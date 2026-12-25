"""Hardening regression tests covering core_v2 lifecycle concurrency, upgrade, and crash-recovery invariants."""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2 import (
    BridgeAdapterError,
    BridgeDeliveryTerminalError,
    BridgeSessionRef,
    BridgeSessionStatus,
    HttpKeyedBridgeClient,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreError,
    TaskStoreV2,
)
from agent_dispatch.core_v2.models import payload_hash


class _HardeningFakeBridge:
    """Fake bridge supporting idempotency_key deduplication, lost responses, handoff, and probe hooks."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.by_key: dict[str, str] = {}
        self.creation_prompts: dict[str, str] = {}
        self.accepted_messages: dict[tuple[str, str], str] = {}
        self.delivered_executions: list[tuple[str, str, str | None]] = []
        self.park_calls: list[str] = []
        self.resume_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.fail_stop = False
        self.drop_next_prompt_response = False
        self.drop_next_ensure_response = False
        self.handoff_successor_sid: str | None = None
        self.on_status_probe: Callable[[str], None] | None = None
        self._seq = 0

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        _ = (target, task_id)
        if dedup_key in self.by_key:
            if self.creation_prompts[dedup_key] != prompt:
                raise BridgeAdapterError("creation_conflict: prompt changed on replay")
            sid = self.by_key[dedup_key]
            return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)
        self._seq += 1
        sid = f"v2-h-{self._seq}"
        self.by_key[dedup_key] = sid
        self.creation_prompts[dedup_key] = prompt
        self.sessions[sid] = "running"
        if self.drop_next_ensure_response:
            self.drop_next_ensure_response = False
            raise BridgeAdapterError("simulated timeout after ensure_session accepted")
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        if self.on_status_probe is not None:
            self.on_status_probe(bridge_session_id)
        state = self.sessions.get(bridge_session_id)
        if state is None:
            return None
        return BridgeSessionStatus(
            session_id=bridge_session_id, state=state, pending_queue_count=0
        )

    def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
        _ = (dedup_key, if_quiescent)
        self.park_calls.append(bridge_session_id)
        if bridge_session_id in self.sessions:
            self.sessions[bridge_session_id] = "stopped"

    def resume_session(self, bridge_session_id: str) -> BridgeSessionRef:
        self.resume_calls.append(bridge_session_id)
        self.sessions[bridge_session_id] = "idle"
        return BridgeSessionRef(session_id=bridge_session_id)

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        queue: bool = True,
        caller_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        _ = (queue, caller_id)
        assert idempotency_key is not None, "SupervisorV2 must supply idempotency_key"
        dedup_pair = (bridge_session_id, idempotency_key)
        duplicate = False
        if dedup_pair in self.accepted_messages:
            if self.accepted_messages[dedup_pair] != prompt:
                raise BridgeAdapterError("managed_message_key_conflict")
            duplicate = True
        else:
            self.accepted_messages[dedup_pair] = prompt
            self.delivered_executions.append((bridge_session_id, prompt, idempotency_key))
        target_sid = bridge_session_id
        if self.handoff_successor_sid is not None:
            target_sid = self.handoff_successor_sid
            self.sessions[target_sid] = "running"
            self.handoff_successor_sid = None
        else:
            self.sessions[bridge_session_id] = "running"
        if self.drop_next_prompt_response:
            self.drop_next_prompt_response = False
            raise BridgeAdapterError("simulated lost response after Bridge accepted message")
        return {"queued": True, "duplicate": duplicate, "session_id": target_sid}

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        _ = dedup_key
        self.stop_calls.append(bridge_session_id)
        if self.fail_stop:
            raise BridgeAdapterError("stop temporarily unavailable")
        self.sessions.pop(bridge_session_id, None)

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        sid = self.by_key.get(dedup_key)
        if sid is None:
            return True
        self.stop_session(sid, dedup_key=stop_dedup_key)
        return True


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


def test_lost_response_on_resume_and_steer_deduplicates_and_holds_slot_and_exclusive_key(
    tmp_path: Path,
) -> None:
    """Covers Findings [1] and [10]: lost response replays identical key without duplicate execution
    and preserves concurrency slot + exclusive_key during backoff."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        max_concurrent=1,
    )

    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="r1", exclusive_key="pr:1", now=10.0
    ).task
    sup.run_cycle(now=15.0)
    store.suspend_task(t1.id, "sup-1", now=20.0)
    sup.run_cycle(now=25.0)
    # Wake t1 first, then enqueue t2 sharing exclusive_key while dropping response to t1's resume submit!
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:1", steer_body="round-2-delta", now=30.0
    )
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="r2", exclusive_key="pr:1", now=31.0
    ).task
    bridge.drop_next_prompt_response = True
    r_lost = sup.run_cycle(now=35.0)
    assert any(err.startswith(f"resume:{t1.id}:") for err in r_lost.errors)
    # Slot and exclusive_key MUST stay reserved during backoff so t2 cannot start!
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 1
    assert len(bridge.delivered_executions) == 1

    # Even if a second steer arrives before retry, retry replays the frozen key/prompt first!
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:1", steer_body="round-2-extra", now=40.0
    )
    r_retry = sup.run_cycle(now=200.0)
    assert r_retry.resumed_tasks == [t1.id]
    # Still only ONE execution of "round-2-delta" (Bridge deduplicated the retry!).
    assert [p for _, p, _ in bridge.delivered_executions] == ["round-2-delta"]

    # Next cycle delivers the newly arrived "round-2-extra" via live steer (also deduplicated on lost response).
    bridge.drop_next_prompt_response = True
    sup.run_cycle(now=205.0)
    assert [p for _, p, _ in bridge.delivered_executions] == ["round-2-delta", "round-2-extra"]
    r_steer_retry = sup.run_cycle(now=225.0)
    assert r_steer_retry.delivered_steers == [t1.id]
    assert [p for _, p, _ in bridge.delivered_executions] == ["round-2-delta", "round-2-extra"]
    assert store.peek_unconsumed_inbox(t1.id) == []
    store.close()


def test_http_client_idempotent_submit_requires_durable_managed_messages() -> None:
    """Covers Finding [1] on HttpKeyedBridgeClient: uses /messages when supported, fails closed otherwise."""
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def opener_supported(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        body = json.loads(req.data.decode("utf-8")) if isinstance(req.data, bytes) else None
        calls.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"capabilities": {"durable_managed_messages": 1}}).encode()
            )
        if req.full_url.endswith("/messages"):
            return _FakeHttpResponse(
                202, json.dumps({"session_id": "v2-s1", "queued": True, "duplicate": False}).encode()
            )
        raise AssertionError(f"unexpected {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_supported
    )
    res = client.submit_prompt("v2-s1", "hello", idempotency_key="key-1", caller_id="c1")
    assert res["queued"] is True
    assert calls[1] == (
        "POST",
        "http://127.0.0.1:45865/api/v1/sessions/v2-s1/messages",
        {"prompt": "hello", "idempotency_key": "key-1", "caller_id": "c1"},
    )

    def opener_unsupported(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(200, json.dumps({"capabilities": {}}).encode())
        raise AssertionError("must fail closed before posting")

    legacy_client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_unsupported
    )
    with pytest.raises(BridgeAdapterError, match="durable_managed_messages"):
        legacy_client.submit_prompt("v2-s1", "hello", idempotency_key="key-1")


