"""Enrollment uses the same custody as an accepted engine or Manager update."""

from pathlib import Path

import pytest

from single_instance_lease.operation import OperationLock, OperationLockedError
from update_driver import core
from worktree_manager import automatic_updates_policy as policy


def test_configure_refuses_active_queue_without_policy_publication(tmp_path: Path) -> None:
    root = tmp_path / "manager"
    policy.configure(root, owner="manager", provenance="user", project="example")
    path = root / policy.POLICY_NAME
    before = path.read_bytes()
    with OperationLock(core.default_root() / "execution.lock"):
        with pytest.raises(OperationLockedError):
            policy.configure(root, owner="disabled", provenance="user")
        assert path.read_bytes() == before
    assert policy.configure(root, owner="disabled", provenance="user").user_disabled


def test_enrollment_barrier_does_not_create_queue_or_execute(tmp_path: Path) -> None:
    policy.configure(tmp_path / "manager", owner="manager", provenance="user", project="example")
    assert (core.default_root() / "execution.lock").is_file()
    assert not (core.default_root() / "queue.sqlite3").exists()
