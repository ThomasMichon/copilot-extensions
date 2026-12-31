"""Automatic ownership is checked by the executor under enrollment's barrier."""

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from single_instance_lease.operation import OperationLockedError
from update_driver import RequestSpec, Transaction, TrustedRunner, drain, enqueue, status
from update_driver.automatic_updates import (
    POLICY_NAME, Policy, PolicyError, engine_refusal, enrollment_custody, read_policy,
)


@pytest.mark.parametrize("owner", ["manager", "external", "disabled", "invalid"])
def test_queued_engine_rechecks_ownership_before_execution(area: Path, owner: str) -> None:
    root, manager = area / "state", area / "manager"
    manager.mkdir()
    request = enqueue(
        RequestSpec(
            "engine", ("--auto", "--no-manager"), cwd=str(area),
            context=(("WORKTREE_MANAGER_ROOT", str(manager)),),
        ),
        runner=TrustedRunner((sys.executable,), str(area)), root=root,
    )
    policy = Policy(
        owner="external" if owner == "external" else "manager" if owner == "manager" else "disabled",
        project="example" if owner == "manager" else None,
        external_controller="controller" if owner == "external" else None,
    )
    (manager / POLICY_NAME).write_text(
        "{" if owner == "invalid" else json.dumps(asdict(policy)), encoding="utf-8",
    )
    assert drain(root=root, executor=lambda _: pytest.fail("unadmitted update ran")) == 0
    result = status(request.id, root=root)
    assert result.state == "completed" and result.exit_code == 3
    assert result.started_at is None
    assert result.error is not None and "nothing ran" in result.error
    manual = enqueue(
        RequestSpec(
            "engine", ("--no-manager",), cwd=str(area), repair=True,
            context=(("WORKTREE_MANAGER_ROOT", str(manager)),),
        ),
        runner=TrustedRunner((sys.executable,), str(area)), root=root,
    )
    assert drain(root=root, executor=lambda _: 47) == 0
    assert status(manual.id, root=root).exit_code == 47


@pytest.mark.parametrize("backend", ["engine", "manager"])
def test_actual_executor_owns_enrollment_barrier_without_nested_lock(area: Path, backend: str) -> None:
    root, manager = area / "state", area / "manager"
    manager.mkdir()
    request = enqueue(
        RequestSpec(
            backend, ("--auto",), cwd=str(area),
            context=(("WORKTREE_MANAGER_ROOT", str(manager)),),
        ),
        runner=TrustedRunner((sys.executable,), str(area)), root=root,
    )

    def execute(transaction: Transaction) -> int:
        transaction.assert_owned()
        with pytest.raises(OperationLockedError):
            with enrollment_custody(root=root):
                pytest.fail("enrollment entered during accepted execution")
        # A nested Manager/engine handoff shares this request, not another queue row.
        with transaction.log_path.open("w") as stream:
            stream.write("canonical result")
        return 37

    assert drain(root=root, executor=execute) == 0
    assert status(request.id, root=root).exit_code == 37
    with enrollment_custody(root=root):
        assert len(status(root=root)) == 1


def test_missing_disabled_and_unreadable_policy_remain_distinct(
    area: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = area / "manager"
    assert read_policy(manager) is None
    assert not manager.exists()
    manager.mkdir()
    path = manager / POLICY_NAME
    path.write_text(json.dumps(asdict(Policy())), encoding="utf-8")
    refusal = engine_refusal(manager)
    assert refusal is not None and "explicitly disabled" in refusal
    read_text = Path.read_text

    def unreadable(candidate: Path, *args: Any, **kwargs: Any) -> str:
        if candidate == path:
            raise PermissionError("fixture denial")
        return read_text(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(PolicyError, match="cannot read"):
        read_policy(manager)
    refusal = engine_refusal(manager)
    assert refusal is not None and "ownership unavailable" in refusal


def test_cell_and_reconciliation_only_keep_independent_scope(area: Path) -> None:
    from update_driver.core import automatic_update_refusal

    manager = area / "manager"
    manager.mkdir()
    (manager / POLICY_NAME).write_text("{", encoding="utf-8")
    cell = (("COPILOT_EXTENSIONS_CONTEXT", str(area / "cell.json")),)
    assert automatic_update_refusal(RequestSpec("engine", ("--auto",), context=cell)) is None
    assert automatic_update_refusal(RequestSpec(
        "engine-launch-update", ("--auto", "--no-update"),
        context=(("WORKTREE_MANAGER_ROOT", str(manager)),),
    )) is None
