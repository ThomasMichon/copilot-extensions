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
        {**base, "update_steer": {"fields": {}, "idempotency_key": "k", "wake": False}},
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
    from agent_dispatch.queue_emitter_steer import resolve_task_candidate_digest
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
        def __init__(self) -> None:
            self.create_calls = 0
            self.steer_calls: list[dict[str, Any]] = []

        def health(self) -> dict[str, Any]:
            raise AssertionError("emitter update_steer must never call /health")

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            self.create_calls += 1
            proposed = bool(fields.pop("proposed", False))
            track_digest = bool(fields.get("track_candidate_digest", False))
            outcome = (
                queue.propose_outcome(title, **fields)
                if proposed
                else queue.create_outcome(title, **fields)
            )
            result = dataclasses.asdict(outcome.task)
            if not track_digest:
                result.pop("candidate_digest", None)
                result.pop("candidate_revision", None)
                return result
            digest, unavailable = resolve_task_candidate_digest(queue, outcome.task)
            extra: dict[str, Any] = {
                "create_disposition": outcome.disposition,
                "candidate_digest": digest,
                "candidate_revision": outcome.task.candidate_revision,
            }
            if unavailable:
                extra["candidate_digest_unavailable"] = True
            if outcome.observation_already_recorded:
                extra["observation_already_recorded"] = True
            return {**result, **extra}

        def emitter_steer(
            self,
            task_id: str,
            *,
            fields: dict[str, Any],
            idempotency_key: str,
            expected_candidate_digest: str,
            expected_candidate_revision: int,
            expected_repo: str,
            expected_source: str,
            expected_origin_ref: str,
            expected_dedup_key: str,
            sender: str | None = None,
            message: str | None = None,
            prompt: str | None = None,
            payload_inline: str | None = None,
            payload_ref: str | None = None,
        ) -> dict[str, Any]:
            self.steer_calls.append(
                {
                    "task_id": task_id,
                    "fields": fields,
                    "sender": sender,
                    "message": message,
                    "idempotency_key": idempotency_key,
                    "expected_candidate_digest": expected_candidate_digest,
                    "expected_candidate_revision": expected_candidate_revision,
                }
            )
            task = queue.submit_emitter_steer(
                task_id,
                fields=fields,
                idempotency_key=idempotency_key,
                expected_candidate_digest=expected_candidate_digest,
                expected_candidate_revision=expected_candidate_revision,
                expected_repo=expected_repo,
                expected_source=expected_source,
                expected_origin_ref=expected_origin_ref,
                expected_dedup_key=expected_dedup_key,
                sender=sender,
                wake_message=steer_wake_message(task_id, message),
                prompt=prompt,
                payload_inline=payload_inline,
                payload_ref=payload_ref,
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

    def _row(
        round_id: str,
        head_sha: str,
        *,
        payload_ref: str | None = None,
        prompt: str | None = "Review PR #7",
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
        if not omit_prompt and prompt is not None:
            entry["prompt"] = prompt
        if not omit_inline:
            entry["payload_inline"] = json.dumps(desc)
        if payload_ref is not None:
            entry["payload_ref"] = payload_ref
        return json.dumps([entry])

    # 1. Existing task created without a prompt (defaulting to "") matches an omitted prompt
    # on first opt-in tick with a fresh client -> 0 /health, 0 /steer!
    client1 = _RealQueueClient()
    out1 = emitter._author_tasks(client1, spec, _row("round-1", "aaaa1111", omit_prompt=True))
    tid = str(out1[0]["id"])
    assert client1.steer_calls == []

    # Fresh client (modeling periodic `emitter tick`) on unchanged row -> 0 /health, 0 /steer!
    client_fresh = _RealQueueClient()
    emitter._author_tasks(client_fresh, spec, _row("round-1", "aaaa1111", omit_prompt=True))
    assert client_fresh.steer_calls == []
    emitter._author_tasks(client_fresh, spec, _row("round-1", "aaaa1111", prompt=""))
    assert client_fresh.steer_calls == []

    # 2. Unclaimed queued task is NOT mutated before assignment (preserves R1 digest);
    # direct emitter_steer before assignment is refused too.
    client = _RealQueueClient()
    out_pre = emitter._author_tasks(
        client, spec, _row("round-1b", "aaaa1112", prompt="Review updated PR #7")
    )
    assert client.steer_calls == []
    assert out_pre[0]["status"] == "queued"
    with pytest.raises(TaskError, match="before assignment"):
        queue.submit_emitter_steer(
            tid,
            fields={"kind": "pr-review-candidate"},
            idempotency_key="too-early",
            expected_candidate_digest=str(queue.get(tid).candidate_digest),  # type: ignore[union-attr]
            expected_candidate_revision=queue.get(tid).candidate_revision,  # type: ignore[union-attr]
            expected_repo=repo,
            expected_source="recipe",
            expected_origin_ref="review-source",
            expected_dedup_key="review-dispatch:org/app:7",
            prompt="Review updated PR #7",
            payload_inline=json.dumps({"head_sha": "aaaa1112"}),
        )

    # Claim & attach under Core V2; once assigned, the next tick immediately delivers Round 1b!
    claimed = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=10.0)
    assert claimed is not None and claimed.id == tid
    store.bind_attachment_and_start(
        tid, "sup-1", expected_attempt=claimed.attempt, bridge_session_id="v2-sess-1", worktree_id="wt-1", now=11.0
    )
    out_assigned = emitter._author_tasks(
        client, spec, _row("round-1b", "aaaa1112", prompt="Review updated PR #7")
    )
    assert len(client.steer_calls) == 1
    assert out_assigned[0]["prompt"] == "Review updated PR #7"
    assert json.loads(queue.read_payload(tid) or "{}")["head_sha"] == "aaaa1112"
    store.take_inbox(tid, "sup-1", now=15.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=20.0)
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "suspended"

    # 3. Round 2 push: changed candidate wakes suspended task and updates DB candidate_digest atomically!
    out2 = emitter._author_tasks(client, spec, _row("round-2", "bbbb2222"))
    assert len(client.steer_calls) == 2
    assert out2[0]["status"] == "queued"
    rec = store.get_task(tid)
    assert rec is not None and rec.status.value == "queued"
    inbox_after_r2 = store.peek_unconsumed_inbox(tid)
    assert len(inbox_after_r2) == 1 and "round-2" in inbox_after_r2[0].body
    steers = queue.steer_log(tid)
    assert len(steers) == 2 and steers[-1]["fields"]["review_round_id"] == "round-2"

    # 4. Re-suspend after Round 2 consumes inbox; fresh client on unchanged Round 2 makes 0 steers & 0 /health!
    claimed2 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=30.0)
    assert claimed2 is not None
    store.take_inbox(tid, "sup-1", now=35.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=40.0)
    client_tick2 = _RealQueueClient()
    out2_repeat = emitter._author_tasks(client_tick2, spec, _row("round-2", "bbbb2222"))
    assert out2_repeat[0]["status"] == "suspended"
    assert client_tick2.create_calls == 1 and client_tick2.steer_calls == []
    assert store.peek_unconsumed_inbox(tid) == []

    # 5. A -> B -> A revert (back to Round 1b logical payload with new round id) MUST steer!
    out_revert = emitter._author_tasks(
        client,
        spec,
        _row("round-1b", "aaaa1112", prompt="Review updated PR #7").replace(
            "pr-review-candidate:round-1b", "pr-review-candidate:round-a2"
        ),
    )
    assert out_revert[0]["status"] == "queued"
    assert len(client.steer_calls) == 3

    # 5b. Queued Core V2 task with retry backoff preserves not_before when steered!
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET not_before = 99999.0 WHERE id = ?", (tid,))
        conn.commit()
    out_backoff = emitter._author_tasks(
        client, spec, _row("round-backoff", "bbbb2223")
    )
    assert out_backoff[0]["status"] == "queued"
    assert float(queue.get(tid).not_before) == 99999.0  # type: ignore[union-attr]
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET not_before = 0.0 WHERE id = ?", (tid,))
        conn.commit()
    assert len(client.steer_calls) == 4

    # 6. payload_ref-only change (without copying ref into update_steer.fields) updates task.payload_ref
    # and delivers the ref in Core V2 inbox BEFORE saving candidate_digest!
    claimed_ref = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=42.0)
    assert claimed_ref is not None
    store.take_inbox(tid, "sup-1", now=43.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=44.0)
    out_ref1 = emitter._author_tasks(
        client, spec, _row("round-ref1", "cccc3333", payload_ref="blob://v1", omit_inline=True)
    )
    assert out_ref1[0]["status"] == "queued"
    assert out_ref1[0]["payload_ref"] == "blob://v1"
    inbox_ref1 = store.peek_unconsumed_inbox(tid)
    assert any("blob://v1" in item.body for item in inbox_ref1)
    assert len(client.steer_calls) == 5
    claimed_ref2 = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=45.0)
    assert claimed_ref2 is not None
    store.take_inbox(tid, "sup-1", now=46.0)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=47.0)
    out_ref2 = emitter._author_tasks(
        client, spec, _row("round-ref2", "cccc3333", payload_ref="blob://v2", omit_inline=True)
    )
    assert out_ref2[0]["status"] == "queued"
    assert out_ref2[0]["payload_ref"] == "blob://v2"
    inbox_ref2 = store.peek_unconsumed_inbox(tid)
    assert any("blob://v2" in item.body for item in inbox_ref2)
    assert len(client.steer_calls) == 6

    # 6b. Held Core V2 task defers without consuming request key or advancing digest; delivers once unheld!
    claimed_hold = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=47.2)
    assert claimed_hold is not None
    store.take_inbox(tid, "sup-1", now=47.3)
    store.suspend_task(tid, "sup-1", reason="idle_turn", now=47.4)
    digest_before_hold = queue.get(tid).candidate_digest  # type: ignore[union-attr]
    queue.set_hold(tid, reason="maintenance", actor="operator", now=47.5)
    before_hold = len(client.steer_calls)
    out_held = emitter._author_tasks(client, spec, _row("round-held", "dddd3334"))
    assert len(client.steer_calls) == before_hold
    assert out_held[0]["hold_reason"] == "maintenance"
    assert queue.get(tid).candidate_digest == digest_before_hold  # type: ignore[union-attr]
    with pytest.raises(TaskError, match="held"):
        queue.submit_emitter_steer(
            tid,
            fields={"kind": "pr-review-candidate"},
            idempotency_key="pr-review-candidate:round-held",
            expected_candidate_digest=str(digest_before_hold),
            expected_candidate_revision=queue.get(tid).candidate_revision,  # type: ignore[union-attr]
            expected_repo=repo,
            expected_source="recipe",
            expected_origin_ref="review-source",
            expected_dedup_key="review-dispatch:org/app:7",
            sender="emitter:review-source",
            wake_message="update",
            payload_inline=json.dumps({"head_sha": "dddd3334"}),
        )
    queue.clear_hold(tid, actor="operator", now=47.6)
    out_unheld = emitter._author_tasks(client, spec, _row("round-held", "dddd3334"))
    assert out_unheld[0]["status"] == "queued"
    assert len(client.steer_calls) == before_hold + 1

    # 7. Pending operator card (awaiting_steer=True): emitter skips & submit_emitter_steer atomically rejects!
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
        queue.submit_emitter_steer(
            tid,
            fields={"kind": "pr-review-candidate"},
            idempotency_key="direct-card-race",
            expected_candidate_digest=str(queue.get(tid).candidate_digest),  # type: ignore[union-attr]
            expected_candidate_revision=queue.get(tid).candidate_revision,  # type: ignore[union-attr]
            expected_repo=repo,
            expected_source="recipe",
            expected_origin_ref="review-source",
            expected_dedup_key="review-dispatch:org/app:7",
            sender="emitter:review-source",
            wake_message="update",
            payload_inline=json.dumps({"head_sha": "dddd4444"}),
        )
    after_card = queue.get(tid)
    assert after_card is not None and after_card.awaiting_steer is True
    assert after_card.card_draft is not None

    # Clear operator card via real operator steer so subsequent checks continue cleanly.
    queue.submit_steer(tid, fields={"ok": True}, sender="operator", wake_requested=True, wake_message="approved", now=50.0)
    claimed_post = store.claim_next("sup-1", repo=repo, labels=["pr-review"], now=51.0)
    assert claimed_post is not None
    store.take_inbox(tid, "sup-1", now=51.5)

    # 8. Foreign emitter sharing dedup_key MUST NOT steer another producer's task.
    other_spec = {**spec, "id": "other-source"}
    before_count = len(client.steer_calls)
    emitter._author_tasks(client, other_spec, _row("round-foreign", "eeee5555"))
    assert len(client.steer_calls) == before_count

    # 9. Managed emitter rejects update_steer cleanly.
    managed_spec = {**spec, "managed_producer": {"grant_command": ["echo", "{}"]}}
    with pytest.raises(emitter.EmitterError, match="managed_producer"):
        emitter._author_tasks(client, managed_spec, _row("round-managed", "eeee5555"))

    # 10. Adapter with only legacy steer() (no guarded emitter_steer) fails closed!
    class _LegacySteerOnlyClient:
        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            return client.create(title, **fields)

        def steer(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("must never fall back to unguarded steer()")

    with pytest.raises(emitter.EmitterError, match="guarded emitter_steer"):
        emitter._author_tasks(_LegacySteerOnlyClient(), spec, _row("round-legacy-adapter", "eeee6666"))

    # 11. Legacy POST /tasks response omitting create_disposition fails closed for opted-in rows!
    class _LegacyNoDispositionClient:
        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            res = client.create(title, **fields)
            res.pop("create_disposition", None)
            return res

        def emitter_steer(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("must not steer when create_disposition is missing")

    with pytest.raises(emitter.EmitterError, match="create_disposition"):
        emitter._author_tasks(_LegacyNoDispositionClient(), spec, _row("round-no-disp", "eeee7777"))

    # 12. Concluded task (submitted awaiting verification) is never steered.
    queue.start(tid, "sup-1", now=52.0)
    queue.complete(tid, "sup-1", result={"ok": True}, now=55.0)
    before_concluded = len(client.steer_calls)
    emitter._author_tasks(client, spec, _row("round-concluded", "ffff6666"))
    assert len(client.steer_calls) == before_concluded
    store.close()


def test_rest_emitter_steer_contract_and_guarded_fingerprint_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify REST `/steer/emitter`, rollback 404 fail-closed, hosted parity, and guarded fingerprint match."""
    import dataclasses
    import json
    from typing import Any

    import httpx
    from fastapi.testclient import TestClient

    from agent_dispatch.client import DispatchClient, DispatchUpgradeRequired
    from agent_dispatch.coordinator import create_app
    from agent_dispatch.producers import emitter
    from agent_dispatch.queue_emitter_steer import resolve_task_candidate_digest
    from agent_dispatch.steering import logical_candidate_digest, steer_wake_message

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "install"))
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    app = create_app(queue)
    rest = TestClient(app)

    # 1. Ordinary create via REST does NOT hash payload and omits tracking-only keys;
    # explicit track_candidate_digest=False is also omitted from the wire for older coordinators!
    r_plain = rest.post(
        "/tasks",
        json={
            "title": "Plain task",
            "repo": "forge.example/org/app",
            "payload_inline": "x" * 2048,
        },
    )
    assert r_plain.status_code == 200
    assert "candidate_digest" not in r_plain.json()
    assert "candidate_revision" not in r_plain.json()
    assert "create_disposition" not in r_plain.json()

    wire_bodies: list[dict[str, Any]] = []

    def _capture_wire(req: httpx.Request) -> httpx.Response:
        wire_bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "t-plain", "status": "queued"})

    wire_client = DispatchClient("http://testserver")
    wire_client._http = httpx.Client(
        transport=httpx.MockTransport(_capture_wire),
        base_url="http://testserver",
    )
    wire_client.create("Plain false", repo="forge.example/org/app", track_candidate_digest=False)
    assert "track_candidate_digest" not in wire_bodies[-1]
    assert "candidate_observation_key" not in wire_bodies[-1]

    r_create = rest.post(
        "/tasks",
        json={
            "title": "Review org/app#9",
            "repo": "forge.example/org/app",
            "dedup_key": "review-dispatch:org/app:9",
            "source": "recipe",
            "origin_ref": "review-source",
            "payload_inline": json.dumps({"head_sha": "1111"}),
            "track_candidate_digest": True,
        },
    )
    assert r_create.status_code == 200
    created = r_create.json()
    assert created["create_disposition"] == "created"
    digest_r1 = logical_candidate_digest(
        payload_inline=json.dumps({"head_sha": "1111"}), payload_ref=None, prompt=""
    )
    assert created["candidate_digest"] == digest_r1
    tid = created["id"]
    # Assign task so emitter_steer is eligible (unclaimed tasks are never mutated before assignment).
    queue.claim_one("worker-1", repo="forge.example/org/app", task_id=tid)
    queue.start(tid, "worker-1")

    # 2. `/tasks/{id}/steer/emitter` rejects wake=False with 422.
    r_bad_wake = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate"},
            "idempotency_key": "bad-wake",
            "expected_candidate_digest": digest_r1,
            "expected_candidate_revision": 0,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "wake": False,
        },
    )
    assert r_bad_wake.status_code == 422

    # 3. Hosted MCP _QueueClient.emitter_steer normalizes message=None & publishes task.steer ONLY on insert;
    # replay via REST with whitespace-padded key returns 200 OK without publishing a second event!
    published: list[tuple[str, dict[str, Any]]] = []

    class _HostedAdapter:
        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            track_digest = bool(fields.get("track_candidate_digest", False))
            outcome = queue.create_outcome(title, **fields)
            result = dataclasses.asdict(outcome.task)
            if not track_digest:
                result.pop("candidate_digest", None)
                result.pop("candidate_revision", None)
                return result
            digest, unavailable = resolve_task_candidate_digest(queue, outcome.task)
            extra: dict[str, Any] = {
                "create_disposition": outcome.disposition,
                "candidate_digest": digest,
                "candidate_revision": outcome.task.candidate_revision,
            }
            if unavailable:
                extra["candidate_digest_unavailable"] = True
            if outcome.observation_already_recorded:
                extra["observation_already_recorded"] = True
            return {**result, **extra}

        def emitter_steer(
            self,
            task_id: str,
            *,
            fields: dict[str, Any],
            idempotency_key: str,
            expected_candidate_digest: str,
            expected_candidate_revision: int,
            expected_repo: str,
            expected_source: str,
            expected_origin_ref: str,
            expected_dedup_key: str,
            sender: str | None = None,
            message: str | None = None,
            prompt: str | None = None,
            payload_inline: str | None = None,
            payload_ref: str | None = None,
        ) -> dict[str, Any]:
            outcome = queue.submit_emitter_steer_outcome(
                task_id,
                fields=fields,
                idempotency_key=idempotency_key,
                expected_candidate_digest=expected_candidate_digest,
                expected_candidate_revision=expected_candidate_revision,
                expected_repo=expected_repo,
                expected_source=expected_source,
                expected_origin_ref=expected_origin_ref,
                expected_dedup_key=expected_dedup_key,
                sender=sender,
                wake_message=steer_wake_message(task_id, message),
                prompt=prompt,
                payload_inline=payload_inline,
                payload_ref=payload_ref,
            )
            result = dataclasses.asdict(outcome.task)
            if outcome.event_type is not None:
                published.append((outcome.event_type, result))
            return result

    spec: dict[str, Any] = {
        "id": "review-source",
        "command": ["review-emitter"],
        "interval_seconds": 30,
        "source": "recipe",
        "task_output": "json",
    }
    payload_r1 = json.dumps({"head_sha": "1111"})
    payload_r2 = json.dumps({"head_sha": "2222"})
    digest_r2 = logical_candidate_digest(payload_inline=payload_r2, payload_ref=None, prompt="")
    row_r2 = json.dumps(
        [
            {
                "title": "Review org/app#9",
                "repo": "forge.example/org/app",
                "dedup_key": "review-dispatch:org/app:9",
                "payload_inline": payload_r2,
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
    assert queue.get(tid).candidate_revision == 1  # type: ignore[union-attr]

    # Exact replay via hosted adapter publishes 0 new task.steer events!
    replay_outcome = queue.submit_emitter_steer_outcome(
        tid,
        fields={"kind": "pr-review-candidate", "head_sha": "2222"},
        idempotency_key="pr-review-candidate:r2",
        expected_candidate_digest=digest_r1,
        expected_candidate_revision=0,
        expected_repo="forge.example/org/app",
        expected_source="recipe",
        expected_origin_ref="review-source",
        expected_dedup_key="review-dispatch:org/app:9",
        sender="emitter:review-source",
        wake_message=steer_wake_message(tid, None),
        prompt=None,
        payload_inline=payload_r2,
        payload_ref=None,
    )
    assert replay_outcome.event_type is None

    # Whitespace-padded key normalizes before receipt lookup (200 OK, not 409) and replays idempotently!
    r_replay = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
            "sender": "emitter:review-source",
            "wake": True,
            "message": "",
            "idempotency_key": "  pr-review-candidate:r2  ",
            "expected_candidate_digest": digest_r1,
            "expected_candidate_revision": 0,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "prompt": None,
            "payload_inline": payload_r2,
            "payload_ref": None,
        },
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["steer_receipt"] is not None
    assert len(queue.steer_log(tid)) == 1

    # 3b. CAS checks + receipt-only isolation outside task_steer:
    # A concurrent A->B update with a second key records ONLY in emitter_candidate_observations
    # (never in task_steer, so rolled-back coordinators / reattach / Core V2 recovery never see it!).
    concurrent_req = {
        "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
        "sender": "emitter:review-source",
        "wake": True,
        "message": "concurrent",
        "idempotency_key": "pr-review-candidate:r2-concurrent",
        "expected_candidate_digest": digest_r1,
        "expected_candidate_revision": 0,
        "expected_repo": "forge.example/org/app",
        "expected_source": "recipe",
        "expected_origin_ref": "review-source",
        "expected_dedup_key": "review-dispatch:org/app:9",
        "payload_inline": payload_r2,
    }
    with queue._connect() as conn:
        raw_steers_before = conn.execute(
            "SELECT COUNT(*) FROM task_steer WHERE task_id = ?", (tid,)
        ).fetchone()[0]
    r_already = rest.post(f"/tasks/{tid}/steer/emitter", json=concurrent_req)
    assert r_already.status_code == 200
    assert r_already.json()["steer_wake_status"] == "already_applied"
    assert r_already.json()["steer_receipt"] is not None
    with queue._connect() as conn:
        raw_steers_after = conn.execute(
            "SELECT COUNT(*) FROM task_steer WHERE task_id = ?", (tid,)
        ).fetchone()[0]
    assert raw_steers_after == raw_steers_before  # zero receipt-only rows in task_steer!

    # Revert B -> A cleanly (revision 1 -> 2).
    r_revert = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "1111"},
            "sender": "emitter:review-source",
            "wake": True,
            "message": "revert to r1",
            "idempotency_key": "pr-review-candidate:r1-revert",
            "expected_candidate_digest": digest_r2,
            "expected_candidate_revision": 1,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "payload_inline": payload_r1,
        },
    )
    assert r_revert.status_code == 200
    assert queue.get(tid).candidate_digest == digest_r1  # type: ignore[union-attr]
    assert queue.get(tid).candidate_revision == 2  # type: ignore[union-attr]

    # A -> B -> A delayed A -> C with stale expected_candidate_revision=0 (even though digest==digest_r1!)
    # MUST be rejected with 409!
    r_aba_stale = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "3333"},
            "sender": "emitter:review-source",
            "wake": True,
            "message": "delayed C after A->B->A",
            "idempotency_key": "pr-review-candidate:r3-aba-stale",
            "expected_candidate_digest": digest_r1,
            "expected_candidate_revision": 0,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "payload_inline": json.dumps({"head_sha": "3333"}),
        },
    )
    assert r_aba_stale.status_code == 409
    assert queue.get(tid).candidate_digest == digest_r1  # type: ignore[union-attr]

    # Delayed retry of the second A->B key AFTER revert MUST NOT reapply B!
    r_delayed_retry = rest.post(f"/tasks/{tid}/steer/emitter", json=concurrent_req)
    assert r_delayed_retry.status_code == 200
    assert queue.get(tid).candidate_digest == digest_r1  # type: ignore[union-attr]
    assert json.loads(queue.read_payload(tid) or "{}")["head_sha"] == "1111"

    # Unchanged observation key recorded in emitter_candidate_observations cannot revert a newer update,
    # AND reusing that key for different content raises a conflict!
    row_r1_obs = json.dumps(
        [
            {
                "title": "Review org/app#9",
                "repo": "forge.example/org/app",
                "dedup_key": "review-dispatch:org/app:9",
                "payload_inline": payload_r1,
                "update_steer": {
                    "fields": {"kind": "pr-review-candidate", "head_sha": "1111"},
                    "idempotency_key": "pr-review-candidate:r1-observed",
                    "wake": True,
                },
            }
        ]
    )
    emitter._author_tasks(_HostedAdapter(), spec, row_r1_obs)
    row_r2_reuse_conflict = json.dumps(
        [
            {
                "title": "Review org/app#9",
                "repo": "forge.example/org/app",
                "dedup_key": "review-dispatch:org/app:9",
                "payload_inline": payload_r2,
                "update_steer": {
                    "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
                    "idempotency_key": "pr-review-candidate:r1-observed",
                    "wake": True,
                },
            }
        ]
    )
    with pytest.raises(TaskError, match="conflicts"):
        emitter._author_tasks(_HostedAdapter(), spec, row_r2_reuse_conflict)
    row_r2_side = json.dumps(
        [
            {
                "title": "Review org/app#9",
                "repo": "forge.example/org/app",
                "dedup_key": "review-dispatch:org/app:9",
                "payload_inline": payload_r2,
                "update_steer": {
                    "fields": {"kind": "pr-review-candidate", "head_sha": "2222"},
                    "idempotency_key": "pr-review-candidate:r2-sideload",
                    "wake": True,
                },
            }
        ]
    )
    emitter._author_tasks(_HostedAdapter(), spec, row_r2_side)  # advances task to r2 (rev=3)
    assert queue.get(tid).candidate_digest == digest_r2  # type: ignore[union-attr]
    emitter._author_tasks(_HostedAdapter(), spec, row_r1_obs)  # delayed retry of r1-observed MUST NOT revert!
    assert queue.get(tid).candidate_digest == digest_r2  # type: ignore[union-attr]
    # Revert back to r1 for downstream assertions (rev 3 -> 4).
    r_revert2 = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "1111"},
            "sender": "emitter:review-source",
            "wake": True,
            "message": "restore r1",
            "idempotency_key": "pr-review-candidate:r1-restore2",
            "expected_candidate_digest": digest_r2,
            "expected_candidate_revision": 3,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "payload_inline": payload_r1,
        },
    )
    assert r_revert2.status_code == 200
    cur_rev = queue.get(tid).candidate_revision  # type: ignore[union-attr]

    # matches_emitter_scope does not double-canonicalize a repo ending in .git.
    from agent_dispatch.producers.emitter_updates import matches_emitter_scope
    assert matches_emitter_scope(
        {"repo": "forge.example/org/app.git", "source": "recipe", "origin_ref": "s", "dedup_key": "k"},
        {"repo": "https://forge.example/org/app.git.git", "source": "recipe", "origin_ref": "s", "dedup_key": "k"},
    )

    # DB trigger invalidates candidate_digest when a rolled-back prior writer updates payload_inline
    # directly, while storage-only blob compaction (payload_inline=NULL) preserves candidate_digest!
    pre_t = queue.create(
        "Queued tracked",
        repo="forge.example/org/app",
        dedup_key="queued-inv:1",
        source="recipe",
        origin_ref="review-source",
        payload_inline="A",
        track_candidate_digest=True,
    )
    assert isinstance(pre_t, Task) and pre_t.candidate_digest is not None
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET payload_inline = 'B' WHERE id = ?", (pre_t.id,))
        conn.commit()
    after_prior_writer = queue.get(pre_t.id)
    assert after_prior_writer is not None and after_prior_writer.candidate_digest is None
    assert after_prior_writer.candidate_revision == 1

    # Drain gate inhibits REST emitter steers with 503 during graceful cutover!
    app.state.drain_gate.set_draining(True)
    r_draining = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate", "head_sha": "3333"},
            "idempotency_key": "during-drain",
            "expected_candidate_digest": digest_r1,
            "expected_candidate_revision": cur_rev,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "payload_inline": json.dumps({"head_sha": "3333"}),
        },
    )
    assert r_draining.status_code == 503
    app.state.drain_gate.set_draining(False)

    # 3c. Server-side scope mismatch, managed-task protection, and dead_letter status all reject with 409!
    r_wrong_scope = rest.post(
        f"/tasks/{tid}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate"},
            "idempotency_key": "wrong-scope",
            "expected_candidate_digest": digest_r1,
            "expected_candidate_revision": cur_rev,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "other-emitter",
            "expected_dedup_key": "review-dispatch:org/app:9",
            "payload_inline": json.dumps({"head_sha": "4444"}),
        },
    )
    assert r_wrong_scope.status_code == 409

    grant = queue.handoff_producer_scope("forge.example/org/managed", "recipe", producer_id="mgr", expected_generation=0)
    managed_task = queue.create(
        "Managed task",
        repo="forge.example/org/managed",
        dedup_key="managed:1",
        source="recipe",
        origin_ref="mgr",
        payload_inline="A",
        track_candidate_digest=True,
        producer_scope={"repo": "forge.example/org/managed", "source": "recipe"},
        producer_id="mgr",
        producer_generation=1,
        producer_capability=grant.producer_capability,
        producer_request_id="req-1",
    )
    assert isinstance(managed_task, Task)
    queue.claim_one("worker-m", repo="forge.example/org/managed", task_id=managed_task.id)
    r_managed = rest.post(
        f"/tasks/{managed_task.id}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate"},
            "idempotency_key": "managed-bypass",
            "expected_candidate_digest": str(managed_task.candidate_digest),
            "expected_candidate_revision": 0,
            "expected_repo": "forge.example/org/managed",
            "expected_source": "recipe",
            "expected_origin_ref": "mgr",
            "expected_dedup_key": "managed:1",
            "payload_inline": "B",
        },
    )
    assert r_managed.status_code == 409
    assert queue.get(managed_task.id).payload_inline == "A"  # type: ignore[union-attr]

    # dead_letter task is refused before inserting a steer.
    dl_task = queue.create(
        "Dead-letter task",
        repo="forge.example/org/app",
        dedup_key="dl:1",
        source="recipe",
        origin_ref="review-source",
        payload_inline="A",
        track_candidate_digest=True,
    )
    assert isinstance(dl_task, Task)
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'dead_letter' WHERE id = ?", (dl_task.id,))
        conn.commit()
    r_dl = rest.post(
        f"/tasks/{dl_task.id}/steer/emitter",
        json={
            "fields": {"kind": "pr-review-candidate"},
            "idempotency_key": "dl-key",
            "expected_candidate_digest": str(dl_task.candidate_digest),
            "expected_candidate_revision": 0,
            "expected_repo": "forge.example/org/app",
            "expected_source": "recipe",
            "expected_origin_ref": "review-source",
            "expected_dedup_key": "dl:1",
            "payload_inline": "B",
        },
    )
    assert r_dl.status_code == 409
    assert queue.steer_log(dl_task.id) == []

    # 3d. Legacy missing blob: ordinary dedup succeeds (no 500!), opted-in dedup reports unavailable cleanly;
    # and matching explicit blob ref + normalized prompt on untracked blob task is treated as unchanged!
    blob_ref = "blob:0000000000000000000000000000000000000000000000000000000000000000"
    blob_task = queue.create(
        "Legacy blob task",
        repo="forge.example/org/app",
        dedup_key="blob:1",
        source="recipe",
        origin_ref="review-source",
        payload_ref=blob_ref,
    )
    assert isinstance(blob_task, Task)
    queue.claim_one("worker-b", repo="forge.example/org/app", task_id=blob_task.id)
    r_ordinary_blob = rest.post(
        "/tasks",
        json={
            "title": "Legacy blob task",
            "repo": "forge.example/org/app",
            "dedup_key": "blob:1",
            "source": "recipe",
            "origin_ref": "review-source",
        },
    )
    assert r_ordinary_blob.status_code == 200
    assert r_ordinary_blob.json()["id"] == blob_task.id

    r_opted_blob = rest.post(
        "/tasks",
        json={
            "title": "Legacy blob task",
            "repo": "forge.example/org/app",
            "dedup_key": "blob:1",
            "source": "recipe",
            "origin_ref": "review-source",
            "track_candidate_digest": True,
        },
    )
    assert r_opted_blob.status_code == 200
    assert r_opted_blob.json()["candidate_digest"] is None
    assert r_opted_blob.json()["candidate_digest_unavailable"] is True

    # Exact ref + prompt match on an untracked blob task skips without steering!
    class _BlobRefOnlyClient:
        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            return dict(r_opted_blob.json())

        def emitter_steer(self, task_id: str, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("matching blob ref + prompt must be treated as unchanged")

    row_same_blob = json.dumps(
        [
            {
                "title": "Legacy blob task",
                "repo": "forge.example/org/app",
                "dedup_key": "blob:1",
                "payload_ref": blob_ref,
                "update_steer": {
                    "fields": {"kind": "pr-review-candidate"},
                    "idempotency_key": "blob-same",
                    "wake": True,
                },
            }
        ]
    )
    emitter._author_tasks(_BlobRefOnlyClient(), spec, row_same_blob)

    # 3e. Older strict coordinator rejecting track_candidate_digest translates to DispatchUpgradeRequired!
    strict_old_client = DispatchClient("http://old-coordinator")
    strict_old_client._http = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                422,
                json={"detail": [{"type": "extra_forbidden", "loc": ["body", "track_candidate_digest"], "msg": "Extra inputs are not permitted"}]},
            )
        ),
        base_url="http://old-coordinator",
    )
    with pytest.raises(DispatchUpgradeRequired, match="candidate tracking"):
        emitter._author_tasks(strict_old_client, spec, row_r2)

    # 4. Rolled-back / older coordinator lacking `/tasks/{id}/steer/emitter` returns 404 -> DispatchUpgradeRequired.
    old_client = DispatchClient("http://old-coordinator")
    old_client._http = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(404, json={"detail": "Not Found"})
        ),
        base_url="http://old-coordinator",
    )
    with pytest.raises(DispatchUpgradeRequired, match="emitter update-steering"):
        old_client.emitter_steer(
            tid,
            fields={"kind": "pr-review-candidate"},
            idempotency_key="r3",
            expected_candidate_digest=digest_r1,
            expected_candidate_revision=cur_rev,
            expected_repo="forge.example/org/app",
            expected_source="recipe",
            expected_origin_ref="review-source",
            expected_dedup_key="review-dispatch:org/app:9",
            payload_inline=json.dumps({"head_sha": "3333"}),
        )


