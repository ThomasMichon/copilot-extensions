"""Verify the exact packaged master-to-child writer epoch selection."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_dispatch import supervise_cli, supervisor_registration
from agent_dispatch.core_v2.lane_runner import can_run_local_headless_lane_v2
from agent_dispatch.supervise_registration_cli import register_supervise_commands
from agent_dispatch.supervisor_daemon import SupervisorDaemon
from agent_dispatch.supervisor_registration import (
    ManagedUnit, ProcHandle, SelectedEpochLauncher, UnsupportedKind, build_command,
)


class RecordingLauncher:
    def __init__(self) -> None:
        self.launched: list[tuple[str, list[str]]] = []

    def launch(self, reg: dict[str, Any], cmd: list[str]) -> ProcHandle:
        self.launched.append((reg["id"], cmd))
        return cast(ProcHandle, object())


def _arguments(*tokens: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--shared", action="store_true")
    register_supervise_commands(parser.add_subparsers(), handler=lambda _: 0)
    return parser.parse_args(list(tokens))


def _lane(registration: str = "declared:fixture:reviews", **changes: Any) -> dict[str, Any]:
    return {
        "id": registration, "kind": "supervised-lane", "machine": "fixture",
        "env": "default", "spec": {"all_repos": True, "labels": ["review"]}, **changes,
    }


def test_owner_selection_preserves_the_registered_lane_identity_and_siblings() -> None:
    actual = RecordingLauncher()
    registered, sibling = _lane(), _lane("declared:fixture:unselected")
    launcher = SelectedEpochLauncher(actual, [f"{registered['id']}=17"], machine="fixture", env="default")
    ordinary = build_command(registered, python="PY", target_args=("--local",))
    sibling_command = build_command(sibling, python="PY", target_args=("--local",))
    launcher.launch(registered, ordinary)
    launcher.launch(sibling, sibling_command)
    assert actual.launched == [
        (registered["id"], [*ordinary, "--writer-epoch", "17"]),
        (sibling["id"], sibling_command),
    ]
    assert "--writer-epoch" not in ordinary
    args = _arguments(*actual.launched[0][1][3:])
    assert args.supervisor_id == registered["id"] and args.registration_machine == "fixture"
    assert args.registration_env == "default" and args.writer_epoch == 17
    assert can_run_local_headless_lane_v2(args, environ={}, managed_scope=("fixture", "default"))


@pytest.mark.parametrize("wrong_scope", [{"machine": "other"}, {"env": "other"}, {"kind": "placed-supervised-lane"}])
def test_selected_registration_refuses_a_mismatched_target(wrong_scope: dict[str, str]) -> None:
    actual = RecordingLauncher()
    reg = _lane(**wrong_scope)
    launcher = SelectedEpochLauncher(actual, [f"{reg['id']}=17"], machine="fixture", env="default")
    with pytest.raises(OSError, match="exact registered local lane"):
        launcher.launch(reg, ["PY", "-m", "agent_dispatch", "--local", "supervise"])
    assert not actual.launched


@pytest.mark.parametrize("selections", [["a=1", "a=2"], ["a=0"], ["a=+2"], ["a"], ["a=2 "]])
def test_invalid_or_duplicate_master_selection_is_refused(selections: list[str]) -> None:
    with pytest.raises(ValueError, match="unique REGISTRATION=GENERATION"):
        SelectedEpochLauncher(RecordingLauncher(), selections, machine="fixture", env="default")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux local epoch selection")
@pytest.mark.parametrize("binding", ["machine", "supervisor.env"])
def test_packaged_master_uses_installed_binding_without_worktrees_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding: str,
) -> None:
    import contextlib
    from agent_dispatch import identity, procutil, remote_dispatch, supervisor_daemon

    (tmp_path / binding).write_text(
        "fixture\n" if binding == "machine" else "AGENT_DISPATCH_SUPERVISE_MACHINE=fixture\n",
        encoding="utf-8",
    )
    actual = RecordingLauncher()
    reg = _lane()
    captured: list[list[str]] = []

    class FixtureMaster:
        def __init__(self, _client: object, machine: str, env: str, **kwargs: Any) -> None:
            assert (machine, env) == ("fixture", "default")
            self.launcher = kwargs["launcher"]
            self.target_args = kwargs["target_args"]

        def serve(self, **_kwargs: Any) -> int:
            cmd = build_command(reg, python="PY", target_args=self.target_args)
            self.launcher.launch(reg, cmd)
            captured.extend(argv for _, argv in actual.launched)
            return 0

    monkeypatch.setattr(procutil, "relocate_off_payload", lambda: None)
    monkeypatch.setattr(identity, "resolve_machine", lambda: None)
    monkeypatch.setattr(remote_dispatch, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(supervise_cli, "_client", lambda *_, **__: contextlib.nullcontext(object()))
    monkeypatch.setattr(supervise_cli, "configure_file_logging", lambda _: None)
    monkeypatch.setattr(supervisor_registration, "SubprocessLauncher", lambda: actual)
    monkeypatch.setattr(supervisor_daemon, "SupervisorDaemon", FixtureMaster)
    args = _arguments(
        "--local", "supervise", "serve", "--no-declared", "--once",
        "--lane-writer-epoch", f"{reg['id']}=17",
    )
    assert supervise_cli._cmd_supervise_serve(args) == 0
    assert len(captured) == 1 and captured[0][-2:] == ["--writer-epoch", "17"]


@pytest.mark.parametrize("retained", [False, True])
def test_daemon_rejects_selected_companion_before_any_provider_or_retirement(
    monkeypatch: pytest.MonkeyPatch, retained: bool,
) -> None:
    companion = _lane(kind="plugin-companion", spec={"managed_runtime": {"fixture": True}})
    rid = companion["id"]
    actual = RecordingLauncher()
    launcher = SelectedEpochLauncher(actual, [f"{rid}=17"], machine="fixture", env="default")
    daemon = SupervisorDaemon(None, "fixture", "default", launcher=launcher, pool_publication_enabled=False)
    if retained:
        daemon._units[rid] = ManagedUnit(rid, "plugin-companion", "original", registration=companion)
    monkeypatch.setattr(daemon, "_effective_registrations", lambda: {} if retained else {rid: companion})
    monkeypatch.setattr(daemon, "_companion", lambda: pytest.fail("incompatible selection reached companion effects"))
    monkeypatch.setattr(daemon, "_stop", lambda _: pytest.fail("incompatible selection retired a live unit"))
    with pytest.raises(UnsupportedKind, match="exact registered local lane"):
        daemon.reconcile_once()
    assert not actual.launched
    if retained:
        assert daemon._units[rid].fingerprint == "original"


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("non-linux", "identified local Linux master"),
        ("remote-coordinator", "identified local Linux master"),
        ("missing-master-scope", "identified local Linux master"),
        ("missing-machine-identity", "must select this machine's scope"),
        ("different-machine-identity", "must select this machine's scope"),
        ("unreadable-installed-binding", "installed machine binding is unreadable"),
    ],
)
def test_packaged_master_refuses_before_coordinator_or_child_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, message: str,
) -> None:
    from agent_dispatch import identity, procutil, remote_dispatch

    machine = None if case == "missing-master-scope" else "fixture"
    if case == "unreadable-installed-binding":
        (tmp_path / "machine").mkdir()
    elif case != "missing-machine-identity":
        value = "another-machine" if case == "different-machine-identity" else "fixture"
        (tmp_path / "machine").write_text(f"{value}\n", encoding="utf-8")
    monkeypatch.setattr(procutil, "relocate_off_payload", lambda: None)
    monkeypatch.setattr(supervise_cli, "configure_file_logging", lambda _: None)
    monkeypatch.setattr(supervise_cli, "_registration_scope", lambda _: (machine, "default"))
    monkeypatch.setattr(remote_dispatch, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(identity, "resolve_machine", lambda: None)
    monkeypatch.setattr(
        supervisor_registration, "sys", SimpleNamespace(platform="win32" if case == "non-linux" else "linux"),
    )
    monkeypatch.setattr(supervise_cli, "_client", lambda *_, **__: pytest.fail("opened coordinator client"))
    monkeypatch.setattr(supervisor_registration, "SubprocessLauncher", lambda: pytest.fail("built child launcher"))
    args = _arguments(
        "--shared" if case == "remote-coordinator" else "--local",
        "supervise", "serve", "--lane-writer-epoch", "declared:fixture:reviews=17",
    )
    with pytest.raises(SystemExit, match=message):
        supervise_cli._cmd_supervise_serve(args)
