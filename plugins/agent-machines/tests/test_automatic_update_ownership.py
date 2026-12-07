"""The additive ownership contract observes policy without enrolling an updater."""

from __future__ import annotations

import argparse
import os
import sys
from agent_machines import cli_fleet_update, fleet_update, fleet_update_tasks, legacy_update_inventory, self_update, self_update_tasks
from agent_machines.legacy_fleet_definitions import historical_linux_bodies, historical_windows_arguments
from agent_machines.resource_fleet_update import FleetUpdateResourceHandler
from agent_machines.resources import ResolvedResource, ResourceContext
from agent_machines.self_update_state import lock_path
from agent_machines.self_update_types import StepResult
from ._manager_compatibility_helpers import unit_guarded_manager_update

import json
from pathlib import Path
from typing import Any

import pytest
from zdd.cutover_lock import CutoverLockedError

from agent_machines import automatic_update_ownership as ownership


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def write_policy(tmp_path: Path, owner: str = "manager", **overrides: Any) -> Path:
    payload = {
        "schema": "copilot-extensions.automatic-updates",
        "version": 1,
        "owner": owner,
        "provenance": "explicit-user",
        "user_disabled": False,
        "interval_seconds": 3600,
        "project": "example" if owner == "manager" else None,
        "external_controller": "example-controller" if owner == "external" else None,
        **overrides,
    }
    path = tmp_path / "manager" / "automatic-updates.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_automatic_ownership_absent_is_standalone(tmp_path: Path) -> None:
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "standalone"
    assert not result.blocks_legacy_schedule
    assert not result.hands_off_suite
    assert result.refusal(automatic=True) is None
    assert not result.path.parent.exists()


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_automatic_ownership_valid_contract(tmp_path: Path, owner: str) -> None:
    path = write_policy(tmp_path, owner)
    before = path.read_bytes()
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == owner
    assert result.blocks_legacy_schedule
    assert result.hands_off_suite
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_automatic_ownership_nullable_project_requires_non_manager(
    tmp_path: Path,
    owner: str,
) -> None:
    write_policy(tmp_path, owner, project=None)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == ("refused" if owner == "manager" else owner)
    if owner == "manager":
        assert "requires a nonempty project" in result.detail


@pytest.mark.parametrize(
    "override",
    [
        {"unexpected": True},
        {"version": True},
        {"version": 2},
        {"schema": "other"},
        {"owner": []},
        {"owner": "unknown"},
        {"provenance": " "},
        {"provenance": "line\nbreak"},
        {"user_disabled": 1},
        {"user_disabled": True},
        {"interval_seconds": True},
        {"interval_seconds": 299},
        {"interval_seconds": 86401},
        {"interval_seconds": 300.0},
        {"project": ""},
        {"project": []},
        {"external_controller": "conflict"},
    ],
)
def test_automatic_ownership_invalid_contract_refused(
    tmp_path: Path,
    override: dict[str, Any],
) -> None:
    write_policy(tmp_path, **override)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert result.blocks_legacy_schedule
    assert not result.hands_off_suite
    assert result.refusal() == result.detail


def test_automatic_ownership_external_requires_controller(tmp_path: Path) -> None:
    write_policy(tmp_path, "external", external_controller=None)
    assert ownership.read_update_ownership(tmp_path).state == "refused"


