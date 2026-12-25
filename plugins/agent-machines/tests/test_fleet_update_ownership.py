"""Fleet ownership admission preserves independent scheduler maintenance."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

import pytest

from agent_machines import automatic_update_ownership as ownership
from agent_machines import fleet_update, fleet_update_tasks, self_update
from agent_machines.resource_fleet_update import FleetUpdateResourceHandler
from agent_machines.resource_self_update import SelfUpdateResourceHandler
from agent_machines.resources import ResolvedResource, ResourceContext

from .test_automatic_update_ownership import write_policy


@pytest.fixture(autouse=True)
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))


def forbidden(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("ownership refusal must precede scheduler or updater activity")


def resource(kind: str, *, present: bool = True) -> ResolvedResource:
    return ResolvedResource(
        kind, "sweep", (kind, "sweep"),
        {"state": "present" if present else "absent"},
    )


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_fleet_resource_refuses_before_scheduler_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, dry_run: bool,
) -> None:
    write_policy(tmp_path, owner)
    monkeypatch.setattr(fleet_update, "query_task_state", forbidden)
    monkeypatch.setattr(fleet_update, "reconcile_scheduled_task", forbidden)
    result = FleetUpdateResourceHandler().apply(
        resource("fleet-update"),
        ResourceContext(tmp_path, {}, "windows", runner=forbidden),
        dry_run,
    )
    assert result.status == ("error" if owner == "refused" else "blocked")
    assert not result.ok and not result.changed
    assert result.dry_run == dry_run
    assert result.commands == []
    assert not (tmp_path / ".agent-machines").exists()


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
def test_fleet_registration_refuses_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    write_policy(tmp_path, owner)
    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", forbidden)
    result = fleet_update.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path, runner=forbidden,
    )
    assert result.status == ("error" if owner == "refused" else "blocked")
    assert not result.changed and not result.ok


def test_fleet_registration_serializes_with_policy_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", forbidden)
    with ownership.suite_update_transaction(tmp_path):
        result = fleet_update.reconcile_scheduled_task(
            "sweep", desired_present=True, home=tmp_path, runner=forbidden,
        )
    assert result.status == "deferred" and not result.changed


def test_fleet_resource_reports_policy_change_during_admission_as_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def enter(home: Path | None) -> Iterator[None]:
        write_policy(tmp_path)
        with ownership.suite_update_transaction(home):
            yield

    monkeypatch.setattr(fleet_update, "suite_update_transaction", enter)
    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", forbidden)
    result = FleetUpdateResourceHandler().apply(
        resource("fleet-update"),
        ResourceContext(tmp_path, {}, "windows", runner=forbidden),
        False,
    )
    assert result.status == "blocked" and not result.ok and not result.changed
    assert result.blocked_reason is not None


def test_transaction_setup_error_is_a_resource_error_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "manager" / "automatic-updates"
    path.parent.mkdir()
    path.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", forbidden)
    result = FleetUpdateResourceHandler().apply(
        resource("fleet-update"),
        ResourceContext(tmp_path, {}, "windows", runner=forbidden),
        False,
    )
    assert result.status == "error" and not result.ok and not result.changed
    assert "admission is unavailable" in result.detail
    assert path.read_text(encoding="utf-8") == "not a directory"


def test_fleet_registration_holds_admission_through_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd.cutover_lock import CutoverLockedError

    def reconcile(tier: str, **kwargs: Any) -> fleet_update_tasks.ScheduledTaskReconcileResult:
        assert kwargs["desired_present"] is True
        with pytest.raises(CutoverLockedError):
            with ownership.suite_update_transaction(tmp_path):
                pytest.fail("policy writer entered during scheduler registration")
        return fleet_update_tasks.ScheduledTaskReconcileResult(
            tier, "present", "changed", True, "registered",
        )

    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", reconcile)
    result = fleet_update.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path, runner=forbidden,
    )
    assert result.ok and result.changed
    with ownership.suite_update_transaction(tmp_path):
        pass


def test_fleet_registration_rechecks_policy_after_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def enter(home: Path | None) -> Iterator[None]:
        write_policy(tmp_path)
        with ownership.suite_update_transaction(home):
            yield

    monkeypatch.setattr(fleet_update, "suite_update_transaction", enter)
    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", forbidden)
    result = fleet_update.reconcile_scheduled_task(
        "sweep", desired_present=True, home=tmp_path, runner=forbidden,
    )
    assert result.status == "blocked" and not result.changed


def test_backend_io_failure_is_not_reported_as_unchanged_admission_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    effect = tmp_path / "scheduler-effect"

    def reconcile(tier: str, **kwargs: Any) -> NoReturn:
        effect.write_text("changed", encoding="utf-8")
        raise OSError("failure after backend entry")

    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", reconcile)
    with pytest.raises(OSError, match="after backend entry"):
        fleet_update.reconcile_scheduled_task(
            "sweep", desired_present=True, home=tmp_path, runner=forbidden,
        )
    assert effect.read_text(encoding="utf-8") == "changed"


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
def test_explicit_fleet_retirement_keeps_canonical_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    write_policy(tmp_path, owner)
    expected = fleet_update_tasks.ScheduledTaskReconcileResult(
        "sweep", "absent", "deferred", True, "retirement remains unconfirmed",
    )

    def reconcile(tier: str, **kwargs: Any) -> fleet_update_tasks.ScheduledTaskReconcileResult:
        assert tier == "sweep" and kwargs["desired_present"] is False
        assert kwargs["home"] == tmp_path
        return expected

    monkeypatch.setattr(fleet_update, "_reconcile_scheduled_task", reconcile)
    result = FleetUpdateResourceHandler().apply(
        resource("fleet-update", present=False),
        ResourceContext(tmp_path, {}, "windows", runner=forbidden),
        False,
    )
    assert result.status == "deferred" and result.changed
    assert result.detail == expected.detail


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "refused"])
def test_fleet_run_refuses_before_tier_lock_or_attempt_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    write_policy(tmp_path, owner)
    monkeypatch.setattr(fleet_update, "TierLock", forbidden)
    monkeypatch.setattr(fleet_update, "run_compatible_manager_update", forbidden)
    result = fleet_update.run_tier("sweep", opted_in=True, home=tmp_path, runner=forbidden)
    assert result.status == ("error" if owner == "refused" else "deferred")
    assert not result.ok and result.attempted_at is None and result.success_at is None
    assert result.steps[0].name == "suite-update-ownership"
    assert not (tmp_path / ".agent-machines").exists()


@pytest.mark.parametrize("kind", ["self-update", "fleet-update"])
@pytest.mark.parametrize("status", ["deferred", "error"])
@pytest.mark.parametrize("changed", [False, True])
def test_resource_preserves_partial_scheduler_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, status: str, changed: bool,
) -> None:
    commands = [["agent-machines", kind, "install", "--tier", "sweep"]]

    def reconcile(tier: str, **kwargs: Any) -> fleet_update_tasks.ScheduledTaskReconcileResult:
        return fleet_update_tasks.ScheduledTaskReconcileResult(
            tier, "present", status, changed, "scheduler outcome unconfirmed",
            commands=commands,
        )

    module = self_update if kind == "self-update" else fleet_update
    monkeypatch.setattr(module, "reconcile_scheduled_task", reconcile)
    handler = SelfUpdateResourceHandler() if kind == "self-update" else FleetUpdateResourceHandler()
    result = handler.apply(
        resource(kind), ResourceContext(tmp_path, {}, "windows", runner=forbidden), False,
    )
    assert result.status == status
    assert result.changed is changed and result.commands == commands
    assert result.detail == "scheduler outcome unconfirmed"


@pytest.mark.parametrize("tier", ["watchdog", "sweep"])
def test_self_scheduler_remains_independent_of_suite_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str,
) -> None:
    write_policy(tmp_path)

    def reconcile(tier: str, **kwargs: Any) -> fleet_update_tasks.ScheduledTaskReconcileResult:
        return fleet_update_tasks.ScheduledTaskReconcileResult(
            tier, "present", "changed", True, "independent self maintenance",
        )

    monkeypatch.setattr(self_update, "reconcile_scheduled_task", reconcile)
    resolved = resource("self-update")
    resolved.id = tier
    result = SelfUpdateResourceHandler().apply(
        resolved, ResourceContext(tmp_path, {}, "windows", runner=forbidden), False,
    )
    assert result.status == "changed"
