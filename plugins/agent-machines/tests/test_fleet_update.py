"""Tests for agent-machines' fleet-update tier -- mirrors the shape of
``test_self_update.py``'s scheduling-engine coverage (manifest validation,
resource selection, locking, register/reconcile/status, CLI, and the Linux
systemd --user path), scoped to fleet-update's single ``sweep`` tier and its
much simpler business logic (one subprocess call to ``worktree-manager
update`` instead of self-update's dtssh/repo-sweep steps).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, NoReturn

import pytest

from agent_machines import __main__ as cli
from agent_machines import (
    cli_fleet_update,
    fleet_update,
    fleet_update_lock,
    fleet_update_state,
    fleet_update_tasks,
    reconcile,
    resources,
    validator,
)
from agent_machines.manifest import ManifestError, RequirementPackage, load_package
from agent_machines.reconcile import plan
from agent_machines.resources import ResourceContext, Runner, apply_resources, resolve_resources
from agent_machines.scheduler_retirement import SchedulerRunner

from ._helpers import base_package, write_package
from ._manager_compatibility_helpers import unit_guarded_manager_update
from ._scheduler_safety_helpers import fixture_unit_properties

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _real_transaction_lock_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    from zdd import cutover_lock

    monkeypatch.setattr(cutover_lock, "sys", SimpleNamespace(platform=sys.platform))
    monkeypatch.setattr(fleet_update, "run_compatible_manager_update", unit_guarded_manager_update)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def _pkg(
    tmp_path: Path,
    name: str,
    resources: list[dict[str, Any]],
    *,
    authority: int | None = None,
) -> RequirementPackage:
    data = base_package(
        name=name,
        schema_version=4,
        gate=["box-1"],
        manage={},
        resources=resources,
    )
    if authority is not None:
        data["authority"] = authority
    path = write_package(tmp_path / name.replace("/", "_"), "pkg.yaml", data)
    return load_package(path, source_repo=name.split("/")[0])


def _ctx(tmp_path: Path, runner: Runner, plat: str="windows") -> ResourceContext:
    return ResourceContext(
        home=tmp_path, repo_paths={"acme": tmp_path}, platform=plat, runner=runner
    )


class _FakeMutex:
    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.released = False
        self.closed = False

    def try_acquire(self) -> str:
        return self.outcome

    def release(self) -> None:
        self.released = True

    def close(self) -> None:
        self.closed = True


def _task_snapshot(
    tier: str,
    *,
    present: bool,
    matching: bool = True,
    enabled: bool | None = True,
    home: Path | None = None,
) -> fleet_update_tasks.ScheduledTaskSnapshot:
    return fleet_update_tasks.ScheduledTaskSnapshot(
        task_name=fleet_update_state.TIER_SPECS[tier].task_name,
        present=present,
        enabled=enabled,
        logon_type="Interactive" if present else None,
        description=fleet_update.task_description(tier) if present else None,
        execute="conhost.exe" if present else None,
        arguments=fleet_update_tasks.task_action_arguments(tier, home=home),
        working_directory=fleet_update_tasks.task_working_directory(home),
        matching=matching,
        state="Ready" if present else None,
        task_path="\\", action_count=1, trigger_count=1, run_level="Limited",
        trigger_kind=fleet_update_state.TIER_SPECS[tier].schedule_kind,
        trigger_value=fleet_update_state.TIER_SPECS[tier].schedule_value,
        observed_user=r"EXAMPLE\User", user_id=r"EXAMPLE\User",
        start_boundary="2026-01-02T04:00:00", end_boundary="",
        repetition_seconds=0, execution_limit_seconds=0, random_delay_seconds=0,
        disallow_start_if_on_batteries=False, stop_if_going_on_batteries=False,
        start_when_available=True,
    )


# --------------------------------------------------------------------------- #
# Manifest validation + resource selection
# --------------------------------------------------------------------------- #
def test_manifest_accepts_fleet_update_resource_and_rejects_bad_tier(tmp_path: Path) -> None:
    package = _pkg(
        tmp_path,
        "acme/fleet",
        [{"type": "fleet-update", "tier": "sweep"}],
    )
    assert package.resources[0]["tier"] == "sweep"
    with pytest.raises(ManifestError, match="fleet-update tier"):
        _pkg(
            tmp_path,
            "acme/invalid",
            [{"type": "fleet-update", "tier": "watchdog"}],
        )


def test_fleet_update_resource_selects_highest_authority_and_equal_highest_conflicts(
    tmp_path: Path,
) -> None:
    disabled = _pkg(
        tmp_path,
        "acme/disabled",
        [{"type": "fleet-update", "tier": "sweep", "state": "absent"}],
        authority=0,
    )
    enabled = _pkg(
        tmp_path,
        "acme/enabled",
        [{"type": "fleet-update", "tier": "sweep", "state": "present"}],
        authority=10,
    )
    resolved, findings = resolve_resources([disabled, enabled], "box-1", "windows")
    sweep = next(resource for resource in resolved if resource.type == "fleet-update")
    assert sweep.desired["state"] == "present"
    assert any(finding.code == "authority-supersession" for finding in findings)
    equal = _pkg(
        tmp_path,
        "acme/equal",
        [{"type": "fleet-update", "tier": "sweep", "state": "absent"}],
        authority=10,
    )
    _, equal_findings = resolve_resources([equal, enabled], "box-1", "windows")
    assert any(finding.code == "resource-conflict" for finding in equal_findings)


def test_plan_includes_fleet_update_observed_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    fleet_update_state.write_status(
        tmp_path,
        "sweep",
        attempt="2026-09-14T09:00:00+00:00",
        success="2026-09-14T09:05:00+00:00",
    )
    package = _pkg(
        tmp_path,
        "acme/fleet",
        [{"type": "fleet-update", "tier": "sweep"}],
    )
    current = plan([package], "box-1", "windows")
    resource = next(item for item in current.resources if item["type"] == "fleet-update")
    assert resource["observed"] == {
        "last_attempt": "2026-09-14T09:00:00+00:00",
        "last_success": "2026-09-14T09:05:00+00:00",
    }
    assert "last-attempt=2026-09-14T09:00:00+00:00" in resource["summary"]


# --------------------------------------------------------------------------- #
# run_tier
# --------------------------------------------------------------------------- #
def test_run_noops_when_tier_not_opted_in() -> None:
    result = fleet_update.run_tier("sweep", opted_in=False)
    assert result.ok is True
    assert result.status == "noop"
    assert result.detail == "tier 'sweep' is not opted in"


def test_run_tier_rejects_unknown_tier() -> None:
    with pytest.raises(ValueError, match="unknown fleet-update tier"):
        fleet_update.run_tier("nightly", opted_in=True)


def test_run_tier_invokes_worktree_manager_update_and_records_success(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], timeout: float=3600) -> fleet_update.CommandResult:
        calls.append(argv)
        return fleet_update.CommandResult(argv, 0, "updated 12 plugins", "")

    result = fleet_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.ok is True
    assert result.status == "ok"
    assert calls == [[
        "worktree-manager", "update", "--auto", "--automatic-trigger", "legacy-agent-machines",
    ]]
    assert result.success_at is not None
    status = fleet_update_state.tier_status(tmp_path, "sweep")
    assert status.last_success == result.success_at


def test_run_tier_reports_error_when_worktree_manager_update_fails(tmp_path: Path) -> None:
    def runner(argv: list[str], timeout: float=3600) -> fleet_update.CommandResult:
        return fleet_update.CommandResult(argv, 1, "", "network unreachable")

    result = fleet_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert result.ok is False
    assert result.status == "error"
    assert "network unreachable" in result.detail
    status = fleet_update_state.tier_status(tmp_path, "sweep")
    assert status.last_success is None


@pytest.mark.parametrize(("returncode", "detail", "expected"), [
    (3, "automatic-update KillSwitch active; nothing ran", "noop"),
    (3, "engine configuration is unavailable", "error"),
    (1, "automatic-update KillSwitch active; nothing ran", "error"),
])
def test_held_fleet_update_preserves_no_work_without_recording_success(
    tmp_path: Path, returncode: int, detail: str, expected: str,
) -> None:
    previous = "2026-09-14T09:05:00+00:00"
    fleet_update_state.write_status(tmp_path, "sweep", success=previous)
    calls = []

    def runner(argv: list[str], timeout: float=3600) -> fleet_update.CommandResult:
        calls.append(argv)
        return fleet_update.CommandResult(argv, returncode, "", detail)

    result = fleet_update.run_tier("sweep", opted_in=True, runner=runner, home=tmp_path)
    assert calls == [[
        "worktree-manager", "update", "--auto", "--automatic-trigger", "legacy-agent-machines",
    ]]
    assert result.status == result.steps[0].status == expected
    assert result.ok is (expected == "noop")
    assert detail in result.detail
    assert result.success_at is None
    status = fleet_update_state.tier_status(tmp_path, "sweep")
    assert status.last_attempt == result.attempted_at
    assert status.last_success == previous


def test_run_tier_converts_unexpected_exception_into_error_result_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mirrors self_update.run_tier's own safety-net test: an unexpected
    exception from the runner must come back as a normal error `RunResult`
    (lock released, `last_attempt` recorded) instead of propagating past
    `run_tier` and crashing the whole `fleet-update run` CLI invocation."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    created_mutexes: list[_FakeMutex] = []

    def _make_mutex(_name: str) -> _FakeMutex:
        mutex = _FakeMutex("acquired")
        created_mutexes.append(mutex)
        return mutex

    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", _make_mutex)
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))

    def boom(argv: list[str], timeout: float=3600) -> NoReturn:
        raise RuntimeError("boom")

    result = fleet_update.run_tier("sweep", opted_in=True, runner=boom, home=tmp_path)

    assert result.status == "error"
    assert "boom" in result.detail
    assert result.attempted_at is not None
    assert len(created_mutexes) == 1
    assert created_mutexes[0].released is True
    assert created_mutexes[0].closed is True
    assert not fleet_update_state.lock_path("sweep", tmp_path).exists()


def test_default_command_runner_tree_kills_job_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same bug class as self_update_types.default_command_runner: a hung
    child (and any grandchildren it spawned) must be torn down as a whole
    Job, not just the immediate process, or a surviving grandchild can keep
    the stdout pipe open and hang `communicate()` forever past the timeout."""
    closed = {"job": False}

    class _FakeJob:
        def close(self) -> None:
            closed["job"] = True

    class _Proc:
        returncode = None
        killed = False

        def communicate(self, timeout: float | None=None) -> tuple[str, str]:
            assert timeout is not None
            if not closed["job"]:
                raise subprocess.TimeoutExpired(cmd="slow", timeout=timeout)
            return "partial", ""

        def kill(self) -> None:
            self.killed = True

    proc = _Proc()

    def fake_spawn(argv: list[str], **kwargs: Any) -> tuple[_Proc, _FakeJob]:
        return proc, _FakeJob()

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(fleet_update, "spawn_sync_in_kill_on_close_job", fake_spawn)
    result = fleet_update.default_command_runner(["slow-command"], timeout=5)

    assert closed["job"] is True
    assert not proc.killed
    assert result.returncode == fleet_update.TIMEOUT_RETURNCODE
    assert "timed out after 5s" in result.stderr
    assert result.stdout == "partial"