@pytest.mark.parametrize(
    "text",
    ["{", "[]", "null", '{"owner":"manager","owner":"external"}'],
)
def test_automatic_ownership_invalid_json_refused(tmp_path: Path, text: str) -> None:
    path = write_policy(tmp_path)
    path.write_text(text, encoding="utf-8")
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_duplicate_in_complete_policy_refused(tmp_path: Path) -> None:
    path = write_policy(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(text[:-1] + ', "owner": "external"}', encoding="utf-8")
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert "duplicate policy field: owner" in result.detail


def test_automatic_ownership_directory_is_not_absent(tmp_path: Path) -> None:
    path = tmp_path / "manager" / "automatic-updates.json"
    path.mkdir(parents=True)
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_invalid_encoding_is_not_absent(tmp_path: Path) -> None:
    path = write_policy(tmp_path)
    path.write_bytes(b"\xff")
    assert ownership.read_update_ownership(tmp_path).state == "refused"


@pytest.mark.parametrize("linked_part", ["policy", "root", "ancestor"])
def test_automatic_ownership_dangling_is_not_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_part: str,
) -> None:
    root = tmp_path / "manager"
    if linked_part == "policy":
        root.mkdir()
        link = root / "automatic-updates.json"
    elif linked_part == "root":
        link = root
    else:
        link = tmp_path / "linked-parent"
        monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(link / "manager"))
    _symlink(link, tmp_path / "missing", directory=linked_part != "policy")
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert result.blocks_legacy_schedule


def _symlink(link: Path, target: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")


@pytest.mark.parametrize("linked_part", ["root", "ancestor"])
@pytest.mark.parametrize("policy_present", [False, True])
def test_automatic_ownership_valid_linked_root_preserves_absence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_part: str,
    policy_present: bool,
) -> None:
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "linked"
    _symlink(link, target, directory=True)
    root = link if linked_part == "root" else link / "manager"
    if policy_present:
        path = write_policy(tmp_path)
        destination = target / "automatic-updates.json"
        if linked_part == "ancestor":
            destination = target / "manager" / "automatic-updates.json"
            destination.parent.mkdir()
        destination.write_bytes(path.read_bytes())
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == ("manager" if policy_present else "standalone")


@pytest.mark.parametrize("owner", ["manager", "external"])
def test_automatic_ownership_declared_owner_refuses_suite_update(
    tmp_path: Path, owner: str,
) -> None:
    write_policy(tmp_path, owner)
    result = ownership.read_update_ownership(tmp_path)
    for automatic in (False, True):
        refusal = result.refusal(automatic=automatic)
        assert refusal is not None and owner in refusal


def test_automatic_ownership_user_disable_only_refuses_automatic(tmp_path: Path) -> None:
    write_policy(tmp_path, "disabled", user_disabled=True)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "disabled"
    assert result.refusal() is None
    refusal = result.refusal(automatic=True)
    assert refusal is not None and "explicitly disabled" in refusal


@pytest.mark.parametrize("interval", [300, 86400])
def test_automatic_ownership_interval_boundaries(tmp_path: Path, interval: int) -> None:
    write_policy(tmp_path, interval_seconds=interval)
    assert ownership.read_update_ownership(tmp_path).state == "manager"


def test_automatic_ownership_home_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    assert ownership.ownership_policy_path() == (
        tmp_path / "profile" / ".worktree-manager" / "automatic-updates.json"
    )
    assert ownership.ownership_policy_path(tmp_path) == (
        tmp_path / ".worktree-manager" / "automatic-updates.json"
    )
    monkeypatch.delenv("USERPROFILE")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert ownership.ownership_policy_path() == (
        tmp_path / "home" / ".worktree-manager" / "automatic-updates.json"
    )


@pytest.mark.parametrize("supplied_home", ["~", "~/nested"])
def test_automatic_ownership_expands_supplied_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    supplied_home: str,
) -> None:
    profile = tmp_path / "profile"
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    base = profile / "nested" if supplied_home.endswith("nested") else profile
    assert ownership.ownership_policy_path(Path(supplied_home)) == (
        base / ".worktree-manager" / "automatic-updates.json"
    )


def test_automatic_ownership_transaction_is_inert_until_acquired(tmp_path: Path) -> None:
    guard = ownership.suite_update_transaction(tmp_path)
    assert not guard.held
    assert not (tmp_path / "manager").exists()


def test_automatic_ownership_transaction_serializes_same_root(tmp_path: Path) -> None:
    first = ownership.suite_update_transaction(tmp_path)
    second = ownership.suite_update_transaction(tmp_path)
    with first:
        with pytest.raises(CutoverLockedError):
            second.acquire()
    with second:
        assert second.held


