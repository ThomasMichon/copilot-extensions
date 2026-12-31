"""Focused tests for agent-dispatch core_v2 TaskStoreV2 and SupervisorV2."""

from __future__ import annotations

import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from agent_dispatch.core_v2 import (
    BridgeSessionRef,
    BridgeSessionStatus,
    IdempotencyConflictError,
    LeaseOwnershipError,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreV2,
    session_dedup_key_for,
)


def test_active_work_dedup_vs_request_idempotency_and_recurring_key_release(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dispatch.db"
    store = TaskStoreV2(db_path)
    try:
        if sys.platform != "win32":
            assert (db_path.stat().st_mode & 0o077) == 0

        # Initial create with both dedup_key and request_id.
        out1 = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-1",
            now=100.0,
        )
        assert out1.created is True
        assert out1.deduplicated_by is None

        # Duplicate request with same request_id converges via request_idempotency.
        out_retry = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-1",
            now=101.0,
        )
        assert out_retry.created is False
        assert out_retry.task.id == out1.task.id
        assert out_retry.deduplicated_by == "request_idempotency"

        # Conflicting payload on same request_id raises IdempotencyConflictError.
        with pytest.raises(IdempotencyConflictError):
            store.create_task(
                repo="org/repo",
                prompt="different prompt",
                dedup_key="sweep:nightly",
                request_id="req-1",
                now=102.0,
            )

        # Different request_id while first task is active deduplicates via active_work.
        out_active = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-2",
            now=103.0,
        )
        assert out_active.created is False
        assert out_active.task.id == out1.task.id
        assert out_active.deduplicated_by == "active_work"

        # Claim + unverified submit (require_verification=False) releases dedup_key!
        claimed = store.claim_next("worker-1", now=110.0)
        assert claimed is not None and claimed.id == out1.task.id
        submitted = store.submit_task(
            out1.task.id,
            "worker-1",
            result={"ok": True},
            request_id="sub-1",
            now=120.0,
        )
        assert submitted.status is TaskStatusV2.SUBMITTED
        # Retrying submit with same request_id is idempotent; conflicting result fails.
        assert store.submit_task(
            out1.task.id, "worker-1", result={"ok": True}, request_id="sub-1", now=121.0
        ).status is TaskStatusV2.SUBMITTED
        with pytest.raises(IdempotencyConflictError):
            store.submit_task(
                out1.task.id, "worker-1", result={"ok": False}, request_id="sub-1", now=122.0
            )

        # Retrying ORIGINAL req-1 still converges to task 1 (request idempotency stays distinct!).
        out_old_req = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-1",
            now=130.0,
        )
        assert out_old_req.created is False
        assert out_old_req.task.id == out1.task.id
        assert out_old_req.deduplicated_by == "request_idempotency"

        # A recurring run with a new request_id immediately creates a fresh task reusing dedup_key!
        out2 = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-3",
            require_verification=True,
            now=140.0,
        )
        assert out2.created is True
        assert out2.task.id != out1.task.id

        # When require_verification=True, SUBMITTED still occupies dedup_key until COMPLETED!
        c2 = store.claim_next("worker-1", now=145.0)
        assert c2 is not None and c2.id == out2.task.id
        store.submit_task(out2.task.id, "worker-1", result={"pr": 42}, now=150.0)
        out_still_held = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-4",
            now=155.0,
        )
        assert out_still_held.created is False
        assert out_still_held.task.id == out2.task.id
        assert out_still_held.deduplicated_by == "active_work"

        # Confirming to COMPLETED releases dedup_key for the next recurring run.
        store.complete_task(out2.task.id, now=160.0)
        out3 = store.create_task(
            repo="org/repo",
            prompt="nightly sweep",
            dedup_key="sweep:nightly",
            request_id="req-5",
            now=170.0,
        )
        assert out3.created is True
        assert out3.task.id not in {out1.task.id, out2.task.id}

        # Pruning old request_idempotency records never touches task rows.
        pruned = store.prune_request_idempotency(max_age_seconds=50.0, now=200.0)
        assert pruned >= 3
        assert len(store.list_tasks(repo="org/repo")) == 3
    finally:
        store.close()


