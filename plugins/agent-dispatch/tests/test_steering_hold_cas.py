"""Strict-typed regression tests for atomic hold-CAS in Task.steering_revision and submit_steer."""

from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import SpawnState, Status, TaskError


@pytest.fixture()
def q(tmp_path: Path) -> TaskQueue:
    return TaskQueue(tmp_path / "tasks.db")


def _suspended_card(q: TaskQueue, *, session: str | None = "sess-1") -> Task:
    task = q.create("review PR #42", repo="example-org/example-repo")
    assert isinstance(task, Task)
    claimed = q.claim_one("host/worker", repo="example-org/example-repo", task_id=task.id)
    assert claimed is not None
    if session is not None:
        q.bind_owner_session(task.id, "host/worker", session)
    return q.set_card(
        task.id, "host/worker",
        card={"title": "Candidate review", "request_input": {"fields": [{"name": "answer"}]}},
        now=1000,
    )


def _snapshot(q: TaskQueue, task_id: str) -> dict[str, Any]:
    task = q.get(task_id)
    return {
        "task": asdict(task) if task is not None else None,
        "steers": q.steer_log(task_id),
        "wakes": [asdict(w) for w in q.list_wakes(task_id)],
    }


def test_steering_revision_changes_on_hold_reason_transitions(q: TaskQueue) -> None:
    original = _suspended_card(q)
    assert replace(original, hold_reason="operator pause").steering_revision != original.steering_revision

    held = q.set_hold(original.id, reason="operator pause", actor="operator", now=1001)
    assert held.steering_revision != original.steering_revision

    reworded = q.set_hold(original.id, reason="maintenance window", actor="operator", now=1002)
    assert reworded.steering_revision != held.steering_revision

    unheld = q.clear_hold(original.id, actor="operator", now=1003)
    assert unheld.steering_revision == original.steering_revision


def test_hold_placed_between_read_and_submit_steer_refuses_atomically(q: TaskQueue) -> None:
    original = _suspended_card(q)
    unheld_revision = original.steering_revision
    held = q.set_hold(original.id, reason="operator pause", actor="operator", now=1001)
    assert held.steering_revision != unheld_revision
    before = _snapshot(q, original.id)

    with pytest.raises(TaskError, match="card or owner changed"):
        q.submit_steer(
            original.id,
            fields={"answer": "stale"},
            sender="emitter",
            wake_requested=True,
            expected_status=original.status,
            expected_revision=unheld_revision,
            idempotency_key="stale-unheld-cas",
            now=1002,
        )
    assert _snapshot(q, original.id) == before


def test_submit_steer_on_held_suspended_task_does_not_resume_or_wake(q: TaskQueue) -> None:
    original = _suspended_card(q)
    held = q.set_hold(original.id, reason="operator hold", actor="operator", now=1001)

    res = q.submit_steer(
        original.id,
        fields={"answer": "retain while held"},
        sender="operator",
        wake_requested=True,
        expected_status=held.status,
        expected_revision=held.steering_revision,
        idempotency_key="held-suspended-steer",
        now=1002,
    )
    assert res.status == Status.SUSPENDED
    assert res.hold_reason == "operator hold"
    assert res.awaiting_steer is False
    assert res.resume_requested is False
    assert q.list_wakes(original.id) == []
    receipt = q.steer_receipt(original.id, "held-suspended-steer")
    assert receipt is not None
    assert receipt["wake"] is None
    assert receipt["wake_status"] == "held"
    assert receipt["acceptance"]["status"] == Status.SUSPENDED
    assert receipt["acceptance"]["steering_revision"] == held.steering_revision


def test_submit_steer_on_held_cold_headless_task_does_not_request_resume(q: TaskQueue) -> None:
    task = q.create("review PR #42", repo="example-org/example-repo")
    assert isinstance(task, Task)
    reservation, _ = q.reserve_spawn(task.id, reserved_by="supervisor", now=1000)
    claimed = q.claim_one("host/worker", repo="example-org/example-repo", task_id=task.id)
    assert claimed is not None
    q.bind_owner_session(task.id, "host/worker", "sess-1")
    original = q.set_card(
        task.id, "host/worker",
        card={"title": "Candidate review", "request_input": {"fields": [{"name": "answer"}]}},
        now=1000,
    )
    with q._connect() as conn:
        conn.execute(
            "UPDATE spawn_reservations SET state = ?, session_handle = ? WHERE key = ?",
            (SpawnState.COLD, "local-body:worker-1", reservation.key),
        )
        conn.commit()
    held = q.set_hold(original.id, reason="paused cold body", actor="operator", now=1001)

    res = q.submit_steer(
        original.id,
        fields={"answer": "cold held"},
        sender="operator",
        wake_requested=True,
        expected_status=held.status,
        expected_revision=held.steering_revision,
        idempotency_key="held-cold-steer",
        now=1002,
    )
    assert res.status == Status.SUSPENDED
    assert res.resume_requested is False
    assert res.hold_reason == "paused cold body"
    assert q.list_wakes(original.id) == []
    receipt = q.steer_receipt(original.id, "held-cold-steer")
    assert receipt is not None
    assert receipt["wake_status"] == "held"


def test_submit_steer_on_held_started_task_does_not_enqueue_wake(q: TaskQueue) -> None:
    original = _suspended_card(q)
    started = q.resume(original.id, "host/worker", now=1001)
    assert started.status == Status.STARTED
    held = q.set_hold(original.id, reason="pause live worker", actor="operator", now=1002)

    res = q.submit_steer(
        original.id,
        fields={"answer": "note while held"},
        sender="operator",
        wake_requested=True,
        expected_status=held.status,
        expected_revision=held.steering_revision,
        idempotency_key="held-started-steer",
        now=1003,
    )
    assert res.status == Status.STARTED
    assert res.hold_reason == "pause live worker"
    assert q.list_wakes(original.id) == []
    receipt = q.steer_receipt(original.id, "held-started-steer")
    assert receipt is not None
    assert receipt["wake"] is None
    assert receipt["wake_status"] == "held"