def test_automatic_ownership_transaction_roots_are_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = ownership.suite_update_transaction(tmp_path)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "other-manager"))
    second = ownership.suite_update_transaction(tmp_path)
    with first, second:
        assert first.held and second.held


def test_automatic_ownership_absent_is_standalone_legacy_integration(tmp_path: Path) -> None:
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "standalone"
    assert not result.blocks_legacy_schedule


@pytest.mark.parametrize("owner", ["manager", "external", "disabled"])
def test_automatic_ownership_valid_contract_legacy_integration(tmp_path: Path, owner: str) -> None:
    write_policy(tmp_path, owner)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == owner
    assert result.blocks_legacy_schedule
    assert result.hands_off_suite


@pytest.mark.parametrize(
    "override",
    [
        {"unexpected": True},
        {"version": True},
        {"version": 2},
        {"schema": "other"},
        {"owner": []},
        {"owner": "unknown"},
        {"provenance": " "},
        {"provenance": "line\nbreak"},
        {"user_disabled": 1},
        {"user_disabled": True},
        {"interval_seconds": True},
        {"interval_seconds": 299},
        {"interval_seconds": 86401},
        {"project": ""},
        {"project": []},
        {"external_controller": "conflict"},
    ],
)
def test_automatic_ownership_invalid_contract_refused_legacy_integration(
    tmp_path: Path,
    override: dict[str, Any],
) -> None:
    write_policy(tmp_path, **override)
    result = ownership.read_update_ownership(tmp_path)
    assert result.state == "refused"
    assert "refused" in result.detail


@pytest.mark.parametrize("text", ["{", "[]", '{"owner":"manager","owner":"external"}'])
def test_automatic_ownership_invalid_json_refused_legacy_integration(tmp_path: Path, text: str) -> None:
    path = write_policy(tmp_path)
    path.write_text(text, encoding="utf-8")
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_unreadable_is_not_absent(tmp_path: Path) -> None:
    path = tmp_path / "manager" / "automatic-updates.json"
    path.mkdir(parents=True)
    assert ownership.read_update_ownership(tmp_path).state == "refused"


def test_automatic_ownership_user_disable_wins(tmp_path: Path) -> None:
    write_policy(tmp_path, "disabled", user_disabled=True)
    assert ownership.read_update_ownership(tmp_path).state == "disabled"


def test_automatic_ownership_home_fallback_legacy_integration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))
    assert ownership.ownership_policy_path() == (
        tmp_path / "profile" / ".worktree-manager" / "automatic-updates.json"
    )
    assert ownership.ownership_policy_path(tmp_path) == (
        tmp_path / ".worktree-manager" / "automatic-updates.json"
    )


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused", None])
def test_automatic_ownership_self_sweep_preserves_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str | None,
) -> None:
    if owner is not None:
        path = write_policy(tmp_path, "manager" if owner == "refused" else owner)
        if owner == "refused":
            path.write_text("{}", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        self_update,
        "sweep_repo_paths",
        lambda repos, **kwargs: [StepResult("git-pull", "ok", "sync preserved")],
    )

    def runner(argv: list[str], **kwargs: Any) -> self_update.CommandResult:
        calls.append(argv)
        return self_update.CommandResult(argv, 0, "ok")

    result = self_update.run_tier(
        "sweep",
        opted_in=True,
        runner=runner,
        home=tmp_path,
    )
    assert result.steps[0].name == "git-pull"
    assert [
        "agent-machines",
        "restore",
        "--apply",
        "--all-projects",
        "--maintenance-safe",
    ] in calls
    assert any(call[0] == "agent-worktrees" for call in calls) is (owner is None)
    assert result.status == ("error" if owner == "refused" else "ok")
    if owner is not None:
        assert any(step.name == "suite-update-ownership" for step in result.steps)


