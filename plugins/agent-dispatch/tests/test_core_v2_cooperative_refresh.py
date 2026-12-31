"""Acceptance tests for Pass-1 cooperative runtime & guidance refresh (``core_v2``)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2.bridge_sync import (
    conflicting_core_v2_exclusive_holder,
    enqueue_core_v2_inbox_and_wake,
)
from agent_dispatch.core_v2.models import (
    BridgeSessionBusyError,
    LeaseOwnershipError,
    TaskStatusV2,
    TaskStoreError,
)
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import SupervisorV2
from agent_dispatch.core_v2.supervisor_types import BridgeSessionRef, BridgeSessionStatus
from agent_dispatch.core_v2.worktree_adapter import WorktreesWorkspaceAuthority
from agent_dispatch.monitors import CooldownMonitor, MonitorKind, UpdateMonitor, is_resolved
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_writer_epoch import QueueWriterEpoch, advance_writer_epoch


class _FakeRefreshBridge:
    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.quiescent: dict[str, bool] = {}
        self.pending_queues: dict[str, int] = {}
        self.sent_prompts: list[tuple[str, str, str]] = []
        self.park_calls: list[tuple[str, bool]] = []
        self.resume_calls: list[tuple[str, bool]] = []
        self.stop_calls: list[str] = []
        self.park_raise_busy: bool = False
        self.park_leave_stopping: bool = False
        self.session_missing: bool = False

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        _ = (dedup_key, target, prompt)
        sid = f"sid-{task_id}"
        self.states[sid] = "idle"
        self.quiescent[sid] = True
        self.pending_queues[sid] = 0
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        if self.session_missing or bridge_session_id not in self.states:
            return None
        return BridgeSessionStatus(
            session_id=bridge_session_id,
            state=self.states[bridge_session_id],
            pending_queue_count=self.pending_queues.get(bridge_session_id, 0),
            quiescent=self.quiescent.get(bridge_session_id, True),
        )

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        queue: bool = True,
        caller_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        _ = (queue, caller_id)
        self.sent_prompts.append((bridge_session_id, idempotency_key, prompt))
        self.states[bridge_session_id] = "idle"
        return {"session_id": bridge_session_id, "delivery_state": "accepted"}

    def park_session(
        self,
        bridge_session_id: str,
        *,
        dedup_key: str,
        if_quiescent: bool = False,
    ) -> None:
        _ = dedup_key
        self.park_calls.append((bridge_session_id, if_quiescent))
        if self.park_raise_busy:
            raise BridgeSessionBusyError("session busy")
        self.states[bridge_session_id] = "stopping" if self.park_leave_stopping else "stopped"

    def resume_session(
        self,
        bridge_session_id: str,
        *,
        allow_already_active: bool = False,
    ) -> BridgeSessionRef:
        self.resume_calls.append((bridge_session_id, allow_already_active))
        self.states[bridge_session_id] = "idle"
        return BridgeSessionRef(session_id=bridge_session_id, state="idle")

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        _ = dedup_key
        self.stop_calls.append(bridge_session_id)
        self.states[bridge_session_id] = "ended"

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        _ = (dedup_key, stop_dedup_key)
        return True


class _FakeRefreshWorkspaces:
    def __init__(self, sync_result: dict[str, Any] | None = None) -> None:
        self.sync_calls: list[tuple[str, str | None]] = []
        self.sync_result: dict[str, Any] = sync_result or {
            "ok": True,
            "updated": True,
            "reason": "updated",
            "detail": "",
            "paired": True,
        }

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        _ = (repo, dedup_key)
        return f"wt-{task_id}"

    def sync_workspace(self, worktree_id: str, *, repo: str | None = None) -> dict[str, Any]:
        self.sync_calls.append((worktree_id, repo))
        return dict(self.sync_result)

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
        _ = (worktree_id, task_id)
        return True

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
        _ = (dedup_key, task_id)
        return True


def _setup_started_task(
    tmp_path: Path,
    *,
    auto_suspend_on_idle: bool = False,
    max_concurrent: int = 2,
    exclusive_key: str | None = None,
    sync_result: dict[str, Any] | None = None,
) -> tuple[TaskStoreV2, SupervisorV2, _FakeRefreshBridge, _FakeRefreshWorkspaces, str]:
    db_path = tmp_path / "tasks.db"
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    workspaces = _FakeRefreshWorkspaces(sync_result=sync_result)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-refresh",
        repo="owner/repo",
        max_concurrent=max_concurrent,
        auto_suspend_on_idle=auto_suspend_on_idle,
        idle_suspend_grace_seconds=0.0,
    )
    created = store.create_task(
        repo="owner/repo",
        prompt="Do review work",
        exclusive_key=exclusive_key,
        now=1000.0,
    )
    task_id = created.task.id
    rep = sup.run_cycle(now=1001.0)
    assert rep.dispatched == [task_id]
    task = store.get_task(task_id)
    assert task is not None and task.status is TaskStatusV2.STARTED
    return store, sup, bridge, workspaces, task_id


def test_monitor_kind_update_never_resolves_as_cooldown(tmp_path: Path) -> None:
    assert MonitorKind.UPDATE.value == "update"
    assert is_resolved(UpdateMonitor(refresh_id="r1"), now=9_999_999_999.0) is False
    assert is_resolved(CooldownMonitor(kind=MonitorKind.COOLDOWN, not_before=10.0), now=10.0) is True

    db_path = tmp_path / "shared.db"
    q = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    workspaces = _FakeRefreshWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-1",
        repo="owner/repo",
    )
    task_id = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(task_id, request_id="req-1", now=1002.0)
    store.acknowledge_refresh_update(task_id, "worker-1", refresh_id=req.request_id, now=1003.0)
    # Cooldown reconciler must never touch monitor_kind='update' tasks.
    assert q.reconcile_cooldowns(now=999_999.0) == 0
    cur = store.get_task(task_id)
    assert cur is not None and cur.status is TaskStatusV2.SUSPENDED and cur.monitor_kind == "update"
    store.close()


def test_cooperative_refresh_end_to_end_single_fresh_resume_under_capacity_gating(
    tmp_path: Path,
) -> None:
    store, sup, bridge, workspaces, task_id = _setup_started_task(
        tmp_path, max_concurrent=1
    )
    req = store.request_cooperative_refresh(
        task_id, reason="copilot upgrade", grace_seconds=120.0, request_id="ref-e2e", now=1010.0
    )
    assert req.phase == "nudge_pending"
    assert req.grace_deadline_at is None

    # Cycle 1: delivers refresh nudge and starts grace deadline only after delivery.
    rep1 = sup.run_cycle(now=1015.0)
    assert rep1.delivered_steers == [task_id]
    req1 = store.get_refresh_request(task_id)
    assert req1 is not None and req1.phase == "nudge_sent"
    assert req1.grace_deadline_at == pytest.approx(1135.0)

    # Worker acknowledges cooperatively via capability-gated transition.
    task_ack, req_ack = store.acknowledge_refresh_update(
        task_id, "worker-wt", refresh_id="ref-e2e", now=1020.0
    )
    assert task_ack.status is TaskStatusV2.SUSPENDED
    assert task_ack.monitor_kind == "update"
    assert req_ack.phase == "awaiting_park"

    # Cycle 2: parks quiescent session, syncs worktree, atomically wakes task,
    # and resumes under capacity gating with exactly one resume message.
    rep2 = sup.run_cycle(now=1025.0)
    assert rep2.parked_sessions == [task_id]
    assert rep2.refreshed_tasks == [task_id]
    assert rep2.resumed_tasks == [task_id]
    assert workspaces.sync_calls == [(f"wt-{task_id}", "owner/repo")]
    assert bridge.park_calls == [(f"sid-{task_id}", True)]
    assert [sid for sid, already in bridge.resume_calls if not already] == [f"sid-{task_id}"]

    final_task = store.get_task(task_id)
    final_req = store.get_refresh_request(task_id)
    assert final_task is not None and final_task.status is TaskStatusV2.STARTED
    assert final_task.monitor_kind is None
    assert final_req is not None and final_req.phase == "completed"
    # Sent prompts: 1 nudge + 1 resume message (no duplicates).
    assert len(bridge.sent_prompts) == 2
    assert "refresh completed" in bridge.sent_prompts[1][2].lower()
    store.close()


def test_duplicate_refresh_request_and_stale_acknowledgment_rejected(tmp_path: Path) -> None:
    store, _sup, _bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-dup", now=1010.0)
    # Same request_id is idempotent.
    replay = store.request_cooperative_refresh(task_id, request_id="req-dup", now=1011.0)
    assert replay.request_id == req.request_id
    # Different request_id while active is rejected.
    with pytest.raises(TaskStoreError, match="already has an active refresh"):
        store.request_cooperative_refresh(task_id, request_id="req-other", now=1012.0)
    # Wrong refresh_id, wrong attempt, wrong attachment_id are rejected.
    with pytest.raises(LeaseOwnershipError, match="Stale refresh_id"):
        store.acknowledge_refresh_update(task_id, "w", refresh_id="wrong", now=1013.0)
    with pytest.raises(LeaseOwnershipError, match="Stale attempt"):
        store.acknowledge_refresh_update(
            task_id, "w", refresh_id="req-dup", expected_attempt=99, now=1013.0
        )
    with pytest.raises(LeaseOwnershipError, match="attachment changed"):
        store.acknowledge_refresh_update(
            task_id, "w", refresh_id="req-dup", expected_attachment_id=9999, now=1013.0
        )
    # Idempotent replay of valid acknowledgment succeeds cleanly, while stale bindings
    # on an already-acknowledged task are still rejected!
    t1, r1 = store.acknowledge_refresh_update(task_id, "w", refresh_id="req-dup", now=1014.0)
    t2, r2 = store.acknowledge_refresh_update(task_id, "w", refresh_id="req-dup", now=1015.0)
    assert t1.status is TaskStatusV2.SUSPENDED and t2.status is TaskStatusV2.SUSPENDED
    assert r1.phase == r2.phase == "awaiting_park"
    with pytest.raises(LeaseOwnershipError, match="Stale attempt"):
        store.acknowledge_refresh_update(
            task_id, "w", refresh_id="req-dup", expected_attempt=99, now=1016.0
        )
    with pytest.raises(LeaseOwnershipError, match="attachment changed"):
        store.acknowledge_refresh_update(
            task_id, "w", refresh_id="req-dup", expected_attachment_id=9999, now=1016.0
        )
    store.close()


def test_auto_suspend_suppressed_while_refresh_nudge_outstanding(tmp_path: Path) -> None:
    store, sup, _bridge, _ws, task_id = _setup_started_task(
        tmp_path, auto_suspend_on_idle=True
    )
    store.request_cooperative_refresh(task_id, request_id="req-auto", grace_seconds=60.0, now=1010.0)
    sup.run_cycle(now=1011.0)
    # Next cycle: session is idle/quiescent, but active refresh suppresses idle_turn auto-suspend.
    rep = sup.run_cycle(now=1020.0)
    assert rep.auto_suspended == []
    task = store.get_task(task_id)
    assert task is not None and task.status is TaskStatusV2.STARTED
    store.close()


def test_steer_during_park_sync_retained_without_premature_wake_and_exclusive_held(
    tmp_path: Path,
) -> None:
    store, sup, bridge, _ws, task_id = _setup_started_task(
        tmp_path, exclusive_key="pr-review:123"
    )
    req = store.request_cooperative_refresh(task_id, request_id="req-steer", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    store.mark_refresh_parked(task_id, request_id=req.request_id, now=1012.0)

    # Exclusive key must remain held while parked for workspace sync -- BOTH in the
    # shared helper AND in TaskStoreV2.claim_next() V2 admission itself!
    other_id = store.create_task(
        repo="owner/repo", prompt="other", exclusive_key="pr-review:123", now=1012.5
    ).task.id
    with store._lock:
        holder = conflicting_core_v2_exclusive_holder(store._conn, other_id, "pr-review:123")
    assert holder == task_id
    assert store.claim_next("sup-other", repo="owner/repo", now=1012.6) is None

    # Ordinary steer arriving during syncing_worktree must be retained without waking prematurely.
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        inbox_id = enqueue_core_v2_inbox_and_wake(
            store._conn,
            task_id,
            body="New PR comment arrived",
            kind="steer",
            sender="observer",
            ts=1013.0,
            wake_suspended=True,
        )
        store._conn.execute("COMMIT")
    assert inbox_id is not None
    t_mid = store.get_task(task_id)
    assert t_mid is not None and t_mid.status is TaskStatusV2.SUSPENDED
    assert t_mid.monitor_kind == "update"

    # Once bridge is stopped and supervisor runs sync, task wakes and delivers BOTH steer + resume.
    bridge.states[f"sid-{task_id}"] = "stopped"
    rep = sup.run_cycle(now=1015.0)
    assert rep.refreshed_tasks == [task_id]
    assert rep.resumed_tasks == [task_id]
    assert "New PR comment arrived" in bridge.sent_prompts[-1][2]
    store.close()


def test_grace_expiry_marks_expired_without_killing_worker(tmp_path: Path) -> None:
    store, sup, bridge, workspaces, task_id = _setup_started_task(tmp_path)
    store.request_cooperative_refresh(task_id, request_id="req-exp", grace_seconds=30.0, now=1010.0)
    sup.run_cycle(now=1011.0)
    # After grace elapses (1011 + 30 = 1041), request expires without parking or stopping worker.
    sup.run_cycle(now=1050.0)
    req = store.get_refresh_request(task_id)
    task = store.get_task(task_id)
    assert req is not None and req.phase == "expired"
    assert task is not None and task.status is TaskStatusV2.STARTED
    assert bridge.park_calls == []
    assert bridge.stop_calls == []
    assert workspaces.sync_calls == []
    store.close()


def test_bridge_409_busy_defers_and_404_lost_cancels_without_git_mutation(tmp_path: Path) -> None:
    store, sup, bridge, workspaces, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-409", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)

    bridge.park_raise_busy = True
    sup.run_cycle(now=1012.0)
    assert len(bridge.park_calls) == 1
    assert workspaces.sync_calls == []
    cur = store.get_refresh_request(task_id)
    assert cur is not None and cur.phase == "awaiting_park"

    # Immediate next cycle within backoff window MUST NOT hammer Bridge again!
    sup.run_cycle(now=1013.0)
    assert len(bridge.park_calls) == 1

    # After backoff elapses (1012 + 15 = 1027), simulate Bridge 404 (session gone) ->
    # must NOT sync workspace, must hold task with refresh-session-lost, and must NOT
    # schedule workspace cleanup even across subsequent supervisor cycles.
    bridge.park_raise_busy = False
    bridge.session_missing = True
    sup.run_cycle(now=1030.0)
    assert workspaces.sync_calls == []
    cur2 = store.get_refresh_request(task_id)
    assert cur2 is not None and cur2.phase == "cancelled"
    held_task = store.get_task(task_id)
    assert held_task is not None and held_task.hold_reason == "refresh-session-lost"
    assert store.active_attachment(task_id) is None

    # Another supervisor cycle MUST NOT schedule or run workspace cleanup for the held task.
    sup.run_cycle(now=1040.0)
    with store._lock:
        cleanups = store._conn.execute(
            "SELECT worktree_id FROM v2_workspace_cleanups WHERE task_id = ?", (task_id,)
        ).fetchall()
    assert cleanups == []
    assert workspaces.sync_calls == []
    store.close()


@pytest.mark.parametrize(
    ("sync_payload", "expected_reason"),
    [
        ({"ok": False, "updated": False, "reason": "pair-sync-blocked", "detail": "repo: dirty"}, "pair-sync-blocked"),
        ({"ok": False, "updated": False, "reason": "pair-sync-blocked", "detail": "repo: ahead"}, "pair-sync-blocked"),
        ({"ok": False, "updated": False, "reason": "pair-sync-blocked", "detail": "repo: branch-drift"}, "pair-sync-blocked"),
        ({"ok": False, "updated": False, "reason": "pair-unavailable", "detail": "Sync requires two writable worktrees, not an anchor"}, "pair-unavailable"),
    ],
)
def test_worktree_sync_refusals_hold_cleanly_without_fallback_or_discard(
    tmp_path: Path, sync_payload: dict[str, Any], expected_reason: str
) -> None:
    calls: list[list[str]] = []

    def fake_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, json.dumps(sync_payload), "")

    adapter = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res = adapter.sync_workspace("wt-1", repo="owner/repo")
    assert res["ok"] is False
    assert res["reason"] == expected_reason
    # Refusals must NEVER fall back to single-worktree sync!
    assert len(calls) == 1
    assert "--paired" in calls[0]

    # Verify SupervisorV2 holds the task cleanly on sync refusal while preserving
    # the retryable ``syncing_worktree`` phase, and after repair + unhold completes sync & resume!
    store, sup, bridge, ws, task_id = _setup_started_task(tmp_path, sync_result=res)
    req = store.request_cooperative_refresh(task_id, request_id="req-hold", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    bridge.states[f"sid-{task_id}"] = "stopped"
    sup.run_cycle(now=1012.0)
    held_task = store.get_task(task_id)
    held_req = store.get_refresh_request(task_id)
    assert held_task is not None and held_task.status is TaskStatusV2.SUSPENDED
    assert held_task.hold_reason == f"refresh-sync-blocked:{expected_reason}"
    assert held_req is not None and held_req.phase == "syncing_worktree"

    # Repair workspace and clear hold -> next cycle automatically retries sync and resumes!
    ws.sync_result = {"ok": True, "updated": True, "reason": "updated", "detail": "", "paired": True}
    with store._lock:
        store._conn.execute("UPDATE tasks SET hold_reason = NULL WHERE id = ?", (task_id,))
        store._conn.commit()
    rep_retry = sup.run_cycle(now=1015.0)
    assert rep_retry.refreshed_tasks == [task_id]
    assert rep_retry.resumed_tasks == [task_id]
    assert store.get_refresh_request(task_id).phase == "completed"  # type: ignore[union-attr]
    store.close()


def test_worktree_sync_genuinely_unpaired_succeeds_on_initial_invocation_and_pair_unavailable_fails_closed() -> None:
    calls: list[list[str]] = []

    def fake_unpaired_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({
                "worktree_id": "wt-unpaired",
                "updated": True,
                "reason": "updated",
                "behind": 2,
                "fetch_verified": True,
                "plugins": "ready",
            }),
            "",
        )

    adapter = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_unpaired_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res = adapter.sync_workspace("wt-unpaired", repo="owner/repo")
    assert res["ok"] is True
    assert res["paired"] is False
    assert res["updated"] is True
    assert len(calls) == 1
    assert "--paired" in calls[0]

    # Legacy unpaired sync lacking fetch_verified MUST fail closed so a swallowed fetch
    # failure from an older worktrees binary cannot pass as up-to-date against stale refs.
    def fake_legacy_unverified_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({"worktree_id": "wt-old", "updated": False, "reason": "up-to-date", "behind": 0}),
            "",
        )

    adapter_old = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_legacy_unverified_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res_old = adapter_old.sync_workspace("wt-old", repo="owner/repo")
    assert res_old["ok"] is False
    assert res_old["reason"] == "sync-fetch-unverified"

    # Unpaired sync with fetch_verified=True but missing plugins=ready MUST also fail closed.
    def fake_unprepared_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({
                "worktree_id": "wt-unprep", "updated": True, "reason": "updated",
                "behind": 1, "fetch_verified": True,
            }),
            "",
        )

    adapter_unprep = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_unprepared_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res_unprep = adapter_unprep.sync_workspace("wt-unprep", repo="owner/repo")
    assert res_unprep["ok"] is False
    assert res_unprep["reason"] == "plugin-preparation-unverified"

    # A configured pair returning pair-unavailable (missing sibling / broken binding) MUST
    # fail closed on the initial call and never retry without --paired.
    pair_calls: list[list[str]] = []

    def fake_broken_pair_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        pair_calls.append(list(argv))
        return subprocess.CompletedProcess(
            list(argv),
            1,
            json.dumps({"ok": False, "reason": "pair-unavailable", "detail": "paired checkout is unavailable"}),
            "",
        )

    adapter2 = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_broken_pair_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res2 = adapter2.sync_workspace("wt-broken-pair", repo="owner/repo")
    assert res2["ok"] is False
    assert res2["reason"] == "pair-unavailable"
    assert len(pair_calls) == 1


def test_supervisor_restart_across_park_sync_resume_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "tasks.db"
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    workspaces = _FakeRefreshWorkspaces()

    def make_sup() -> SupervisorV2:
        return SupervisorV2(
            store=store,
            bridge=bridge,
            workspaces=workspaces,
            supervisor_id="sup-restart",
            repo="owner/repo",
        )

    task_id = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    make_sup().run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(task_id, request_id="req-restart", now=1002.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1003.0)

    # First supervisor triggers park, Bridge stays 'stopping' across crash/restart.
    bridge.park_leave_stopping = True
    make_sup().run_cycle(now=1004.0)
    assert workspaces.sync_calls == []
    assert store.get_refresh_request(task_id).phase == "awaiting_park"  # type: ignore[union-attr]

    # Bridge finishes stopping; a fresh SupervisorV2 instance confirms reap, syncs, and resumes once.
    bridge.park_leave_stopping = False
    bridge.states[f"sid-{task_id}"] = "stopped"
    rep = make_sup().run_cycle(now=1008.0)
    assert rep.refreshed_tasks == [task_id]
    assert rep.resumed_tasks == [task_id]
    assert len(workspaces.sync_calls) == 1
    assert len(bridge.resume_calls) == 1
    assert store.get_refresh_request(task_id).phase == "completed"  # type: ignore[union-attr]
    store.close()


def _refresh_queue(db_path: Path, epoch_backed: bool) -> tuple[TaskQueue, QueueWriterEpoch | None]:
    from agent_dispatch.epoch_task_queue import EpochTaskQueue

    queue = TaskQueue(db_path)
    if not epoch_backed:
        return queue, None
    queue.close()
    if sys.platform != "linux":
        pytest.skip("Linux queue writer epoch custody")
    advance_writer_epoch(db_path, previous=None, successor=1)
    epoch = QueueWriterEpoch(db_path, 1)
    return EpochTaskQueue(epoch), epoch


@pytest.mark.parametrize("epoch_backed", [False, True])
def test_coordinator_http_refresh_and_suspend_for_update_routes(tmp_path: Path, epoch_backed: bool) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app

    db_path = tmp_path / "coord.db"
    queue, epoch = _refresh_queue(db_path, epoch_backed)
    app = create_app(queue)
    client = TestClient(app)

    store = TaskStoreV2(db_path, writer_epoch=epoch)
    bridge = _FakeRefreshBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, workspaces=_FakeRefreshWorkspaces(),
        supervisor_id="sup-http", repo="owner/repo",
    )
    task_id = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)

    r_create = client.post(
        f"/tasks/{task_id}/refresh",
        json={"reason": "new copilot binary", "grace_seconds": 90.0, "request_id": "http-r1"},
    )
    assert r_create.status_code == 200
    assert r_create.json()["phase"] == "nudge_pending"

    r_get = client.get(f"/tasks/{task_id}/refresh")
    assert r_get.status_code == 200
    assert r_get.json()["request_id"] == "http-r1"

    # Stale refresh_id returns 409.
    r_bad = client.post(
        f"/tasks/{task_id}/suspend-for-update",
        json={"worker_id": "w", "refresh_id": "stale-id", "reason": "ready"},
    )
    assert r_bad.status_code == 409

    # Exact refresh_id transitions to suspended on monitor_kind='update'.
    r_ack = client.post(
        f"/tasks/{task_id}/suspend-for-update",
        json={"worker_id": "w", "refresh_id": "http-r1", "reason": "ready"},
    )
    assert r_ack.status_code == 200
    body = r_ack.json()
    assert body["status"] == "suspended"
    assert body["monitor_kind"] == "update"
    assert body["refresh"]["phase"] == "awaiting_park"

    # Unknown task returns 404.
    assert client.post("/tasks/nonexistent/refresh", json={}).status_code == 404
    if epoch_backed:
        advance_writer_epoch(db_path, previous=1, successor=2)
        assert client.get(f"/tasks/{task_id}/refresh").status_code == 409
        assert client.post(f"/tasks/{task_id}/refresh", json={}).status_code == 409
        assert client.post(
            f"/tasks/{task_id}/suspend-for-update", json={"worker_id": "w", "refresh_id": "http-r1"},
        ).status_code == 409
    client.close()
    store.close()
    queue.close()


def test_refresh_dry_run_is_side_effect_free(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app

    db_path = tmp_path / "dry.db"
    queue = TaskQueue(db_path)
    app = create_app(queue)
    client = TestClient(app)

    store = TaskStoreV2(db_path)
    sup = SupervisorV2(
        store=store, bridge=_FakeRefreshBridge(), workspaces=_FakeRefreshWorkspaces(),
        supervisor_id="sup-dry", repo="owner/repo",
    )
    task_id = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)

    r_dry = client.post(
        f"/tasks/{task_id}/refresh",
        json={"reason": "preview upgrade", "grace_seconds": 60.0, "dry_run": True},
    )
    assert r_dry.status_code == 200
    body = r_dry.json()
    assert body["dry_run"] is True and body["would_request"] is True
    assert store.get_refresh_request(task_id) is None
    assert store.peek_unconsumed_inbox(task_id) == []
    store.close()


@pytest.mark.parametrize("epoch_backed", [False, True])
def test_task_scoped_worker_can_acknowledge_suspend_for_update_and_not_ordinary_suspend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, epoch_backed: bool,
) -> None:
    import argparse
    from fastapi.testclient import TestClient

    from agent_dispatch.client import DispatchError
    from agent_dispatch.coordinator import create_app
    from agent_dispatch.task_scope import TASK_SCOPE_HEADER, mint_task_scope_token
    from agent_dispatch.task_worker_cli import TaskWorker, run_task_worker

    db_path = tmp_path / "scoped.db"
    queue, writer_epoch = _refresh_queue(db_path, epoch_backed)
    app = create_app(queue, token="shared-secret", control_token="control-secret")
    client = TestClient(app)

    store = TaskStoreV2(db_path, writer_epoch=writer_epoch)
    bridge = _FakeRefreshBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, workspaces=_FakeRefreshWorkspaces(),
        supervisor_id="sup-scoped", repo="owner/repo",
    )
    task_id = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(task_id, request_id="scoped-r1", now=1002.0)

    # Mint a genuine task-scoped token for this task/owner/session/generation/epoch.
    q_task = queue.get(task_id)
    assert q_task is not None
    epoch = app.state.task_fencing_guard.current_epoch()
    scoped_token = mint_task_scope_token(
        "control-secret",
        task_id=task_id,
        worker_id=q_task.owner or "sup-scoped",
        owner_session_id=q_task.owner_session_id or f"sid-{task_id}",
        generation=q_task.generation,
        epoch=epoch,
    )

    # Task-scoped token is accepted on /suspend-for-update for the exact task/owner.
    r_ok = client.post(
        f"/tasks/{task_id}/suspend-for-update",
        json={"worker_id": q_task.owner, "refresh_id": req.request_id, "reason": "ready"},
        headers={TASK_SCOPE_HEADER: scoped_token},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "suspended"
    assert r_ok.json()["monitor_kind"] == "update"

    # Retry with the same task-scoped token after a lost HTTP response MUST still succeed (200)!
    r_retry = client.post(
        f"/tasks/{task_id}/suspend-for-update",
        json={"worker_id": q_task.owner, "refresh_id": req.request_id, "reason": "ready"},
        headers={TASK_SCOPE_HEADER: scoped_token},
    )
    assert r_retry.status_code == 200
    assert r_retry.json()["refresh"]["phase"] == "awaiting_park"

    # Task-scoped token is rejected on ordinary /suspend (403).
    r_forbid = client.post(
        f"/tasks/{task_id}/suspend",
        json={"worker_id": q_task.owner, "reason": "ordinary"},
        headers={TASK_SCOPE_HEADER: scoped_token},
    )
    assert r_forbid.status_code == 403

    # Task-worker CLI allows `suspend --for-update` and rejects ordinary `suspend` (403).
    worker = TaskWorker(
        token=scoped_token,
        task_id=task_id,
        url="http://127.0.0.1:8765",
        worker_id=q_task.owner or "sup-scoped",
    )
    with pytest.raises(DispatchError, match="only use suspend --for-update"):
        run_task_worker(
            argparse.Namespace(
                command="suspend", task_id=task_id, worker_id=worker.worker_id,
                reason="nope", for_update=False, refresh_id=None,
                no_cooldown=False, cooldown_seconds=None,
            ),
            worker,
        )

    called: list[tuple[str, str]] = []

    class _DummyClient:
        def __enter__(self) -> _DummyClient:
            return self
        def __exit__(self, *_a: object) -> None:
            return None
        def suspend_for_update(self, tid: str, wid: str, *, refresh_id: str, reason: str) -> dict[str, Any]:
            called.append((tid, refresh_id))
            return {"task_id": tid, "status": "suspended", "monitor_kind": "update"}

    monkeypatch.setattr(TaskWorker, "client", lambda _self: _DummyClient())
    rc = run_task_worker(
        argparse.Namespace(
            command="suspend", task_id=task_id, worker_id=worker.worker_id,
            reason="ready", for_update=True, refresh_id="scoped-r1",
            no_cooldown=False, cooldown_seconds=None,
        ),
        worker,
    )
    assert rc == 0
    assert called == [(task_id, "scoped-r1")]
    if writer_epoch is not None:
        advance_writer_epoch(db_path, previous=1, successor=2)
        refused = client.post(
            f"/tasks/{task_id}/suspend-for-update",
            json={"worker_id": q_task.owner, "refresh_id": req.request_id},
            headers={TASK_SCOPE_HEADER: scoped_token},
        )
        assert refused.status_code == 409
        assert refused.json()["detail"] == "coordinator writer epoch unavailable"
    client.close()
    store.close()
    queue.close()


def test_matching_nudge_pending_delivery_settled_on_ack_and_unrelated_rejected(tmp_path: Path) -> None:
    store, sup, bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-nudge-crash", now=1010.0)
    assert req.nudge_inbox_id is not None
    # Simulate lost reply after Bridge accepted nudge: pending_delivery_* still on task row.
    store.record_pending_delivery(
        task_id,
        "sup-refresh",
        expected_attempt=1,
        delivery_key=f"dispatch-steer:{task_id}:{req.nudge_inbox_id}-{req.nudge_inbox_id}",
        delivery_prompt="old nudge prompt",
        inbox_ids=[req.nudge_inbox_id],
        mark_launch_attempted=False,
        now=1011.0,
    )
    task_ack, _ = store.acknowledge_refresh_update(
        task_id, "w", refresh_id=req.request_id, now=1012.0
    )
    assert task_ack.pending_delivery_key is None
    assert task_ack.pending_delivery_inbox_ids == ()

    # Subsequent park + sync + resume must deliver the NEW resume prompt, not the old nudge!
    bridge.states[f"sid-{task_id}"] = "stopped"
    rep = sup.run_cycle(now=1015.0)
    assert rep.resumed_tasks == [task_id]
    assert "refresh completed" in bridge.sent_prompts[-1][2].lower()
    assert "old nudge prompt" not in bridge.sent_prompts[-1][2].lower()

    # Unrelated pending_delivery_* on a fresh refresh must be rejected rather than silently cleared.
    req2 = store.request_cooperative_refresh(task_id, request_id="req-unrelated", now=1020.0)
    cur2 = store.get_task(task_id)
    assert cur2 is not None
    store.record_pending_delivery(
        task_id,
        "sup-refresh",
        expected_attempt=cur2.attempt,
        delivery_key="dispatch-steer:unrelated:999",
        delivery_prompt="unrelated steer",
        inbox_ids=[999999],
        mark_launch_attempted=False,
        now=1021.0,
    )
    with pytest.raises(TaskStoreError, match="unrelated in-flight delivery"):
        store.acknowledge_refresh_update(task_id, "w", refresh_id=req2.request_id, now=1022.0)
    store.close()


def test_late_sync_failure_cannot_clobber_settled_task_and_preserves_operator_hold(
    tmp_path: Path,
) -> None:
    store, _sup, _bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-late", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    store.mark_refresh_parked(task_id, request_id=req.request_id, now=1012.0)

    # Pre-existing operator hold must not be overwritten by a sync failure hold.
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET hold_reason = 'operator-manual-hold' WHERE id = ?",
            (task_id,),
        )
        store._conn.commit()
    res = store.hold_refresh_failure(
        task_id, request_id=req.request_id,
        hold_reason="refresh-sync-blocked:dirty", detail="dirty", now=1013.0,
    )
    assert res is not None
    assert res[0].hold_reason == "operator-manual-hold"

    # Once task is abandoned/concluded, a late hold_refresh_failure MUST be a no-op.
    store.abandon_task(task_id, note="cancelled", now=1014.0)
    late = store.hold_refresh_failure(
        task_id, request_id=req.request_id,
        hold_reason="refresh-sync-blocked:late", detail="late error", now=1015.0,
    )
    assert late is None
    after = store.get_task(task_id)
    assert after is not None and after.status is TaskStatusV2.ABANDONED
    assert after.hold_reason == "operator-manual-hold"
    store.close()


def test_start_resumed_task_atomically_completes_refresh_across_restart(tmp_path: Path) -> None:
    store, sup, bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-atomic-resume", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    store.mark_refresh_parked(task_id, request_id=req.request_id, now=1012.0)
    woke = store.complete_refresh_sync_and_wake(
        task_id,
        request_id=req.request_id,
        sync_result={"ok": True, "reason": "updated"},
        resume_message="Resumed after refresh",
        now=1013.0,
    )
    assert woke is not None
    assert woke[1].phase == "resuming"

    # Claim + start_resumed_task increments task.attempt from 1 -> 2 and atomically completes refresh.
    claimed = store.claim_next("sup-restart", repo="owner/repo", now=1014.0)
    assert claimed is not None and claimed.attempt == 2
    att = store.active_attachment(task_id)
    assert att is not None
    inbox_ids = [e.id for e in store.peek_unconsumed_inbox(task_id)]
    store.start_resumed_task(
        task_id,
        "sup-restart",
        expected_attempt=claimed.attempt,
        expected_attachment_id=att.id,
        consumed_inbox_ids=inbox_ids,
        now=1015.0,
    )
    settled_req = store.get_refresh_request(task_id)
    assert settled_req is not None
    assert settled_req.phase == "completed"
    assert settled_req.attempt == 2

    # A restarted supervisor running its next cycle must NOT cancel the completed refresh!
    bridge.states[f"sid-{task_id}"] = "idle"
    sup.run_cycle(now=1016.0)
    assert store.get_refresh_request(task_id).phase == "completed"  # type: ignore[union-attr]
    store.close()


def test_overlapping_supervisors_claim_exclusive_sync_ownership_and_recover_after_lease_expiry(
    tmp_path: Path,
) -> None:
    store, _sup1, bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-overlap", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    store.mark_refresh_parked(task_id, request_id=req.request_id, now=1012.0)

    # First supervisor acquires the crash-recoverable sync lease; overlapping second supervisor
    # cannot acquire it while unexpired and cannot commit/hold with a wrong token.
    tok1 = store.claim_refresh_sync(
        task_id, request_id=req.request_id, owner="sup-A", lease_seconds=60.0, now=1013.0
    )
    assert tok1 is not None
    assert (
        store.claim_refresh_sync(
            task_id, request_id=req.request_id, owner="sup-B", lease_seconds=60.0, now=1020.0
        )
        is None
    )
    assert (
        store.hold_refresh_failure(
            task_id,
            request_id=req.request_id,
            hold_reason="refresh-sync-blocked:stale",
            detail="stale",
            expected_sync_claim_token="wrong-token",
            now=1021.0,
        )
        is None
    )
    # Second supervisor running a full cycle while sup-A holds the lease MUST NOT call sync!
    ws_b = _FakeRefreshWorkspaces()
    sup_b = SupervisorV2(
        store=store, bridge=bridge, workspaces=ws_b, supervisor_id="sup-B", repo="owner/repo"
    )
    bridge.states[f"sid-{task_id}"] = "stopped"
    sup_b.run_cycle(now=1030.0)
    assert ws_b.sync_calls == []

    # After sup-A's lease expires (1013 + 60 = 1073), sup-B recovers cleanly and completes sync!
    rep_b = sup_b.run_cycle(now=1080.0)
    assert ws_b.sync_calls == [(f"wt-{task_id}", "owner/repo")]
    assert rep_b.refreshed_tasks == [task_id]
    assert rep_b.resumed_tasks == [task_id]
    store.close()


def test_closeout_during_refresh_stays_behind_sync_barrier(tmp_path: Path) -> None:
    store, _sup, _bridge, _ws, task_id = _setup_started_task(tmp_path)
    req = store.request_cooperative_refresh(task_id, request_id="req-closeout", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    store.mark_refresh_parked(task_id, request_id=req.request_id, now=1012.0)
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        inbox_id = enqueue_core_v2_inbox_and_wake(
            store._conn,
            task_id,
            body="PR merged externally; close out",
            kind="closeout",
            sender="relevance",
            ts=1013.0,
            wake_suspended=True,
        )
        store._conn.execute("COMMIT")
    assert inbox_id is not None
    cur = store.get_task(task_id)
    assert cur is not None and cur.status is TaskStatusV2.SUSPENDED
    assert cur.monitor_kind == "update"
    store.close()


def test_queued_refresh_waiting_behind_capacity_does_not_timeout_before_admission(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cap.db"
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    workspaces = _FakeRefreshWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="sup-cap",
        repo="owner/repo",
        max_concurrent=1,
        pickup_timeout_seconds=10.0,
    )
    t1 = store.create_task(repo="owner/repo", prompt="task 1", now=1000.0).task.id
    sup.run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(t1, request_id="req-cap", now=1002.0)
    store.acknowledge_refresh_update(t1, "w", refresh_id=req.request_id, now=1003.0)
    bridge.states[f"sid-{t1}"] = "stopped"
    store.mark_refresh_parked(t1, request_id=req.request_id, now=1004.0)

    # First claim t2 into the sole slot, then wake t1 into QUEUED while t2 holds the slot.
    t2 = store.create_task(repo="owner/repo", prompt="task 2", now=1005.0).task.id
    claimed_t2 = store.claim_next("sup-cap", repo="owner/repo", now=1005.5)
    assert claimed_t2 is not None and claimed_t2.id == t2
    store.attach_session(t2, bridge_session_id=f"sid-{t2}", worktree_id=f"wt-{t2}", now=1005.8)
    store.start_task(t2, "sup-cap", now=1006.0)
    bridge.states[f"sid-{t2}"] = "running"

    woke = store.complete_refresh_sync_and_wake(
        t1, request_id=req.request_id, sync_result={"ok": True, "reason": "updated"},
        resume_message="Resumed after refresh", now=1007.0,
    )
    assert woke is not None and woke[0].resume_started_at is None

    # Even 100s later (10x pickup_timeout_seconds), t1 waiting behind capacity MUST NOT time out!
    rep_wait = sup.run_cycle(now=1107.0)
    assert rep_wait.timed_out_rounds == []
    assert store.get_task(t1).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    assert store.active_attachment(t1) is not None

    # Once t2 completes and frees the slot, t1 admits and completes its refresh cleanly.
    store.complete_task(t2, worker="sup-cap", result={"status": "done"}, now=1110.0)
    rep_admit = sup.run_cycle(now=1111.0)
    assert rep_admit.resumed_tasks == [t1]
    assert store.get_refresh_request(t1).phase == "completed"  # type: ignore[union-attr]
    store.close()


def test_reclaimed_timeout_cancels_refresh_and_unblocks_same_exclusive_key_claim(
    tmp_path: Path,
) -> None:
    store, sup, _bridge, _ws, task_id = _setup_started_task(
        tmp_path, exclusive_key="pr:exhausted"
    )
    store.request_cooperative_refresh(task_id, request_id="req-reclaim", now=1010.0)
    att = store.active_attachment(task_id)
    assert att is not None
    reclaimed = store.reclaim_timed_out_round(
        task_id,
        supervisor_id="sup-refresh",
        expected_attachment_id=att.id,
        expected_bridge_session_id=att.bridge_session_id,
        expected_attempt=1,
        expected_owner="sup-refresh",
        reason="review_timeout",
        max_attempts=1,
        now=1020.0,
    )
    assert reclaimed is True
    assert store.get_refresh_request(task_id).phase == "cancelled"  # type: ignore[union-attr]

    # Drain deferred session cleanup, then a replacement task sharing the same exclusive_key
    # MUST be claimable immediately (not blocked by a stale active refresh row!).
    sup.run_cycle(now=1020.5)
    replacement = store.create_task(
        repo="owner/repo", prompt="replacement", exclusive_key="pr:exhausted", now=1021.0
    ).task
    claimed = store.claim_next("sup-other", repo="owner/repo", now=1022.0)
    assert claimed is not None and claimed.id == replacement.id
    store.close()


def test_mixed_version_supervisor_without_refresh_capability_is_rejected_and_ordinary_suspend_cannot_overwrite_update(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app

    db_path = tmp_path / "mixed.db"
    queue = TaskQueue(db_path)
    app = create_app(queue)
    client = TestClient(app)

    store = TaskStoreV2(db_path)
    # Simulate an older resident supervisor owning a started task WITHOUT advertising capability.
    tid_old = store.create_task(repo="owner/repo", prompt="old sup work", now=1000.0).task.id
    claimed = store.claim_next("legacy-sup-v0", repo="owner/repo", now=1001.0)
    assert claimed is not None
    store.attach_session(tid_old, bridge_session_id="sid-old", worktree_id="wt-old", now=1001.5)
    store.start_task(tid_old, "legacy-sup-v0", now=1002.0)

    r_mixed = client.post(f"/tasks/{tid_old}/refresh", json={"reason": "upgrade"})
    assert r_mixed.status_code == 409
    assert "does not advertise cooperative refresh support" in r_mixed.json()["detail"]

    # Once a capable supervisor owns the task and it suspends on monitor_kind='update',
    # an ordinary same-owner /suspend retry MUST be rejected and preserve monitor_kind='update'.
    # Heartbeat/progress updates advance tasks.updated_at WITHOUT invalidating a valid capability.
    store.record_supervisor_capability("legacy-sup-v0", supports_cooperative_refresh=True, now=1003.0)
    with store._lock:
        store._conn.execute("UPDATE tasks SET updated_at = 1500.0 WHERE id = ?", (tid_old,))
        store._conn.commit()
    r_ok = client.post(
        f"/tasks/{tid_old}/refresh", json={"reason": "upgrade", "request_id": "req-protect"}
    )
    assert r_ok.status_code == 200
    r_ack = client.post(
        f"/tasks/{tid_old}/suspend-for-update",
        json={"worker_id": "legacy-sup-v0", "refresh_id": "req-protect", "reason": "ready"},
    )
    assert r_ack.status_code == 200

    r_overwrite = client.post(
        f"/tasks/{tid_old}/suspend",
        json={"worker_id": "legacy-sup-v0", "reason": "ordinary retry"},
    )
    assert r_overwrite.status_code == 409
    cur = store.get_task(tid_old)
    assert cur is not None and cur.monitor_kind == "update"

    # Simulate same-ID rollback: the supervisor_id advertised capability at t=1003,
    # then rolled back to an older executable that starts a new task at t=2000 without
    # refreshing v2_supervisor_capabilities.updated_at -> refresh MUST be rejected!
    tid_rolled_back = store.create_task(repo="owner/repo", prompt="rolled back", now=1999.0).task.id
    store.claim_next("legacy-sup-v0", repo="owner/repo", now=2000.0)
    store.attach_session(
        tid_rolled_back, bridge_session_id="sid-rb", worktree_id="wt-rb", now=2000.5
    )
    store.start_task(tid_rolled_back, "legacy-sup-v0", now=2001.0)
    r_rb = client.post(f"/tasks/{tid_rolled_back}/refresh", json={"reason": "upgrade"})
    assert r_rb.status_code == 409
    assert "stale for the current task incarnation" in r_rb.json()["detail"]

    # Also test same-ID rollback on an ALREADY-STARTED task whose lease is later renewed
    # by the rolled-back binary (advancing lease_until past the capable supervisor's horizon).
    tid_existing = store.create_task(repo="owner/repo", prompt="existing started", now=2500.0).task.id
    store.claim_next("sup-existing", repo="owner/repo", lease_seconds=60.0, now=2501.0)
    store.attach_session(
        tid_existing, bridge_session_id="sid-ex", worktree_id="wt-ex", now=2501.5
    )
    store.start_task(tid_existing, "sup-existing", now=2502.0)
    store.record_supervisor_capability(
        "sup-existing", supports_cooperative_refresh=True, lease_horizon=2562.0, now=2502.0
    )
    # Rolled-back binary renews the existing task's lease to 2600 without updating capabilities.
    att_ex = store.active_attachment(tid_existing)
    assert att_ex is not None
    store.adopt_or_renew_lease(
        tid_existing, "sup-existing", lease_seconds=60.0,
        expected_attempt=1, expected_owner="sup-existing", expected_attachment_id=att_ex.id,
        now=2540.0,
    )
    r_rb_existing = client.post(f"/tasks/{tid_existing}/refresh", json={"reason": "upgrade"})
    assert r_rb_existing.status_code == 409
    assert "stale for the current task incarnation" in r_rb_existing.json()["detail"]
    store.close()


def test_public_update_or_wake_and_wake_or_abandon_obsolete_respect_refresh_barrier(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "pub_wake.db"
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    workspaces = _FakeRefreshWorkspaces()
    sup = SupervisorV2(
        store=store, bridge=bridge, workspaces=workspaces,
        supervisor_id="sup-pub", repo="owner/repo",
    )
    tid = store.create_task(
        repo="owner/repo", dedup_key="pr:99", prompt="initial review", now=1000.0
    ).task.id
    sup.run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(tid, request_id="req-pub", now=1002.0)
    store.acknowledge_refresh_update(tid, "w", refresh_id=req.request_id, now=1003.0)
    store.mark_refresh_parked(tid, request_id=req.request_id, now=1004.0)

    # Public update_or_wake_task() during syncing_worktree MUST preserve SUSPENDED/update.
    out_head = store.update_or_wake_task(
        repo="owner/repo",
        dedup_key="pr:99",
        prompt="new head sha",
        steer_body="Head moved to deadbeef",
        sender="emitter",
        now=1005.0,
    )
    assert out_head is not None and out_head.action == "steered_active"
    assert out_head.task.status is TaskStatusV2.SUSPENDED
    assert out_head.task.monitor_kind == "update"

    # Public wake_or_abandon_obsolete() during syncing_worktree MUST also stay behind barrier.
    out_close = store.wake_or_abandon_obsolete(
        tid, reason="pr_merged", sender="relevance", now=1006.0
    )
    assert out_close is not None and out_close.action == "steered_for_closeout"
    assert out_close.task.status is TaskStatusV2.SUSPENDED
    assert out_close.task.monitor_kind == "update"
    # Both inbox entries are retained for delivery after refresh sync completes.
    kinds = [e.kind for e in store.peek_unconsumed_inbox(tid)]
    assert "head_update" in kinds and "closeout" in kinds
    store.close()


def test_scoped_suspend_for_update_rejects_ownership_transfer_between_auth_and_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch import coordinator_refresh
    from agent_dispatch.coordinator import create_app
    from agent_dispatch.task_authority import resolve_task_authority as real_resolve
    from agent_dispatch.task_scope import TASK_SCOPE_HEADER, mint_task_scope_token

    db_path = tmp_path / "transfer_race.db"
    queue = TaskQueue(db_path)
    control_secret = "ctrl-secret-transfer-test"
    app = create_app(queue, token="shared-secret-transfer-test", control_token=control_secret)
    client = TestClient(app)

    store = TaskStoreV2(db_path)
    tid = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    store.claim_next("worker-A", repo="owner/repo", now=1001.0)
    store.attach_session(tid, bridge_session_id="sid-A", worktree_id="wt-A", now=1001.5)
    store.start_task(tid, "worker-A", now=1002.0)
    store.record_supervisor_capability("worker-A", supports_cooperative_refresh=True, now=1003.0)
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET owner_session_id = 'sess-A', generation = 1 WHERE id = ?",
            (tid,),
        )
        store._conn.commit()
    req = store.request_cooperative_refresh(tid, request_id="req-race", now=1004.0)
    epoch = app.state.task_fencing_guard.current_epoch()
    tok = mint_task_scope_token(
        control_secret,
        task_id=tid,
        worker_id="worker-A",
        owner_session_id="sess-A",
        generation=1,
        epoch=epoch,
    )

    def _transfer_after_auth(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
        res = real_resolve(*args, **kwargs)
        # Simulate lease adoption transferring ownership AFTER HTTP auth passes,
        # while refresh_id, attachment_id, and attempt remain unchanged.
        with store._lock:
            store._conn.execute(
                "UPDATE tasks SET owner = 'worker-B', owner_session_id = 'sess-B', "
                "generation = 2 WHERE id = ?",
                (tid,),
            )
            store._conn.commit()
        return res

    monkeypatch.setattr(coordinator_refresh, "resolve_task_authority", _transfer_after_auth)
    resp = client.post(
        f"/tasks/{tid}/suspend-for-update",
        headers={TASK_SCOPE_HEADER: tok},
        json={"refresh_id": req.request_id, "reason": "stale ack"},
    )
    assert resp.status_code == 409
    assert "ownership incarnation changed" in resp.json()["detail"]
    cur = store.get_task(tid)
    assert cur is not None and cur.status is TaskStatusV2.STARTED
    assert store.get_refresh_request(tid).phase == "nudge_pending"  # type: ignore[union-attr]
    store.close()


def test_overlapping_supervisor_revalidates_before_parking_fresh_resumed_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "overlap_park.db"
    store = TaskStoreV2(db_path)
    bridge_a = _FakeRefreshBridge()
    bridge_b = _FakeRefreshBridge()
    ws_a = _FakeRefreshWorkspaces()
    ws_b = _FakeRefreshWorkspaces()
    sup_a = SupervisorV2(
        store=store, bridge=bridge_a, workspaces=ws_a, supervisor_id="sup-A", repo="owner/repo"
    )
    sup_b = SupervisorV2(
        store=store, bridge=bridge_b, workspaces=ws_b, supervisor_id="sup-B", repo="owner/repo"
    )
    tid = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup_a.run_cycle(now=1001.0)
    sid = f"sid-{tid}"
    bridge_b.states[sid] = "idle"
    req = store.request_cooperative_refresh(tid, request_id="req-ov", now=1002.0)
    store.acknowledge_refresh_update(tid, "w", refresh_id=req.request_id, now=1003.0)

    # While sup-A is probing bridge status on attempt 1, sup-B finishes park, sync,
    # and resume so attempt 2 is now live on the same bridge session.
    interleaved = {"done": False}
    orig_get_status = bridge_a.get_session_status

    def _interleaving_status(session_id: str) -> Any:
        snap = orig_get_status(session_id)
        if not interleaved["done"] and session_id == sid:
            interleaved["done"] = True
            sup_b.run_cycle(now=1004.0)
            assert store.get_task(tid).status is TaskStatusV2.STARTED  # type: ignore[union-attr]
            assert store.get_task(tid).attempt == 2  # type: ignore[union-attr]
        return snap

    monkeypatch.setattr(bridge_a, "get_session_status", _interleaving_status)
    sup_a.run_cycle(now=1005.0)
    # sup-A MUST NOT park the freshly resumed child of attempt 2!
    assert bridge_a.park_calls == []
    cur = store.get_task(tid)
    assert cur is not None and cur.status is TaskStatusV2.STARTED and cur.attempt == 2

    # Separately verify park lease exclusion: while sup-A holds claim_refresh_park,
    # sup-B cannot acquire claim_refresh_park or mark_refresh_parked.
    req2 = store.request_cooperative_refresh(tid, request_id="req-ov-2", now=1010.0)
    store.acknowledge_refresh_update(tid, "w", refresh_id=req2.request_id, now=1011.0)
    att = store.active_attachment(tid)
    assert att is not None
    park_tok = store.claim_refresh_park(
        tid,
        request_id=req2.request_id,
        owner="sup-A",
        expected_attachment_id=att.id,
        expected_bridge_session_id=sid,
        expected_attempt=2,
        lease_seconds=60.0,
        now=1012.0,
    )
    assert park_tok is not None
    assert (
        store.claim_refresh_park(
            tid,
            request_id=req2.request_id,
            owner="sup-B",
            expected_attachment_id=att.id,
            expected_bridge_session_id=sid,
            expected_attempt=2,
            lease_seconds=60.0,
            now=1020.0,
        )
        is None
    )
    assert store.mark_refresh_parked(tid, request_id=req2.request_id, now=1020.0) is None
    assert store.release_refresh_claim(tid, request_id=req2.request_id, claim_token=park_tok, now=1021.0)
    store.close()


def test_stopped_but_unreaped_session_requires_park_reap_before_sync(tmp_path: Path) -> None:
    store, sup, bridge, ws, task_id = _setup_started_task(tmp_path)
    sid = f"sid-{task_id}"
    req = store.request_cooperative_refresh(task_id, request_id="req-detached", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)

    # Simulate Bridge's non-reaping detach(): status reports "stopped" while the old child
    # process is still alive (busy on first park attempt). Refresh MUST NOT skip parking!
    bridge.states[sid] = "stopped"
    bridge.park_raise_busy = True
    sup.run_cycle(now=1012.0)
    assert ws.sync_calls == []
    assert store.get_refresh_request(task_id).phase == "awaiting_park"  # type: ignore[union-attr]

    # Once the reaping park_session succeeds, sync proceeds and the task resumes cleanly.
    bridge.park_raise_busy = False
    rep = sup.run_cycle(now=1030.0)
    assert any(call[0] == sid for call in bridge.park_calls)
    assert ws.sync_calls == [(f"wt-{task_id}", "owner/repo")]
    assert rep.refreshed_tasks == [task_id]
    assert rep.resumed_tasks == [task_id]
    store.close()


def test_stale_cycle_cannot_cancel_newer_replacement_refresh_request(tmp_path: Path) -> None:
    store, sup, bridge, _ws, task_id = _setup_started_task(tmp_path)
    stale_attempt1_task = store.get_task(task_id)
    att = store.active_attachment(task_id)
    assert stale_attempt1_task is not None and att is not None and stale_attempt1_task.attempt == 1

    # Complete an initial refresh so the task advances cleanly to attempt 2, then open a new
    # refresh request bound to attempt 2.
    req1 = store.request_cooperative_refresh(task_id, request_id="req-old", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req1.request_id, now=1011.0)
    sup.run_cycle(now=1012.0)
    live_task = store.get_task(task_id)
    assert live_task is not None and live_task.attempt == 2 and live_task.status is TaskStatusV2.STARTED

    req2 = store.request_cooperative_refresh(task_id, request_id="req-new", now=1020.0)
    # Stale attempt-1 snapshot enters _reconcile_refresh_started(): MUST NOT cancel req-new!
    sup._reconcile_refresh_started(stale_attempt1_task, att.id, ts=1021.0)
    assert store.get_refresh_request(task_id).phase == "nudge_pending"  # type: ignore[union-attr]

    # Delayed bridge_session_gone cancellation conditioned on req-old / attempt 1 MUST NOT
    # cancel the replacement req-new bound to attempt 2!
    cancelled = store.cancel_refresh_request(
        task_id,
        reason="bridge_session_gone",
        expected_request_id=req1.request_id,
        expected_attachment_id=att.id,
        expected_bridge_session_id=att.bridge_session_id,
        expected_attempt=1,
        now=1022.0,
    )
    assert cancelled is False
    cur_req = store.get_refresh_request(task_id)
    assert cur_req is not None and cur_req.request_id == req2.request_id
    assert cur_req.phase == "nudge_pending"
    store.close()


def test_mixed_version_worktree_provider_refused_before_mutating_git_head(tmp_path: Path) -> None:
    import argparse

    remote_dir = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_dir)], check=True, capture_output=True)
    seed_dir = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote_dir), str(seed_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=seed_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=seed_dir, check=True)
    (seed_dir / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=seed_dir, check=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=seed_dir, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed_dir, check=True)

    wt_dir = tmp_path / "wt"
    subprocess.run(["git", "clone", str(remote_dir), str(wt_dir)], check=True, capture_output=True)
    initial_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    # Push a newer commit upstream so a mutating legacy provider would fast-forward HEAD.
    (seed_dir / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=seed_dir, check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=seed_dir, check=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=seed_dir, check=True)

    # Simulate an older agent-worktrees binary whose `sync` parser lacks `--require-verified-sync`.
    def _legacy_provider_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        parser = argparse.ArgumentParser(prog="agent-worktrees", allow_abbrev=False)
        parser.add_argument("-p", "--project")
        sub = parser.add_subparsers(dest="cmd")
        sp = sub.add_parser("sync", allow_abbrev=False)
        sp.add_argument("--paired", action="store_true")
        sp.add_argument("--worktree-id")
        sp.add_argument("--json", action="store_true")
        try:
            parser.parse_args(list(argv)[1:])
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
            return subprocess.CompletedProcess(
                list(argv), code, "", "agent-worktrees sync: error: unrecognized arguments: --require-verified-sync\n"
            )
        # If parsing ever succeeded on the legacy provider, it would fast-forward Git!
        subprocess.run(["git", "pull", "--ff-only"], cwd=wt_dir, check=True, capture_output=True)
        return subprocess.CompletedProcess(list(argv), 0, json.dumps({"worktree_id": "wt-legacy", "updated": True, "reason": "updated"}), "")

    adapter = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=_legacy_provider_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res = adapter.sync_workspace("wt-legacy", repo="owner/repo")
    assert res["ok"] is False
    assert res["reason"] == "sync-provider-unsupported"
    after_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert after_head == initial_head


def test_release_suspended_and_adopting_resume_respect_refresh_barrier(tmp_path: Path) -> None:
    from agent_dispatch.queue_records import TaskError

    db_path = tmp_path / "barrier_pub.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeRefreshBridge()
    sup = SupervisorV2(
        store=store, bridge=bridge, workspaces=_FakeRefreshWorkspaces(),
        supervisor_id="sup-barrier", repo="owner/repo",
    )
    tid = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)
    req = store.request_cooperative_refresh(tid, request_id="req-bar", now=1002.0)
    store.acknowledge_refresh_update(tid, "sup-barrier", refresh_id=req.request_id, now=1003.0)
    store.mark_refresh_parked(tid, request_id=req.request_id, now=1004.0)

    # TaskQueue.release_suspended() MUST NOT bypass the active update refresh barrier.
    with pytest.raises(TaskError, match="active update refresh"):
        queue.release_suspended(tid, "sup-barrier", reason="premature release", now=1005.0)
    cur = store.get_task(tid)
    assert cur is not None and cur.status is TaskStatusV2.SUSPENDED and cur.monitor_kind == "update"

    # Adopting resume MUST NOT bypass the active update refresh barrier either.
    with pytest.raises(TaskError, match="active update refresh"):
        queue.resume(
            tid,
            "sup-barrier",
            adopt_owner_session_id="adopted-sess",
            now=1006.0,
        )
    cur2 = store.get_task(tid)
    assert cur2 is not None and cur2.status is TaskStatusV2.SUSPENDED and cur2.monitor_kind == "update"
    store.close()


def test_dead_letter_task_cancels_active_refresh_on_terminal_cleanup(tmp_path: Path) -> None:
    store, _sup, _bridge, _ws, tid = _setup_started_task(tmp_path)
    store.request_cooperative_refresh(tid, request_id="req-dl", now=1010.0)
    with store._lock:
        store._conn.execute("UPDATE tasks SET status = 'dead_letter' WHERE id = ?", (tid,))
        store._conn.commit()
    cancelled = store.cancel_refresh_request(
        tid, reason="task_dead_letter", only_if_task_concluded=True, now=1015.0
    )
    assert cancelled is True
    assert store.get_refresh_request(tid).phase == "cancelled"  # type: ignore[union-attr]
    store.close()


def test_unsafe_refresh_request_ids_rejected_at_store_and_http(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app

    db_path = tmp_path / "unsafe_ids.db"
    queue = TaskQueue(db_path)
    app = create_app(queue)
    client = TestClient(app)

    store = TaskStoreV2(db_path)
    sup = SupervisorV2(
        store=store, bridge=_FakeRefreshBridge(), workspaces=_FakeRefreshWorkspaces(),
        supervisor_id="sup-safe-id", repo="owner/repo",
    )
    tid = store.create_task(repo="owner/repo", prompt="work", now=1000.0).task.id
    sup.run_cycle(now=1001.0)

    for bad_id in ("upgrade 1", "req;rm -rf /", "req$(whoami)", "req`id`", "a/b"):
        with pytest.raises(TaskStoreError, match="Invalid refresh request_id"):
            store.preview_cooperative_refresh(tid, request_id=bad_id)
        with pytest.raises(TaskStoreError, match="Invalid refresh request_id"):
            store.request_cooperative_refresh(tid, request_id=bad_id, now=1002.0)
        with pytest.raises(TaskStoreError, match="Invalid refresh request_id"):
            store.acknowledge_refresh_update(tid, "w", refresh_id=bad_id, now=1002.0)
        r_http = client.post(f"/tasks/{tid}/refresh", json={"request_id": bad_id})
        assert r_http.status_code == 422
        r_ack = client.post(
            f"/tasks/{tid}/suspend-for-update", json={"worker_id": "w", "refresh_id": bad_id}
        )
        assert r_ack.status_code == 422
    store.close()



