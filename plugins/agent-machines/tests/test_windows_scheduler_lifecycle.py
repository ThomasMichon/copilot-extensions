"""Owned Windows scheduler lifecycle controls, without Manager ownership changes."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_machines import fleet_update, fleet_update_tasks, resources, self_update, self_update_tasks
from agent_machines.legacy_fleet_definitions import historical_windows_arguments
from agent_machines.manifest import load_package
from agent_machines.reconcile import Plan, RestoreResult, restore, restore_result_to_dict
from agent_machines.resources import ResourceContext, RunOutcome, apply_resources
from agent_machines.scheduler_retirement import RetirementBusy, RetirementRefused
from agent_machines.scheduler_retirement import WINDOWS_BUSY_MARKER, WINDOWS_MUTATION_MARKER
from agent_machines.self_update_state import TIER_SPECS

from ._helpers import base_package, write_package
@pytest.fixture(autouse=True)
def isolated_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)



def windows_payload(home: Path, **overrides: Any) -> dict[str, Any]:
    return {
        "present": True,
        "task_name": fleet_update_tasks.TIER_SPECS["sweep"].task_name,
        "observed_user": r"EXAMPLE\User",
        "user_id": r"EXAMPLE\User",
        "enabled": True,
        "state": "Ready",
        "task_path": "\\",
        "action_count": 1,
        "trigger_count": 1,
        "run_level": "Limited",
        "logon_type": "Interactive",
        "description": fleet_update_tasks.task_description("sweep"),
        "execute": "conhost.exe",
        "arguments": fleet_update_tasks.task_action_arguments("sweep", home=home),
        "working_directory": fleet_update_tasks.task_working_directory(home),
        "trigger_kind": "daily",
        "trigger_value": 1,
        "start_boundary": "2026-01-02T04:00:00",
        "end_boundary": "",
        "repetition_seconds": 0,
        "execution_limit_seconds": 0,
        "random_delay_seconds": 0,
        "disallow_start_if_on_batteries": False,
        "stop_if_going_on_batteries": False,
        "start_when_available": True,
        **overrides,
    }



def windows_runner(
    payload: dict[str, Any],
    calls: list[str],
    *,
    failure: str | None = None,
) -> Any:
    state = dict(payload)

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        script = argv[-1]
        calls.append(script)
        if "Unregister-ScheduledTask" not in script:
            return fleet_update.CommandResult(argv, 0, json.dumps(state))
        assert "Unregister-ScheduledTask" in script
        if not failure:
            state["present"] = False
        return fleet_update.CommandResult(argv, 1 if failure else 0, "", failure or "")

    return runner



def use_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(fleet_update_tasks, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(fleet_update, "shutil_which", lambda binary: binary)



@pytest.mark.parametrize(
    "changes",
    [
        {"state": "Running"},
        {"state": "Queued"},
        {"state": None},
        {"arguments": "cmd.exe /c foreign.exe"},
        {"execute": "foreign.exe"},
        {"action_count": 2},
        {"task_path": "\\Foreign\\"},
        {"run_level": "Highest"},
        {"present": "false"},
        {"enabled": None},
    ],
)
def test_scheduler_retirement_windows_blocks_unproved_or_busy_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
) -> None:
    use_windows(monkeypatch)
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=False,
        home=tmp_path,
        runner=windows_runner(windows_payload(tmp_path, **changes), calls),
    )
    assert not result.ok
    assert not result.changed
    if changes.get("state") in {"Running", "Queued"}:
        assert result.status == "deferred"
    assert not any(
        "Unregister-ScheduledTask" in call or "Stop-ScheduledTask" in call for call in calls
    )



def test_scheduler_retirement_windows_live_lock_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    path = tmp_path / ".agent-machines" / "fleet-update" / "sweep.lock.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=False,
        home=tmp_path,
        runner=windows_runner(windows_payload(tmp_path), calls),
    )
    assert result.status == "deferred"
    assert path.exists()
    assert not any("Unregister-ScheduledTask" in call for call in calls)



@pytest.mark.parametrize("old", [False, True])
def test_scheduler_retirement_windows_exact_owned_definition_can_retire_after_adoption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old: bool,
) -> None:
    use_windows(monkeypatch)
    policy = tmp_path / "manager" / "automatic-updates.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.automatic-updates",
                "version": 1,
                "owner": "manager",
                "provenance": "explicit-user",
                "user_disabled": False,
                "interval_seconds": 3600,
                "project": "example",
                "external_controller": None,
            }
        ),
        encoding="utf-8",
    )
    payload = windows_payload(tmp_path)
    if old:
        payload["arguments"] = historical_windows_arguments(fleet_update_tasks, home=tmp_path)[0]
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=False,
        home=tmp_path,
        runner=windows_runner(payload, calls),
    )
    assert result.ok and result.changed
    assert sum("Unregister-ScheduledTask" in call for call in calls) == 1
    assert not any("Stop-ScheduledTask" in call for call in calls)
    assert json.loads(policy.read_text())["owner"] == "manager"



def test_scheduler_retirement_windows_unregister_failure_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=False,
        home=tmp_path,
        runner=windows_runner(windows_payload(tmp_path), calls, failure="access denied"),
    )
    assert result.status == "error"
    assert not result.changed
    assert "access denied" in result.detail



def test_scheduler_retirement_windows_read_failure_never_unregisters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    calls: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        calls.append(argv[-1])
        return fleet_update.CommandResult(argv, 1, "", "query denied")

    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=False,
        home=tmp_path,
        runner=runner,
    )
    assert result.status == "error"
    assert not any("Unregister-ScheduledTask" in call for call in calls)



def test_scheduler_retirement_direct_windows_boundary_preserves_running_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    calls: list[str] = []
    with pytest.raises(RetirementBusy):
        fleet_update_tasks.unregister_scheduled_task(
            "sweep",
            home=tmp_path,
            runner=windows_runner(windows_payload(tmp_path, state="Running"), calls),
            resolve_binary=lambda binary: binary,
        )
    assert not any("Unregister-ScheduledTask" in call for call in calls)



def windows_registration_runner(
    home: Path,
    initial: dict[str, Any],
    calls: list[str],
    *,
    registered: dict[str, Any] | None = None,
) -> Any:
    state = dict(initial)

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        script = argv[-1]
        calls.append(script)
        if "Register-ScheduledTask" not in script:
            return fleet_update.CommandResult(argv, 0, json.dumps(state))
        assert "Register-ScheduledTask" in script
        assert "Stop-ScheduledTask" not in script
        assert "Unregister-ScheduledTask" not in script
        assert "if ($matches.Count -eq 0) { exit 0 }" not in script
        state.clear()
        state.update(windows_payload(home) if registered is None else registered)
        return fleet_update.CommandResult(argv, 0)

    return runner



@pytest.mark.parametrize("old", [False, True])
def test_scheduler_registration_windows_absent_or_owned_inactive_old_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old: bool,
) -> None:
    use_windows(monkeypatch)
    initial = (
        windows_payload(
            tmp_path,
            arguments=historical_windows_arguments(fleet_update_tasks, home=tmp_path)[0],
        )
        if old
        else windows_payload(tmp_path, present=False)
    )
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=True,
        home=tmp_path,
        runner=windows_registration_runner(tmp_path, initial, calls),
    )
    assert result.ok and result.changed, result.detail
    assert result.snapshot is not None and result.snapshot.matching
    assert sum("Register-ScheduledTask" in script for script in calls) == 1



@pytest.mark.parametrize(
    "change",
    [
        {"state": "Running"},
        {"state": "Queued"},
        {"state": None},
        {"arguments": "cmd.exe /c foreign.exe"},
        {"action_count": 2},
    ],
)
def test_scheduler_registration_windows_foreign_busy_unknown_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    use_windows(monkeypatch)
    initial = windows_payload(
        tmp_path,
        arguments=historical_windows_arguments(fleet_update_tasks, home=tmp_path)[0],
    )
    initial.update(change)
    calls: list[str] = []
    result = fleet_update.reconcile_scheduled_task(
        "sweep",
        desired_present=True,
        home=tmp_path,
        runner=windows_registration_runner(tmp_path, initial, calls),
    )
    assert not result.ok and not result.changed
    assert not any("Register-ScheduledTask" in script for script in calls)



def test_scheduler_registration_direct_windows_boundary_refuses_running_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    calls: list[str] = []
    with pytest.raises(RetirementBusy):
        fleet_update_tasks.register_scheduled_task(
            "sweep",
            home=tmp_path,
            resolve_binary=lambda name: name,
            runner=windows_registration_runner(
                tmp_path,
                windows_payload(tmp_path, state="Running"),
                calls,
            ),
        )
    assert not any("Register-ScheduledTask" in script for script in calls)



def self_windows_payload(
    home: Path, machine: str | None, **overrides: Any,
) -> dict[str, Any]:
    return windows_payload(
        home,
        task_name=TIER_SPECS["sweep"].task_name,
        start_boundary="2026-01-02T03:00:00",
        description=self_update_tasks.task_description("sweep"),
        arguments=self_update_tasks.task_action_arguments("sweep", home=home, machine=machine),
        working_directory=self_update_tasks.task_working_directory(home),
        **overrides,
    )


@pytest.mark.parametrize(
    "present,old_machine,enabled",
    [
        (True, "box-1", True),
        (False, None, True),
        (True, None, True),
        (True, None, False),
        (True, "old-box", True),
    ],
    ids=["matching", "absent", "no-selector", "disabled-no-selector", "different-selector"],
)
def test_restore_preserves_windows_self_update_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    present: bool,
    old_machine: str | None,
    enabled: bool,
) -> None:
    machine = "box-1"
    use_windows(monkeypatch)
    monkeypatch.setattr(self_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update, "shutil_which", lambda name: name)
    calls: list[str] = []
    expected = self_windows_payload(tmp_path, machine)
    runner = windows_registration_runner(
        tmp_path,
        self_windows_payload(
            tmp_path, old_machine, present=present, enabled=enabled,
            state="Ready" if enabled else "Disabled",
        ),
        calls,
        registered=expected,
    )
    monkeypatch.setattr(resources, "subprocess", SimpleNamespace(run=runner))
    package = load_package(
        write_package(
            tmp_path / "repo", "scheduler.yaml",
            base_package(
                name="example/scheduler", schema_version=4, manage={},
                resources=[{"type": "self-update", "tier": "sweep"}],
            ),
        ),
        source_repo="example",
    )
    expected_change = not present or old_machine != machine

    def run_restore(dry_run: bool) -> dict[str, Any]:
        payload = restore_result_to_dict(restore(
            [package], machine, dry_run=dry_run, plat="windows", home=tmp_path,
            only=["self-update:sweep"],
        ))
        assert payload["ok"], payload
        outcome, = payload["resources"]
        assert isinstance(outcome, dict)
        return outcome

    preview = run_restore(dry_run=True)
    assert preview["changed"] is expected_change
    assert preview["action"] == ("install" if expected_change else "none")
    if expected_change:
        assert ("would refresh" if present else "would register") in preview["detail"]
    assert not any("Register-ScheduledTask" in script for script in calls)

    applied = run_restore(dry_run=False)
    assert applied["changed"] is expected_change
    assert applied["action"] == preview["action"]
    mutations = [script for script in calls if "Register-ScheduledTask" in script]
    assert len(mutations) == int(expected_change)
    if mutations:
        action = mutations[0].split("$action = New-ScheduledTaskAction", 1)[1]
        assert "--machine box-1" in expected["arguments"]
        assert f"-Argument {self_update_tasks._ps_literal(expected['arguments'])}" in action

    status = self_update.scheduled_task_status(
        "sweep", opted_in=True, machine=machine, home=tmp_path, runner=runner,
    )
    assert status.registered and status.enabled and status.matching
    assert run_restore(dry_run=True)["changed"] is False


@pytest.mark.parametrize(
    "old_machine,state,expected_remove",
    [
        ("box-1", "Ready", True),
        (None, "Ready", True),
        ("other-box", "Ready", False),
        (None, "Running", False),
    ],
    ids=["matching", "legacy-unscoped", "other-machine", "legacy-running"],
)
def test_restore_absent_windows_self_update_machine_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_machine: str | None,
    state: str,
    expected_remove: bool,
) -> None:
    machine = "box-1"
    use_windows(monkeypatch)
    monkeypatch.setattr(self_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update, "shutil_which", lambda name: name)
    calls: list[str] = []
    runner = windows_runner(self_windows_payload(tmp_path, old_machine, state=state), calls)
    monkeypatch.setattr(resources, "subprocess", SimpleNamespace(run=runner))
    package = load_package(
        write_package(
            tmp_path / "repo", "scheduler.yaml",
            base_package(
                name="example/scheduler", schema_version=4, manage={},
                resources=[{"type": "self-update", "tier": "sweep", "state": "absent"}],
            ),
        ),
        source_repo="example",
    )

    def run_restore(dry_run: bool) -> dict[str, Any]:
        payload = restore_result_to_dict(restore(
            [package], machine, dry_run=dry_run, plat="windows", home=tmp_path,
            only=["self-update:sweep"],
        ))
        outcome, = payload["resources"]
        assert isinstance(outcome, dict)
        return outcome

    preview = run_restore(dry_run=True)
    if old_machine == "other-box":
        assert preview["changed"] is False
        assert preview["action"] == "blocked"
        assert preview["status"] == "blocked"
        assert "preserved" in preview["detail"]
    elif state in ("Running", "Queued"):
        assert preview["changed"] is False
        assert preview["action"] == "defer"
        assert preview["status"] == "deferred"
        assert state in preview["detail"]
    else:
        assert preview["changed"] is True
        assert preview["action"] == "uninstall"
        assert "would remove" in preview["detail"]
    assert not any("Unregister-ScheduledTask" in script for script in calls)

    applied = run_restore(dry_run=False)
    removals = [script for script in calls if "Unregister-ScheduledTask" in script]
    if expected_remove:
        assert applied["changed"] is True
        assert applied["action"] == "uninstall"
        assert applied["status"] == "changed"
        assert len(removals) == 1
        assert run_restore(dry_run=True)["changed"] is False
    else:
        assert applied["changed"] is False
        assert len(removals) == 0
        if state == "Running":
            assert applied["status"] == "deferred"
        else:
            assert applied["action"] == "error"
            assert applied["status"] == "error"


@pytest.mark.parametrize(
    "unsafe_machine",
    ["box-1&calc", "box-1|echo", "box-1%TEMP%", 'box-1" & calc', "box 1", "-box-1"],
)
def test_restore_windows_self_update_rejects_unsafe_cmd_machine_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe_machine: str,
) -> None:
    use_windows(monkeypatch)
    monkeypatch.setattr(self_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update, "shutil_which", lambda name: name)
    calls: list[str] = []
    runner = windows_registration_runner(
        tmp_path, self_windows_payload(tmp_path, None, present=False), calls,
    )
    monkeypatch.setattr(resources, "subprocess", SimpleNamespace(run=runner))
    package = load_package(
        write_package(
            tmp_path / "repo", "scheduler.yaml",
            base_package(
                name="example/scheduler", schema_version=4, gate=["*"], manage={},
                resources=[{"type": "self-update", "tier": "sweep"}],
            ),
        ),
        source_repo="example",
    )

    preview = restore_result_to_dict(restore(
        [package], unsafe_machine, dry_run=True, plat="windows", home=tmp_path,
        only=["self-update:sweep"],
    ))
    assert preview["ok"] is False
    outcome, = preview["resources"]
    assert outcome["changed"] is False
    assert outcome["action"] == "blocked"
    assert outcome["status"] == "blocked"

    applied = restore_result_to_dict(restore(
        [package], unsafe_machine, dry_run=False, plat="windows", home=tmp_path,
        only=["self-update:sweep"],
    ))
    assert applied["ok"] is False
    applied_outcome, = applied["resources"]
    assert applied_outcome["changed"] is False
    assert applied_outcome["action"] == "error"
    assert applied_outcome["status"] == "error"

    with pytest.raises(ValueError, match="cmd.exe"):
        self_update_tasks.register_scheduled_task(
            "sweep", machine=unsafe_machine, home=tmp_path,
            runner=runner, resolve_binary=lambda name: name,
        )
    assert calls == []


@pytest.mark.parametrize("old,new", [("old-box", "new-box"), ("old-box", None), (None, "new-box")])
@pytest.mark.parametrize("direct", [False, True])
def test_self_registration_windows_rebinds_exact_owned_inactive_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old: str | None,
    new: str | None,
    direct: bool,
) -> None:
    use_windows(monkeypatch)
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    initial = self_windows_payload(tmp_path, old)
    calls: list[str] = []
    runner = windows_registration_runner(
        tmp_path, initial, calls, registered=self_windows_payload(tmp_path, new),
    )
    if direct:
        registered = self_update_tasks.register_scheduled_task(
            "sweep", home=tmp_path, machine=new, runner=runner, resolve_binary=lambda name: name,
        )
        assert registered.returncode == 0
    else:
        result = self_update_tasks.reconcile_scheduled_task(
            "sweep", desired_present=True, home=tmp_path, machine=new, runner=runner,
            resolve_binary=lambda name: name, record_task_config=lambda *args, **kwargs: None,
        )
        assert result.ok and result.changed, result.detail
        assert result.snapshot is not None and result.snapshot.matching
    scripts = [script for script in calls if "Register-ScheduledTask" in script]
    assert len(scripts) == 1
    guard, action = scripts[0].split("$action = New-ScheduledTaskAction", 1)
    from agent_machines.windows_scheduler_query import _ps_literal

    old_arguments = _ps_literal(initial["arguments"])
    new_arguments = self_update_tasks._ps_literal(
        self_update_tasks.task_action_arguments("sweep", home=tmp_path, machine=new),
    )
    assert f"arguments = {old_arguments}" in guard
    assert new_arguments not in guard
    assert f"-Argument {new_arguments}" in action
    assert "Scheduled Task changed or cannot be verified" in guard



@pytest.mark.parametrize(
    "change",
    [
        {"state": "Running"},
        {"state": "Queued"},
        {"state": None},
        {"enabled": None},
        {"execute": "foreign.exe"},
        {"arguments": "cmd.exe /c foreign.exe --machine old-box"},
        {"action_count": 2},
        {"task_path": "\\Foreign\\"},
    ],
)
@pytest.mark.parametrize("direct", [False, True])
def test_self_registration_windows_rebind_preserves_unsafe_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    direct: bool,
) -> None:
    use_windows(monkeypatch)
    monkeypatch.setattr(self_update_tasks, "sys", SimpleNamespace(platform="win32"))
    initial = self_windows_payload(tmp_path, "old-box")
    initial.update(change)
    calls: list[str] = []
    runner = windows_registration_runner(tmp_path, initial, calls)
    kwargs = dict(
        home=tmp_path, machine="new-box", runner=runner, resolve_binary=lambda name: name,
    )
    if direct:
        with pytest.raises(RetirementRefused):
            self_update_tasks.register_scheduled_task("sweep", **kwargs)
    else:
        result = self_update_tasks.reconcile_scheduled_task(
            "sweep", desired_present=True, **kwargs,
            record_task_config=lambda *args, **kwargs: None,
        )
        assert not result.ok and not result.changed
    assert not any("Register-ScheduledTask" in script for script in calls)


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("operation", ["register", "enable", "remove", "post-registration-query"])
def test_caller_failure_after_mutation_boundary_never_claims_no_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, operation: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    if operation in {"register", "post-registration-query"}:
        payload["present"] = False
    if operation == "enable":
        payload.update(enabled=False, state="Disabled")
    mutated = False
    records: list[Any] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        nonlocal mutated
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            if mutated:
                raise RuntimeError("controlled post-registration query failure")
            return fleet_update.CommandResult(argv, 0, json.dumps(payload))
        mutated = True
        return fleet_update.CommandResult(
            argv, 0 if operation == "post-registration-query" else 1,
            WINDOWS_MUTATION_MARKER + "\n", "controlled native mutation failure",
        )

    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=operation != "remove", home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert mutated and not result.ok and result.changed
    assert result.status == "error"
    assert records == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("operation", ["register", "enable", "remove"])
def test_caller_requires_post_mutation_state_before_recording_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, operation: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    if operation == "register":
        payload["present"] = False
    elif operation == "enable":
        payload.update(enabled=False, state="Disabled")
    mutated = False
    records: list[Any] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        nonlocal mutated
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            return fleet_update.CommandResult(argv, 0, json.dumps(payload))
        mutated = True
        if operation == "register":
            payload.update(present=True, user_id=r"EXAMPLE\Foreign")
        return fleet_update.CommandResult(argv, 0, WINDOWS_MUTATION_MARKER + "\n")

    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=operation != "remove", home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert mutated and result.status == "error" and result.changed
    assert "could not be verified" in result.detail
    assert records == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_caller_does_not_record_an_unknown_enabled_state_as_a_successful_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    payload["enabled"] = None
    calls: list[str] = []
    records: list[Any] = []
    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path,
        runner=windows_runner(payload, calls), resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert result.status == "error" and not result.changed
    assert "enablement cannot be verified" in result.detail
    assert len(calls) == 1 and records == []


@pytest.mark.parametrize(("kind", "operation", "capture"), [
    ("self", "register", "text"),
    ("fleet", "register", "bytes"),
    ("self", "enable", "bytes"),
    ("fleet", "enable", "text"),
    ("self", "remove", "missing"),
    ("fleet", "remove", "bytes"),
    ("self", "register", "returncode"),
    ("fleet", "remove", "returncode"),
])
def test_caller_mutation_timeout_preserves_possible_effects_without_recording_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    kind: str, operation: str, capture: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    if operation == "register":
        payload["present"] = False
    elif operation == "enable":
        payload.update(enabled=False, state="Disabled")
    records: list[Any] = []
    mutations: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            return fleet_update.CommandResult(argv, 0, json.dumps(payload))
        mutations.append(argv[-1])
        receipt = WINDOWS_MUTATION_MARKER + "\n"
        if capture == "returncode":
            return fleet_update.CommandResult(argv, 124, "", "controlled timeout")
        output = receipt.encode("utf-8") if capture == "bytes" else (
            receipt if capture == "text" else None
        )
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=output)

    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=operation != "remove", home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert len(mutations) == 1 and result.status == "error" and result.changed
    assert "timed out" in result.detail and "outcome is unknown" in result.detail
    assert ("after its start receipt" in result.detail) == (capture in {"text", "bytes"})
    assert records == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_query_timeout_does_not_claim_a_scheduler_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    records: list[Any] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert result.status == "error" and not result.changed and records == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("operation", ["register", "enable", "remove"])
def test_mutation_time_mutex_contention_defers_without_replaying_or_recording_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, operation: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    if operation == "register":
        payload["present"] = False
    elif operation == "enable":
        payload.update(enabled=False, state="Disabled")
    records: list[Any] = []
    mutations: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            return fleet_update.CommandResult(argv, 0, json.dumps(payload))
        mutations.append(argv[-1])
        return fleet_update.CommandResult(
            argv, 1, WINDOWS_BUSY_MARKER + "\n", "Legacy update tier is busy",
        )

    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=operation != "remove", home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: records.append((args, kwargs)),
    )
    assert len(mutations) == 1 and result.status == "deferred" and not result.changed
    assert "busy" in result.detail and records == []


def test_busy_receipt_after_mutation_cannot_hide_partial_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_windows(monkeypatch)
    payload = windows_payload(tmp_path, present=False)

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            return fleet_update.CommandResult(argv, 0, json.dumps(payload))
        return fleet_update.CommandResult(
            argv, 1, WINDOWS_MUTATION_MARKER + "\n" + WINDOWS_BUSY_MARKER + "\n",
        )

    result = fleet_update_tasks.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path,
        runner=runner, resolve_binary=lambda name: name,
        record_task_config=lambda *args, **kwargs: pytest.fail("partial state was recorded"),
    )
    assert result.status == "error" and result.changed


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("failure", ["partial", "readback", "timeout", "busy"])
def test_resource_restore_json_retains_actual_partial_effect_and_error_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, failure: str,
) -> None:
    use_windows(monkeypatch)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(self_update, "shutil_which", lambda name: name)
    payload = (
        self_windows_payload(tmp_path, None) if kind == "self" else windows_payload(tmp_path)
    )
    payload["present"] = False
    mutations: list[str] = []

    def runner(argv: list[str]) -> RunOutcome:
        if "Write-Output '" + WINDOWS_MUTATION_MARKER + "'" not in argv[-1]:
            return RunOutcome(0, json.dumps(payload))
        mutations.append(argv[-1])
        if failure == "timeout":
            raise subprocess.TimeoutExpired(
                argv, 30, output=(WINDOWS_MUTATION_MARKER + "\n").encode("utf-8"),
            )
        if failure == "busy":
            return RunOutcome(1, WINDOWS_BUSY_MARKER + "\n")
        return RunOutcome(
            0 if failure == "readback" else 1, WINDOWS_MUTATION_MARKER + "\n",
            "controlled native failure" if failure == "partial" else "",
        )

    package = load_package(
        write_package(
            tmp_path / "repo", "scheduler.yaml",
            base_package(
                name="example/scheduler", schema_version=4, manage={},
                resources=[{"type": kind + "-update", "tier": "sweep"}],
            ),
        ),
        source_repo="example",
    )
    results = apply_resources(
        [package], "box-1", "windows",
        ResourceContext(tmp_path, {"example": tmp_path / "repo"}, "windows", runner=runner),
        dry_run=False,
    )
    serialized = restore_result_to_dict(RestoreResult(
        Plan("box-1", [], "fixture", ["example/scheduler"]), resource_results=results,
    ))
    assert len(mutations) == len(results) == 1
    outcome = serialized["resources"][0]
    assert outcome["changed"] is (failure != "busy")
    assert outcome["status"] == ("deferred" if failure == "busy" else "error")
    assert serialized["ok"] is (failure == "busy")