def test_automatic_ownership_watchdog_does_not_depend_on_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_policy(tmp_path).write_text("malformed", encoding="utf-8")
    monkeypatch.setattr(
        self_update,
        "ensure_watchdog",
        lambda **kwargs: [StepResult("dtssh-launcher", "ok")],
    )
    result = self_update.run_tier(
        "watchdog",
        opted_in=True,
        home=tmp_path,
        host_healer=lambda: StepResult("dtssh-host-health", "ok"),
        mesh_refresher=lambda: StepResult("mesh", "ok"),
    )
    assert result.ok
    assert [step.name for step in result.steps] == ["dtssh-launcher", "dtssh-host-health", "mesh"]


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused", None])
@pytest.mark.parametrize("opted_in", [False, True])
def test_automatic_ownership_fleet_run_admission(
    tmp_path: Path,
    owner: str | None,
    opted_in: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fleet_update, "run_compatible_manager_update", unit_guarded_manager_update)
    if owner is not None:
        path = write_policy(tmp_path, "manager" if owner == "refused" else owner)
        if owner == "refused":
            path.write_text("{}", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> fleet_update.CommandResult:
        calls.append(argv)
        return fleet_update.CommandResult(argv, 0, "ok")

    result = fleet_update.run_tier(
        "sweep",
        opted_in=opted_in,
        runner=runner,
        home=tmp_path,
    )
    allowed = opted_in and owner is None
    assert bool(calls) is allowed
    assert result.ok is (not opted_in or allowed)
    if not opted_in:
        assert result.status == "noop"
        assert result.detail == "tier 'sweep' is not opted in"
    elif not allowed:
        assert result.status == ("error" if owner == "refused" else "deferred")


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_automatic_ownership_stale_present_resource_never_registers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
    dry_run: bool,
) -> None:
    path = write_policy(tmp_path, "manager" if owner == "refused" else owner)
    if owner == "refused":
        path.write_text("{}", encoding="utf-8")
    before = path.read_bytes()

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("ownership refusal must not query, register, or retire a scheduler")

    monkeypatch.setattr(fleet_update, "query_task_state", unexpected)
    monkeypatch.setattr(fleet_update, "reconcile_scheduled_task", unexpected)
    result = FleetUpdateResourceHandler().apply(
        ResolvedResource("fleet-update", "sweep", ("fleet-update", "sweep"), {"state": "present"}),
        ResourceContext(tmp_path, {}, "linux", runner=unexpected),
        dry_run,
    )
    assert not result.ok
    assert not result.changed
    assert result.dry_run is dry_run
    assert result.status == ("error" if owner == "refused" else "blocked")
    assert path.read_bytes() == before


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
def test_automatic_ownership_direct_fleet_reconcile_cannot_resurrect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
) -> None:
    path = write_policy(tmp_path, "manager" if owner == "refused" else owner)
    if owner == "refused":
        path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        fleet_update,
        "_reconcile_scheduled_task",
        lambda *args, **kwargs: pytest.fail("no legacy scheduler mutation allowed"),
    )
    result = fleet_update.reconcile_scheduled_task("sweep", desired_present=True, home=tmp_path)
    assert not result.ok
    assert not result.changed
    assert "nothing was changed" in result.detail.lower()


