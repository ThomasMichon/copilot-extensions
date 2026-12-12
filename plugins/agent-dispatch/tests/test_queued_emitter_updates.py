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


def test_emitter_update_steer_wakes_suspended_core_v2_task_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses
    import json
    from typing import Any

    from agent_dispatch.core_v2 import TaskStoreV2
    from agent_dispatch.producers import emitter
    from agent_dispatch.steering import steer_wake_message

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "install"))
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    # Populate queue with unrelated rows to verify unchanged ticks never scan /health or /steer.
    for idx in range(50):
        queue.create(f"Background {idx}", repo=repo, prompt="bg", dedup_key=f"bg:{idx}")

    class _RealQueueClient:
        def __init__(self, *, advertise_idem: bool = True, advertise_cap: bool = True) -> None:
            self.url = "http://127.0.0.1:46141"
            self.advertise_idem = advertise_idem
            self.advertise_cap = advertise_cap
            self.health_calls = 0
            self.create_calls = 0
            self.steer_calls: list[dict[str, Any]] = []

        def health(self) -> dict[str, Any]:
            self.health_calls += 1
            data: dict[str, Any] = {"steer_idempotency_key": self.advertise_idem}
            if self.advertise_cap:
                data["emitter_update_steer"] = 1
            return data

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            self.create_calls += 1
            proposed = bool(fields.pop("proposed", False))
            outcome = (
                queue.propose_outcome(title, **fields)
                if proposed
                else queue.create_outcome(title, **fields)
            )
            return {**dataclasses.asdict(outcome.task), "create_disposition": outcome.disposition}

        def steer(
            self,
            task_id: str,
            *,
            fields: dict[str, Any],
            sender: str | None = None,
            wake: bool = True,
            message: str | None = None,
            idempotency_key: str | None = None,
            reject_awaiting_steer: bool = False,
        ) -> dict[str, Any]:
            self.steer_calls.append(
                {
                    "task_id": task_id,
                    "fields": fields,
                    "sender": sender,
                    "wake": wake,
                    "message": message,
                    "idempotency_key": idempotency_key,
                    "reject_awaiting_steer": reject_awaiting_steer,
                }
            )
            task = queue.submit_steer(
                task_id,
                fields=fields,
                sender=sender,
                wake_requested=wake,
                wake_message=steer_wake_message(task_id, message),
                idempotency_key=idempotency_key,
                reject_awaiting_steer=reject_awaiting_steer,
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

    def _row(
        round_id: str,
        head_sha: str,
        *,
        payload_ref: str | None = None,
        omit_prompt: bool = False,
        omit_inline: bool = False,
    ) -> str:
        desc = {
            "kind": "pr-review",
            "repo": "org/app",
            "pr_number": 7,
            "head_sha": head_sha,
            "review_round_id": round_id,
        }
        entry: dict[str, Any] = {
            "title": "Review org/app#7",
            "repo": repo,
            "dedup_key": "review-dispatch:org/app:7",
            "labels": ["pr-review"],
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
        if not omit_prompt:
            entry["prompt"] = "Review PR #7"
        if not omit_inline:
            entry["payload_inline"] = json.dumps(desc)
        if payload_ref is not None:
            entry["payload_ref"] = payload_ref
        return json.dumps([entry])

    # 1. Round 1 create (with omitted prompt filled by queue): explicit create_disposition='created'
    # seeds baseline and NEVER steers or probes /health.
    out1 = emitter._author_tasks(client, spec, _row("round-1", "aaaa1111", omit_prompt=True))
    tid = str(out1[0]["id"])
    assert client.steer_calls == [] and client.health_calls == 0

    # 2. Repeat Round 1 tick: baseline matches -> 0 /health, 0 /steer!
    emitter._author_tasks(client, spec, _row("round-1", "aaaa1111", omit_prompt=True))
    assert client.steer_calls == [] and client.health_calls == 0

    # 3. Claim, attach under core_v2, and auto-suspend after Round 1.
    claimed = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=10.0)
    assert claimed is not None and claimed.id == tid
    store.bind_attachment_and_start(
        tid, "sup-1", expected_attempt=claimed.attempt, bridge_session_id="v2-sess-1", worktree_id="wt-1", now=11.0
    )
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=20.0)
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "suspended"

    # 4. Round 2 push: changed candidate wakes suspended task, caches /health (1 call), records baseline!
    out2 = emitter._author_tasks(client, spec, _row("round-2", "bbbb2222"))
    assert len(client.steer_calls) == 1
    assert client.steer_calls[0]["reject_awaiting_steer"] is True
    assert client.health_calls == 1
    assert out2[0]["status"] == "queued"
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "queued"
    inbox_after_r2 = store.peek_unconsumed_inbox(tid)
    assert len(inbox_after_r2) == 1 and "round-2" in inbox_after_r2[0].body
    steers = queue.steer_log(tid)
    assert len(steers) == 1 and steers[0]["fields"]["review_round_id"] == "round-2"

    # 5. Re-suspend after Round 2 consumes inbox; unchanged Round 2 tick makes 0 /health & 0 /steer calls!
    claimed2 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=30.0)
    assert claimed2 is not None
    store.take_inbox(tid, "sup-1", now=35.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=40.0)
    create_before = client.create_calls
    out2_repeat = emitter._author_tasks(client, spec, _row("round-2", "bbbb2222"))
    assert out2_repeat[0]["status"] == "suspended"
    assert client.create_calls == create_before + 1
    assert len(client.steer_calls) == 1  # 0 extra /steer calls on unchanged tick!
    assert client.health_calls == 1      # 0 extra /health calls on unchanged tick!
    assert store.peek_unconsumed_inbox(tid) == []

    # 6. A -> B -> A revert (back to Round 1 logical payload with new round id) MUST steer & reuse cached /health!
    out_revert = emitter._author_tasks(client, spec, _row("round-1", "aaaa1111", omit_prompt=True).replace("pr-review-candidate:round-1", "pr-review-candidate:round-a2"))
    assert out_revert[0]["status"] == "queued"
    assert len(client.steer_calls) == 2
    assert client.health_calls == 1  # Still 1 /health call across multiple changed ticks!

    # 7. payload_ref-only change (prompt unchanged, payload_inline omitted) MUST steer!
    claimed_ref = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=42.0)
    assert claimed_ref is not None
    store.take_inbox(tid, "sup-1", now=43.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=44.0)
    out_ref1 = emitter._author_tasks(
        client, spec, _row("round-ref1", "cccc3333", payload_ref="blob://v1", omit_inline=True)
    )
    assert out_ref1[0]["status"] == "queued"
    assert len(client.steer_calls) == 3
    claimed_ref2 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=45.0)
    assert claimed_ref2 is not None
    store.take_inbox(tid, "sup-1", now=46.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=47.0)
    out_ref2 = emitter._author_tasks(
        client, spec, _row("round-ref2", "cccc3333", payload_ref="blob://v2", omit_inline=True)
    )
    assert out_ref2[0]["status"] == "queued"
    assert len(client.steer_calls) == 4

    # 8. Pending operator card (awaiting_steer=True): emitter skips & queue atomically rejects!
    claimed_card = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=48.0)
    assert claimed_card is not None
    store.take_inbox(tid, "sup-1", now=48.5)
    queue.set_card(tid, "sup-1", card={"title": "Need decision", "request_input": [{"name": "ok", "type": "boolean"}]}, now=49.0)
    queue.save_card_draft(tid, fields={"ok": True}, now=49.5)
    before_card = len(client.steer_calls)
    out_card = emitter._author_tasks(client, spec, _row("round-card", "dddd4444"))
    assert len(client.steer_calls) == before_card
    assert out_card[0]["awaiting_steer"] is True
    with pytest.raises(TaskError, match="operator input is pending"):
        queue.submit_steer(
            tid,
            fields={"kind": "pr-review-candidate"},
            sender="emitter:review-source",
            wake_requested=True,
            wake_message="update",
            idempotency_key="direct-card-race",
            reject_awaiting_steer=True,
        )
    after_card = queue.get(tid)
    assert after_card is not None and after_card.awaiting_steer is True
    assert after_card.card_draft is not None

    # Clear operator card via real operator steer so subsequent checks continue cleanly.
    queue.submit_steer(tid, fields={"ok": True}, sender="operator", wake_requested=True, wake_message="approved", now=50.0)
    claimed_post = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=51.0)
    assert claimed_post is not None
    store.take_inbox(tid, "sup-1", now=51.5)

    # 9. Foreign emitter sharing dedup_key MUST NOT steer another producer's task.
    other_spec = {**spec, "id": "other-source"}
    before_count = len(client.steer_calls)
    emitter._author_tasks(client, other_spec, _row("round-foreign", "eeee5555"))
    assert len(client.steer_calls) == before_count

    # 10. Managed emitter rejects update_steer cleanly.
    managed_spec = {**spec, "managed_producer": {"grant_command": ["echo", "{}"]}}
    with pytest.raises(emitter.EmitterError, match="managed_producer"):
        emitter._author_tasks(client, managed_spec, _row("round-managed", "eeee5555"))

    # 11. Adapter with steer() but NO health() fails closed!
    class _NoHealthClient:
        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            return client.create(title, **fields)

        def steer(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("must not steer without affirmative health probe")

    with pytest.raises(emitter.EmitterError, match="health\\(\\) capability probe"):
        emitter._author_tasks(_NoHealthClient(), spec, _row("round-nohealth", "eeee6666"))

    # 12. Older coordinator lacking steer_idempotency_key or emitter_update_steer fails closed.
    for old_client in (
        _RealQueueClient(advertise_idem=False, advertise_cap=True),
        _RealQueueClient(advertise_idem=True, advertise_cap=False),
    ):
        with pytest.raises(emitter.EmitterError, match="steer_idempotency_key"):
            emitter._author_tasks(old_client, spec, _row("round-old", "eeee7777"))

    # 13. Concluded task (submitted awaiting verification) is never steered.
    queue.start(tid, "sup-1", now=52.0)
    queue.complete(tid, "sup-1", result={"ok": True}, now=55.0)
    before_concluded = len(client.steer_calls)
    emitter._author_tasks(client, spec, _row("round-concluded", "ffff6666"))
    assert len(client.steer_calls) == before_concluded
    store.close()


def test_hosted_sideload_steer_normalizes_message_and_publishes_task_steer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hosted side-load steers publish ``task.steer`` and normalize empty messages identically to REST."""
    import json
    from typing import Any

    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app
    from agent_dispatch.producers import emitter

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "install"))
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    published: list[tuple[str, dict[str, Any]]] = []
    app = create_app(queue)

    # Create task via REST (returns explicit create_disposition='created').
    rest = TestClient(app)
    r_create = rest.post(
        "/tasks",
        json={
            "title": "Review org/app#9",
            "repo": "forge.example/org/app",
            "dedup_key": "review-dispatch:org/app:9",
            "source": "recipe",
            "origin_ref": "review-source",
            "payload_inline": json.dumps({"head_sha": "1111"}),
        },
    )
    assert r_create.status_code == 200
    created = r_create.json()
    assert created["create_disposition"] == "created"
    tid = created["id"]

    # Simulate hosted MCP _QueueClient.steer with message=None (exact same logic as mcp_http._QueueClient).
    from agent_dispatch.steering import steer_wake_message

    class _HostedAdapter:
        def health(self) -> dict[str, Any]:
            return {"steer_idempotency_key": True, "emitter_update_steer": 1}

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            outcome = queue.create_outcome(title, **fields)
            import dataclasses

            return {**dataclasses.asdict(outcome.task), "create_disposition": outcome.disposition}

        def steer(
            self,
            task_id: str,
            *,
            fields: dict[str, Any],
            sender: str | None = None,
            wake: bool = True,
            message: str | None = None,
            idempotency_key: str | None = None,
            reject_awaiting_steer: bool = False,
        ) -> dict[str, Any]:
            import dataclasses

            task = queue.submit_steer(
                task_id,
                fields=fields,
                sender=sender,
                wake_requested=wake,
                wake_message=steer_wake_message(task_id, message),
                idempotency_key=idempotency_key,
                reject_awaiting_steer=reject_awaiting_steer,
            )
            result = dataclasses.asdict(task)
            published.append(("task.steer", result))
            return result

    spec: dict[str, Any] = {
        "id": "review-source",
        "command": ["review-emitter"],
        "interval_seconds": 30,
        "source": "recipe",
        "task_output": "json",
    }
    row_r2 = json.dumps(
        [
            {
                "title": "Review org/app#9",
                "repo": "forge.example/org/app",
                "dedup_key": "review-dispatch:org/app:9",
                "payload_inline": json.dumps({"head_sha": "2222"}),
                "update_steer": {
                    "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
                    "message": None,
                    "idempotency_key": "pr-review-candidate:r2",
                    "wake": True,
                },
            }
        ]
    )
    emitter._author_tasks(_HostedAdapter(), spec, row_r2)
    assert [ev for ev, _ in published] == ["task.steer"]

    # Replay the EXACT same key via REST POST /tasks/{id}/steer with message="" -> exact idempotent replay!
    r_replay = rest.post(
        f"/tasks/{tid}/steer",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
            "sender": "emitter:review-source",
            "wake": True,
            "message": "",
            "idempotency_key": "pr-review-candidate:r2",
            "reject_awaiting_steer": True,
        },
    )
    assert r_replay.status_code == 200
    assert len(queue.steer_log(tid)) == 1