def test_retained_history_migration_preserves_reused_dedup_keys_and_legacy_attachments(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-dispatch.db"
    conn = sqlite3.connect(str(db_path))
    # Simulate an existing legacy agent-dispatch database with multiple historical
    # rows sharing (repo, dedup_key), legacy lease_expires_at/attempts on a held task,
    # and legacy task_attachments(session_id TEXT NOT NULL).
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            repo TEXT,
            dedup_key TEXT,
            status TEXT,
            prompt TEXT,
            owner TEXT,
            lease_expires_at REAL,
            attempts INTEGER,
            target_machine TEXT,
            not_before REAL NOT NULL DEFAULT 0,
            created_at REAL,
            updated_at REAL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE task_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            worktree_id TEXT,
            attached_at REAL NOT NULL,
            detached_at REAL
        )
        """
    )
    conn.executemany(
        "INSERT INTO tasks (id, repo, dedup_key, status, prompt, owner, lease_expires_at, attempts, target_machine, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("hist-1", "org/repo", "recurring:k", "completed", "run 1", "w1", None, 1, None, 10.0, 20.0),
            ("hist-2", "org/repo", "recurring:k", "abandoned", "run 2", "w1", None, 1, None, 30.0, 40.0),
            ("hist-3", "org/repo", "recurring:k", "dead_letter", "run 3", "w1", None, 2, None, 50.0, 60.0),
            ("hist-4", "org/repo", "recurring:k", "submitted", "run 4", "w1", None, 1, None, 70.0, 80.0),
            ("hist-held", "org/repo", "held:k", "started", "held run", "w-old", 85.0, 3, None, 75.0, 80.0),
            ("hist-pinned", "org/repo", "pin:b", "queued", "pinned to B", None, None, 0, "host-b", 76.0, 80.0),
        ],
    )
    conn.execute(
        "INSERT INTO task_attachments (task_id, session_id, worktree_id, attached_at, detached_at) "
        "VALUES ('hist-1', 'bridge-old-1', 'wt-old-1', 11.0, 19.0)"
    )
    conn.commit()
    conn.close()

    # Opening with TaskStoreV2 migrates cleanly without rejecting any historical row!
    store = TaskStoreV2(db_path)
    try:
        rows = store.list_tasks(repo="org/repo")
        assert [r.id for r in rows] == [
            "hist-1",
            "hist-2",
            "hist-3",
            "hist-4",
            "hist-held",
            "hist-pinned",
        ]
        # Legacy target_machine placement pin was preserved separately from Bridge target
        # so host-a cannot steal host-b's task while host-b (case-insensitively) can claim it!
        pinned_row = store.get_task("hist-pinned")
        assert pinned_row is not None
        assert pinned_row.target_machine == "host-b"
        assert pinned_row.target is None
        assert (
            store.claim_next(
                "sup-a", repo="org/repo", target="task-worker", machine="host-a", now=88.0
            )
            is None
        )
        claimed_pinned = store.claim_next(
            "sup-b", repo="org/repo", target="task-worker", machine="HOST-B", now=88.0
        )
        assert claimed_pinned is not None and claimed_pinned.id == "hist-pinned"
        assert claimed_pinned.target == "task-worker"
        assert claimed_pinned.target_machine == "host-b"
        held = store.get_task("hist-held")
        assert held is not None and held.lease_until == 85.0 and held.attempt == 3
        # Backfilled legacy lease expires cleanly!
        assert store.release_expired_leases(now=90.0) == ["hist-held"]

        atts = store.list_attachments("hist-1")
        assert len(atts) == 1
        assert atts[0].bridge_session_id == "bridge-old-1"
        assert atts[0].worktree_id == "wt-old-1"

        # Writing a NEW attachment on the upgraded legacy DB satisfies legacy session_id NOT NULL!
        new_att = store.attach_session("hist-held", bridge_session_id="bridge-new-1", worktree_id="wt-new-1", now=91.0)
        assert new_att.bridge_session_id == "bridge-new-1"

        # New recurring task reusing the historical dedup_key succeeds cleanly.
        fresh = store.create_task(
            repo="org/repo",
            prompt="run 5",
            dedup_key="recurring:k",
            now=92.0,
        )
        assert fresh.created is True
        assert len(store.list_tasks(repo="org/repo")) == 7

        # While run 5 is active, another run with the same key deduplicates onto run 5.
        dup = store.create_task(
            repo="org/repo",
            prompt="run 5 dup",
            dedup_key="recurring:k",
            now=95.0,
        )
        assert dup.created is False
        assert dup.task.id == fresh.task.id

        # Claiming, yielding, and completing on a legacy NOT NULL not_before DB all succeed!
        claimed_legacy = store.claim_next("w-new", now=96.0)
        assert claimed_legacy is not None and claimed_legacy.id == "hist-held"
        yielded_legacy = store.yield_task("hist-held", "w-new", now=97.0)
        assert yielded_legacy.status is TaskStatusV2.QUEUED and yielded_legacy.not_before is None
        reclaimed_legacy = store.claim_next("w-new", now=98.0)
        assert reclaimed_legacy is not None and reclaimed_legacy.id == "hist-held"
        done_legacy = store.complete_task("hist-held", worker="w-new", now=99.0)
        assert done_legacy.status is TaskStatusV2.COMPLETED
    finally:
        store.close()


def test_leases_inbox_and_idempotent_attachments(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "dispatch.db")
    try:
        t = store.create_task(repo="org/repo", prompt="work", now=100.0).task
        claimed = store.claim_next("w1", lease_seconds=30.0, now=100.0)
        assert claimed is not None and claimed.attempt == 1
        store.start_task(t.id, "w1", now=105.0)

        # Wrong worker cannot renew or submit.
        with pytest.raises(LeaseOwnershipError):
            store.renew_lease(t.id, "w2", now=110.0)

        # Inbox messages enforce current ownership and atomically consume once.
        store.post_inbox(t.id, body="steer 1", sender="op", now=106.0)
        store.post_inbox(t.id, body="steer 2", sender="op", now=107.0)
        with pytest.raises(LeaseOwnershipError):
            store.take_inbox(t.id, "w2", now=107.5)
        taken = store.take_inbox(t.id, "w1", now=108.0)
        assert [m.body for m in taken] == ["steer 1", "steer 2"]
        assert store.take_inbox(t.id, "w1", now=109.0) == []

        # Attaching the same (bridge_session_id, worktree_id) is idempotent.
        a1 = store.attach_session(t.id, bridge_session_id="b-1", worktree_id="wt-1", now=110.0)
        a2 = store.attach_session(t.id, bridge_session_id="b-1", worktree_id="wt-1", now=111.0)
        assert a1.id == a2.id
        # Replacing detaches prior attachment and creates a new row.
        a3 = store.attach_session(t.id, bridge_session_id="b-2", worktree_id="wt-1", now=112.0)
        assert a3.id != a1.id
        assert len(store.list_attachments(t.id)) == 2

        # Expired lease returns task to queued so another worker can claim attempt 2.
        released = store.release_expired_leases(now=200.0)
        assert released == [t.id]
        claimed2 = store.claim_next("w2", lease_seconds=30.0, now=201.0)
        assert claimed2 is not None and claimed2.attempt == 2 and claimed2.owner == "w2"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# SupervisorV2 tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeKeyedBridge:
    sessions_by_key: dict[str, BridgeSessionRef] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    ensure_calls: list[str] = field(default_factory=list)
    stop_calls: list[tuple[str, str]] = field(default_factory=list)
    probe_error: Exception | None = None

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        self.ensure_calls.append(dedup_key)
        existing = self.sessions_by_key.get(dedup_key)
        if existing is not None:
            return existing
        ref = BridgeSessionRef(
            session_id=f"bridge-{len(self.sessions_by_key) + 1}",
            worktree_id=worktree_id,
        )
        self.sessions_by_key[dedup_key] = ref
        self.states[ref.session_id] = "running"
        return ref

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        if self.probe_error is not None:
            raise self.probe_error
        st = self.states.get(bridge_session_id)
        if st is None:
            return None
        return BridgeSessionStatus(session_id=bridge_session_id, state=st)

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.stop_calls.append((bridge_session_id, dedup_key))
        self.states[bridge_session_id] = "stopped"

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        ref = self.sessions_by_key.get(dedup_key)
        if ref is None:
            return True
        self.stop_calls.append((ref.session_id, stop_dedup_key))
        self.states[ref.session_id] = "stopped"
        return True


@dataclass
class _FakeWorkspaceAuthority:
    allocated: dict[str, str] = field(default_factory=dict)
    allow_release: bool = True
    release_calls: list[tuple[str, str]] = field(default_factory=list)

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        existing = self.allocated.get(dedup_key)
        if existing is not None:
            return existing
        wt = f"wt-{len(self.allocated) + 1}"
        self.allocated[dedup_key] = wt
        return wt

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
        self.release_calls.append((worktree_id, task_id))
        return self.allow_release

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
        wt = self.allocated.get(dedup_key)
        if wt is None:
            return True
        self.release_calls.append((wt, task_id))
        return self.allow_release


def test_supervisor_v2_dispatches_keyed_reconciles_and_delegates_cleanup(tmp_path: Path) -> None:
    store = TaskStoreV2(tmp_path / "dispatch.db")
    bridge = _FakeKeyedBridge()
    workspaces = _FakeWorkspaceAuthority()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-1",
        repo="org/repo",
        max_concurrent=1,
        lease_seconds=60.0,
    )
    try:
        t1 = store.create_task(repo="org/repo", prompt="fix bug 1", dedup_key="bug:1", now=10.0).task
        t2 = store.create_task(repo="org/repo", prompt="fix bug 2", dedup_key="bug:2", now=11.0).task

        # Cycle 1 dispatches only t1 (max_concurrent=1) with stable attempt dedup_key.
        r1 = sup.run_cycle(now=20.0)
        assert r1.dispatched == [t1.id]
        t1_started = store.get_task(t1.id)
        assert t1_started is not None and t1_started.status is TaskStatusV2.STARTED
        assert bridge.ensure_calls == [session_dedup_key_for(t1_started)]
        att = store.active_attachment(t1.id)
        assert att is not None and att.bridge_session_id == "bridge-1" and att.worktree_id == "wt-1"

        # Transient bridge probe failure does NOT kill or requeue t1.
        bridge.probe_error = RuntimeError("bridge restarting")
        r_err = sup.run_cycle(now=30.0)
        assert r_err.requeued_lost_sessions == []
        assert len(r_err.errors) == 1
        bridge.probe_error = None

        # Disconnected (reconnecting) bridge session is still treated as live and renews lease!
        bridge.states["bridge-1"] = "disconnected"
        r_reconn = sup.run_cycle(now=40.0)
        assert r_reconn.requeued_lost_sessions == []
        t1_renewed = store.get_task(t1.id)
        assert t1_renewed is not None and t1_renewed.lease_until == 100.0

        # If bridge confirms session stopped/gone, supervisor requeues t1 cleanly.
        bridge.states["bridge-1"] = "stopped"
        r_gone = sup.run_cycle(now=50.0)
        assert r_gone.requeued_lost_sessions == [t1.id]
        # Same cycle (capacity freed) immediately dispatches t2 (oldest queued now or t1).
        assert len(r_gone.dispatched) == 1

        # Complete whichever task is active; workspace authority initially declines release.
        active_id = r_gone.dispatched[0]
        other_id = t2.id if active_id == t1.id else t1.id
        store.complete_task(active_id, worker="sup-1", result={"done": True}, now=60.0)
        workspaces.allow_release = False
        r_declined = sup.run_cycle(now=65.0)
        # Attachment stays active because workspace authority declined cleanup.
        assert store.active_attachment(active_id) is not None
        assert r_declined.cleaned_attachments == []

        # Once workspace authority allows release, cleanup finishes and detaches cleanly.
        workspaces.allow_release = True
        r_clean = sup.run_cycle(now=70.0)
        assert active_id in r_clean.cleaned_attachments
        assert store.active_attachment(active_id) is None
        # And the remaining queued task gets dispatched.
        assert store.get_task(other_id) is not None
    finally:
        store.close()


def test_supervisor_v2_lease_expiry_adoption_verified_submit_takeover_timeout_and_backoff(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "dispatch.db")
    bridge = _FakeKeyedBridge()
    workspaces = _FakeWorkspaceAuthority()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-1",
        repo="org/repo",
        max_concurrent=2,
        lease_seconds=30.0,
    )
    try:
        # 1. Cycle gap beyond lease expiry adopts live session without duplicating!
        t_live = store.create_task(
            repo="org/repo",
            prompt="long task",
            dedup_key="live:1",
            require_verification=True,
            now=10.0,
        ).task
        sup.run_cycle(now=10.0)
        assert len(bridge.ensure_calls) == 1
        # Jump well past lease_until (10 + 30 = 40 -> now = 200): session still running -> adopted!
        r_adopt = sup.run_cycle(now=200.0)
        assert r_adopt.expired_leases == []
        assert len(bridge.ensure_calls) == 1
        adopted_task = store.get_task(t_live.id)
        assert adopted_task is not None and adopted_task.lease_until == 230.0

        # 2. Verified SUBMITTED retains workspace & attachment until COMPLETED!
        store.submit_task(t_live.id, "sup-1", result={"pr": 1}, now=210.0)
        workspaces.release_calls.clear()
        sup.run_cycle(now=215.0)
        assert workspaces.release_calls == []
        assert store.active_attachment(t_live.id) is not None
        # Once confirmed COMPLETED, workspace releases and attachment detaches.
        store.complete_task(t_live.id, now=220.0)
        sup.run_cycle(now=225.0)
        assert len(workspaces.release_calls) == 1
        assert store.active_attachment(t_live.id) is None

        # 3. Uncertain ensure_session timeout preserves pending_dedup_key + pending_worktree_id
        # so retry converges on ONE remote session & ONE workspace, and failing task doesn't starve next!
        t_flaky = store.create_task(repo="org/repo", prompt="flaky", dedup_key="flaky:1", now=300.0).task
        t_ok = store.create_task(repo="org/repo", prompt="healthy", dedup_key="ok:1", now=301.0).task
        flaky_created = False
        orig_ensure = bridge.ensure_session

        def timeout_after_remote_create(**kw: object) -> BridgeSessionRef:
            nonlocal flaky_created
            ref = orig_ensure(**kw)  # type: ignore[arg-type]
            if kw.get("task_id") == t_flaky.id and not flaky_created:
                flaky_created = True
                raise TimeoutError("response timed out after remote create")
            return ref

        bridge.ensure_session = timeout_after_remote_create  # type: ignore[method-assign]
        r_mixed = sup.run_cycle(now=310.0)
        # Healthy t_ok STILL dispatched in the same cycle despite t_flaky failing (no starvation)!
        assert r_mixed.dispatched == [t_ok.id]
        flaky_after_fail = store.get_task(t_flaky.id)
        assert flaky_after_fail is not None
        assert flaky_after_fail.pending_dedup_key is not None
        assert flaky_after_fail.pending_worktree_id is not None
        saved_key = flaky_after_fail.pending_dedup_key
        saved_wt = flaky_after_fail.pending_worktree_id
        # Before backoff expires, t_flaky is not retried.
        assert sup.run_cycle(now=315.0).dispatched == []
        # After backoff expires, t_flaky reuses exact saved_key & saved_wt -> converges on same session!
        r_retry = sup.run_cycle(now=340.0)
        assert r_retry.dispatched == [t_flaky.id]
        assert bridge.ensure_calls.count(saved_key) == 2
        att_flaky = store.active_attachment(t_flaky.id)
        assert att_flaky is not None and att_flaky.worktree_id == saved_wt

        # 4. Stale delayed launch cannot overwrite successor's attachment!
        with pytest.raises(LeaseOwnershipError):
            store.bind_attachment_and_start(
                t_ok.id,
                "stale-sup",
                expected_attempt=1,
                bridge_session_id="stale-bridge",
                worktree_id="stale-wt",
                now=350.0,
            )
        assert store.active_attachment(t_ok.id) is not None
        assert store.active_attachment(t_ok.id).bridge_session_id != "stale-bridge"  # type: ignore[union-attr]

        # 5. Dead session retains deferred cleanup obligation for old workspace until authority accepts.
        old_wt = att_flaky.worktree_id
        assert old_wt is not None
        bridge.states[att_flaky.bridge_session_id] = "stopped"
        workspaces.allow_release = False
        sup.run_cycle(now=360.0)
        assert any(wt == old_wt for wt, _tid in store.list_workspace_cleanups())
        workspaces.allow_release = True
        sup.run_cycle(now=370.0)
        assert all(wt != old_wt for wt, _tid in store.list_workspace_cleanups())
    finally:
        store.close()


def test_supervisor_v2_abandon_after_timeout_scoping_takeover_race_and_no_workspace_authority(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "dispatch.db")
    try:
        # 1. Abandoning a task between ensure_session timeout and retry stops the orphaned worker.
        bridge1 = _FakeKeyedBridge()
        ws1 = _FakeWorkspaceAuthority()
        sup1 = SupervisorV2(
            store=store,
            bridge=bridge1,
            workspaces=ws1,
            supervisor_id="sup-a",
            repo="org/repo-a",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        t_ab = store.create_task(repo="org/repo-a", prompt="timeout-then-abandon", now=10.0).task
        orig_ensure = bridge1.ensure_session

        def timeout_once(**kw: object) -> BridgeSessionRef:
            orig_ensure(**kw)  # type: ignore[arg-type]
            raise TimeoutError("lost response after remote create")

        bridge1.ensure_session = timeout_once  # type: ignore[method-assign]
        sup1.run_cycle(now=10.0)
        created_sid = next(iter(bridge1.states))
        assert bridge1.states[created_sid] == "running"
        bridge1.ensure_session = orig_ensure  # type: ignore[method-assign]

        # Abandon while queued (still holding pending_dedup_key + pending_worktree_id).
        store.abandon_task(t_ab.id, note="cancelled", now=15.0)
        assert len(store.list_session_cleanups(repo="org/repo-a")) == 1
        assert len(store.list_workspace_cleanups(repo="org/repo-a")) == 1
        sup1.run_cycle(now=20.0)
        assert bridge1.states[created_sid] == "stopped"
        assert store.list_session_cleanups(repo="org/repo-a") == []
        assert store.list_workspace_cleanups(repo="org/repo-a") == []

        # 2. Scoped supervisors for repo A and repo B never adopt/expire/clean each other's work.
        bridge_b = _FakeKeyedBridge()
        ws_b = _FakeWorkspaceAuthority()
        sup_b = SupervisorV2(
            store=store,
            bridge=bridge_b,
            workspaces=ws_b,
            supervisor_id="sup-b",
            repo="org/repo-b",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        t_b = store.create_task(repo="org/repo-b", prompt="repo b work", now=30.0).task
        sup_b.run_cycle(now=30.0)
        b_before = store.get_task(t_b.id)
        assert b_before is not None and b_before.owner == "sup-b" and b_before.lease_until == 60.0
        # Advance past t_b's lease expiry; running sup1 (repo-a) must NOT adopt or expire t_b!
        r_a = sup1.run_cycle(now=100.0)
        assert r_a.expired_leases == []
        b_after_a = store.get_task(t_b.id)
        assert b_after_a is not None and b_after_a.owner == "sup-b" and b_after_a.lease_until == 60.0
        # Running sup_b DOES adopt/renew its own expired live task.
        sup_b.run_cycle(now=100.0)
        b_after_b = store.get_task(t_b.id)
        assert b_after_b is not None and b_after_b.owner == "sup-b" and b_after_b.lease_until == 130.0

        # 3. Delayed status probe returning gone after another supervisor replaced the attempt
        # must NOT detach or requeue the successor's live attempt.
        t_race = store.create_task(repo="org/repo-a", prompt="race", now=200.0).task
        sup1.run_cycle(now=200.0)
        att1 = store.active_attachment(t_race.id)
        assert att1 is not None

        sup_a2 = SupervisorV2(
            store=store,
            bridge=bridge1,
            workspaces=ws1,
            supervisor_id="sup-a2",
            repo="org/repo-a",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        takeover_done = False
        orig_probe = bridge1.get_session_status

        def delayed_probe_with_takeover(bridge_session_id: str) -> BridgeSessionStatus | None:
            nonlocal takeover_done
            if bridge_session_id == att1.bridge_session_id and not takeover_done:
                takeover_done = True
                # While sup1's probe is in flight, sup_a2 replaces expired attempt 1 with attempt 2!
                store.reconcile_lost_attachment(
                    t_race.id,
                    supervisor_id="sup-a2",
                    expected_attachment_id=att1.id,
                    expected_bridge_session_id=att1.bridge_session_id,
                    expected_attempt=1,
                    expected_owner="sup-a",
                    now=250.0,
                )
                sup_a2.run_cycle(now=251.0)
                return None  # Old probe finally returns gone!
            return orig_probe(bridge_session_id)

        bridge1.get_session_status = delayed_probe_with_takeover  # type: ignore[method-assign]
        r_stale = sup1.run_cycle(now=252.0)
        bridge1.get_session_status = orig_probe  # type: ignore[method-assign]
        assert t_race.id not in r_stale.requeued_lost_sessions
        t_race_now = store.get_task(t_race.id)
        assert t_race_now is not None
        assert t_race_now.status is TaskStatusV2.STARTED
        assert t_race_now.attempt == 2
        assert t_race_now.owner == "sup-a2"
        att2 = store.active_attachment(t_race.id)
        assert att2 is not None and att2.id != att1.id

        # 4. Concluded task with workspace when workspaces=None retains attachment until authority runs.
        store.complete_task(t_race.id, worker="sup-a2", now=260.0)
        sup_no_ws = SupervisorV2(
            store=store,
            bridge=bridge1,
            workspaces=None,
            supervisor_id="sup-no-ws",
            repo="org/repo-a",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        r_no_ws = sup_no_ws.run_cycle(now=265.0)
        assert r_no_ws.cleaned_attachments == []
        assert bridge1.states[att2.bridge_session_id] == "stopped"
        assert store.active_attachment(t_race.id) is not None
        # Once a supervisor WITH workspace authority runs, workspace releases and attachment detaches.
        r_with_ws = sup_a2.run_cycle(now=270.0)
        assert t_race.id in r_with_ws.cleaned_attachments
        assert store.active_attachment(t_race.id) is None
    finally:
        store.close()


def test_supervisor_v2_target_pinning_yield_cleanup_verified_pending_submit_and_probe_outage(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "dispatch.db")
    try:
        # 1. Task with target=None pins supervisor A's target atomically on claim so a timeout
        # retry never jumps to supervisor B on a different target!
        bridge_a = _FakeKeyedBridge()
        bridge_b = _FakeKeyedBridge()
        ws_a = _FakeWorkspaceAuthority()
        ws_b = _FakeWorkspaceAuthority()
        sup_a = SupervisorV2(
            store=store,
            bridge=bridge_a,
            workspaces=ws_a,
            supervisor_id="sup-a",
            repo="org/repo",
            target="host-a",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        sup_b = SupervisorV2(
            store=store,
            bridge=bridge_b,
            workspaces=ws_b,
            supervisor_id="sup-b",
            repo="org/repo",
            target="host-b",
            max_concurrent=2,
            lease_seconds=30.0,
        )
        t_pin = store.create_task(repo="org/repo", prompt="pin target", target=None, now=10.0).task
        orig_a = bridge_a.ensure_session

        def timeout_a(**kw: object) -> BridgeSessionRef:
            orig_a(**kw)  # type: ignore[arg-type]
            raise TimeoutError("host-a timeout after create")

        bridge_a.ensure_session = timeout_a  # type: ignore[method-assign]
        sup_a.run_cycle(now=10.0)
        bridge_a.ensure_session = orig_a  # type: ignore[method-assign]
        pinned = store.get_task(t_pin.id)
        assert pinned is not None and pinned.target == "host-a"
        # After backoff expires, supervisor B (host-b) MUST NOT claim the host-a task!
        assert sup_b.run_cycle(now=60.0).dispatched == []
        # Supervisor A (host-a) retries and converges on the same remote session!
        r_retry_a = sup_a.run_cycle(now=60.0)
        assert r_retry_a.dispatched == [t_pin.id]
        assert len(bridge_a.sessions_by_key) == 1
        assert len(bridge_b.sessions_by_key) == 0

        # 2. Yielding an attached STARTED task detaches and records session + workspace cleanups!
        att_before_yield = store.active_attachment(t_pin.id)
        assert att_before_yield is not None
        old_sid = att_before_yield.bridge_session_id
        old_wt = att_before_yield.worktree_id
        assert old_wt is not None
        store.yield_task(t_pin.id, "sup-a", note="retry fresh", now=70.0)
        assert store.active_attachment(t_pin.id) is None
        assert len(store.list_session_cleanups(repo="org/repo", target="host-a")) == 1
        assert len(store.list_workspace_cleanups(repo="org/repo", target="host-a")) == 1
        sup_a.run_cycle(now=75.0)
        assert bridge_a.states[old_sid] == "stopped"
        assert (old_wt, t_pin.id) in ws_a.release_calls
        assert store.list_session_cleanups(repo="org/repo", target="host-a") == []
        assert store.list_workspace_cleanups(repo="org/repo", target="host-a") == []
        att_after_yield = store.active_attachment(t_pin.id)
        assert att_after_yield is not None and att_after_yield.bridge_session_id != old_sid

        # 3. Verified task submitted BEFORE attachment binding retains pending_worktree_id until
        # completion or abandonment!
        t_ver = store.create_task(
            repo="org/repo",
            prompt="fast verified submit",
            target="host-b",
            require_verification=True,
            now=100.0,
        ).task
        claimed_v = store.claim_next("sup-b", repo="org/repo", target="host-b", now=100.0)
        assert claimed_v is not None
        store.record_pending_workspace(
            t_ver.id, "sup-b", expected_attempt=claimed_v.attempt, worktree_id="wt-ver-1", now=101.0
        )
        store.submit_task(t_ver.id, "sup-b", result={"pr": 99}, now=102.0)
        assert store.list_workspace_cleanups(repo="org/repo", target="host-b") == []
        v_sub = store.get_task(t_ver.id)
        assert v_sub is not None and v_sub.pending_worktree_id == "wt-ver-1"
        sup_b.run_cycle(now=105.0)
        assert ("wt-ver-1", t_ver.id) not in ws_b.release_calls
        # Once accepted to COMPLETED, pending_worktree_id is enqueued and released!
        store.complete_task(t_ver.id, now=110.0)
        assert any(wt == "wt-ver-1" for wt, _tid in store.list_workspace_cleanups(repo="org/repo", target="host-b"))
        sup_b.run_cycle(now=115.0)
        assert ("wt-ver-1", t_ver.id) in ws_b.release_calls

        # 4. Probe outage spanning lease expiry MUST NOT requeue/duplicate an attached task!
        att_live = store.active_attachment(t_pin.id)
        assert att_live is not None
        bridge_a.probe_error = RuntimeError("bridge temporarily unreachable")
        # Jump well past lease_until (75 + 30 = 105 -> now = 200):
        r_outage = sup_a.run_cycle(now=200.0)
        assert r_outage.expired_leases == []
        assert r_outage.dispatched == []
        assert store.active_attachment(t_pin.id) == att_live
        t_pin_outage = store.get_task(t_pin.id)
        assert t_pin_outage is not None and t_pin_outage.status is TaskStatusV2.STARTED
        # Once outage resolves, supervisor adopts/renews the surviving session cleanly!
        bridge_a.probe_error = None
        r_recovered = sup_a.run_cycle(now=210.0)
        assert r_recovered.expired_leases == []
        t_pin_ok = store.get_task(t_pin.id)
        assert t_pin_ok is not None and t_pin_ok.lease_until == 240.0
        assert store.active_attachment(t_pin.id) == att_live
    finally:
        store.close()


def test_round4_concurrent_migration_prebinding_yield_max_concurrent_and_abandon_during_alloc(
    tmp_path: Path,
) -> None:
    import concurrent.futures

    # 1. Simultaneous opens against a legacy upgrade fixture never race on ALTER TABLE.
    mig_db = tmp_path / "concurrent-legacy.db"
    raw_conn = sqlite3.connect(str(mig_db))
    raw_conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT, status TEXT, prompt TEXT, target_machine TEXT)"
    )
    raw_conn.execute(
        "INSERT INTO tasks (id, repo, status, prompt, target_machine) "
        "VALUES ('t-leg', 'org/repo', 'queued', 'work', 'host-z')"
    )
    raw_conn.commit()
    raw_conn.close()

    def _open_and_read() -> str | None:
        s = TaskStoreV2(mig_db)
        try:
            t = s.get_task("t-leg")
            return t.target_machine if t is not None else None
        finally:
            s.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _open_and_read(), range(4)))
    assert results == ["host-z", "host-z", "host-z", "host-z"]

    store = TaskStoreV2(tmp_path / "dispatch-r4.db")
    try:
        # 2. Pre-binding yield_task(..., preserve_pending=False) preserves cleanup obligations
        # for pending_dedup_key and pending_worktree_id before clearing them!
        bridge = _FakeKeyedBridge()
        ws = _FakeWorkspaceAuthority()
        t_pre = store.create_task(repo="org/repo", prompt="pre-binding yield", now=10.0).task
        c_pre = store.claim_next("sup-1", repo="org/repo", now=10.0)
        assert c_pre is not None and c_pre.pending_dedup_key is not None
        pre_dk = c_pre.pending_dedup_key
        store.record_pending_workspace(
            t_pre.id, "sup-1", expected_attempt=c_pre.attempt, worktree_id="wt-pre-1", now=11.0
        )
        ref_pre = bridge.ensure_session(
            dedup_key=pre_dk, target=None, worktree_id="wt-pre-1", prompt="pre-binding yield", task_id=t_pre.id
        )
        store.yield_task(t_pre.id, "sup-1", preserve_pending=False, now=12.0)
        assert any(dk == pre_dk for dk, _tid, _sid in store.list_session_cleanups())
        assert any(wt == "wt-pre-1" for wt, _tid in store.list_workspace_cleanups())
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            workspaces=ws,
            supervisor_id="sup-1",
            repo="org/repo",
            max_concurrent=1,
            lease_seconds=30.0,
        )
        sup.run_cycle(now=15.0)
        assert bridge.states[ref_pre.session_id] == "stopped"
        assert ("wt-pre-1", t_pre.id) in ws.release_calls
        # Clean up t_pre so queue is empty for next subtests.
        store.complete_task(t_pre.id, worker="sup-1", now=16.0)
        sup.run_cycle(now=17.0)

        # 3. With max_concurrent=1, timeout-after-create in ensure_session holds the concurrency slot
        # (next task does NOT launch!), whereas retry after backoff still succeeds within its slot!
        t_to = store.create_task(repo="org/repo", prompt="timeout-1", now=100.0).task
        t_next = store.create_task(repo="org/repo", prompt="next-2", now=101.0).task
        orig_ensure = bridge.ensure_session
        timed_out_once = False

        def fail_once_after_create(**kw: object) -> BridgeSessionRef:
            nonlocal timed_out_once
            ref = orig_ensure(**kw)  # type: ignore[arg-type]
            if kw.get("task_id") == t_to.id and not timed_out_once:
                timed_out_once = True
                raise TimeoutError("lost response after remote create")
            return ref

        bridge.ensure_session = fail_once_after_create  # type: ignore[method-assign]
        r_to = sup.run_cycle(now=100.0)
        # Neither t_to nor t_next dispatched because t_to's unresolved launch holds the 1 slot!
        assert r_to.dispatched == []
        # Even on a subsequent cycle before backoff expires, t_next STILL does not exceed max_concurrent=1!
        assert sup.run_cycle(now=105.0).dispatched == []
        # Once backoff expires, t_to retries within its own slot and converges!
        r_retry = sup.run_cycle(now=130.0)
        assert r_retry.dispatched == [t_to.id]
        bridge.ensure_session = orig_ensure  # type: ignore[method-assign]
        store.complete_task(t_to.id, worker="sup-1", now=135.0)
        sup.run_cycle(now=136.0)
        # Clean up t_next as well.
        store.complete_task(t_next.id, worker="sup-1", now=137.0)
        sup.run_cycle(now=138.0)

        # 4. Abandoning a task DURING ensure_workspace() retains the rejected allocation for cleanup!
        t_ab = store.create_task(repo="org/repo", prompt="abandon-during-alloc", now=200.0).task
        orig_alloc = ws.ensure_workspace

        def alloc_while_abandoned(*, repo: str, task_id: str, dedup_key: str) -> str:
            wt = orig_alloc(repo=repo, task_id=task_id, dedup_key=dedup_key)
            if task_id == t_ab.id:
                store.abandon_task(t_ab.id, note="cancelled-mid-alloc", now=200.5)
            return wt

        ws.ensure_workspace = alloc_while_abandoned  # type: ignore[method-assign]
        sup.run_cycle(now=200.0)
        ws.ensure_workspace = orig_alloc  # type: ignore[method-assign]
        cleanups = store.list_workspace_cleanups(repo="org/repo")
        assert len(cleanups) == 1 and cleanups[0][1] == t_ab.id
        orphan_wt = cleanups[0][0]
        sup.run_cycle(now=205.0)
        assert (orphan_wt, t_ab.id) in ws.release_calls
        assert store.list_workspace_cleanups(repo="org/repo") == []
    finally:
        store.close()


def test_round5_reopen_attachment_backfill_execution_key_fence_sql_slots_and_workspace_timeout(
    tmp_path: Path,
) -> None:
    # 1. Upgrade -> legacy writer inserts attachment with session_id only -> reopen backfills!
    leg_db = tmp_path / "reopen-legacy.db"
    c0 = sqlite3.connect(str(leg_db))
    c0.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT, status TEXT, prompt TEXT)")
    c0.execute(
        "CREATE TABLE task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "task_id TEXT NOT NULL, session_id TEXT NOT NULL, worktree_id TEXT, "
        "attached_at REAL NOT NULL, detached_at REAL)"
    )
    c0.execute("INSERT INTO tasks (id, repo, status, prompt) VALUES ('t1', 'org/repo', 'started', 'w')")
    c0.commit()
    c0.close()
    s1 = TaskStoreV2(leg_db)
    s1.close()
    # Now legacy writer inserts a row setting ONLY session_id (bridge_session_id is NULL).
    c1 = sqlite3.connect(str(leg_db))
    c1.execute(
        "INSERT INTO task_attachments (task_id, session_id, worktree_id, attached_at) "
        "VALUES ('t1', 'legacy-sess-99', 'wt-99', 50.0)"
    )
    c1.commit()
    c1.close()
    s2 = TaskStoreV2(leg_db)
    try:
        att = s2.active_attachment("t1")
        assert att is not None and att.bridge_session_id == "legacy-sess-99"
    finally:
        s2.close()

    store = TaskStoreV2(tmp_path / "dispatch-r5.db")
    try:
        # 2. Same-supervisor replacement: attempt 1's stale execution_key is rejected on submit/complete,
        # while attempt 2's execution_key succeeds!
        bridge = _FakeKeyedBridge()
        ws = _FakeWorkspaceAuthority()
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            workspaces=ws,
            supervisor_id="sup-1",
            repo="org/repo",
            target="host-a",
            max_concurrent=1,
            lease_seconds=30.0,
        )
        t = store.create_task(repo="org/repo", prompt="work", target="host-a", now=10.0).task
        sup.run_cycle(now=10.0)
        t_a1 = store.get_task(t.id)
        assert t_a1 is not None and t_a1.execution_key is not None
        exec_1 = t_a1.execution_key
        # Yield attempt 1 and dispatch attempt 2 under the SAME supervisor!
        store.yield_task(t.id, "sup-1", now=15.0)
        sup.run_cycle(now=20.0)
        t_a2 = store.get_task(t.id)
        assert t_a2 is not None and t_a2.execution_key is not None and t_a2.execution_key != exec_1
        exec_2 = t_a2.execution_key
        # Stale worker from attempt 1 cannot overwrite attempt 2's result!
        with pytest.raises(LeaseOwnershipError):
            store.submit_task(
                t.id, "sup-1", result={"stale": True}, expected_execution_key=exec_1, now=25.0
            )
        assert store.get_task(t.id).status is TaskStatusV2.STARTED  # type: ignore[union-attr]
        # Current worker from attempt 2 succeeds cleanly!
        done = store.submit_task(
            t.id, "sup-1", result={"ok": True}, expected_execution_key=exec_2, now=26.0
        )
        assert done.status is TaskStatusV2.SUBMITTED
        sup.run_cycle(now=27.0)

        # 3. Exact scoped SQL slot count: 1,005 older host-B tasks MUST NOT hide host-A's timed-out launch!
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            store._conn.executemany(
                "INSERT INTO tasks (id, repo, status, prompt, target, created_at, updated_at) "
                "VALUES (?, 'org/repo', 'queued', 'host-b', 'host-b', ?, ?)",
                [(f"b-{i:04d}", 100.0 + i * 0.001, 100.0) for i in range(1005)],
            )
            store._conn.execute("COMMIT")
        t_a_to = store.create_task(repo="org/repo", prompt="a-timeout", target="host-a", now=200.0).task
        t_a_2 = store.create_task(repo="org/repo", prompt="a-second", target="host-a", now=201.0).task
        orig_ensure = bridge.ensure_session

        def timeout_a_once(**kw: object) -> BridgeSessionRef:
            orig_ensure(**kw)  # type: ignore[arg-type]
            if kw.get("task_id") == t_a_to.id:
                raise TimeoutError("host-a lost response")
            return orig_ensure(**kw)  # type: ignore[arg-type]

        bridge.ensure_session = timeout_a_once  # type: ignore[method-assign]
        sup.run_cycle(now=200.0)
        bridge.ensure_session = orig_ensure  # type: ignore[method-assign]
        # Exact SQL count sees the 1 pending launch despite 1,005 older host-B tasks!
        assert store.count_active_slots(owner="sup-1", repo="org/repo", target="host-a") == 1
        assert sup.run_cycle(now=205.0).dispatched == []
        # Abandon t_a_to and t_a_2 cleanly to reset queue for test 4.
        store.abandon_task(t_a_to.id, now=206.0)
        store.abandon_task(t_a_2.id, now=206.0)
        sup.run_cycle(now=207.0)

        # 4. ensure_workspace() allocates remotely then times out -> preserves dedup_key for retry
        # AND supports keyed cleanup on abandonment!
        t_ws = store.create_task(repo="org/repo", prompt="ws-timeout", target="host-a", now=300.0).task
        orig_ws = ws.ensure_workspace
        ws_timed_out = False

        def timeout_ws_once(*, repo: str, task_id: str, dedup_key: str) -> str:
            nonlocal ws_timed_out
            wt = orig_ws(repo=repo, task_id=task_id, dedup_key=dedup_key)
            if task_id == t_ws.id and not ws_timed_out:
                ws_timed_out = True
                raise TimeoutError("workspace create response lost")
            return wt

        ws.ensure_workspace = timeout_ws_once  # type: ignore[method-assign]
        sup.run_cycle(now=300.0)
        ws.ensure_workspace = orig_ws  # type: ignore[method-assign]
        t_ws_after = store.get_task(t_ws.id)
        assert t_ws_after is not None and t_ws_after.pending_dedup_key is not None
        saved_ws_key = t_ws_after.pending_dedup_key
        allocated_wt = ws.allocated[saved_ws_key]
        # Abandon before retry -> keyed workspace cleanup releases allocated_wt!
        store.abandon_task(t_ws.id, now=305.0)
        assert any(dk == saved_ws_key for dk, _tid in store.list_workspace_key_cleanups(repo="org/repo", target="host-a"))
        sup.run_cycle(now=310.0)
        assert (allocated_wt, t_ws.id) in ws.release_calls
        assert store.list_workspace_key_cleanups(repo="org/repo", target="host-a") == []
    finally:
        store.close()


def test_round6_upgraded_db_sidecar_permissions_and_conditional_failure_yield(
    tmp_path: Path,
) -> None:
    import os

    # 1. Existing 0644 database + sidecars are restricted to 0600 before/after WAL init!
    db_path = tmp_path / "upgraded-perms.db"
    raw = sqlite3.connect(str(db_path))
    raw.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT, status TEXT, prompt TEXT)")
    raw.commit()
    raw.close()
    if sys.platform != "win32":
        os.chmod(db_path, 0o644)
        for suffix in ("-wal", "-shm"):
            sc = Path(f"{db_path}{suffix}")
            sc.write_bytes(b"")
            os.chmod(sc, 0o644)

    store = TaskStoreV2(db_path)
    try:
        store.create_task(repo="org/repo", prompt="secret prompt", now=1.0)
        if sys.platform != "win32":
            for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                if p.exists():
                    assert (p.stat().st_mode & 0o077) == 0

        # 2a. Delayed launch failure after task conclusion does NOT abort the cycle or mutate status!
        bridge = _FakeKeyedBridge()
        ws = _FakeWorkspaceAuthority()
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            workspaces=ws,
            supervisor_id="sup-1",
            repo="org/repo",
            max_concurrent=4,
            lease_seconds=30.0,
        )
        t_concl = store.create_task(repo="org/repo", prompt="conclude-mid-launch", now=10.0).task
        t_follow = store.create_task(repo="org/repo", prompt="healthy-follow", now=11.0).task
        orig_ensure = bridge.ensure_session

        def conclude_then_fail(**kw: object) -> BridgeSessionRef:
            if kw.get("task_id") == t_concl.id:
                store.abandon_task(t_concl.id, note="cancelled-during-launch", now=10.5)
                raise TimeoutError("launch failed after abandon")
            return orig_ensure(**kw)  # type: ignore[arg-type]

        bridge.ensure_session = conclude_then_fail  # type: ignore[method-assign]
        r_concl = sup.run_cycle(now=10.0)
        bridge.ensure_session = orig_ensure  # type: ignore[method-assign]
        # Cycle did NOT crash; t_concl stayed ABANDONED and t_follow still dispatched!
        assert store.get_task(t_concl.id).status is TaskStatusV2.ABANDONED  # type: ignore[union-attr]
        assert t_follow.id in r_concl.dispatched

        # 2b. Delayed failure after same-supervisor replacement attempt 2 leaves attempt 2 untouched!
        t_repl = store.create_task(repo="org/repo", prompt="replace-mid-launch", now=20.0).task
        replaced = False

        def replace_then_fail(**kw: object) -> BridgeSessionRef:
            nonlocal replaced
            if kw.get("task_id") == t_repl.id and not replaced:
                replaced = True
                # Simulate attempt 1 expiring and same supervisor starting attempt 2!
                store.yield_task(t_repl.id, "sup-1", preserve_pending=False, now=20.5)
                c2 = store.claim_next("sup-1", repo="org/repo", now=20.6)
                assert c2 is not None and c2.attempt == 2
                store.bind_attachment_and_start(
                    t_repl.id,
                    "sup-1",
                    expected_attempt=2,
                    bridge_session_id="bridge-attempt-2",
                    worktree_id="wt-attempt-2",
                    now=20.7,
                )
                raise TimeoutError("attempt 1 timed out after attempt 2 started")
            return orig_ensure(**kw)  # type: ignore[arg-type]

        bridge.ensure_session = replace_then_fail  # type: ignore[method-assign]
        sup.run_cycle(now=20.0)
        bridge.ensure_session = orig_ensure  # type: ignore[method-assign]
        t_repl_now = store.get_task(t_repl.id)
        assert t_repl_now is not None
        assert t_repl_now.status is TaskStatusV2.STARTED
        assert t_repl_now.attempt == 2
        att = store.active_attachment(t_repl.id)
        assert att is not None and att.bridge_session_id == "bridge-attempt-2"
    finally:
        store.close()


def test_round7_workspace_only_failure_slot_and_reclaim_yield_keyed_cleanup(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "dispatch-r7.db")
    try:
        bridge = _FakeKeyedBridge()
        ws = _FakeWorkspaceAuthority()
        sup = SupervisorV2(
            store=store,
            bridge=bridge,
            workspaces=ws,
            supervisor_id="sup-1",
            repo="org/repo",
            target="host-a",
            max_concurrent=1,
            lease_seconds=30.0,
        )

        # 1. With max_concurrent=1, a workspace-only allocation failure preserves its
        # pending_dedup_key for idempotent retry WITHOUT holding a concurrency slot,
        # so healthy work still dispatches on the same and subsequent cycles!
        t_bad = store.create_task(repo="org/repo", prompt="failing-alloc", target="host-a", now=10.0).task
        t_good = store.create_task(repo="org/repo", prompt="healthy-task", target="host-a", now=11.0).task
        orig_ws = ws.ensure_workspace

        def fail_bad_workspace(*, repo: str, task_id: str, dedup_key: str) -> str:
            if task_id == t_bad.id:
                raise RuntimeError("workspace backend error")
            return orig_ws(repo=repo, task_id=task_id, dedup_key=dedup_key)

        ws.ensure_workspace = fail_bad_workspace  # type: ignore[method-assign]
        r1 = sup.run_cycle(now=10.0)
        assert t_good.id in r1.dispatched
        t_bad_after = store.get_task(t_bad.id)
        assert t_bad_after is not None
        assert t_bad_after.status is TaskStatusV2.QUEUED
        assert t_bad_after.pending_dedup_key is not None
        assert t_bad_after.pending_launch_attempted is False
        # Only t_good occupies the slot (1, not 2)!
        assert store.count_active_slots(owner="sup-1", repo="org/repo", target="host-a") == 1
        # Complete t_good and confirm another healthy task dispatches while t_bad is in backoff!
        store.complete_task(t_good.id, worker="sup-1", now=12.0)
        sup.run_cycle(now=13.0)
        assert store.count_active_slots(owner="sup-1", repo="org/repo", target="host-a") == 0
        t_good2 = store.create_task(repo="org/repo", prompt="healthy-2", target="host-a", now=14.0).task
        r2 = sup.run_cycle(now=14.0)
        assert r2.dispatched == [t_good2.id]
        ws.ensure_workspace = orig_ws  # type: ignore[method-assign]
        store.abandon_task(t_bad.id, now=15.0)
        store.complete_task(t_good2.id, worker="sup-1", now=15.0)
        sup.run_cycle(now=16.0)

        # 2. Workspace allocation timeout -> reclaim -> yield_task(preserve_pending=False)
        # enqueues keyed workspace cleanup when pending_worktree_id is unknown!
        t_to = store.create_task(repo="org/repo", prompt="ws-timeout-yield", target="host-a", now=100.0).task
        timed_out = False

        def timeout_once_after_alloc(*, repo: str, task_id: str, dedup_key: str) -> str:
            nonlocal timed_out
            wt = orig_ws(repo=repo, task_id=task_id, dedup_key=dedup_key)
            if task_id == t_to.id and not timed_out:
                timed_out = True
                raise TimeoutError("lost response after workspace alloc")
            return wt

        ws.ensure_workspace = timeout_once_after_alloc  # type: ignore[method-assign]
        sup.run_cycle(now=100.0)
        ws.ensure_workspace = orig_ws  # type: ignore[method-assign]
        t_requeued = store.get_task(t_to.id)
        assert t_requeued is not None and t_requeued.pending_dedup_key is not None
        assert t_requeued.pending_worktree_id is None
        saved_key = t_requeued.pending_dedup_key
        allocated_wt = ws.allocated[saved_key]
        # Reclaim after backoff, then yield with preserve_pending=False before binding!
        reclaimed = store.claim_next("sup-1", repo="org/repo", target="host-a", now=130.0)
        assert reclaimed is not None and reclaimed.id == t_to.id
        store.yield_task(t_to.id, "sup-1", preserve_pending=False, retry_after=60.0, now=131.0)
        assert any(
            dk == saved_key
            for dk, _tid in store.list_workspace_key_cleanups(repo="org/repo", target="host-a")
        )
        sup.run_cycle(now=135.0)
        assert (allocated_wt, t_to.id) in ws.release_calls
        assert store.list_workspace_key_cleanups(repo="org/repo", target="host-a") == []
    finally:
        store.close()

