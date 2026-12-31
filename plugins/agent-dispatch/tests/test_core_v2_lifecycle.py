"""Multi-round PR-review lifecycle, label/pool filtering, KillSwitch, timeout, and HTTP resume tests for core_v2."""

from __future__ import annotations

import io
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2 import (
    BridgeAdapterError,
    BridgePreAdmissionError,
    BridgeSessionNotFoundError,
    BridgeSessionRef,
    BridgeSessionStatus,
    HttpKeyedBridgeClient,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreV2,
    create_supervisor_v2,
)
from agent_dispatch.core_v2.bridge_adapter import workspace_creation_caller_id


class _MultiRoundFakeBridge:
    """In-memory KeyedBridgeClient supporting park, resume, and prompt submission."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.by_key: dict[str, str] = {}
        self.ensure_calls: list[tuple[str, str | None, str]] = []
        self.park_calls: list[str] = []
        self.resume_calls: list[str] = []
        self.prompt_calls: list[tuple[str, str, bool]] = []
        self.stop_calls: list[str] = []
        self.fail_resume_with: Exception | None = None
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
        self.ensure_calls.append((dedup_key, worktree_id, prompt))
        if dedup_key in self.by_key:
            sid = self.by_key[dedup_key]
            return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)
        self._seq += 1
        sid = f"v2-sess-{self._seq}"
        self.by_key[dedup_key] = sid
        self.sessions[sid] = "running"
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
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
        if self.fail_resume_with is not None:
            raise self.fail_resume_with
        if bridge_session_id not in self.sessions:
            raise BridgeSessionNotFoundError(f"missing {bridge_session_id}")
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
        _ = (caller_id, idempotency_key)
        self.prompt_calls.append((bridge_session_id, prompt, queue))
        if bridge_session_id not in self.sessions:
            raise BridgeSessionNotFoundError(f"missing {bridge_session_id}")
        self.sessions[bridge_session_id] = "running"
        return {"queued": False, "session_id": bridge_session_id}

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        _ = dedup_key
        self.stop_calls.append(bridge_session_id)
        self.sessions.pop(bridge_session_id, None)

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        sid = self.by_key.get(dedup_key)
        if sid is None:
            return True
        self.stop_session(sid, dedup_key=stop_dedup_key)
        return True


class _FakeWorkspaces:
    def __init__(self) -> None:
        self.allocated: dict[str, str] = {}
        self.released: list[str] = []
        self._seq = 0

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        _ = (repo, task_id)
        if dedup_key not in self.allocated:
            self._seq += 1
            self.allocated[dedup_key] = f"wt-{self._seq}"
        return self.allocated[dedup_key]

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
        _ = task_id
        self.released.append(worktree_id)
        return True

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
        _ = task_id
        wt = self.allocated.get(dedup_key)
        if wt:
            self.released.append(wt)
        return True


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


def test_full_multi_round_review_suspend_resume_steer_closeout(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _MultiRoundFakeBridge()
    workspaces = _FakeWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-review",
        repo="org/repo",
        target="reviewer-agent",
        labels=("pr-review",),
        max_concurrent=1,
    )

    # Round 1: create two PR tasks; max_concurrent=1 dispatches PR #1 only.
    t1 = store.create_task(
        repo="org/repo",
        dedup_key="pr:1",
        title="Review PR #1",
        prompt="Review PR #1 head sha-1",
        labels=("pr-review", "automated"),
        exclusive_key="pr:1",
        evaluator_ref="review-verification",
        require_verification=True,
        now=100.0,
    ).task
    t2 = store.create_task(
        repo="org/repo",
        dedup_key="pr:2",
        title="Review PR #2",
        prompt="Review PR #2 head sha-a",
        labels=("pr-review",),
        exclusive_key="pr:2",
        require_verification=True,
        now=101.0,
    ).task

    r1 = sup.run_cycle(now=105.0)
    assert r1.dispatched == [t1.id]
    att1 = store.active_attachment(t1.id)
    assert att1 is not None
    assert att1.bridge_session_id == "v2-sess-1"
    assert att1.worktree_id == "wt-1"
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Round 1 verdict posted -> worker suspends t1, freeing the slot while keeping (v2-sess-1, wt-1).
    suspended_t1 = store.suspend_task(
        t1.id, "sup-review", reason="awaiting_author_response", now=120.0
    )
    assert suspended_t1.status is TaskStatusV2.SUSPENDED
    assert suspended_t1.suspend_reason == "awaiting_author_response"
    assert store.active_attachment(t1.id) == att1

    # Next cycle parks v2-sess-1 (NOT ending it) AND immediately dispatches PR #2 in the freed slot!
    r2 = sup.run_cycle(now=125.0)
    assert r2.parked_sessions == [t1.id]
    assert bridge.park_calls == ["v2-sess-1"]
    assert bridge.stop_calls == []
    assert bridge.sessions["v2-sess-1"] == "stopped"
    assert r2.dispatched == [t2.id]

    # PR #2 also suspends and parks.
    store.suspend_task(t2.id, "sup-review", reason="awaiting_author_response", now=130.0)
    r3 = sup.run_cycle(now=135.0)
    assert r3.parked_sessions == [t2.id]

    # Author pushes sha-2 to PR #1 -> update_or_wake_task wakes t1 retaining (v2-sess-1, wt-1).
    wake = store.update_or_wake_task(
        repo="org/repo",
        dedup_key="pr:1",
        prompt="Review PR #1 head sha-2",
        payload={"head_sha": "sha-2"},
        steer_body="Author pushed sha-2; re-review delta.",
        sender="emitter",
        now=140.0,
    )
    assert wake is not None
    assert wake.action == "woke_suspended"
    assert wake.task.status is TaskStatusV2.QUEUED
    assert wake.inbox_entry is not None
    assert store.active_attachment(t1.id) == att1

    # Supervisor resumes the EXACT SAME session (v2-sess-1) and worktree (wt-1) with the steer!
    r4 = sup.run_cycle(now=145.0)
    assert r4.resumed_tasks == [t1.id]
    assert bridge.resume_calls == ["v2-sess-1"]
    assert len(bridge.ensure_calls) == 2  # still only 1 per PR, zero duplicates!
    assert len(workspaces.allocated) == 2
    assert bridge.prompt_calls[-1] == ("v2-sess-1", "Author pushed sha-2; re-review delta.", True)
    assert store.peek_unconsumed_inbox(t1.id) == []

    # Author pushes sha-3 while Round 2 is actively running -> steers live Bridge session FIFO!
    steer = store.update_or_wake_task(
        repo="org/repo",
        dedup_key="pr:1",
        payload={"head_sha": "sha-3"},
        steer_body="Author pushed sha-3 mid-turn.",
        sender="emitter",
        now=150.0,
    )
    assert steer is not None
    assert steer.action == "steered_active"
    assert steer.bridge_session_id == "v2-sess-1"
    r5 = sup.run_cycle(now=155.0)
    assert r5.delivered_steers == [t1.id]
    assert bridge.prompt_calls[-1] == ("v2-sess-1", "Author pushed sha-3 mid-turn.", True)
    assert store.peek_unconsumed_inbox(t1.id) == []

    # Round 2 approves and suspends; PR #1 merges -> relevance closeout wakes SAME session!
    store.suspend_task(t1.id, "sup-review", reason="approved_awaiting_merge", now=160.0)
    sup.run_cycle(now=165.0)
    assert bridge.sessions["v2-sess-1"] == "stopped"

    closeout = store.wake_or_abandon_obsolete(
        t1.id,
        reason="pr_merged",
        closeout_prompt="PR #1 merged; clean disposable review workspace and submit.",
        sender="emitter",
        now=170.0,
    )
    assert closeout.action == "woke_for_closeout"
    assert closeout.task.payload["obsolete"] is True
    assert closeout.task.status is TaskStatusV2.QUEUED

    r6 = sup.run_cycle(now=175.0)
    assert r6.resumed_tasks == [t1.id]
    assert bridge.prompt_calls[-1][1].startswith("PR #1 merged;")

    # Reviewer cleans up and submits; both Bridge session and workspace stay retained while
    # awaiting verification so a rejection can resume the exact submitting conversation.
    store.submit_task(t1.id, "sup-review", result={"closed_out": True}, now=180.0)
    r7 = sup.run_cycle(now=185.0)
    assert "v2-sess-1" not in bridge.stop_calls
    assert "wt-1" not in workspaces.released
    assert store.active_attachment(t1.id) is not None
    assert r7.cleaned_attachments == []

    # Evaluator verifies -> complete_task -> supervisor stops v2-sess-1, releases wt-1, and detaches!
    store.complete_task(t1.id, note="verified", now=190.0)
    r8 = sup.run_cycle(now=195.0)
    assert r8.cleaned_attachments == [t1.id]
    assert "v2-sess-1" in bridge.stop_calls
    assert "wt-1" in workspaces.released
    assert store.active_attachment(t1.id) is None
    store.close()


def test_untouched_obsolete_abandons_and_queued_update_in_place(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    t1 = store.create_task(
        repo="org/repo",
        dedup_key="pr:99",
        title="Review PR #99",
        prompt="head-1",
        labels=("pr-review",),
        now=10.0,
    ).task

    upd = store.update_or_wake_task(
        repo="org/repo",
        dedup_key="pr:99",
        prompt="head-2",
        payload={"head_sha": "sha-2"},
        title="Review PR #99 (updated)",
        now=20.0,
    )
    assert upd is not None
    assert upd.action == "updated_queued"
    assert upd.task.prompt == "head-2"
    assert upd.task.title == "Review PR #99 (updated)"
    assert upd.inbox_entry is None  # untouched queued task needs no steer entry

    closed = store.wake_or_abandon_obsolete(t1.id, reason="pr_closed", now=30.0)
    assert closed.action == "abandoned_untouched"
    assert closed.task.status is TaskStatusV2.ABANDONED
    assert store.find_active_by_dedup_key("org/repo", "pr:99") is None

    # Idempotent repeat on already-concluded task.
    again = store.wake_or_abandon_obsolete(t1.id, reason="pr_closed", now=40.0)
    assert again.action == "already_concluded"
    store.close()


def test_label_isolation_and_exclusive_key_serialization(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge_a = _MultiRoundFakeBridge()
    bridge_b = _MultiRoundFakeBridge()
    sup_a = SupervisorV2(
        store=store,
        bridge=bridge_a,
        supervisor_id="sup-a",
        repo="org/repo",
        labels=("pool-a",),
        max_concurrent=4,
    )
    sup_b = SupervisorV2(
        store=store,
        bridge=bridge_b,
        supervisor_id="sup-b",
        repo="org/repo",
        labels=("pool-b",),
        max_concurrent=4,
    )

    ta1 = store.create_task(
        repo="org/repo",
        dedup_key="a1",
        prompt="a1",
        labels=("pool-a", "pr-review"),
        exclusive_key="res:shared",
        now=10.0,
    ).task
    ta2 = store.create_task(
        repo="org/repo",
        dedup_key="a2",
        prompt="a2",
        labels=("pool-a",),
        exclusive_key="res:shared",
        now=11.0,
    ).task
    tb1 = store.create_task(
        repo="org/repo",
        dedup_key="b1",
        prompt="b1",
        labels=("pool-b",),
        now=12.0,
    ).task

    # sup_a only sees pool-a tasks and serializes ta1 & ta2 via exclusive_key!
    ra = sup_a.run_cycle(now=20.0)
    assert ra.dispatched == [ta1.id]
    assert store.get_task(ta2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.get_task(tb1.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # sup_b only claims pool-b tasks, unaffected by pool-a.
    rb = sup_b.run_cycle(now=21.0)
    assert rb.dispatched == [tb1.id]

    # Suspending ta1 releases exclusive_key so ta2 immediately dispatches!
    store.suspend_task(ta1.id, "sup-a", reason="waiting", now=30.0)
    ra2 = sup_a.run_cycle(now=35.0)
    assert ra2.parked_sessions == [ta1.id]
    assert ra2.dispatched == [ta2.id]
    store.close()


def test_per_pool_killswitch_pauses_admission_but_keeps_cleanup(tmp_path: Path) -> None:
    paused_flag = False
    bridge = _MultiRoundFakeBridge()
    workspaces = _FakeWorkspaces()
    store, sup = create_supervisor_v2(
        db_path=tmp_path / "tasks.db",
        supervisor_id="sup-ks",
        repo="org/repo",
        target="reviewer",
        labels=("pr-review",),
        max_concurrent=2,
        paused=lambda: paused_flag,
        bridge=bridge,
        workspaces=workspaces,
    )

    t1 = store.create_task(repo="org/repo", prompt="p1", labels=("pr-review",), now=10.0).task
    sup.run_cycle(now=15.0)
    assert store.get_task(t1.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Engage per-pool KillSwitch, complete t1, and enqueue t2.
    paused_flag = True
    store.complete_task(t1.id, worker="sup-ks", now=20.0)
    t2 = store.create_task(repo="org/repo", prompt="p2", labels=("pr-review",), now=21.0).task

    r_paused = sup.run_cycle(now=25.0)
    assert r_paused.paused is True
    assert r_paused.cleaned_attachments == [t1.id]  # cleanup still runs while paused!
    assert r_paused.dispatched == []
    assert store.get_task(t2.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Disengage KillSwitch -> t2 dispatches immediately.
    paused_flag = False
    r_resumed = sup.run_cycle(now=30.0)
    assert r_resumed.paused is False
    assert r_resumed.dispatched == [t2.id]
    store.close()


def test_auto_suspend_on_idle_respects_grace_and_pending_steers(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _MultiRoundFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-idle",
        repo="org/repo",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=15.0,
    )

    t1 = store.create_task(repo="org/repo", dedup_key="pr:7", prompt="r1", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(t1.id)
    assert att is not None
    bridge.sessions[att.bridge_session_id] = "idle"

    # Within grace window (100 + 5 < 115): must NOT auto-suspend yet.
    r_grace = sup.run_cycle(now=105.0)
    assert r_grace.auto_suspended == []
    assert store.get_task(t1.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Pending steer takes priority over auto-suspend even past grace!
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:7", steer_body="push-2", now=118.0
    )
    r_steer = sup.run_cycle(now=120.0)
    assert r_steer.delivered_steers == [t1.id]
    assert r_steer.auto_suspended == []

    # After Bridge goes idle again past grace (120 + 15 = 135) with empty inbox -> auto-suspends & parks!
    bridge.sessions[att.bridge_session_id] = "idle"
    r_susp = sup.run_cycle(now=136.0)
    assert r_susp.auto_suspended == [t1.id]
    assert r_susp.parked_sessions == [t1.id]
    assert store.get_task(t1.id).status is TaskStatusV2.SUSPENDED  # type: ignore[union-attr]
    assert bridge.sessions[att.bridge_session_id] == "stopped"
    store.close()


def test_lost_resume_session_recovers_cleanly_and_transient_resume_preserves_session(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _MultiRoundFakeBridge()
    workspaces = _FakeWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-rec",
        repo="org/repo",
        target="reviewer",
    )

    t1 = store.create_task(repo="org/repo", dedup_key="pr:5", prompt="r1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-rec", now=20.0)
    sup.run_cycle(now=25.0)
    store.update_or_wake_task(
        repo="org/repo", dedup_key="pr:5", prompt="r2-full", steer_body="r2-steer", now=30.0
    )

    # Transient 503 during resume preserves attachment and inbox for retry on SAME session.
    bridge.fail_resume_with = BridgeAdapterError("503 temporary")
    r_fail = sup.run_cycle(now=35.0)
    assert any(err.startswith(f"resume:{t1.id}:") for err in r_fail.errors)
    att_after_transient = store.active_attachment(t1.id)
    assert att_after_transient is not None
    assert att_after_transient.bridge_session_id == "v2-sess-1"
    assert len(store.peek_unconsumed_inbox(t1.id)) == 1

    # Permanent loss (404 / BridgeSessionNotFoundError) detaches dead attachment,
    # cleans wt-1, and cleanly falls back to a fresh session with updated prompt!
    bridge.fail_resume_with = BridgeSessionNotFoundError("gone")
    r_recover = sup.run_cycle(now=200.0)
    assert r_recover.dispatched == [t1.id]
    att_fresh = store.active_attachment(t1.id)
    assert att_fresh is not None
    assert att_fresh.bridge_session_id == "v2-sess-2"
    assert att_fresh.worktree_id == "wt-2"
    assert bridge.ensure_calls[-1][2] == "r2-full"
    # Deferred cleanup drains wt-1 on next cycle.
    sup.run_cycle(now=205.0)
    assert "wt-1" in workspaces.released
    store.close()


def test_pickup_and_review_timeouts_and_max_attempts_dead_letter(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _MultiRoundFakeBridge()
    workspaces = _FakeWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-to",
        repo="org/repo",
        target="reviewer",
        pickup_timeout_seconds=600.0,
        review_timeout_seconds=1800.0,
        max_attempts=2,
    )

    t1 = store.create_task(repo="org/repo", dedup_key="pr:8", prompt="r1", now=1000.0).task
    sup.run_cycle(now=1000.0)
    att1 = store.active_attachment(t1.id)
    assert att1 is not None

    # Stuck in "starting" for 600s -> pickup_timeout requeues (attempt 1 < max_attempts 2).
    bridge.sessions[att1.bridge_session_id] = "starting"
    r_pickup = sup.run_cycle(now=1600.0)
    assert r_pickup.timed_out_rounds == [t1.id]
    assert store.get_task(t1.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.active_attachment(t1.id) is None

    # Next cycle after backoff drains old session/worktree cleanup AND dispatches attempt 2.
    r_att2 = sup.run_cycle(now=1700.0)
    assert att1.bridge_session_id in bridge.stop_calls
    assert "wt-1" in workspaces.released
    assert r_att2.dispatched == [t1.id]
    att2 = store.active_attachment(t1.id)
    assert att2 is not None
    assert store.get_task(t1.id).attempt == 2  # type: ignore[union-attr]

    # Stuck in "running" for 1800s on attempt 2 == max_attempts -> dead_letter!
    r_rev = sup.run_cycle(now=3500.0)
    assert r_rev.timed_out_rounds == [t1.id]
    final_task = store.get_task(t1.id)
    assert final_task is not None
    assert final_task.status is TaskStatusV2.DEAD_LETTER
    sup.run_cycle(now=3505.0)
    assert att2.bridge_session_id in bridge.stop_calls
    assert "wt-2" in workspaces.released
    store.close()


def test_http_bridge_client_park_resume_and_submit_prompt() -> None:
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        body = json.loads(req.data.decode("utf-8")) if isinstance(req.data, bytes) else None
        recorded.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/stop?force=false&reap_host=true"):
            return _FakeHttpResponse(204, b"")
        if req.full_url.endswith("/missing/resume") or req.full_url.endswith("/missing/turns"):
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"detail":"not found"}')  # type: ignore[arg-type]
            )
        if req.full_url.endswith("/resume"):
            return _FakeHttpResponse(200, json.dumps({"session_id": "v2-s1", "worktree_id": "wt-9"}).encode())
        if req.full_url.endswith("/turns"):
            return _FakeHttpResponse(202, json.dumps({"queued": True, "session_id": "v2-s1"}).encode())
        raise AssertionError(f"unexpected URL {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="test-token",
        http_opener=fake_opener,
    )

    client.park_session("v2-s1", dedup_key="park-1")
    ref = client.resume_session("v2-s1")
    assert ref == BridgeSessionRef(session_id="v2-s1", worktree_id="wt-9")
    turn_res = client.submit_prompt("v2-s1", "Round 2 prompt", queue=True, caller_id="c1")
    assert turn_res["queued"] is True

    with pytest.raises(BridgeSessionNotFoundError):
        client.resume_session("missing")
    with pytest.raises(BridgeSessionNotFoundError):
        client.submit_prompt("missing", "hello")

    assert recorded[0] == ("POST", "http://127.0.0.1:45865/api/v1/sessions/v2-s1/stop?force=false&reap_host=true", None)
    assert recorded[1] == ("POST", "http://127.0.0.1:45865/api/v1/sessions/v2-s1/resume", {})
    assert recorded[2] == (
        "POST",
        "http://127.0.0.1:45865/api/v1/sessions/v2-s1/turns",
        {"prompt": "Round 2 prompt", "queue": True, "caller_id": "c1"},
    )


def test_schema_migration_preserves_legacy_labels_and_metadata(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE tasks ("
        "id TEXT PRIMARY KEY, repo TEXT, dedup_key TEXT, status TEXT, prompt TEXT, "
        "payload TEXT, title TEXT, labels TEXT, source TEXT, exclusive_key TEXT, "
        "evaluator_ref TEXT, suspended_at REAL, created_at REAL, updated_at REAL)"
    )
    conn.execute(
        "INSERT INTO tasks VALUES ("
        "'t-old', 'org/repo', 'pr:1', 'suspended', 'p', '{}', 'Old PR', "
        "'[\"pr-review\"]', 'emitter-1', 'pr:1', 'eval-1', 50.0, 10.0, 50.0)"
    )
    conn.commit()
    conn.close()

    store = TaskStoreV2(db_path)
    task = store.get_task("t-old")
    assert task is not None
    assert task.status is TaskStatusV2.SUSPENDED
    assert task.title == "Old PR"
    assert task.labels == ("pr-review",)
    assert task.source == "emitter-1"
    assert task.exclusive_key == "pr:1"
    assert task.evaluator_ref == "eval-1"
    assert task.suspended_at == 50.0
    store.close()


def test_stop_session_by_dedup_key_matches_project_derived_caller_id_without_project() -> None:
    """Cleanup without a local workspace/project matches listed sessions by their project-derived caller_id."""
    dedup_key = "dispatch:t-proj:attempt:1"
    hashed = workspace_creation_caller_id("proj-alpha", dedup_key)
    stopped: list[str] = []

    def fake_opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.get_method() == "GET" and req.full_url.endswith("/api/v1/sessions"):
            payload = {
                "sessions": [
                    {
                        "session_id": "v2-live-1",
                        "status": "running",
                        "project": "proj-alpha",
                        "caller_id": hashed,
                    },
                    {
                        "session_id": "v2-unrelated",
                        "status": "running",
                        "project": "proj-alpha",
                        "caller_id": workspace_creation_caller_id("proj-alpha", "other-key"),
                    },
                ]
            }
            return _FakeHttpResponse(200, json.dumps(payload).encode())
        if req.get_method() == "DELETE" and "/api/v1/sessions/" in req.full_url:
            sid = req.full_url.split("/api/v1/sessions/", 1)[1].split("?", 1)[0]
            stopped.append(sid)
            return _FakeHttpResponse(204, b"")
        raise AssertionError(f"unexpected request {req.get_method()} {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="test-token",
        http_opener=fake_opener,
    )
    ok = client.stop_session_by_dedup_key(
        dedup_key,
        stop_dedup_key="stop-1",
        project=None,
        allow_settled_absent=True,
    )
    assert ok is True
    assert stopped == ["v2-live-1"]


def test_idle_disconnected_attachment_recovers_before_resume_delivery(tmp_path: Path) -> None:
    """Woken idle attachments whose client transport disconnected call resume before message delivery."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    call_order: list[tuple[str, Any]] = []

    class _DisconnectedIdleBridge(_MultiRoundFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.client_running = True

        def resume_session(
            self,
            bridge_session_id: str,
            *,
            allow_already_active: bool = False,
        ) -> BridgeSessionRef:
            call_order.append(("resume", (bridge_session_id, allow_already_active)))
            self.client_running = True
            return super().resume_session(bridge_session_id)

        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            assert self.client_running is True, "submit_prompt ran while client was disconnected!"
            call_order.append(("submit", idempotency_key))
            return super().submit_prompt(
                bridge_session_id,
                prompt,
                queue=queue,
                caller_id=caller_id,
                idempotency_key=idempotency_key,
            )

    bridge = _DisconnectedIdleBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-1", now=20.0)
    # Simulate Bridge reporting status='idle' even though the ACP client died (not parked).
    bridge.sessions["v2-sess-1"] = "idle"
    bridge.client_running = False
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="head-2", now=25.0)

    r = sup.run_cycle(now=30.0)
    assert r.resumed_tasks == [t1.id]
    assert call_order[0] == ("resume", ("v2-sess-1", True))
    assert call_order[1][0] == "submit"
    assert store.peek_unconsumed_inbox(t1.id) == []
    store.close()

    # Also verify HttpKeyedBridgeClient.resume_session(allow_already_active=True) accepts
    # legacy 409 "is idle, not stopped" while rejecting other 409 conflicts.
    def conflict_opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        if req.full_url.endswith("/v2-idle/resume"):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"detail":"Session v2-idle is idle, not stopped"}'),
            )
        if req.full_url.endswith("/v2-refused/resume"):
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                {},  # type: ignore[arg-type]
                io.BytesIO(b'{"detail":"Acquisition refused"}'),
            )
        raise AssertionError(f"unexpected URL {req.full_url}")

    http_client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="test-token",
        http_opener=conflict_opener,
    )
    assert http_client.resume_session("v2-idle", allow_already_active=True) == BridgeSessionRef(
        session_id="v2-idle"
    )
    with pytest.raises(BridgeAdapterError, match="Acquisition refused"):
        http_client.resume_session("v2-refused", allow_already_active=True)


