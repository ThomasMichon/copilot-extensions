"""Empty wake polling must not contend with ordinary task production."""

from __future__ import annotations

from pathlib import Path
import time

import pytest

from agent_dispatch import queue as queue_module
from agent_dispatch.queue import TaskQueue
from tests._helpers import RepoDefaultingQueue


@pytest.mark.parametrize("operation", ["recover", "claim"])
@pytest.mark.parametrize("outbox", ["wake", "verification"])
def test_empty_wake_poll_does_not_wait_for_unrelated_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, outbox: str,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    monkeypatch.setattr(queue_module, "_BUSY_TIMEOUT_MS", 100)
    with queue._connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        if outbox == "verification" and operation == "recover":
            assert queue.recover_inflight_verification_requests(now=1000.0) == 0
        elif outbox == "verification":
            assert queue.claim_due_verification_request(now=1000.0) is None
        elif operation == "recover":
            assert queue.recover_inflight_wakes(now=1000.0) == 0
        else:
            assert queue.claim_due_wake(now=1000.0) is None
        assert writer.in_transaction


def test_empty_observations_do_not_hide_a_later_wake(tmp_path: Path) -> None:
    queue = RepoDefaultingQueue(tmp_path / "tasks.db")
    assert queue.recover_inflight_wakes(now=1000.0) == 0
    assert queue.claim_due_wake(now=1000.0) is None

    owner = "host-a/workspace-a"
    task = queue.create("fixture")
    queue.claim_one(owner, task_id=task.id)
    queue.start(task.id, owner, owner_session_id="session-a")
    queue.suspend(task.id, owner, reason="fixture")
    queue.resume(task.id, owner, wake_requested=True, now=1000.0)
    [original] = queue.list_wakes(task.id)

    claimed = queue.claim_due_wake(now=1000.0)
    assert claimed is not None
    assert claimed.id == original.id
    assert queue.recover_inflight_wakes(now=1059.0) == 0
    assert queue.recover_inflight_wakes(now=1060.0) == 1
    recovered = queue.claim_due_wake(now=1060.0)
    assert recovered is not None
    assert recovered.id == original.id
    assert recovered.attempts == 2


def test_empty_observations_do_not_hide_later_verification_or_lease_recovery(
    tmp_path: Path,
) -> None:
    queue = RepoDefaultingQueue(tmp_path / "tasks.db")
    assert queue.recover_inflight_verification_requests() == 0
    assert queue.claim_due_verification_request() is None
    owner = "host-a/workspace-a"
    task = queue.create("fixture", require_verification=True, evaluator_ref="fixture")
    queue.claim_one(owner, task_id=task.id)
    queue.start(task.id, owner)
    queue.complete(task.id, owner)
    [original] = queue.list_verification_requests(task.id)
    now = time.time()
    claimed = queue.claim_due_verification_request(now=now)
    assert claimed is not None and claimed.id == original.id
    assert queue.recover_inflight_verification_requests(now=now + 59) == 0
    assert queue.recover_inflight_verification_requests(now=now + 60) == 1
    recovered = queue.claim_due_verification_request(now=now + 60)
    assert recovered is not None and recovered.id == original.id
    assert recovered.attempts == 2


@pytest.mark.parametrize("state", ["future", "delivering", "delivered"])
def test_verification_poll_without_eligible_work_keeps_its_read_only_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    queue = RepoDefaultingQueue(tmp_path / "tasks.db")
    owner = "host-a/workspace-a"
    task = queue.create("fixture", require_verification=True, evaluator_ref="fixture")
    queue.claim_one(owner, task_id=task.id)
    queue.start(task.id, owner)
    queue.complete(task.id, owner)
    now = time.time()
    if state == "future":
        with queue._connect() as conn:
            conn.execute("UPDATE verification_requests SET not_before=?", (now + 60,))
    else:
        claimed = queue.claim_due_verification_request(now=now)
        assert claimed is not None
        if state == "delivered":
            queue.finish_verification_request(
                claimed.id, claimed.delivery_token or "", delivered=True, now=now,
            )
    monkeypatch.setattr(queue_module, "_BUSY_TIMEOUT_MS", 100)
    with queue._connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert queue.recover_inflight_verification_requests(now=now) == 0
        assert queue.claim_due_verification_request(now=now) is None
        assert writer.in_transaction