def test_default_command_runner_falls_back_to_kill_without_job(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Proc:
        returncode = None
        killed = False

        def communicate(self, timeout: float | None=None) -> tuple[str, str]:
            assert timeout is not None
            if not self.killed:
                raise subprocess.TimeoutExpired(cmd="slow", timeout=timeout)
            return "", ""

        def kill(self) -> None:
            self.killed = True

    proc = _Proc()

    def fake_spawn(argv: list[str], **kwargs: Any) -> tuple[_Proc, None]:
        return proc, None

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(fleet_update, "spawn_sync_in_kill_on_close_job", fake_spawn)
    result = fleet_update.default_command_runner(["slow-command"], timeout=5)

    assert proc.killed is True
    assert result.returncode == fleet_update.TIMEOUT_RETURNCODE


def test_default_command_runner_preserves_partial_output_when_drain_also_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = {"job": False}

    class _FakeJob:
        def close(self) -> None:
            closed["job"] = True

    class _Proc:
        returncode = None

        def communicate(self, timeout: float | None=None) -> tuple[str, str]:
            assert timeout is not None
            if not closed["job"]:
                raise subprocess.TimeoutExpired(cmd="slow", timeout=timeout)
            raise subprocess.TimeoutExpired(
                cmd="slow", timeout=timeout, output="collected-stdout", stderr="collected-stderr"
            )

        def kill(self) -> None:
            pass

    def fake_spawn(argv: list[str], **kwargs: Any) -> tuple[_Proc, _FakeJob]:
        return _Proc(), _FakeJob()

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(fleet_update, "spawn_sync_in_kill_on_close_job", fake_spawn)
    result = fleet_update.default_command_runner(["slow-command"], timeout=5)

    assert closed["job"] is True
    assert result.returncode == fleet_update.TIMEOUT_RETURNCODE
    assert "collected-stdout" in result.stdout
    assert "collected-stderr" in result.stderr


# --------------------------------------------------------------------------- #
# Locking (mirrors self-update's TierLock coverage exactly)
# --------------------------------------------------------------------------- #
def test_lock_refuses_live_owner_without_double_drive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = datetime(2026, 1, 1, tzinfo=UTC)
    fleet_update_state.lock_path("sweep", tmp_path).parent.mkdir(parents=True, exist_ok=True)
    fleet_update_state.lock_path("sweep", tmp_path).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tier": "sweep",
                "pid": 4321,
                "started_at": started.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", lambda _name: _FakeMutex("timeout"))
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("timeout"))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    lock = fleet_update_lock.TierLock(tier="sweep", home=tmp_path)
    acquired, detail = lock.acquire()
    assert acquired is False
    assert "already active" in detail
    assert lock.snapshot is not None
    assert lock.snapshot.pid == 4321