def test_pre_upgrade_idempotency_replay_preserves_legacy_hash(tmp_path: Path) -> None:
    """Covers Finding [2]: retained pre-upgrade create request_id replays cleanly with default fields."""
    db_path = tmp_path / "upgrade.db"
    store = TaskStoreV2(db_path)
    legacy_hash = payload_hash({
        "repo": "org/repo",
        "prompt": "do work",
        "dedup_key": "k1",
        "payload": {"a": 1},
        "target": None,
        "require_verification": False,
        "status": "queued",
    })
    store._conn.execute(
        "INSERT INTO tasks (id, repo, dedup_key, status, prompt, payload, require_verification, "
        "attempt, created_at, updated_at) VALUES ('t-legacy', 'org/repo', 'k1', 'queued', "
        "'do work', '{\"a\":1}', 0, 0, 10.0, 10.0)"
    )
    store._conn.execute(
        "INSERT INTO v2_request_idempotency (scope, request_id, payload_hash, task_id, "
        "response_json, created_at) VALUES ('create', 'req-pre-upgrade', ?, 't-legacy', '{}', 10.0)",
        (legacy_hash,),
    )

    replayed = store.create_task(
        repo="org/repo",
        prompt="do work",
        dedup_key="k1",
        payload={"a": 1},
        request_id="req-pre-upgrade",
    )
    assert replayed.created is False
    assert replayed.deduplicated_by == "request_idempotency"
    assert replayed.task.id == "t-legacy"
    store.close()


def test_unresolved_initial_launch_blocks_exclusive_key_and_preserves_creation_prompt(
    tmp_path: Path,
) -> None:
    """Covers Findings [3] and [5]: lost ensure_session response preserves exclusive_key
    and keeps creation_prompt immutable across emitter head updates."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo", max_concurrent=2
    )

    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="initial-prompt", exclusive_key="res:1", now=10.0
    ).task
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="other-prompt", exclusive_key="res:1", now=11.0
    ).task

    bridge.drop_next_ensure_response = True
    sup.run_cycle(now=15.0)
    # t1 is queued with pending_launch_attempted=1; t2 MUST NOT claim res:1!
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Emitter head update arrives during backoff -> must NOT mutate creation_prompt; queues steer!
    upd = store.update_or_wake_task(
        repo="org/repo",
        dedup_key="pr:1",
        prompt="updated-head-prompt",
        steer_body="head-2-update",
        now=20.0,
    )
    assert upd is not None
    assert upd.task.prompt == "initial-prompt"
    assert upd.inbox_entry is not None

    # Replay succeeds with original creation_prompt (no creation_conflict!) and next cycle delivers steer.
    r_replay = sup.run_cycle(now=200.0)
    assert r_replay.dispatched == [t1.id]
    r_steer = sup.run_cycle(now=205.0)
    assert r_steer.delivered_steers == [t1.id]
    assert bridge.delivered_executions[-1][1] == "head-2-update"
    store.close()


def test_suspend_rejects_unattached_claim_and_unconsumed_inbox_and_active_exclusive_key_change(
    tmp_path: Path,
) -> None:
    """Covers Findings [4], [6], and [13]."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="p1", exclusive_key="key-A", now=10.0
    ).task
    claimed = store.claim_next("sup-1", repo="org/repo", now=12.0)
    assert claimed is not None
    store.record_pending_workspace(t1.id, "sup-1", expected_attempt=claimed.attempt, worktree_id="wt-1", now=13.0)

    # Finding [4]: unattached CLAIMED task cannot be suspended (would discard pending_worktree_id).
    with pytest.raises(TaskStoreError, match="bound active attachment"):
        store.suspend_task(t1.id, "sup-1", now=14.0)
    assert store.get_task(t1.id).pending_worktree_id == "wt-1"  # type: ignore[union-attr]

    # Bind and start, then check Finding [6] (exclusive_key change refused while held).
    store.bind_attachment_and_start(
        t1.id, "sup-1", expected_attempt=claimed.attempt, bridge_session_id="v2-s1", worktree_id="wt-1", now=15.0
    )
    with pytest.raises(TaskStoreError, match="Cannot change exclusive_key"):
        store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", exclusive_key="key-B", now=16.0)

    # Finding [13]: unconsumed inbox message atomically blocks suspension!
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="urgent-update", now=17.0)
    with pytest.raises(TaskStoreError, match="unconsumed inbox"):
        store.suspend_task(t1.id, "sup-1", now=18.0)
    assert store.get_task(t1.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]
    store.close()


def test_failed_teardown_holds_slot_and_blocks_replacement_until_stop_succeeds(
    tmp_path: Path,
) -> None:
    """Covers Finding [7]: unresolved v2_session_cleanups blocks replacement and holds slot."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        max_concurrent=1,
        review_timeout_seconds=100.0,
    )

    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="p1", exclusive_key="ex:1", now=10.0
    ).task
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="p2", exclusive_key="ex:1", now=11.0
    ).task
    sup.run_cycle(now=10.0)

    # Timeout t1 while Bridge stop fails -> slot AND exclusive_key stay held!
    bridge.fail_stop = True
    r_to = sup.run_cycle(now=200.0)
    assert r_to.timed_out_rounds == [t1.id]

    r_blocked = sup.run_cycle(now=300.0)
    assert r_blocked.dispatched == []
    assert store.get_task(t1.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 1

    # Once stop succeeds, cleanup clears and t1 retries cleanly!
    bridge.fail_stop = False
    r_ok = sup.run_cycle(now=310.0)
    assert r_ok.dispatched == [t1.id]
    store.close()


def test_stale_probe_does_not_park_resumed_task_and_handoff_transfers_attachment(
    tmp_path: Path,
) -> None:
    """Covers Findings [8] and [9]: wake/resume racing a probe is never parked, and
    prompt-driven handoff transfers active attachment to the returned successor."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")

    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-1", now=20.0)

    # Simulate an emitter waking the task WHILE get_session_status is in flight!
    woke_once = False

    def _wake_during_probe(_sid: str) -> None:
        nonlocal woke_once
        if not woke_once:
            woke_once = True
            store.update_or_wake_task(
                repo="org/repo", dedup_key="pr:1", steer_body="r2-race", now=22.0
            )

    bridge.on_status_probe = _wake_during_probe
    bridge.handoff_successor_sid = "v2-successor-99"
    r = sup.run_cycle(now=25.0)
    # Must NOT have parked the woken task!
    assert bridge.park_calls == []
    assert r.parked_sessions == []
    # And Step 4 resumed it and transferred attachment to the handoff successor!
    assert r.resumed_tasks == [t1.id]
    att = store.active_attachment(t1.id)
    assert att is not None
    assert att.bridge_session_id == "v2-successor-99"
    store.close()