def test_pre_admission_rejection_clears_launch_marker_freeing_slot_during_backoff(
    tmp_path: Path,
) -> None:
    """Definitive pre-admission rejection clears pending_launch_attempted while retaining workspace/key."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    workspaces = _FakeWorkspaces()

    class _RejectFirstTaskBridge(_MultiRoundFakeBridge):
        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
        ) -> BridgeSessionRef:
            if prompt == "bad-request":
                raise BridgePreAdmissionError("422 invalid agent target")
            return super().ensure_session(
                dedup_key=dedup_key,
                target=target,
                worktree_id=worktree_id,
                prompt=prompt,
                task_id=task_id,
            )

    bridge = _RejectFirstTaskBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-1",
        repo="org/repo",
        target="reviewer",
        max_concurrent=1,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="bad-request", now=10.0).task
    t2 = store.create_task(repo="org/repo", dedup_key="pr:2", prompt="good-request", now=11.0).task

    # Cycle 1: t1 allocates workspace, hits pre-admission 422 -> backs off with workspace/key
    # retained AND pending_launch_attempted cleared, allowing t2 to claim the freed slot!
    r1 = sup.run_cycle(now=12.0)
    t1_after = store.get_task(t1.id)
    assert t1_after is not None
    assert t1_after.status is TaskStatusV2.QUEUED
    assert t1_after.pending_worktree_id == "wt-1"
    assert t1_after.pending_dedup_key is not None
    assert t1_after.pending_launch_attempted is False
    assert t2.id in r1.dispatched
    assert store.get_task(t2.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Finish t2 and retry t1 after backoff: a SECOND consecutive pre-admission rejection MUST
    # still preserve pending_worktree_id='wt-1' without dropping it or allocating a second worktree!
    store.complete_task(t2.id, worker="sup-1", now=20.0)
    sup.run_cycle(now=60.0)
    t1_after2 = store.get_task(t1.id)
    assert t1_after2 is not None
    assert t1_after2.status is TaskStatusV2.QUEUED
    assert t1_after2.pending_worktree_id == "wt-1"
    assert t1_after2.pending_launch_attempted is False
    assert len(workspaces.allocated) == 2  # only wt-1 (t1) and wt-2 (t2), never a duplicate for t1!
    store.close()


def test_paused_killswitch_blocks_fresh_steers_and_pool_resumes_on_started_tasks(
    tmp_path: Path,
) -> None:
    """When paused=True, fresh steers on STARTED tasks never resume idle/disconnected children or submit."""
    store = TaskStoreV2(tmp_path / "tasks.db")
    bridge = _MultiRoundFakeBridge()
    paused_flag = False
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        paused=lambda: paused_flag,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    bridge.sessions["v2-sess-1"] = "idle"
    store.post_inbox(t1.id, body="fresh-steer-while-paused", now=15.0)

    paused_flag = True
    r_paused = sup.run_cycle(now=20.0)
    assert r_paused.delivered_steers == []
    assert bridge.resume_calls == []
    assert bridge.prompt_calls == []
    assert len(store.peek_unconsumed_inbox(t1.id)) == 1

    # Unpausing immediately resumes and delivers the queued steer.
    paused_flag = False
    r_unpaused = sup.run_cycle(now=25.0)
    assert r_unpaused.delivered_steers == [t1.id]
    assert bridge.resume_calls == ["v2-sess-1"]
    assert store.peek_unconsumed_inbox(t1.id) == []
    store.close()


def test_partial_bridge_without_resume_session_rejects_stopped_recovery_before_persisting(
    tmp_path: Path,
) -> None:
    """Adapters lacking resume_session fail closed on stopped attachments before recording delivery."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _NoResumeBridge:
        def __init__(self) -> None:
            self.sessions: dict[str, str] = {}
            self.prompt_calls: list[str] = []

        def ensure_session(
            self, *, dedup_key: str, target: str | None, worktree_id: str | None, prompt: str, task_id: str
        ) -> BridgeSessionRef:
            _ = (dedup_key, target, worktree_id, prompt, task_id)
            self.sessions["v2-s1"] = "running"
            return BridgeSessionRef(session_id="v2-s1")

        def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
            st = self.sessions.get(bridge_session_id)
            return BridgeSessionStatus(session_id=bridge_session_id, state=st, pending_queue_count=0) if st else None

        def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
            _ = dedup_key
            self.sessions[bridge_session_id] = "ended"

        def stop_session_by_dedup_key(
            self, dedup_key: str, *, stop_dedup_key: str
        ) -> bool:
            _ = (dedup_key, stop_dedup_key)
            return True

        def submit_prompt(
            self, bridge_session_id: str, prompt: str, *, queue: bool = True,
            caller_id: str | None = None, idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            _ = (queue, caller_id, idempotency_key)
            self.prompt_calls.append(prompt)
            return {"session_id": bridge_session_id}

    bridge = _NoResumeBridge()
    sup = SupervisorV2(store=store, bridge=bridge, supervisor_id="sup-1", repo="org/repo")
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    store.suspend_task(t1.id, "sup-1", now=15.0)
    bridge.sessions["v2-s1"] = "stopped"
    store.update_or_wake_task(repo="org/repo", dedup_key="pr:1", steer_body="round-2", now=20.0)

    r = sup.run_cycle(now=25.0)
    assert r.resumed_tasks == []
    assert any("lacks resume_session" in e for e in r.errors)
    assert bridge.prompt_calls == []
    t_after = store.get_task(t1.id)
    assert t_after is not None
    assert t_after.status is TaskStatusV2.QUEUED
    assert t_after.pending_delivery_key is None
    assert t_after.pending_launch_attempted is False
    assert len(store.peek_unconsumed_inbox(t1.id)) == 1
    store.close()


def test_unknown_receiver_queue_occupancy_refuses_auto_suspend_and_parking(
    tmp_path: Path,
) -> None:
    """When pending_queue_count is None and has_pending_receiver_work is absent, never force-park."""
    store = TaskStoreV2(tmp_path / "tasks.db")

    class _UnknownQueueBridge(_MultiRoundFakeBridge):
        def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
            st = self.sessions.get(bridge_session_id)
            return BridgeSessionStatus(session_id=bridge_session_id, state=st) if st else None

    bridge = _UnknownQueueBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    t1 = store.create_task(repo="org/repo", dedup_key="pr:1", prompt="p1", now=10.0).task
    sup.run_cycle(now=10.0)
    bridge.sessions["v2-sess-1"] = "idle"

    # Auto-suspend MUST NOT fire when receiver queue occupancy is unknown.
    r_auto = sup.run_cycle(now=30.0)
    assert r_auto.auto_suspended == []
    assert store.get_task(t1.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]

    # Explicit suspension MUST NOT park when receiver queue occupancy is unknown.
    store.suspend_task(t1.id, "sup-1", now=35.0)
    r_park = sup.run_cycle(now=40.0)
    assert r_park.parked_sessions == []
    assert bridge.park_calls == []
    assert any("receiver_queue_unavailable" in e for e in r_park.errors)
    store.close()
