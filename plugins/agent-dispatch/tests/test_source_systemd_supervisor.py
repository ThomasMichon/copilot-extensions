"""The Source unit renderer and entry point use only the selected named lane."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent_dispatch import (
    action_controls,
    early_cli,
    install_paths,
    source_start,
    source_systemd_hold,
    supervise_cli,
    supervisor_native_lifecycle,
)
from agent_dispatch import (
    source_systemd_supervisor as native,
)
from agent_dispatch import (
    supervisor_lane_status as lane,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd registration")


@pytest.mark.parametrize("backend", ["classic", "core-v2"])
@pytest.mark.parametrize("superseded", [False, True])
def test_real_lane_loops_propagate_supersession_but_handle_interrupts(
    backend: str, superseded: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import diagnostic_logs, supervisor, supervisor_retire_signal
    from agent_dispatch.core_v2.lane_runner import _ClassicStatusAdapter

    def impossible_cycle() -> None:
        pytest.fail("the cycle must not start after its callback stopped the lane")

    def stop_lane() -> None:
        if superseded:
            raise lane.LaneSuperseded()
        raise KeyboardInterrupt()

    if backend == "classic":
        monkeypatch.setattr(supervisor, "admit_daemon_instance", lambda *a, **k: nullcontext())
        monkeypatch.setattr(supervisor_retire_signal, "consume_retire_request", lambda _: False)
        monkeypatch.setattr(diagnostic_logs, "maintain_file_logging", lambda: None)
        instance = cast(supervisor.Supervisor, SimpleNamespace(
            event_wake=None, placement_audit=None, _recheck_governance=lambda _: None,
            poll_once=impossible_cycle,
        ))
        serve = supervisor.Supervisor.serve.__get__(instance)
    else:
        serve = _ClassicStatusAdapter(SimpleNamespace(run_cycle=impossible_cycle)).serve
    if superseded:
        with pytest.raises(lane.LaneSuperseded):
            serve(on_cycle_start=stop_lane)
    else:
        serve(on_cycle_start=stop_lane)


@pytest.fixture
def selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    suite = tmp_path / ".copilot-extensions"
    root = suite / "apps" / "agent-dispatch"
    path = root / "supervisors" / "alpha.env"
    path.parent.mkdir(parents=True)
    path.write_text('AGENT_DISPATCH_SUPERVISE_LABELS="ingest,curate"\n', encoding="utf-8")
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(root))
    monkeypatch.setattr(sys, "argv", ["agent-dispatch"])
    return root, path


@pytest.mark.parametrize("name", ["alpha", "-alpha"])
def test_render_then_start_named_lane_without_loading_peers(
    selected: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    root, profile = selected
    if profile.stem != name:
        profile = profile.rename(profile.with_name(f"{name}.env"))
    (profile.parent / "unrelated.env").write_text("not valid or selected\n", encoding="utf-8")
    with profile.open("a", encoding="utf-8") as stream:
        stream.write('SYNTHETIC_LITERAL="$HOME-testing"\n')
    calls: list[tuple[list[str], str, str, str, str]] = []

    def launch(args: argparse.Namespace) -> int:
        import os

        calls.append((
            args.label, os.environ[lane.PROFILE_ENV], os.environ[lane.GENERATION_ENV],
            os.environ["AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT"],
            os.environ["SYNTHETIC_LITERAL"],
        ))
        return 0

    monkeypatch.setattr(supervise_cli, "_cmd_supervise", launch)
    monkeypatch.setattr(
        action_controls, "action_decision",
        lambda *a, **kw: SimpleNamespace(inhibited=False, error=None),
    )
    monkeypatch.setattr(install_paths, "coordinator_config_identity", lambda *a, **kw: "approved")
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit",
        lambda: native._scoped_names(root, name)[1],
    )
    from agent_dispatch.__main__ import main

    assert main([native.COMMAND, "render", "--", name]) == 0
    body = capsys.readouterr().out
    assert f"WorkingDirectory={root}" in body
    assert f"agent-dispatch {native.COMMAND} run -- {name}" in body
    assert "ingest" not in body and "curate" not in body and "EnvironmentFile=" not in body
    assert not calls

    (root.parent.parent / "maintenance.json").write_text(json.dumps({
        "version": 1, "status": "complete", "ownerSessionId": "fixture",
        "startedAt": "2026-01-01T00:00:00Z", "summary": "fixture",
    }), encoding="utf-8")
    exec_start = next(line for line in body.splitlines() if line.startswith("ExecStart="))
    unit_argv = exec_start.split()[1:]
    assert early_cli.dispatch(unit_argv) == 0
    assert calls == [(
        ["ingest", "curate"], str(profile), hashlib.sha256(profile.read_bytes()).hexdigest(),
        native._scoped_names(root, name)[1], "$HOME-testing",
    )]
    def superseded(_args: argparse.Namespace) -> int:
        assert lane.RESTART_NATIVE_LANE.get()
        raise lane.LaneSuperseded()

    monkeypatch.setattr(supervise_cli, "_cmd_supervise", superseded)
    assert early_cli.dispatch(unit_argv) == 75
    assert not lane.RESTART_NATIVE_LANE.get()
    monkeypatch.setattr(supervisor_native_lifecycle, "native_restart_unit", lambda: None)
    assert early_cli.dispatch(unit_argv) == 78
    assert len(calls) == 1


@pytest.mark.parametrize("fence", ["maintenance", "maintenance.json", "footprint-migration/fence"])
def test_boot_stays_inert_while_migration_or_maintenance_holds(
    selected: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fence: str,
) -> None:
    root, _ = selected
    marker = root.parent.parent / fence
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    monkeypatch.setattr(supervise_cli, "_cmd_supervise", lambda _: pytest.fail("must not start"))
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 78


@pytest.mark.parametrize(
    "after_wait", [
        "permit", "generation", "operator", "unit", "expiry", "staged-release", "between-reads",
        "standing-marker", "during-inspection", "first-observation", "open-race",
        "first-release-gap", "first-no-completion", "late-completion", "late-proved-completion",
        "owner-oversleep", "caller-oversleep", "ordinary-read-overrun",
    ],
)
def test_finite_maintenance_wait_and_exact_readmission(
    selected: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, after_wait: str,
) -> None:
    root, _ = selected
    suite = root.parent.parent
    marker, notice_path = suite / "maintenance", suite / "maintenance.json"
    marker.touch()
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    notice = {
        "version": 1, "status": "active", "ownerSessionId": "fixture",
        "startedAt": "2026-12-01T00:00:00Z", "summary": "fixture",
    }
    notice_path.write_text(json.dumps({
        **notice,
        "owner": "worktree-manager footprint migrate:fixture",
        "host": socket.gethostname(), "pid": os.getpid(), "reason": "fixture",
        "enteredAt": notice["startedAt"], "expectedUntil": "2026-12-01T00:01:30Z",
        "token": "fixture-data" * 4,
    }))
    clock = 0.0
    active_root = root
    waits: list[float] = []
    starts: list[bool] = []
    await_release = source_systemd_hold.await_release
    read_record = source_systemd_hold._read
    from agent_dispatch import _installation_context

    inspect_maintenance = getattr(_installation_context, "_maintenance_inspection", None)
    assert callable(inspect_maintenance)

    def release_records() -> None:
        notice_path.unlink()
        marker.unlink()
        notice_path.write_text(json.dumps({**notice, "status": "complete"}))

    real_open = os.open

    def open_record(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int,
                    mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if after_wait == "open-race" and clock == 31 and path == notice_path and marker.exists():
            release_records()
            raise FileNotFoundError(path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def observe(path: Path) -> tuple[bytes, os.stat_result] | None:
        nonlocal clock
        original = read_record(path)
        if after_wait == "ordinary-read-overrun" and clock == 1 and path == notice_path:
            clock = 91
        if clock == 31 and path == marker and original is not None:
            if after_wait == "between-reads":
                marker.unlink()
                notice_path.write_text(json.dumps({**notice, "status": "complete"}))
            elif after_wait == "standing-marker":
                notice_path.write_text(json.dumps({**notice, "status": "complete"}))
        return original

    def inspect(**kwargs: object) -> object:
        if (after_wait, clock) in {
            ("during-inspection", 31), ("first-observation", 0), ("late-proved-completion", 31),
        }:
            release_records()
        elif after_wait in {
            "first-release-gap", "first-no-completion", "late-completion",
        } and clock == 0:
            notice_path.unlink()
            marker.unlink()
        return inspect_maintenance(**kwargs)

    def sleep(delay: float) -> None:
        nonlocal clock, active_root
        assert not starts
        waits.append(delay)
        clock += delay
        if after_wait in {"owner-oversleep", "caller-oversleep", "ordinary-read-overrun"}:
            release_records()
            clock = {"owner-oversleep": 91, "caller-oversleep": 3,
                     "ordinary-read-overrun": 1}[after_wait]
            return
        if after_wait == "late-completion":
            clock = 4
            notice_path.write_text(json.dumps({**notice, "status": "complete"}))
            return
        if after_wait == "late-proved-completion":
            if delay < 1:
                clock = 91
            return
        if after_wait in {"first-release-gap", "first-no-completion"}:
            assert not marker.exists()
            if after_wait == "first-release-gap" and len(waits) == 2:
                notice_path.write_text(json.dumps({**notice, "status": "complete"}))
            return
        if after_wait in {
            "between-reads", "standing-marker", "during-inspection", "first-observation",
            "open-race",
        }:
            return
        if after_wait == "staged-release":
            if clock == 31:
                notice_path.unlink()
                assert marker.is_file()
            elif clock == 61:
                marker.unlink()
                notice_path.write_text(json.dumps({**notice, "status": "complete"}))
            return
        if clock >= 61 and after_wait != "expiry" and marker.exists():
            marker.unlink()
            notice_path.write_text(json.dumps({**notice, "status": "complete"}))
            if after_wait == "generation":
                active_root = suite

    def fake_wait(root: Path, validate: Callable[[], None], **_: object) -> bool:
        return await_release(
            root, validate, clock=lambda: clock,
            deadline=2.0 if after_wait == "caller-oversleep" else None,
            wall=lambda: start.timestamp() + clock, sleep=sleep,
        )

    def launch(_: argparse.Namespace) -> int:
        starts.append(True)
        return 0

    monkeypatch.setattr(source_systemd_hold, "await_release", fake_wait)
    monkeypatch.setattr(source_systemd_hold, "_read", observe)
    monkeypatch.setattr(os, "open", open_record)
    monkeypatch.setattr(_installation_context, "_maintenance_inspection", inspect)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: active_root)
    monkeypatch.setattr(supervise_cli, "_cmd_supervise", launch)
    monkeypatch.setattr(install_paths, "coordinator_config_identity", lambda *a, **kw: "approved")
    monkeypatch.setattr(
        action_controls, "action_decision",
        lambda *a, **kw: SimpleNamespace(inhibited=after_wait == "operator", error=None),
    )
    monkeypatch.setattr(
        supervisor_native_lifecycle, "native_restart_unit",
        lambda: None if after_wait == "unit" else native._scoped_names(root, "alpha")[1],
    )
    retry_cases = {"between-reads", "during-inspection", "first-observation", "open-race"}
    admitted = after_wait in retry_cases | {"permit", "staged-release", "first-release-gap"}
    assert early_cli.dispatch([native.COMMAND, "run", "--", "alpha"]) == (0 if admitted else 78)
    if after_wait == "first-release-gap":
        assert waits == [0.1, 0.1] and starts == [True]
        return
    if after_wait == "first-no-completion":
        assert sum(waits) == pytest.approx(3.0) and not starts
        return
    if after_wait == "late-completion":
        assert waits == [0.1] and clock == 4 and not starts
        return
    if after_wait == "late-proved-completion":
        assert waits == [1, 2, 4, 8, 16, 0.1] and clock == 91 and not starts
        return
    if after_wait in {"owner-oversleep", "caller-oversleep", "ordinary-read-overrun"}:
        assert waits == [1] and not starts
        assert json.loads(notice_path.read_text())["status"] == "complete"
        return
    if after_wait == "standing-marker":
        assert waits == [1, 2, 4, 8, 16] and marker.is_file() and not starts
        return
    if after_wait in retry_cases:
        expected = [] if after_wait == "first-observation" else [1, 2, 4, 8, 16]
        assert waits == [*expected, 0.1] and starts == [True]
        return
    assert waits[:6] == [1, 2, 4, 8, 16, 30]
    assert waits[6:] == ([29] if after_wait == "expiry" else [])
    assert starts == ([True] if admitted else [])


@pytest.mark.parametrize("outcome", ["released", "foreign", "wait-budget", "final-stat"])
def test_migration_retry_requires_exact_local_inode_and_owner(
    selected: tuple[Path, Path], outcome: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil._daemon_instance_identity import birth_identity

    root, _ = selected
    directory = root.parent.parent / "footprint-migration"
    directory.mkdir()
    fence = directory / "fence"
    pid = os.getpid()
    fence.write_text(f"{pid} 9000 migration-fixture\n", encoding="ascii")
    link = directory / ".fence-owner-0"
    os.link(fence, link)
    scope = hashlib.sha256("\0".join((
        sys.platform, socket.gethostname(),
        Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip(),
        os.readlink("/proc/self/ns/pid"),
    )).encode()).hexdigest()
    info = link.stat()
    link.with_suffix(".json").write_text(json.dumps({
        "version": 1, "pid": pid, "migrationId": "migration-fixture",
        "fileId": [info.st_dev, info.st_ino], "start": birth_identity(pid).rsplit(":", 1)[-1],
        "scope": scope if outcome != "foreign" else "not-local",
    }))
    waits: list[float] = []
    owned = source_systemd_hold._owned
    reads = 0

    def stat_record(path: Path) -> os.stat_result:
        nonlocal reads
        if path == fence:
            reads += 1
            if outcome == "final-stat" and reads == 3:
                fence.unlink()
        return owned(path)

    monkeypatch.setattr(source_systemd_hold, "_owned", stat_record)

    def sleep(delay: float) -> None:
        waits.append(delay)
        if outcome == "released":
            fence.unlink()

    def admit() -> bool:
        return source_systemd_hold.await_release(
            root, lambda: None, deadline=3.0, clock=lambda: sum(waits),
            wall=lambda: 1.0 + sum(waits), sleep=sleep,
        )

    if outcome == "released":
        assert admit() and waits == [1]
    elif outcome == "final-stat":
        assert admit() and waits == [0.1] and not fence.exists()
    elif outcome == "foreign":
        with pytest.raises(ValueError, match="matching live owner"):
            admit()
        assert not waits
    else:
        with pytest.raises(ValueError, match="wait budget"):
            admit()
        assert waits == [1, 2] and fence.is_file()


def test_refuses_duplicate_master_custody_and_unselected_footprint(
    selected: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = selected
    monkeypatch.setattr(supervise_cli, "_cmd_supervise", lambda _: pytest.fail("must not start"))
    (root / "supervisor.env").write_text("AGENT_DISPATCH_SUPERVISE_MODE=serve\n", encoding="utf-8")
    assert early_cli.dispatch([native.COMMAND, "render", "alpha"]) == 78
    (root.parent.parent / "install-footprint").write_text("legacy\n", encoding="ascii")
    assert early_cli.dispatch([native.COMMAND, "run", "alpha"]) == 78