def test_restart_recovery_of_claimed_resume_before_and_after_bridge_call(tmp_path: Path) -> None:
    """Covers Finding [11]: restart while task is CLAIMED with retained attachment recovers cleanly."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup1 = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-old", repo="org/repo", lease_seconds=60.0)
    sup2 = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-new", repo="org/repo", lease_seconds=60.0)

    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="r1", now=10.0).task
    sup1.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-old", now=20.0)
    sup1.run_cycle(now=25.0)  # parks v2-h-1 -> stopped
    assert bridge.sessions["v2-h-1"] == "stopped"

    # Wake t1 and simulate sup-old claiming t1, then crashing BEFORE calling Bridge!
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="r2-after-crash", now=30.0)
    claimed = store.claim_next("sup-old", repo="org/repo", lease_seconds=60.0, now=35.0)
    assert claimed is not None
    assert claimed.status is TaskStatusV2.CLAIMED

    # sup-new starts after lease expiry -> adopts CLAIMED attachment, resumes stopped session, starts task!
    r_rec = sup2.run_cycle(now=120.0)
    assert r_rec.resumed_tasks == [t1.id]
    assert r_rec.requeued_lost_sessions == []
    task_after = store.get_task(t1.id)
    assert task_after is not None
    assert task_after.status is TaskStatusV2.STARTED
    assert task_after.owner == "sup-new"
    assert store.peek_unconsumed_inbox(t1.id) == []
    assert [p for _, p, _ in bridge.delivered_executions] == ["r2-after-crash"]
    store.close()


def test_pre_upgrade_started_timeout_and_claimed_pickup_timeout_survives_lease_renewals(
    tmp_path: Path,
) -> None:
    """Covers Findings [12] and [14]."""
    db_path = tmp_path / "pre_upgrade.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT, dedup_key TEXT, status TEXT, "
        "prompt TEXT, payload TEXT, owner TEXT, lease_until REAL, attempt INTEGER, "
        "created_at REAL, updated_at REAL)"
    )
    conn.execute(
        "CREATE TABLE task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
        "bridge_session_id TEXT, worktree_id TEXT, attached_at REAL, detached_at REAL)"
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-pre', 'org/repo', 'pr:pre', 'started', 'p', '{}', "
        "'sup-1', 5000.0, 1, 100.0, 100.0)"
    )
    conn.execute(
        "INSERT INTO task_attachments (task_id, bridge_session_id, worktree_id, attached_at) "
        "VALUES ('t-pre', 'v2-pre', NULL, 100.0)"
    )
    conn.commit()
    conn.close()

    store = TaskStoreV2(db_path)
    pre = store.get_task("t-pre")
    assert pre is not None
    assert pre.round_started_at == 100.0  # Finding [12]: backfilled on migration!

    bridge = _HardeningFakeBridge()
    bridge.sessions["v2-pre"] = "running"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        pickup_timeout_seconds=10.0,
        review_timeout_seconds=50.0,
    )
    r_pre = sup.run_cycle(now=200.0)
    assert r_pre.timed_out_rounds == ["t-pre"]

    # Finding [14]: CLAIMED attachment polled every 5s (renewing lease) still hits 10s pickup timeout!
    class _NoSubmitBridge(_HardeningFakeBridge):
        submit_prompt = None  # type: ignore[assignment]

    no_sub = _NoSubmitBridge()
    no_sub.sessions["v2-stuck"] = "idle"
    sup_claim = SupervisorV2(
        store=store,
        bridge=no_sub,
        supervisor_id="sup-c",
        repo="org/repo-claim",
        pickup_timeout_seconds=10.0,
    )
    t_c = store.create_task(repo="org/repo-claim", dedup_key="pr:stuck", prompt="p", now=1000.0).task
    claimed = store.claim_next("sup-c", repo="org/repo-claim", now=1000.0)
    assert claimed is not None and claimed.id == t_c.id
    store.attach_session(t_c.id, bridge_session_id="v2-stuck", now=1000.0)

    # Poll at t=1005 (renews lease -> updates updated_at=1005, must NOT reset claimed_at=1000!).
    r5 = sup_claim.run_cycle(now=1005.0)
    assert r5.timed_out_rounds == []
    assert store.get_task(t_c.id).claimed_at == 1000.0  # type: ignore[union-attr]

    # Poll at t=1010 -> 10s elapsed since claimed_at=1000 -> pickup_timeout fires!
    r10 = sup_claim.run_cycle(now=1010.0)
    assert r10.timed_out_rounds == [t_c.id]
    store.close()


def test_terminal_undelivered_receipt_rejected_and_does_not_consume_inbox(tmp_path: Path) -> None:
    """Covers Round 2 Finding [1]: removed / target_changed receipts raise BridgeDeliveryTerminalError."""
    def opener_removed(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"capabilities": {"durable_managed_messages": 1}}).encode()
            )
        if req.full_url.endswith("/messages"):
            return _FakeHttpResponse(
                202,
                json.dumps({
                    "session_id": "v2-s1",
                    "queued": True,
                    "duplicate": True,
                    "delivery_state": "target_changed",
                }).encode(),
            )
        raise AssertionError(f"unexpected {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_removed
    )
    with pytest.raises(BridgeDeliveryTerminalError, match="target_changed"):
        client.submit_prompt("v2-s1", "hello", idempotency_key="k-term")

    store = TaskStoreV2(tmp_path / "tasks.db")

    class _TerminalReceiptBridge(_HardeningFakeBridge):
        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            _ = (bridge_session_id, prompt, queue, caller_id, idempotency_key)
            return {"session_id": bridge_session_id, "queued": True, "delivery_state": "removed"}

    bridge = _TerminalReceiptBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="must-not-drop", now=15.0)
    r = sup.run_cycle(now=20.0)
    assert r.delivered_steers == []
    assert any(err.startswith(f"delivery_terminal:{t1.id}:") for err in r.errors)
    # Inbox entry MUST remain unconsumed; compromised attachment was detached and requeued!
    assert len(store.peek_unconsumed_inbox(t1.id)) == 1
    assert store.active_attachment(t1.id) is None
    store.close()


def test_yield_cleanup_failed_park_and_cleanup_exclusive_key_guard(tmp_path: Path) -> None:
    """Covers Round 2 Findings [2], [3], and [4]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _FlakyParkBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_park = False

        def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
            if self.fail_park:
                raise BridgeAdapterError("park failed")
            super().park_session(bridge_session_id, dedup_key=dedup_key, if_quiescent=if_quiescent)

    bridge = _FlakyParkBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        max_concurrent=1,
        review_timeout_seconds=50.0,
    )
    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="p1", exclusive_key="ex:A", now=10.0
    ).task
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="p2", exclusive_key="ex:A", now=11.0
    ).task
    sup.run_cycle(now=10.0)

    # Finding [3]: suspend + failed park_session retains slot & exclusive_key!
    store.suspend_task(t1.id, "sup-1", now=20.0)
    bridge.fail_park = True
    r_park_fail = sup.run_cycle(now=25.0)
    assert any(err.startswith(f"park:{t1.id}:") for err in r_park_fail.errors)
    assert r_park_fail.dispatched == []
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 1

    # Once park retry backoff (15s from t=25) elapses and park succeeds, slot & exclusive_key release and t2 dispatches!
    bridge.fail_park = False
    r_park_ok = sup.run_cycle(now=45.0)
    assert r_park_ok.parked_sessions == [t1.id]
    assert r_park_ok.dispatched == [t2.id]

    # Finding [2] & [4]: yield_task detaches running t2 with blocking cleanup; failed stop
    # holds slot, blocks exclusive_key change, and blocks new claims until stop succeeds!
    bridge.fail_stop = True
    store.yield_task(t2.id, "sup-1", preserve_pending=False, now=50.0)
    with pytest.raises(TaskStoreError, match="Cannot change exclusive_key"):
        store.update_or_wake_task(repo="org/repo", dedup_key="pr:2", exclusive_key="ex:B", now=51.0)
    t3 = store.create_task(
        repo="org/repo", dedup_key="pr:3", prompt="p3", exclusive_key="ex:A", now=52.0
    ).task
    r_blocked = sup.run_cycle(now=55.0)
    assert r_blocked.dispatched == []
    assert store.get_task(t3.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Once stop succeeds, cleanup drains and t2/t3 can proceed.
    bridge.fail_stop = False
    r_unblocked = sup.run_cycle(now=60.0)
    assert r_unblocked.dispatched == [t2.id]
    store.close()


def test_recovery_prompt_preserved_after_steer_consumption_and_session_loss(tmp_path: Path) -> None:
    """Covers Round 2 Finding [5]: replacement after losing bound session uses updated recovery_prompt."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")

    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="head-1-prompt", now=10.0).task
    bridge.drop_next_ensure_response = True
    sup.run_cycle(now=10.0)

    # Update arrives while initial launch is backing off -> frozen prompt stays head-1-prompt,
    # recovery_prompt captures head-2-prompt!
    store.update_or_wake_task(
        repo="org/repo",
        dedup_key="pr:1",
        prompt="head-2-prompt",
        steer_body="head-2-steer",
        now=15.0,
    )
    assert store.get_task(t1.id).prompt == "head-1-prompt"  # type: ignore[union-attr]
    assert store.get_task(t1.id).recovery_prompt == "head-2-prompt"  # type: ignore[union-attr]

    # Replay succeeds using head-1-prompt and promotes recovery_prompt -> prompt!
    sup.run_cycle(now=200.0)
    assert store.get_task(t1.id).prompt == "head-2-prompt"  # type: ignore[union-attr]
    # Steer is delivered and consumed (inbox now empty).
    sup.run_cycle(now=205.0)
    assert store.peek_unconsumed_inbox(t1.id) == []

    # Now lose that session -> replacement MUST launch with head-2-prompt (NOT obsolete head-1-prompt)!
    att = store.active_attachment(t1.id)
    assert att is not None
    bridge.sessions.pop(att.bridge_session_id, None)
    sup.run_cycle(now=210.0)
    new_att = store.active_attachment(t1.id)
    assert new_att is not None
    assert new_att.bridge_session_id != att.bridge_session_id
    latest_dk = f"dispatch:{t1.id}:attempt:{store.get_task(t1.id).attempt}"  # type: ignore[union-attr]
    assert bridge.creation_prompts[latest_dk] == "head-2-prompt"
    store.close()


def test_delivery_capability_checked_before_resume_and_kwargs_adapter_supported(
    tmp_path: Path,
) -> None:
    """Covers Round 2 Findings [6] and [8]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _NoIdemKeyBridge(_HardeningFakeBridge):
        def submit_prompt(  # type: ignore[override]
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
        ) -> dict[str, Any]:
            return {"session_id": bridge_session_id}

    bridge = _NoIdemKeyBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-1", now=20.0)
    sup.run_cycle(now=25.0)
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="r2", now=30.0)

    r_refuse = sup.run_cycle(now=35.0)
    assert any("does not accept idempotency_key" in e for e in r_refuse.errors)
    assert bridge.resume_calls == []  # MUST NOT resume parked child!
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 0

    # Also test a Bridge whose require_managed_messages_support fails closed before resume.
    class _UnsupportedPeerBridge(_HardeningFakeBridge):
        def require_managed_messages_support(self) -> None:
            raise BridgeAdapterError("daemon lacks durable_managed_messages")

    peer_bridge = _UnsupportedPeerBridge()
    peer_bridge.sessions["v2-h-1"] = "stopped"
    sup_peer = SupervisorV2(store=store, bridge=peer_bridge, supervisor_id="sup-1", repo="org/repo")
    r_peer = sup_peer.run_cycle(now=200.0)
    assert any("durable_managed_messages" in e for e in r_peer.errors)
    assert peer_bridge.resume_calls == []
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 0

    # Forwarding **kwargs adapter MUST receive idempotency_key and succeed!
    received_keys: list[str | None] = []

    class _KwargsBridge(_HardeningFakeBridge):
        def submit_prompt(
            self, bridge_session_id: str, prompt: str, **kwargs: Any
        ) -> dict[str, Any]:
            received_keys.append(kwargs.get("idempotency_key"))
            return super().submit_prompt(bridge_session_id, prompt, **kwargs)

    kw_bridge = _KwargsBridge()
    kw_bridge.sessions["v2-h-1"] = "stopped"
    sup_kw = SupervisorV2(store=store, bridge=kw_bridge, supervisor_id="sup-1", repo="org/repo")
    r_kw = sup_kw.run_cycle(now=500.0)
    assert r_kw.resumed_tasks == [t1.id]
    assert len(received_keys) == 1 and received_keys[0] is not None
    store.close()


