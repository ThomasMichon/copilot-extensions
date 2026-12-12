from __future__ import annotations

from pathlib import Path

import pytest

from agent_dispatch.queue import TaskQueue
from agent_dispatch import queue_emitter_updates
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_emitter_updates import QueuedObservation, observe_queued, update_queued
from agent_dispatch.queue_records import TaskError


def test_queued_update_keeps_task_and_refuses_late_replay(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    def create(payload: str) -> Task:
        task = queue.create("Review example/project#7", payload_inline=payload, repo="example/project",
                            dedup_key="review:7", source="recipe", origin_ref="reviews")
        assert isinstance(task, Task)
        return task

    task = create("A")

    def basis() -> QueuedObservation:
        return observe_queued(queue, task.id, repo="example/project", key="review:7", source="recipe", origin="reviews")

    a = basis()
    assert update_queued(queue, a, "B")
    b = basis()
    assert not update_queued(queue, a, "B") and basis() == b
    assert update_queued(queue, b, "C")
    with pytest.raises(TaskError, match="changed"):
        update_queued(queue, a, "B")
    current = create("D")
    assert (current.id, current.status, current.payload_inline) == (task.id, "queued", "C")
    assert not queue.list_wakes(task.id)


def test_queue_claim_and_hold_win_over_an_earlier_observation(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("Review", repo="example", dedup_key="key", source="recipe", origin_ref="reviews",
                        payload_inline="A")
    assert isinstance(task, Task)
    with pytest.raises(TaskError, match="original task"):
        observe_queued(queue, task.id, repo="example", key="key", source="recipe", origin="someone-else")
    a = observe_queued(queue, task.id, repo="example", key="key", source="recipe", origin="reviews")
    queue.set_hold(task.id, reason="maintenance", actor="operator")
    with pytest.raises(TaskError, match="available queued"):
        update_queued(queue, a, "B")
    queue.clear_hold(task.id)
    queue.claim_one("fixture", repo="example", task_id=task.id)
    with pytest.raises(TaskError, match="available queued"):
        update_queued(queue, a, "B")
    current = queue.get(task.id)
    assert current is not None and current.payload_inline == "A"
    yielded = queue.yield_task(task.id, "fixture")
    assert yielded.status == "queued" and not queue.list_reservations(task_id=task.id)
    with pytest.raises(TaskError, match="previously assigned"):
        observe_queued(queue, task.id, repo="example", key="key", source="recipe", origin="reviews")


def test_cursor_seeks_to_same_status_event_among_unrelated_history(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create("review", repo="example", dedup_key="key", source="recipe", origin_ref="reviews")
    assert isinstance(task, Task)
    with queue._connect() as conn:
        conn.execute("BEGIN")
        tail = conn.execute(
            "INSERT INTO task_events(task_id,ts,from_status,to_status) VALUES (?,1,'queued','queued')",
            (task.id,),
        ).lastrowid
        conn.executemany("INSERT INTO task_events(task_id,ts) VALUES (?,2)", ((f"other-{i}",) for i in range(4096)))
        conn.execute("ANALYZE task_events")
        plan = conn.execute("EXPLAIN QUERY PLAN " + queue_emitter_updates._CURSOR_QUERY, (task.id,)).fetchall()
    assert any("SEARCH task_events USING COVERING INDEX idx_task_events_task (task_id=?)" in r[3] for r in plan)
    basis = observe_queued(queue, task.id, repo="example", key="key", source="recipe", origin="reviews")
    assert basis.last_event == tail


@pytest.mark.parametrize("protection", ["fenced-task", "new-source-scope", "foreign-label"])
def test_managed_protection_refuses_without_changing_payload_or_cursor(tmp_path: Path, protection: str) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    lane, key, source, origin = "example/project", "review:7", "recipe", "reviews"
    if protection == "fenced-task":
        grant = queue.handoff_producer_scope(lane, source, producer_id=origin, expected_generation=0)
        task = queue.create("review", repo=lane, dedup_key=key, source=source, origin_ref=origin,
                            payload_inline="A", producer_scope={"repo": lane, "source": source},
                            producer_id=origin, producer_generation=1, producer_capability=grant.producer_capability,
                            producer_request_id="first")
    else:
        task = queue.create("review", repo=lane, dedup_key=key, source=source, origin_ref=origin, payload_inline="A")
    assert isinstance(task, Task)
    if protection == "fenced-task":
        # A supplied basis must not bypass admission even with the correct cursor.
        with queue._connect() as conn:
            basis = QueuedObservation(task.id, lane, key, source, origin, queue_emitter_updates._cursor(conn, task.id))
    else:
        basis = observe_queued(queue, task.id, repo=lane, key=key, source=source, origin=origin)
        if protection == "new-source-scope":
            queue.handoff_producer_scope(lane, source, producer_id=origin, expected_generation=0)
        else:
            queue.handoff_producer_scope("other/project", "other-source", producer_id="other",
                                         expected_generation=0, required_label="protected")
            # Normal creation rejects foreign protected labels. Model a legacy row.
            with queue._connect() as conn:
                conn.execute("UPDATE tasks SET labels=? WHERE id=?", ('["protected"]', task.id))
    before = queue.get(task.id), queue.events(task.id)
    with pytest.raises(TaskError, match="managed emitter observations"):
        observe_queued(queue, task.id, repo=lane, key=key, source=source, origin=origin)
    with pytest.raises(TaskError, match="managed emitter observations"):
        update_queued(queue, basis, "B")
    assert (queue.get(task.id), queue.events(task.id)) == before


def test_emitter_update_steer_validation() -> None:
    import json

    from agent_dispatch.producers import emitter

    base = {
        "title": "Review PR #1",
        "dedup_key": "review:1",
        "update_steer": {"fields": {"kind": "candidate"}, "idempotency_key": "round:1"},
    }
    assert emitter._task_specs(json.dumps([base]))[0]["update_steer"]["idempotency_key"] == "round:1"

    for bad in (
        {**base, "dedup_key": ""},
        {**base, "update_steer": "not-a-dict"},
        {**base, "update_steer": {"fields": {}, "idempotency_key": "k", "extra": 1}},
        {**base, "update_steer": {"fields": "bad", "idempotency_key": "k"}},
        {**base, "update_steer": {"fields": {}, "idempotency_key": "   "}},
        {**base, "update_steer": {"fields": {}, "idempotency_key": "k", "wake": "yes"}},
        {**base, "update_steer": {"fields": {}, "idempotency_key": "k", "message": 123}},
        {**base, "update_steer": {"fields": {}, "idempotency_key": "k", "sender": ""}},
    ):
        with pytest.raises(emitter.EmitterError):
            emitter._task_specs(json.dumps([bad]))


def test_emitter_update_steer_wakes_suspended_core_v2_task_idempotently(tmp_path: Path) -> None:
    import dataclasses
    import json
    from typing import Any

    from agent_dispatch.core_v2 import TaskStoreV2
    from agent_dispatch.producers import emitter

    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    class _RealQueueClient:
        def __init__(self, *, advertise_idem: bool = True) -> None:
            self.advertise_idem = advertise_idem
            self.steer_calls: list[dict[str, Any]] = []

        def health(self) -> dict[str, Any]:
            return {"steer_idempotency_key": self.advertise_idem}

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            task = queue.create(title, **fields)
            assert isinstance(task, Task)
            return dataclasses.asdict(task)

        def steer(
            self,
            task_id: str,
            *,
            fields: dict[str, Any],
            sender: str | None = None,
            wake: bool = True,
            message: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            self.steer_calls.append(
                {
                    "task_id": task_id,
                    "fields": fields,
                    "sender": sender,
                    "wake": wake,
                    "message": message,
                    "idempotency_key": idempotency_key,
                }
            )
            task = queue.submit_steer(
                task_id,
                fields=fields,
                sender=sender,
                wake_requested=wake,
                wake_message=message,
                idempotency_key=idempotency_key,
            )
            return dataclasses.asdict(task)

    spec: dict[str, Any] = {
        "id": "review-source",
        "command": ["review-emitter", "tick"],
        "interval_seconds": 30,
        "source": "recipe",
        "task_output": "json",
        "require_verification": True,
        "evaluator_ref": "eval-1",
    }
    client = _RealQueueClient()

    def _row(round_id: str, head_sha: str) -> str:
        desc = {
            "kind": "pr-review",
            "repo": "org/app",
            "pr_number": 7,
            "head_sha": head_sha,
            "review_round_id": round_id,
        }
        return json.dumps(
            [
                {
                    "title": "Review org/app#7",
                    "repo": repo,
                    "dedup_key": "review-dispatch:org/app:7",
                    "labels": ["pr-review"],
                    "payload_inline": json.dumps(desc),
                    "update_steer": {
                        "fields": {
                            "kind": "pr-review-candidate",
                            "review_round_id": round_id,
                            "candidate": desc,
                        },
                        "message": f"Review candidate {round_id} ready at {head_sha[:8]}.",
                        "idempotency_key": f"pr-review-candidate:{round_id}",
                        "wake": True,
                    },
                }
            ]
        )

    # 1. Round 1 create: no steer submitted (fresh task matches payload_inline).
    out1 = emitter._author_tasks(client, spec, _row("round-1", "aaaa1111"))
    tid = str(out1[0]["id"])
    assert client.steer_calls == []

    # 2. Repeat Round 1 tick: payload unchanged -> still no steer.
    emitter._author_tasks(client, spec, _row("round-1", "aaaa1111"))
    assert client.steer_calls == []

    # 3. Claim, attach under core_v2, and auto-suspend after Round 1.
    claimed = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=10.0)
    assert claimed is not None and claimed.id == tid
    store.bind_attachment_and_start(
        tid, "sup-1", expected_attempt=claimed.attempt, bridge_session_id="v2-sess-1", worktree_id="wt-1", now=11.0
    )
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=20.0)
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "suspended"

    # 4. Round 2 push: payload_inline changed -> update_steer wakes suspended task & records pr-review-candidate!
    out2 = emitter._author_tasks(client, spec, _row("round-2", "bbbb2222"))
    assert len(client.steer_calls) == 1
    assert out2[0]["status"] == "queued"
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "queued"
    inbox_after_r2 = store.peek_unconsumed_inbox(tid)
    assert len(inbox_after_r2) == 1
    assert "round-2" in inbox_after_r2[0].body
    steers = queue.steer_log(tid)
    assert len(steers) == 1 and steers[0]["fields"]["review_round_id"] == "round-2"

    # 5. Re-suspend after Round 2 consumes inbox & finishes; repeat Round 2 tick MUST be idempotent (NO re-wake!).
    claimed2 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=30.0)
    assert claimed2 is not None
    store.take_inbox(tid, "sup-1", now=35.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=40.0)
    out2_repeat = emitter._author_tasks(client, spec, _row("round-2", "bbbb2222"))
    assert out2_repeat[0]["status"] == "suspended"
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "suspended"
    assert len(queue.steer_log(tid)) == 1
    assert store.peek_unconsumed_inbox(tid) == []

    # 6. Round 3 push with new round_id wakes again cleanly!
    out3 = emitter._author_tasks(client, spec, _row("round-3", "cccc3333"))
    assert out3[0]["status"] == "queued"
    assert len(queue.steer_log(tid)) == 2

    # 7. Foreign emitter sharing dedup_key MUST NOT steer another producer's task.
    other_spec = {**spec, "id": "other-source"}
    before_count = len(client.steer_calls)
    emitter._author_tasks(client, other_spec, _row("round-4", "dddd4444"))
    assert len(client.steer_calls) == before_count

    # 8. Older coordinator lacking steer_idempotency_key fails closed.
    old_client = _RealQueueClient(advertise_idem=False)
    with pytest.raises(emitter.EmitterError, match="steer_idempotency_key"):
        emitter._author_tasks(old_client, spec, _row("round-5", "eeee5555"))

    # 9. Concluded task (submitted awaiting verification) is never steered.
    claimed3 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=50.0)
    assert claimed3 is not None
    queue.start(tid, "sup-1", now=51.0)
    queue.complete(tid, "sup-1", result={"ok": True}, now=55.0)
    before_concluded = len(client.steer_calls)
    emitter._author_tasks(client, spec, _row("round-6", "ffff6666"))
    assert len(client.steer_calls) == before_concluded
    store.close()