def test_automatic_ownership_cli_install_and_run_enforce_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_policy(tmp_path)
    resource = ResolvedResource("fleet-update", "sweep", ("fleet-update", "sweep"), {})
    monkeypatch.setattr(
        cli_fleet_update,
        "_resolve_fleet_update_resources",
        lambda args: (None, "example", {"sweep": resource}),
    )
    args = argparse.Namespace(tier=["sweep"], json=True)
    assert cli_fleet_update.cmd_install(args) == 2
    assert not json.loads(capsys.readouterr().out)["ok"]
    args.tier = "sweep"
    assert cli_fleet_update.cmd_run(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "deferred"


def test_automatic_ownership_generated_fleet_trigger_identified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    unit = fleet_update_tasks.render_linux_service_unit("sweep", home=tmp_path)
    assert "fleet-update run --tier sweep" in unit
    assert "--automatic-trigger" not in unit
    monkeypatch.setattr(sys, "platform", "win32")
    args = fleet_update_tasks.task_action_arguments("sweep", home=tmp_path)
    assert "fleet-update run --tier sweep" in args
    assert "--automatic-trigger" not in args


@pytest.mark.parametrize("active", ["active", "activating", "deactivating", "inactive"])
def test_automatic_ownership_inventory_reports_old_trigger_and_inflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: str,
    private_retirement_manager: Any,
) -> None:
    from dbus_fast import Variant

    monkeypatch.setattr(sys, "platform", "linux")
    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    service = units / "agent-machines-fleet-update-sweep.service"
    service.write_text(
        next(
            body
            for body in historical_linux_bodies(fleet_update_tasks, home=tmp_path)
            if "Environment=" in body and "--automatic-trigger" not in body
        ),
        encoding="utf-8",
    )
    timer = units / "agent-machines-fleet-update-sweep.timer"
    timer.write_text(fleet_update_tasks.render_linux_timer_unit("sweep"), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in units.iterdir()}

    def cached_activity(request: Any, reply: Any) -> Any:
        if request.member == "GetAll" and request.path.endswith("unit0"):
            reply.body[0]["ActiveState"] = Variant("s", active)
        return reply

    connections = private_retirement_manager(tmp_path, change=cached_activity)

    def runner(argv: list[str], **kwargs: Any) -> Any:
        pytest.fail(f"inventory attempted an ambient command: {argv}")

    result = legacy_update_inventory.inventory_legacy_updates(home=tmp_path, runner=runner)[0]
    assert result.present is True
    assert result.preflag_trigger is None
    assert result.in_flight is None
    assert not result.inspection_complete
    assert result.retirement_required and result.blocks_adoption
    assert connections and all(bus.disconnected and bus.settled for bus in connections)
    assert not any(
        call.member in {"GetAll", "RefUnit", "Reload", "StopUnit", "StartUnit"}
        for bus in connections for call in bus.calls
    )
    private_retirement_manager(tmp_path, loaded=False)
    result = legacy_update_inventory.inventory_legacy_updates(home=tmp_path, runner=runner)[0]
    assert result.preflag_trigger is True
    assert result.retirement_required
    assert result.in_flight is False
    assert result.inspection_complete
    assert result.blocks_adoption
    assert before == {path.name: path.read_bytes() for path in units.iterdir()}


def test_automatic_ownership_inventory_unavailable_is_blocker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_scheduler_manager: Any,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    connections = private_scheduler_manager(tmp_path, "fleet", unavailable=True)
    results = legacy_update_inventory.inventory_legacy_updates(home=tmp_path)
    assert all(item.blocks_adoption and item.in_flight is None for item in results)
    assert all(not item.inspection_complete for item in results)
    assert len(connections) == 2 and all(not bus.connected for bus in connections)