def test_durable_resume_deadline_enforced_across_queued_retries(tmp_path: Path) -> None:
    """Covers Round 2 Finding [7]: persistent resume failure hits deadline/max_attempts and frees slot."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _AlwaysFailSubmitBridge(_HardeningFakeBridge):
        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            _ = (bridge_session_id, prompt, queue, caller_id, idempotency_key)
            raise BridgeAdapterError("persistent delivery outage")

    bridge = _AlwaysFailSubmitBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        pickup_timeout_seconds=100.0,
        max_attempts=3,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=1000.0).task
    sup.run_cycle(now=1000.0)
    store.suspend_task(t1.id, "sup-1", now=1010.0)
    sup.run_cycle(now=1015.0)
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="r2", now=1020.0)

    # First resume attempt at t=1025 fails -> backs off with resume_started_at=1025.0 preserved.
    sup.run_cycle(now=1025.0)
    task_mid = store.get_task(t1.id)
    assert task_mid is not None
    assert task_mid.status is TaskStatusV2.QUEUED
    assert task_mid.resume_started_at == 1025.0

    # At t=1130 (> 100s after resume_started_at=1025.0), even while STILL queued in backoff,
    # Step 2 enforces the durable deadline, detaches the broken attachment, and queues teardown!
    r_deadline = sup.run_cycle(now=1130.0)
    assert r_deadline.timed_out_rounds == [t1.id]
    assert store.active_attachment(t1.id) is None
    assert store.get_task(t1.id).resume_started_at is None  # type: ignore[union-attr]
    store.close()


def test_waking_unparked_suspended_task_keeps_slot_and_resumes_without_extra_slot(
    tmp_path: Path,
) -> None:
    """Covers Round 3 Finding [1]: waking before parking keeps reservation & resumes in Step 4a."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo", max_concurrent=1
    )

    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="p1", exclusive_key="ex:1", now=10.0
    ).task
    sup.run_cycle(now=10.0)
    # Suspend t1, then wake BEFORE parking runs!
    store.suspend_task(t1.id, "sup-1", now=15.0)
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:1", steer_body="r2-before-park", now=16.0
    )
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="p2", exclusive_key="ex:1", now=17.0
    ).task

    # Unparked woken t1 still holds slot + exclusive_key -> t2 cannot claim ex:1!
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 1
    assert store.get_task(t1.id).parked_at is None  # type: ignore[union-attr]
    r = sup.run_cycle(now=20.0)
    assert r.resumed_tasks == [t1.id]
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    store.close()


