"""Acceptance tests for Pass-1 cooperative runtime & guidance refresh (``core_v2``)."""

from __future__ import annotations

import json
import subprocess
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
    # Idempotent replay of valid acknowledgment succeeds cleanly.
    t1, r1 = store.acknowledge_refresh_update(task_id, "w", refresh_id="req-dup", now=1014.0)
    t2, r2 = store.acknowledge_refresh_update(task_id, "w", refresh_id="req-dup", now=1015.0)
    assert t1.status is TaskStatusV2.SUSPENDED and t2.status is TaskStatusV2.SUSPENDED
    assert r1.phase == r2.phase == "awaiting_park"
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

    # Exclusive key must remain held while parked for workspace sync.
    other_id = store.create_task(
        repo="owner/repo", prompt="other", exclusive_key="pr-review:123", now=1012.5
    ).task.id
    with store._lock:
        holder = conflicting_core_v2_exclusive_holder(store._conn, other_id, "pr-review:123")
    assert holder == task_id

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
    assert workspaces.sync_calls == []
    cur = store.get_refresh_request(task_id)
    assert cur is not None and cur.phase == "awaiting_park"

    # Now simulate Bridge 404 (session gone) -> must NOT sync workspace, must cancel refresh.
    bridge.park_raise_busy = False
    bridge.session_missing = True
    sup.run_cycle(now=1015.0)
    assert workspaces.sync_calls == []
    cur2 = store.get_refresh_request(task_id)
    assert cur2 is not None and cur2.phase == "cancelled"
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

    # Verify SupervisorV2 holds the task cleanly on sync refusal.
    store, sup, bridge, _ws, task_id = _setup_started_task(tmp_path, sync_result=res)
    req = store.request_cooperative_refresh(task_id, request_id="req-hold", now=1010.0)
    store.acknowledge_refresh_update(task_id, "w", refresh_id=req.request_id, now=1011.0)
    bridge.states[f"sid-{task_id}"] = "stopped"
    sup.run_cycle(now=1012.0)
    held_task = store.get_task(task_id)
    held_req = store.get_refresh_request(task_id)
    assert held_task is not None and held_task.status is TaskStatusV2.SUSPENDED
    assert held_task.hold_reason == f"refresh-sync-blocked:{expected_reason}"
    assert held_req is not None and held_req.phase == "held"
    store.close()


def test_worktree_sync_genuinely_unpaired_falls_back_to_single_sync() -> None:
    calls: list[list[str]] = []

    def fake_runner(argv: Any, _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "--paired" in argv:
            return subprocess.CompletedProcess(
                list(argv),
                1,
                json.dumps({"ok": False, "reason": "pair-unavailable", "detail": "paired checkout is unavailable"}),
                "",
            )
        return subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({"worktree_id": "wt-unpaired", "updated": True, "reason": "updated", "behind": 2}),
            "",
        )

    adapter = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=fake_runner,
        default_project="demo",
        project_map={"owner/repo": "demo"},
    )
    res = adapter.sync_workspace("wt-unpaired", repo="owner/repo")
    assert res["ok"] is True
    assert res["paired"] is False
    assert res["updated"] is True
    assert len(calls) == 2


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

    # Bridge finishes stopping; a fresh SupervisorV2 instance finishes sync + resume once.
    bridge.states[f"sid-{task_id}"] = "stopped"
    rep = make_sup().run_cycle(now=1008.0)
    assert rep.refreshed_tasks == [task_id]
    assert rep.resumed_tasks == [task_id]
    assert len(workspaces.sync_calls) == 1
    assert len(bridge.resume_calls) == 1
    assert store.get_refresh_request(task_id).phase == "completed"  # type: ignore[union-attr]
    store.close()


def test_coordinator_http_refresh_and_suspend_for_update_routes(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_dispatch.coordinator import create_app

    db_path = tmp_path / "coord.db"
    queue = TaskQueue(db_path)
    app = create_app(queue)
    client = TestClient(app)

    store = TaskStoreV2(db_path)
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
    store.close()