def test_lock_reclaims_dead_owner_only_after_stale_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = datetime(2026, 1, 1, tzinfo=UTC)
    path = fleet_update_state.lock_path("sweep", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tier": "sweep",
                "pid": 4321,
                "started_at": started.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    lock = fleet_update_lock.TierLock(
        tier="sweep",
        home=tmp_path,
        pid=9999,
        now=lambda: started + timedelta(hours=27),
        pid_alive=lambda _pid: False,
    )
    acquired, detail = lock.acquire()
    assert acquired is True
    assert detail == "acquired"
    assert lock.reclaimed is True
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["pid"] == 9999
    lock.release()


def test_tier_lock_acquires_and_releases_on_posix(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX-only lock path")
    lock = fleet_update_lock.TierLock(tier="sweep", home=tmp_path)
    acquired, detail = lock.acquire()
    assert acquired is True
    assert detail == "acquired"
    assert fleet_update_state.lock_path("sweep", tmp_path).exists()
    lock.release()
    assert not fleet_update_state.lock_path("sweep", tmp_path).exists()


def test_tier_lock_refuses_concurrent_holder_on_posix(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX-only lock path")
    first = fleet_update_lock.TierLock(tier="sweep", home=tmp_path, pid=111)
    acquired_first, _ = first.acquire()
    assert acquired_first is True

    second = fleet_update_lock.TierLock(
        tier="sweep", home=tmp_path, pid=222, pid_alive=lambda _p: True
    )
    acquired_second, detail = second.acquire()
    assert acquired_second is False
    assert "already active" in detail
    first.release()


# --------------------------------------------------------------------------- #
# Windows Scheduled Task register/reconcile/status
# --------------------------------------------------------------------------- #
def test_reconcile_task_registers_new_opt_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    state = {"present": False}

    def query(tier: str, *, runner: SchedulerRunner | None=None, resolve_binary: Callable[[str], str | None] | None=None, home: Path | None=None) -> fleet_update_tasks.ScheduledTaskSnapshot:
        return _task_snapshot(tier, present=state["present"])

    def register(tier: str, *, runner: SchedulerRunner | None=None, resolve_binary: Callable[[str], str | None] | None=None, home: Path | None=None) -> fleet_update.CommandResult:
        state["present"] = True
        return fleet_update.CommandResult(["pwsh"], 0, "", "")

    monkeypatch.setattr(fleet_update_tasks, "query_scheduled_task", query)
    monkeypatch.setattr(fleet_update_tasks, "register_scheduled_task", register)
    result = fleet_update.reconcile_scheduled_task("sweep", desired_present=True, home=tmp_path)
    assert result.status == "changed"
    assert result.changed is True
    assert result.snapshot is not None and result.snapshot.present is True


def test_register_scheduled_task_daily_has_no_repetition_parameters() -> None:
    captured: dict[str, list[str]] = {}

    def fake_runner(argv: list[str], *, timeout: float=300) -> fleet_update.CommandResult:
        captured["argv"] = argv
        return fleet_update.CommandResult(
            argv, 0, json.dumps({
                "present": False, "task_name": fleet_update_tasks.TIER_SPECS["sweep"].task_name,
                "task_path": "\\", "observed_user": r"EXAMPLE\User",
            }) if "ConvertTo-Json" in argv[-1] else "",
        )

    fleet_update_tasks.register_scheduled_task(
        "sweep",
        runner=fake_runner,
        resolve_binary=lambda name: f"/usr/bin/{name}",
        home=Path("/home/operator"),
    )
    script = captured["argv"][-1]
    assert "-Daily -At '4:00AM' -DaysInterval 1" in script
    assert "-RepetitionInterval" not in script


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_task_action_arguments_uses_guarded_agent_machines_binstub(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    home = Path(r"C:\Users\operator" if platform == "win32" else "/home/operator")
    args = fleet_update_tasks.task_action_arguments("sweep", home=home)
    if platform == "win32":
        assert args.startswith("--headless cmd.exe /c ")
        assert r"C:\Users\operator\.local\bin\agent-machines.cmd" in args
    else:
        assert args.startswith("--headless ")
        assert fleet_update_tasks._linux_exec_start("sweep", home=home).endswith(
            " fleet-update run --tier sweep"
        )
    assert args.endswith(" fleet-update run --tier sweep")
    assert "self-update" not in args
    assert "worktree-manager.cmd" not in args
    assert "--automatic-trigger" not in args


@pytest.mark.parametrize("home", [r"C:\Users\operator", r"C:\Users\operator name"])
def test_task_definition_matches_its_own_generated_arguments(monkeypatch: pytest.MonkeyPatch, home: str | Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    home = Path(home)
    snapshot = _task_snapshot("sweep", present=True, home=home)
    assert fleet_update_tasks.task_definition_matches(snapshot, "sweep", home=home)
    from dataclasses import replace

    assert snapshot.arguments is not None
    for marker in ("", " --tier other", " --tier sweep --tier sweep", " --TIER sweep"):
        invalid = replace(snapshot, arguments=snapshot.arguments.replace(" --tier sweep", marker))
        assert not fleet_update_tasks.task_definition_matches(invalid, "sweep", home=home)
    for old, new in ((" fleet-update", " FLEET-UPDATE"), ("--headless", "--HEADLESS")):
        invalid = replace(snapshot, arguments=snapshot.arguments.replace(old, new))
        assert not fleet_update_tasks.task_definition_matches(invalid, "sweep", home=home)
    quoted = replace(snapshot, arguments=snapshot.arguments.replace(" --tier", ' "--tier"'))
    assert not fleet_update_tasks.task_definition_matches(quoted, "sweep", home=home)
    path_case = replace(snapshot, arguments=snapshot.arguments.replace(
        "agent-machines.cmd", "AGENT-MACHINES.CMD",
    ))
    assert fleet_update_tasks.task_definition_matches(path_case, "sweep", home=home)


def test_reconcile_task_defers_to_elevated_install_when_registration_is_denied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(
        fleet_update_tasks,
        "query_scheduled_task",
        lambda tier, **kwargs: _task_snapshot(tier, present=False, matching=False),
    )
    monkeypatch.setattr(
        fleet_update_tasks,
        "register_scheduled_task",
        lambda tier, **kwargs: fleet_update.CommandResult(["pwsh"], 1, "", "Access is denied."),
    )
    result = fleet_update.reconcile_scheduled_task("sweep", desired_present=True, home=tmp_path)
    assert result.status == "deferred"
    assert result.ok is False
    assert result.commands == [["agent-machines", "fleet-update", "install", "--tier", "sweep"]]
    assert "run once from an elevated PowerShell" in result.detail


def test_reconcile_task_removes_opted_out_task_without_retry_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(fleet_update_lock, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    monkeypatch.setattr(fleet_update_state, "_WindowsMutex", lambda _name: _FakeMutex("acquired"))
    calls: list[str] = []
    monkeypatch.setattr(
        fleet_update_tasks,
        "query_scheduled_task",
        lambda tier, **kwargs: _task_snapshot(
            tier, present=not calls, matching=True, enabled=True, home=kwargs.get("home"),
        ),
    )

    def unregister(tier: str, *, runner: SchedulerRunner | None=None, resolve_binary: Callable[[str], str | None] | None=None, home: Path | None=None) -> fleet_update.CommandResult:
        calls.append(tier)
        return fleet_update.CommandResult(["pwsh"], 0, "", "")

    monkeypatch.setattr(fleet_update_tasks, "unregister_scheduled_task", unregister)
    result = fleet_update.reconcile_scheduled_task("sweep", desired_present=False, home=tmp_path)
    assert result.status == "changed"
    assert result.changed is True
    assert calls == ["sweep"]
    assert "elevated PowerShell" not in result.detail


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_fleet_update_run_emits_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        cli_fleet_update,
        "_resolve_machine_identity",
        lambda args: type(
            "Identity",
            (),
            {"canonical": "box-1", "accepted": ("box-1",), "warnings": [], "raw": "box-1"},
        )(),
    )
    monkeypatch.setattr(cli_fleet_update, "_emit_identity_warnings", lambda identity: None)
    monkeypatch.setattr(
        cli_fleet_update, "_collect_all_packages", lambda machine, accepted_machines=None: []
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_union",
        lambda packages, machine, accepted_machines=None: [],
    )
    monkeypatch.setattr(
        validator, "validate", lambda resolved, machine, plat=None: []
    )
    monkeypatch.setattr(
        resources, "resolve_resources", lambda resolved, machine, plat: ([], [])
    )
    monkeypatch.setattr(
        fleet_update,
        "run_tier",
        lambda tier, **kwargs: fleet_update.RunResult(
            tier=tier,
            status="noop",
            opted_in=False,
            detail="tier 'sweep' is not opted in",
        ),
    )
    rc = cli.main(["fleet-update", "run", "--tier", "sweep", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["tier"] == "sweep"
    assert payload["status"] == "noop"


def test_cli_fleet_update_install_skips_non_opted_in_tier_without_registration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli_fleet_update,
        "_resolve_machine_identity",
        lambda args: type(
            "Identity",
            (),
            {"canonical": "box-1", "accepted": ("box-1",), "warnings": [], "raw": "box-1"},
        )(),
    )
    monkeypatch.setattr(cli_fleet_update, "_emit_identity_warnings", lambda identity: None)
    monkeypatch.setattr(
        cli_fleet_update, "_collect_all_packages", lambda machine, accepted_machines=None: []
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_union",
        lambda packages, machine, accepted_machines=None: [],
    )
    monkeypatch.setattr(
        validator, "validate", lambda resolved, machine, plat=None: []
    )
    monkeypatch.setattr(
        resources, "resolve_resources", lambda resolved, machine, plat: ([], [])
    )
    registered = []
    monkeypatch.setattr(
        fleet_update,
        "reconcile_scheduled_task",
        lambda tier, **kwargs: registered.append(tier),
    )
    rc = cli.main(["fleet-update", "install", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert registered == []
    assert payload["tiers"][0]["status"] == "skipped"


def test_cli_fleet_update_status_emits_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        cli_fleet_update,
        "_resolve_machine_identity",
        lambda args: type(
            "Identity",
            (),
            {"canonical": "box-1", "accepted": ("box-1",), "warnings": [], "raw": "box-1"},
        )(),
    )
    monkeypatch.setattr(cli_fleet_update, "_emit_identity_warnings", lambda identity: None)
    monkeypatch.setattr(
        cli_fleet_update, "_collect_all_packages", lambda machine, accepted_machines=None: []
    )
    monkeypatch.setattr(
        reconcile,
        "resolve_union",
        lambda packages, machine, accepted_machines=None: [],
    )
    monkeypatch.setattr(
        validator, "validate", lambda resolved, machine, plat=None: []
    )
    monkeypatch.setattr(
        resources, "resolve_resources", lambda resolved, machine, plat: ([], [])
    )
    monkeypatch.setattr(
        fleet_update,
        "scheduled_task_status",
        lambda tier, **kwargs: fleet_update_tasks.ScheduledTaskStatus(
            tier=tier,
            opted_in=False,
            task_name=fleet_update_state.TIER_SPECS[tier].task_name,
            registered=False,
            detail="Scheduled Task is not registered",
        ),
    )
    rc = cli.main(["fleet-update", "status", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["tiers"][0]["registered"] is False


# --------------------------------------------------------------------------- #
# Linux/WSL: systemd --user timers
# --------------------------------------------------------------------------- #
def test_render_linux_timer_unit_daily() -> None:
    unit = fleet_update_tasks.render_linux_timer_unit("sweep")
    assert "OnCalendar=*-*-* 04:00:00" in unit
    assert "Persistent=true" in unit


def test_render_linux_service_unit_includes_workdir(tmp_path: Path) -> None:
    unit = fleet_update_tasks.render_linux_service_unit("sweep", home=tmp_path)
    assert "Type=oneshot" in unit
    assert str(tmp_path / ".agent-machines") in unit
    assert "agent-machines" in unit
    assert "fleet-update run --tier sweep" in unit


def test_render_linux_service_unit_sets_path_environment_for_local_bin(tmp_path: Path) -> None:
    """Regression: see the identical test/comment in test_self_update.py --
    the same systemd --user minimal-PATH gap affects this sibling sweep too
    (its `worktree-manager` binstub, and anything it shells out to, also
    lives only in `~/.local/bin`)."""
    if sys.platform == "win32":
        pytest.skip("Linux systemd unit rendering assumes a POSIX host")
    unit = fleet_update_tasks.render_linux_service_unit("sweep", home=tmp_path)
    assert f"Environment=PATH={tmp_path}/.local/bin:" in unit


def test_render_linux_service_unit_quotes_path_for_home_with_whitespace(tmp_path: Path) -> None:
    """See the identical test in test_self_update.py -- same quoting fix,
    same _systemd_quote helper (duplicated per-module by design)."""
    if sys.platform == "win32":
        pytest.skip("Linux systemd unit rendering assumes a POSIX host")
    spacey_home = tmp_path / "Build User"
    unit = fleet_update_tasks.render_linux_service_unit("sweep", home=spacey_home)
    assert f'Environment="PATH={spacey_home}/.local/bin:' in unit


def test_linux_systemd_user_available_false_without_binary() -> None:
    assert (
        fleet_update_tasks.linux_systemd_user_available(
            resolve_binary=lambda _b: None,
            runner=lambda *a, **k: pytest.fail("missing systemctl must not reach runner"),
        )
        is False
    )


def _fake_command_result(argv: list[str], returncode: int, stdout: str="") -> fleet_update.CommandResult:
    return fleet_update.CommandResult(argv, returncode, stdout, "")


def test_query_systemd_timer_matches_after_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    buses = private_scheduler_manager(tmp_path, "fleet")

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        if "show" in argv:
            return _fake_command_result(
                argv, 0,
                fixture_unit_properties(argv[3], fleet_update_tasks._linux_unit_dir(tmp_path)),
            )
        if "is-system-running" in argv:
            return _fake_command_result(argv, 0, "running\n")
        if "is-enabled" in argv:
            return _fake_command_result(argv, 0, "enabled\n")
        if "is-active" in argv:
            return _fake_command_result(argv, 0, "active\n")
        return _fake_command_result(argv, 0)

    fleet_update_tasks.register_systemd_timer(
        "sweep", runner=runner, resolve_binary=lambda name: f"/usr/bin/{name}", home=tmp_path
    )
    snapshot = fleet_update_tasks.query_systemd_timer(
        "sweep",
        runner=runner,
        resolve_binary=lambda name: f"/usr/bin/{name}",
        home=tmp_path,
    )
    assert snapshot.present is True
    assert not snapshot.unavailable and not snapshot.definition_verified
    assert snapshot.enabled is None and snapshot.state is None
    assert not snapshot.matching and snapshot.execute is None
    assert not any(
        call.member in {"RefUnit", "GetAll", "Reload", "StartUnit"} for call in buses[-1].calls
    )


def test_unregister_systemd_timer_removes_units_and_disables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    buses = private_scheduler_manager(tmp_path, "fleet")
    calls = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        calls.append(argv)
        if argv[2] == "show":
            return _fake_command_result(
                argv, 0,
                fixture_unit_properties(argv[3], fleet_update_tasks._linux_unit_dir(tmp_path)),
            )
        return _fake_command_result(argv, 0)

    fleet_update_tasks.register_systemd_timer(
        "sweep", runner=runner, resolve_binary=lambda name: f"/usr/bin/{name}", home=tmp_path
    )
    fleet_update_tasks.unregister_systemd_timer(
        "sweep", runner=runner, resolve_binary=lambda name: f"/usr/bin/{name}", home=tmp_path
    )
    assert not fleet_update_tasks._linux_service_unit_path("sweep", tmp_path).exists()
    assert not fleet_update_tasks._linux_timer_unit_path("sweep", tmp_path).exists()
    assert buses[-1].stop_count == 1 and not calls


def test_reconcile_scheduled_task_registers_on_linux_when_systemd_available(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(fleet_update, "shutil_which", lambda _b: "/usr/bin/systemctl")
    private_scheduler_manager(tmp_path, "fleet")

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        if "show" in argv:
            return _fake_command_result(
                argv, 0,
                fixture_unit_properties(argv[3], fleet_update_tasks._linux_unit_dir(tmp_path)),
            )
        if "is-system-running" in argv:
            return _fake_command_result(argv, 0, "running\n")
        if "is-enabled" in argv:
            return _fake_command_result(argv, 0, "enabled\n")
        if "is-active" in argv:
            return _fake_command_result(argv, 0, "active\n")
        return _fake_command_result(argv, 0)

    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=True,
        runner=runner,
        home=tmp_path,
    )
    assert result.status == "changed"
    assert result.changed is True


def test_reconcile_scheduled_task_skips_when_no_systemd_user_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    private_scheduler_manager(tmp_path, "fleet", unavailable=True)
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=True,
        runner=lambda *a, **k: _fake_command_result(a[0] if a else [], 1),
        home=tmp_path,
    )
    assert result.status == "skipped"
    assert result.changed is False


# --------------------------------------------------------------------------- #
# Declarative resource handler (apply/dry-run), mirroring self-update's
# resource tests in test_resources.py.
# --------------------------------------------------------------------------- #
def test_fleet_update_resource_registers_opted_in_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines.resources import RunOutcome

    class FakeRunner:
        def __call__(self, argv: list[str]) -> RunOutcome:
            return RunOutcome(0, "", "")

    pkg = _pkg(tmp_path, "acme/fleet", [{"type": "fleet-update", "tier": "sweep"}])
    monkeypatch.setattr(
        "agent_machines.resource_fleet_update._fleet_update.reconcile_scheduled_task",
        lambda tier, **kwargs: fleet_update_tasks.ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="present",
            status="changed",
            changed=True,
            detail="registered the Scheduled Task",
        ),
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
    )
    res = results[0]
    assert res.type == "fleet-update"
    assert res.action == "install"
    assert res.changed is True
    assert res.detail == "registered the Scheduled Task"


def test_fleet_update_resource_defers_registration_with_install_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_machines.resources import RunOutcome

    class FakeRunner:
        def __call__(self, argv: list[str]) -> RunOutcome:
            return RunOutcome(0, "", "")

    pkg = _pkg(tmp_path, "acme/fleet", [{"type": "fleet-update", "tier": "sweep"}])
    monkeypatch.setattr(
        "agent_machines.resource_fleet_update._fleet_update.reconcile_scheduled_task",
        lambda tier, **kwargs: fleet_update_tasks.ScheduledTaskReconcileResult(
            tier=tier,
            desired_state="present",
            status="deferred",
            changed=False,
            detail=(
                "Scheduled Task registration needs elevation -- run once from an "
                "elevated PowerShell to install the Scheduled Task: "
                "agent-machines fleet-update install --tier sweep"
            ),
            commands=[["agent-machines", "fleet-update", "install", "--tier", tier]],
            attempted_elevation=True,
        ),
    )
    results = apply_resources(
        [pkg],
        "box-1",
        "windows",
        _ctx(tmp_path, FakeRunner()),
        dry_run=False,
    )
    res = results[0]
    assert res.status == "deferred"
    assert res.deferred_reason is not None and "elevated PowerShell" in res.deferred_reason
    assert res.commands == [["agent-machines", "fleet-update", "install", "--tier", "sweep"]]


def test_fleet_update_resource_dry_run_queries_systemd_timer_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    private_scheduler_manager: Callable[..., list[Any]],
) -> None:
    # Regression: apply()'s dry-run path called query_scheduled_task() (always
    # the Windows PowerShell/Scheduled Task probe) directly, unconditionally,
    # instead of dispatching by platform the way reconcile_scheduled_task()
    # does -- so a Linux/WSL dry-run tried to run pwsh/Get-ScheduledTask (or
    # errored) instead of reporting the systemd --user timer's real state.
    from agent_machines.resources import RunOutcome

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(fleet_update, "shutil_which", lambda _b: "/usr/bin/systemctl")
    private_scheduler_manager(tmp_path, "fleet")

    class FakeRunner:
        def __call__(self, argv: list[str]) -> RunOutcome:
            if "is-system-running" in argv:
                return RunOutcome(0, "running\n", "")
            return RunOutcome(0, "", "")

    pkg = _pkg(tmp_path, "acme/fleet", [{"type": "fleet-update", "tier": "sweep"}])
    results = apply_resources(
        [pkg],
        "box-1",
        "linux",
        _ctx(tmp_path, FakeRunner(), plat="linux"),
        dry_run=True,
    )
    res = results[0]
    assert res.type == "fleet-update"
    assert res.action == "install"
    assert res.changed is True
    assert "systemd --user timer" in res.detail
    assert "Scheduled Task" not in res.detail