def test_closeout_steer_updates_recovery_prompt_for_replacement_after_session_loss(
    tmp_path: Path,
) -> None:
    """Covers Round 3 Finding [2]: session loss after closeout steer uses closeout prompt."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")

    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="review-pr-1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.wake_or_abandon_obsolete(
        t1.id, reason="pr_merged", closeout_prompt="PR #1 merged: closeout only.", now=15.0
    )
    # Deliver and consume closeout steer.
    sup.run_cycle(now=20.0)
    assert store.peek_unconsumed_inbox(t1.id) == []

    # Now lose the session -> replacement MUST launch with the closeout prompt, NOT review-pr-1!
    att = store.active_attachment(t1.id)
    assert att is not None
    bridge.sessions.pop(att.bridge_session_id, None)
    sup.run_cycle(now=25.0)
    latest_dk = f"dispatch:{t1.id}:attempt:{store.get_task(t1.id).attempt}"  # type: ignore[union-attr]
    assert bridge.creation_prompts[latest_dk] == "PR #1 merged: closeout only."
    store.close()


def test_workspace_cleanup_deferred_until_session_teardown_succeeds(tmp_path: Path) -> None:
    """Covers Round 3 Finding [3]: workspace is never released while session teardown is failing."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    released: list[str] = []

    class _Ws:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id, dedup_key)
            return "wt-guarded"

        def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
            _ = task_id
            released.append(worktree_id)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
            _ = (dedup_key, task_id)
            return True

    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=_Ws(),
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        review_timeout_seconds=50.0,
    )
    store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0)
    sup.run_cycle(now=10.0)
    bridge.fail_stop = True
    sup.run_cycle(now=100.0)  # times out t1, enqueues both session + workspace cleanups

    # Next cycle: session stop fails -> workspace MUST NOT be released yet!
    sup.run_cycle(now=105.0)
    assert released == []

    # Once session stop succeeds, workspace releases in the same cycle!
    bridge.fail_stop = False
    sup.run_cycle(now=110.0)
    assert released == ["wt-guarded"]
    store.close()