def test_automatic_ownership_inventory_finds_manual_inflight_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_retirement_manager: Any,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    private_retirement_manager(tmp_path, "self", loaded=False)
    pid = os.getpid()
    path = lock_path("sweep", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pid": pid, "started_at": "2026-01-01T00:00:00+00:00"}))
    result = legacy_update_inventory.inventory_legacy_updates(home=tmp_path)[1]
    assert result.in_flight is True
    assert result.lock_owner_pid == pid
    assert result.blocks_adoption


@pytest.mark.parametrize("state", ["Running", "Queued", "Ready", None])
def test_automatic_ownership_windows_inventory_preserves_uncertainty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    for tasks in (fleet_update_tasks, self_update_tasks):

        def snapshot(*args: Any, _tasks: Any = tasks, **kwargs: Any) -> Any:
            arguments = (
                historical_windows_arguments(_tasks, home=tmp_path)[0]
                if _tasks is fleet_update_tasks
                else _tasks.task_action_arguments("sweep", home=tmp_path)
            )
            return fleet_update_tasks.ScheduledTaskSnapshot(
                task_name=_tasks.TIER_SPECS["sweep"].task_name,
                present=True,
                enabled=True,
                state=state,
                arguments=arguments,
                task_path="\\",
                action_count=1,
                trigger_count=1,
                run_level="Limited",
                logon_type="Interactive",
                description=_tasks.task_description("sweep"),
                execute="conhost.exe",
                working_directory=_tasks.task_working_directory(tmp_path),
                trigger_kind="daily",
                trigger_value=1,
                observed_user=r"EXAMPLE\User",
                user_id=r"EXAMPLE\User",
                start_boundary=(
                    "2026-01-02T04:00:00" if _tasks is fleet_update_tasks
                    else "2026-01-02T03:00:00"
                ),
                end_boundary="",
                repetition_seconds=0,
                execution_limit_seconds=0,
                random_delay_seconds=0,
                disallow_start_if_on_batteries=False,
                stop_if_going_on_batteries=False,
                start_when_available=True,
            )

        monkeypatch.setattr(
            tasks,
            "query_scheduled_task",
            snapshot,
        )
    result = legacy_update_inventory.inventory_legacy_updates(home=tmp_path)[0]
    assert result.blocks_adoption
    if state is None:
        assert result.in_flight is None
        assert "refused" in result.detail
    else:
        assert result.preflag_trigger is True
        assert result.in_flight is (state in {"Running", "Queued"})


def test_automatic_ownership_invalid_policy_status_is_loud(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_policy(tmp_path).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        cli_fleet_update,
        "_resolve_fleet_update_resources",
        lambda args: (None, "example", {}),
    )
    args = argparse.Namespace(tier=[], json=True, legacy_inventory=True)
    monkeypatch.setattr(cli_fleet_update, "inventory_legacy_updates", lambda: [])
    monkeypatch.setattr(
        fleet_update,
        "scheduled_task_status",
        lambda *args, **kwargs: fleet_update_tasks.ScheduledTaskStatus(
            "sweep",
            False,
            "example",
            False,
        ),
    )
    assert cli_fleet_update.cmd_status(args) == 2
    payload = json.loads(capsys.readouterr().out)
    assert not payload["ok"]
    assert not payload["adoption_ready"]
    assert payload["ownership"]["state"] == "refused"


@pytest.mark.parametrize("tasks", [self_update_tasks, fleet_update_tasks])
def test_automatic_ownership_failed_retirement_keeps_unit_evidence(
    tmp_path: Path,
    tasks: Any,
    private_retirement_manager: Any,
) -> None:
    from dbus_fast import Message
    from agent_machines.scheduler_retirement import RetirementPartialMutation

    units = tmp_path / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    name = tasks.TIER_SPECS["sweep"].task_name
    paths = [units / f"{name}.{suffix}" for suffix in ("timer", "service")]
    paths[0].write_text(tasks.render_linux_timer_unit("sweep"), encoding="utf-8")
    paths[1].write_text(tasks.render_linux_service_unit("sweep", home=tmp_path), encoding="utf-8")
    before = {path: path.read_bytes() for path in paths}

    def deny_stop(request: Any, reply: Any) -> Any:
        if request.member == "StopUnit":
            denied = Message.new_error(
                request, "org.freedesktop.DBus.Error.AccessDenied", "permission denied",
            )
            denied.sender = reply.sender
            return denied
        return reply

    connections = private_retirement_manager(
        tmp_path, "self" if tasks is self_update_tasks else "fleet", change=deny_stop,
    )

    def runner(argv: list[str], **kwargs: Any) -> Any:
        pytest.fail(f"retirement attempted an ambient command: {argv}")

    with pytest.raises(RetirementPartialMutation, match="method-error") as raised:
        tasks.unregister_systemd_timer(
            "sweep",
            runner=runner,
            resolve_binary=lambda name: None,
            home=tmp_path,
        )
    assert raised.value.changed
    assert getattr(raised.value.__cause__, "error_name", None) == (
        "org.freedesktop.DBus.Error.AccessDenied"
    )
    assert all(path.read_bytes() == before[path] for path in paths)
    assert sum(bus.stop_count for bus in connections) == 1
    assert all(bus.disconnected and bus.settled and not bus.references for bus in connections)
    assert not any(
        call.member in {"DisableUnitFiles", "StartUnit"}
        for bus in connections for call in bus.calls
    )