def test_unattached_launch_enforces_pickup_timeout_and_max_attempts(tmp_path: Path) -> None:
    """Covers Round 3 Finding [4]: repeated initial ensure_session failures respect limits."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _AlwaysFailEnsureBridge(_HardeningFakeBridge):
        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
        ) -> BridgeSessionRef:
            _ = (dedup_key, target, worktree_id, prompt, task_id)
            raise BridgeAdapterError("persistent create timeout")

    bridge = _AlwaysFailEnsureBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        pickup_timeout_seconds=100.0,
        max_attempts=2,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=1000.0).task
    sup.run_cycle(now=1000.0)
    assert store.get_task(t1.id).pending_launch_attempted is True  # type: ignore[union-attr]

    # Retry attempt 2 at t=1050 hits max_attempts=2 -> dead-letters and queues dedup-key cleanup!
    r2 = sup.run_cycle(now=1050.0)
    assert r2.timed_out_rounds == [t1.id]
    assert store.get_task(t1.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    assert len(store.list_session_cleanups(repo="org/repo")) == 1
    store.close()


def test_auto_suspend_waits_for_bridge_receiver_queued_work_and_suspended_probes_backoff(
    tmp_path: Path,
) -> None:
    """Covers Round 3 Findings [5] and [6]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _QueuedAndCountingBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.receiver_queued = False
            self.status_probe_count = 0
            self.fail_park = False

        def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
            self.status_probe_count += 1
            return super().get_session_status(bridge_session_id)

        def has_pending_receiver_work(self, bridge_session_id: str) -> bool:
            _ = bridge_session_id
            return self.receiver_queued

        def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
            if self.fail_park:
                raise BridgeAdapterError("park transiently unavailable")
            super().park_session(bridge_session_id, dedup_key=dedup_key, if_quiescent=if_quiescent)

    bridge = _QueuedAndCountingBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=5.0,
        suspended_probe_interval_seconds=300.0,
        park_retry_base_seconds=30.0,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(t1.id)
    assert att is not None

    # Finding [5]: steer accepted (202 queued) and Bridge still reports idle with queued work!
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="s1", now=102.0)
    sup.run_cycle(now=105.0)  # delivers steer and consumes Dispatch inbox
    bridge.sessions[att.bridge_session_id] = "idle"
    bridge.receiver_queued = True
    r_wait = sup.run_cycle(now=120.0)  # well past 5s grace
    assert r_wait.auto_suspended == []
    assert store.get_task(t1.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Once receiver drains its queue, auto-suspend fires cleanly!
    bridge.receiver_queued = False
    bridge.fail_park = True
    r_susp = sup.run_cycle(now=125.0)
    assert r_susp.auto_suspended == [t1.id]

    # Finding [6]: failed park backs off (30s) rather than hammering Bridge every 5s!
    probes_before = bridge.status_probe_count
    sup.run_cycle(now=130.0)  # first failed park -> sets next retry at 160.0
    assert bridge.status_probe_count == probes_before + 1
    sup.run_cycle(now=140.0)  # within 30s backoff -> ZERO probe calls!
    assert bridge.status_probe_count == probes_before + 1

    # After backoff elapses and park succeeds, parked_at is set -> subsequent cycles skip probing for 300s!
    bridge.fail_park = False
    sup.run_cycle(now=165.0)
    assert store.get_task(t1.id).parked_at == 165.0  # type: ignore[union-attr]
    probes_after_park = bridge.status_probe_count
    sup.run_cycle(now=200.0)
    sup.run_cycle(now=300.0)
    assert bridge.status_probe_count == probes_after_park
    store.close()


def test_concluded_task_failed_stop_holds_slot_and_exclusive_key_until_stopped(
    tmp_path: Path,
) -> None:
    """Covers Round 4 Finding [1]: concluding an attached task creates blocking session cleanup."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo", max_concurrent=1
    )
    t1 = store.create_task(
        repo="org/repo", dedup_key="pr:1", prompt="p1", exclusive_key="ex:1", now=10.0
    ).task
    t2 = store.create_task(
        repo="org/repo", dedup_key="pr:2", prompt="p2", exclusive_key="ex:1", now=11.0
    ).task
    sup.run_cycle(now=10.0)

    # Complete t1 while Bridge stop fails -> slot & exclusive_key MUST stay held!
    bridge.fail_stop = True
    store.complete_task(t1.id, worker="sup-1", now=20.0)
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 1
    r_blocked = sup.run_cycle(now=25.0)
    assert r_blocked.dispatched == []
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Once stop succeeds, cleanup clears and t2 dispatches cleanly!
    bridge.fail_stop = False
    r_ok = sup.run_cycle(now=30.0)
    assert r_ok.dispatched == [t2.id]
    store.close()


def test_http_cleanup_resolves_hashed_caller_and_never_creates_on_miss() -> None:
    """Covers Round 5 Finding [1]: teardown resolves hashed project/dir caller IDs without creating a child."""
    from agent_dispatch.core_v2.bridge_adapter import workspace_creation_caller_id

    dk = "dispatch:t-99:attempt:1"
    hashed_caller = workspace_creation_caller_id("my-proj", dk)
    stopped: list[str] = []

    def opener_hashed(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            return _FakeHttpResponse(
                200,
                json.dumps({
                    "sessions": [
                        {"session_id": "v2-hashed-1", "caller_id": hashed_caller, "status": "running"}
                    ]
                }).encode(),
            )
        if req.get_method() == "DELETE" and "v2-hashed-1" in req.full_url:
            stopped.append("v2-hashed-1")
            return _FakeHttpResponse(204, b"")
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")

    client1 = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_hashed
    )
    assert client1.stop_session_by_dedup_key(dk, stop_dedup_key="stop-1", project="my-proj") is True
    assert stopped == ["v2-hashed-1"]

    # When GET /sessions finds no match, teardown MUST fail closed and NEVER call POST /workspace-creations!
    def opener_miss(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            return _FakeHttpResponse(200, json.dumps({"sessions": []}).encode())
        raise AssertionError(f"teardown must not issue {req.get_method()} {req.full_url}")

    client2 = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_miss
    )
    assert (
        client2.stop_session_by_dedup_key(
            dk,
            stop_dedup_key="stop-2",
            project="my-proj",
            creation_request={"task_id": "t-99", "target": "rev", "prompt": "p1", "payload": {}},
        )
        is False
    )


def test_obsolete_uncertain_launch_steers_closeout_instead_of_abandoning(tmp_path: Path) -> None:
    """Covers Round 4 Finding [3]: unattached queued task with pending_launch_attempted=True gets closeout steer."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")

    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="review-p1", now=10.0).task
    bridge.drop_next_ensure_response = True
    sup.run_cycle(now=10.0)
    assert store.get_task(t1.id).pending_launch_attempted is True  # type: ignore[union-attr]

    # PR merges while creation replay is backing off -> MUST steer closeout, NOT abandon!
    out = store.wake_or_abandon_obsolete(
        t1.id, reason="pr_merged", closeout_prompt="Closeout PR #1.", now=15.0
    )
    assert out.action == "steered_for_closeout"
    assert out.task.status is TaskStatusV2.QUEUED
    assert out.task.prompt == "review-p1"  # frozen creation prompt preserved for replay!
    assert out.task.recovery_prompt == "Closeout PR #1."

    # Replay succeeds and next cycle delivers the closeout steer to the live worker!
    sup.run_cycle(now=200.0)
    r_steer = sup.run_cycle(now=205.0)
    assert r_steer.delivered_steers == [t1.id]
    assert bridge.delivered_executions[-1][1] == "Closeout PR #1."
    store.close()


def test_review_timeout_enforced_during_probe_outage_and_claimed_unattached_restart_and_steer_backoff(
    tmp_path: Path,
) -> None:
    """Covers Round 4 Findings [4], [5], and [6]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _ProbeAndSteerFlakyBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_probe = False
            self.fail_steer = False
            self.steer_attempts = 0

        def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
            if self.fail_probe:
                raise BridgeAdapterError("probe 503")
            return super().get_session_status(bridge_session_id)

        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            self.steer_attempts += 1
            if self.fail_steer:
                raise BridgeAdapterError("steer 503")
            return super().submit_prompt(
                bridge_session_id,
                prompt,
                queue=queue,
                caller_id=caller_id,
                idempotency_key=idempotency_key,
            )

    bridge = _ProbeAndSteerFlakyBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        pickup_timeout_seconds=30.0,
        review_timeout_seconds=100.0,
        steer_retry_base_seconds=20.0,
        lease_seconds=300.0,
    )

    # Finding [6]: failing live steer backs off per delivery key instead of retrying every poll.
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=1000.0).task
    sup.run_cycle(now=1000.0)
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="s1", now=1005.0)
    bridge.fail_steer = True
    sup.run_cycle(now=1010.0)  # attempt 1 fails -> backoff 20s until 1030.0
    assert bridge.steer_attempts == 1
    sup.run_cycle(now=1020.0)  # inside backoff -> skipped!
    assert bridge.steer_attempts == 1
    bridge.fail_steer = False
    r_ok = sup.run_cycle(now=1035.0)  # after backoff -> replays frozen key & succeeds!
    assert r_ok.delivered_steers == [t1.id]
    assert bridge.steer_attempts == 2

    # Finding [4]: persistent status-probe outage still enforces review_timeout_seconds!
    bridge.fail_probe = True
    r_to = sup.run_cycle(now=1200.0)
    assert r_to.timed_out_rounds == [t1.id]
    assert store.active_attachment(t1.id) is None
    assert len(store.list_session_cleanups(repo="org/repo")) == 1
    bridge.fail_probe = False

    # Finding [5]: restart leaving an unattached CLAIMED launch with pending_launch_attempted=1
    # still enforces pickup_timeout_seconds (< lease_seconds) without waiting for lease expiry!
    t2 = store.create_task(repo="org/repo-2", dedup_key="pr:2", prompt="p2", now=2000.0).task
    claimed2 = store.claim_next("sup-1", repo="org/repo-2", lease_seconds=300.0, now=2000.0)
    assert claimed2 is not None
    store.record_pending_launch_attempted(t2.id, "sup-1", expected_attempt=claimed2.attempt, now=2001.0)
    sup2 = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo-2",
        pickup_timeout_seconds=30.0,
        max_attempts=1,
    )
    # At t=2040, lease (2300) is NOT expired, but pickup_timeout (30s) IS exceeded -> dead-lettered!
    r_cl = sup2.run_cycle(now=2040.0)
    assert r_cl.timed_out_rounds == [t2.id]
    assert store.get_task(t2.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    store.close()


def test_unlaunched_claim_skips_session_cleanup_and_guards_relabeling_target_dir_and_explicit_suspend(
    tmp_path: Path,
) -> None:
    """Covers Round 5 Findings [2], [3], [4], and [5]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    # Finding [2]: yielding an unlaunched claim (pending_launch_attempted=False) enqueues
    # workspace cleanup only, NEVER a blocking session cleanup!
    t_unlaunched = store.create_task(
        repo="org/repo",
        dedup_key="pr:unlaunched",
        prompt="p",
        payload={"target_dir": "/tmp/orig"},
        labels=("pool-a",),
        now=10.0,
    ).task
    cl = store.claim_next("sup-1", repo="org/repo", now=11.0)
    assert cl is not None
    store.record_pending_workspace(
        t_unlaunched.id, "sup-1", expected_attempt=cl.attempt, worktree_id="wt-pre", now=12.0
    )
    # Finding [3] & [4]: relabeling active task and changing target_dir during in-flight launch refused!
    with pytest.raises(TaskStoreError, match="Cannot change labels"):
        store.update_or_wake_task(
            repo="org/repo", dedup_key="pr:unlaunched", labels=("pool-b",), now=13.0
        )
    with pytest.raises(TaskStoreError, match="Cannot change payload target_dir"):
        store.update_or_wake_task(
            repo="org/repo",
            dedup_key="pr:unlaunched",
            payload={"target_dir": "/tmp/other"},
            now=13.5,
        )
    store.yield_task(t_unlaunched.id, "sup-1", preserve_pending=False, now=14.0)
    # Non-blocking cleanup never holds capacity, never blocks workspace release, and never blocks redispatch!
    assert store.count_active_slots(owner="sup-1", repo="org/repo") == 0
    assert store.list_workspace_cleanups_with_repo(repo="org/repo") == [
        ("wt-pre", t_unlaunched.id, "org/repo")
    ]

    # Finding [5]: explicit suspension while Bridge has receiver-queued work restores STARTED
    # instead of parking and stranding the accepted steer!
    class _QueuedReceiverBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.receiver_queued = False
            self.fail_queue_check = False

        def has_pending_receiver_work(self, bridge_session_id: str) -> bool:
            _ = bridge_session_id
            if self.fail_queue_check:
                raise BridgeAdapterError("queue 503")
            return self.receiver_queued

    bridge = _QueuedReceiverBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo", labels=("pool-a",)
    )
    sup.run_cycle(now=20.0)
    assert store.get_task(t_unlaunched.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Worker explicitly suspends while Bridge still holds an accepted queued steer!
    store.suspend_task(t_unlaunched.id, "sup-1", reason="worker_suspend", now=25.0)
    bridge.receiver_queued = True
    r_restore = sup.run_cycle(now=30.0)
    assert r_restore.parked_sessions == []
    assert bridge.park_calls == []
    assert store.get_task(t_unlaunched.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Round 7 Finding [1]: transient /queue probe failure leaves explicit suspension SUSPENDED
    # (never restoring STARTED) and retries parking cleanly with backoff once /queue recovers!
    store.suspend_task(t_unlaunched.id, "sup-1", reason="worker_suspend_2", now=35.0)
    bridge.fail_queue_check = True
    r_qerr = sup.run_cycle(now=40.0)
    assert any(e.startswith(f"probe:{t_unlaunched.id}:receiver_queue_unavailable") for e in r_qerr.errors)
    assert store.get_task(t_unlaunched.id).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]
    assert bridge.park_calls == []

    # Once /queue recovers and backoff elapses, parking completes cleanly!
    bridge.fail_queue_check = False
    bridge.receiver_queued = False
    r_qok = sup.run_cycle(now=60.0)
    assert r_qok.parked_sessions == [t_unlaunched.id]
    assert store.get_task(t_unlaunched.id).parked_at == 60.0  # type: ignore[union-attr]
    store.close()


def test_pickup_timeout_enforced_during_probe_outage_and_pre_effect_protocol_rejection_releases_slot(
    tmp_path: Path,
) -> None:
    """Covers Round 6 Findings [1] and [2]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    # Finding [1]: starting session followed by persistent probe outage still hits pickup_timeout_seconds!
    class _StartingThenOutageBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_probe = False

        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
        ) -> BridgeSessionRef:
            ref = super().ensure_session(
                dedup_key=dedup_key,
                target=target,
                worktree_id=worktree_id,
                prompt=prompt,
                task_id=task_id,
            )
            self.sessions[ref.session_id] = "starting"
            return ref

        def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
            if self.fail_probe:
                raise BridgeAdapterError("probe 503")
            return super().get_session_status(bridge_session_id)

    bridge = _StartingThenOutageBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        pickup_timeout_seconds=60.0,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=1000.0).task
    sup.run_cycle(now=1000.0)
    # Probe sees "starting" at 1020 -> pickup_confirmed_at remains None.
    sup.run_cycle(now=1020.0)
    assert store.get_task(t1.id).pickup_confirmed_at is None  # type: ignore[union-attr]
    # Persistent probe outage begins -> at t=1065 (> 60s), pickup_timeout fires BEFORE probe!
    bridge.fail_probe = True
    r_to = sup.run_cycle(now=1065.0)
    assert r_to.timed_out_rounds == [t1.id]
    assert store.active_attachment(t1.id) is None

    # Finding [2]: with max_attempts=1, worktree-backed launch rejected by Bridge protocol check
    # before any POST does NOT create a blocking session-cleanup obligation -> pool unblocks on upgrade!
    protocol_version = 30

    def opener_proto(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200,
                json.dumps({"protocol_version": protocol_version, "min_protocol_version": 1}).encode(),
            )
        if req.get_method() == "POST" and req.full_url.endswith("/workspace-creations"):
            return _FakeHttpResponse(201, json.dumps({"session_id": "v2-upgraded-1"}).encode())
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            return _FakeHttpResponse(200, json.dumps({"sessions": []}).encode())
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")

    http_bridge = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="tok",
        discovery_ttl_s=0.0,
        http_opener=opener_proto,
    )

    class _SimpleWs:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id, dedup_key)
            return "wt-proto-1"

        def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
            _ = (worktree_id, task_id)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
            _ = (dedup_key, task_id)
            return True

    sup_proto = SupervisorV2(
        store=store,
        bridge=http_bridge,
        workspaces=_SimpleWs(),
        supervisor_id="sup-proto",
        repo="org/repo-proto",
        target="reviewer",
        max_concurrent=1,
        max_attempts=1,
    )
    t_proto = store.create_task(repo="org/repo-proto", dedup_key="pr:p1", prompt="p1", now=2000.0).task
    r_old = sup_proto.run_cycle(now=2000.0)
    assert any("protocol 34" in e for e in r_old.errors)
    # No blocking session cleanup was created and slot is NOT permanently wedged!
    assert store.list_session_cleanups(repo="org/repo-proto") == []
    assert store.count_active_slots(owner="sup-proto", repo="org/repo-proto") == 0

    # Once Bridge is upgraded to protocol 34, the single-slot pool immediately dispatches!
    protocol_version = 34
    r_up = sup_proto.run_cycle(now=2100.0)
    assert r_up.dispatched == [t_proto.id]
    store.close()


def test_replacement_launch_consumes_incorporated_wake_inbox_and_queue_probe_race_never_parks(
    tmp_path: Path,
) -> None:
    """Covers Round 8 Findings [1] and [2]."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    # Finding [1]: wake inbox included in replacement creation prompt is consumed atomically on bind!
    bridge = _HardeningFakeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="r1", now=10.0).task
    sup.run_cycle(now=10.0)
    att1 = store.active_attachment(t1.id)
    assert att1 is not None
    store.suspend_task(t1.id, "sup-1", now=15.0)
    sup.run_cycle(now=20.0)
    # Lose the parked session, then wake with updated prompt="r2" (which also queues inbox entry).
    bridge.sessions.pop(att1.bridge_session_id, None)
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:1", prompt="r2", steer_body="r2", now=25.0
    )
    assert len(store.peek_unconsumed_inbox(t1.id)) == 1
    sup.run_cycle(now=30.0)  # detaches dead att1 and immediately launches replacement with prompt="r2"
    assert store.peek_unconsumed_inbox(t1.id) == []
    # Next cycle MUST NOT re-send "r2" as a live steer!
    r_next = sup.run_cycle(now=35.0)
    assert r_next.delivered_steers == []
    assert bridge.delivered_executions == []

    # Finding [2]: wake/resume racing inside has_pending_receiver_work MUST NOT be force-parked!
    class _RacingQueueBridge(_HardeningFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.on_queue_probe: Callable[[], None] | None = None

        def has_pending_receiver_work(self, bridge_session_id: str) -> bool:
            _ = bridge_session_id
            if self.on_queue_probe is not None:
                cb = self.on_queue_probe
                self.on_queue_probe = None
                cb()
            return False

    rbridge = _RacingQueueBridge()
    sup2 = SupervisorV2(store=store, bridge=rbridge, supervisor_id="sup-2", repo="org/repo-q")
    t2 = store.create_task(repo="org/repo-q", dedup_key="pr:2", prompt="p1", now=100.0).task
    sup2.run_cycle(now=100.0)
    store.suspend_task(t2.id, "sup-2", now=105.0)

    def _wake_during_queue_probe() -> None:
        store.update_or_wake_task(
            repo="org/repo-q", dedup_key="pr:2", steer_body="r2-during-qprobe", now=108.0
        )

    rbridge.on_queue_probe = _wake_during_queue_probe
    r_race = sup2.run_cycle(now=110.0)
    assert r_race.parked_sessions == []
    assert rbridge.park_calls == []
    assert r_race.resumed_tasks == [t2.id]
    assert store.get_task(t2.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]
    store.close()


def test_connection_refused_pre_admission_and_bounded_uncertain_cleanup_settlement(
    tmp_path: Path,
) -> None:
    """Covers Round 9 Finding [1]: connection-refused with max_attempts=1 never wedges a slot,
    and truly uncertain launches settle non-destructively after healthy Bridge absent probes."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    refuse_post = True

    def opener_refused(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"protocol_version": 34, "min_protocol_version": 1}).encode()
            )
        if req.get_method() == "POST" and req.full_url.endswith("/workspace-creations"):
            if refuse_post:
                raise urllib.error.URLError(ConnectionRefusedError("connection refused"))
            return _FakeHttpResponse(201, json.dumps({"session_id": "v2-recovered-1"}).encode())
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            return _FakeHttpResponse(200, json.dumps({"sessions": []}).encode())
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")

    http_bridge = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_refused
    )
    sup = SupervisorV2(
        store=store,
        bridge=http_bridge,
        supervisor_id="sup-conn",
        repo="org/repo-conn",
        target="reviewer",
        max_concurrent=1,
        max_attempts=1,
        uncertain_cleanup_settle_seconds=60.0,
    )
    t1 = store.create_task(repo="org/repo-conn", dedup_key="pr:c1", prompt="p1", now=100.0).task
    sup.run_cycle(now=100.0)
    # t1 hit connection refused with max_attempts=1 -> dead-lettered with ZERO blocking cleanup!
    assert store.get_task(t1.id).status is TaskStatusV2.DEAD_LETTER  # type: ignore[union-attr]
    assert store.list_session_cleanups(repo="org/repo-conn") == []
    assert store.count_active_slots(owner="sup-conn", repo="org/repo-conn") == 0

    # Once Bridge recovers, unrelated t2 immediately dispatches on max_concurrent=1!
    refuse_post = False
    t2 = store.create_task(repo="org/repo-conn", dedup_key="pr:c2", prompt="p2", now=105.0).task
    r_ok = sup.run_cycle(now=110.0)
    assert r_ok.dispatched == [t2.id]

    # Now verify truly uncertain timeout (OSError TimeoutError) settles after 60s healthy absent probes!
    def opener_timeout(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/health"):
            return _FakeHttpResponse(
                200, json.dumps({"protocol_version": 34, "min_protocol_version": 1}).encode()
            )
        if req.get_method() == "POST" and req.full_url.endswith("/workspace-creations"):
            raise TimeoutError("socket read timed out after POST sent")
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            return _FakeHttpResponse(200, json.dumps({"sessions": []}).encode())
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")

    http_to = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=opener_timeout
    )
    sup_to = SupervisorV2(
        store=store,
        bridge=http_to,
        supervisor_id="sup-to",
        repo="org/repo-to",
        target="reviewer",
        max_concurrent=1,
        max_attempts=1,
        uncertain_cleanup_settle_seconds=60.0,
    )
    store.create_task(repo="org/repo-to", dedup_key="pr:u1", prompt="p1", now=500.0)
    sup_to.run_cycle(now=500.0)
    assert len(store.list_session_cleanups(repo="org/repo-to")) == 1
    # First healthy probe at t=510 (before 60s settle grace): stays blocking!
    sup_to.run_cycle(now=510.0)
    assert len(store.list_session_cleanups(repo="org/repo-to")) == 1
    # Second healthy probe at t=565 (past 60s settle grace): confirms absent non-destructively!
    sup_to.run_cycle(now=565.0)
    assert store.list_session_cleanups(repo="org/repo-to") == []
    assert store.count_active_slots(owner="sup-to", repo="org/repo-to") == 0
    store.close()
