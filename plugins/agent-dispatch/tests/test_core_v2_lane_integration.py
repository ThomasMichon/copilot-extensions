"""End-to-end integration tests for shared-DB TaskQueue <-> core_v2 SupervisorV2 lane wiring."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from agent_dispatch.core_v2 import (
    BridgeSessionRef,
    BridgeSessionStatus,
    SupervisorV2,
    TaskStatusV2,
    TaskStoreV2,
    can_run_local_headless_lane_v2,
    format_lane_launch_prompt,
    run_local_headless_lane_v2,
)
from agent_dispatch.overrides import set_override
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_relevance import RelevanceScope


class _SharedDbFakeBridge:
    """In-memory KeyedBridgeClient supporting create, park, resume, and idempotent messages."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.ensure_calls: list[tuple[str, str | None, str]] = []
        self.park_calls: list[str] = []
        self.resume_calls: list[str] = []
        self.message_calls: list[tuple[str, str, str | None]] = []
        self.stop_calls: list[str] = []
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
        self._seq += 1
        sid = f"v2-live-{self._seq}"
        self.sessions[sid] = "running"
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        st = self.sessions.get(bridge_session_id)
        if st is None:
            return None
        return BridgeSessionStatus(
            session_id=bridge_session_id,
            state=st,
            pending_queue_count=0,
        )

    def park_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        _ = dedup_key
        self.park_calls.append(bridge_session_id)
        if bridge_session_id in self.sessions:
            self.sessions[bridge_session_id] = "stopped"

    def resume_session(
        self,
        bridge_session_id: str,
        *,
        allow_already_active: bool = False,
    ) -> BridgeSessionRef:
        _ = allow_already_active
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
        self.message_calls.append((bridge_session_id, prompt, idempotency_key))
        self.sessions[bridge_session_id] = "running"
        return {"session_id": bridge_session_id, "delivery_state": "accepted"}

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        _ = dedup_key
        self.stop_calls.append(bridge_session_id)
        self.sessions[bridge_session_id] = "ended"

    def stop_session_by_dedup_key(
        self,
        dedup_key: str,
        *,
        stop_dedup_key: str,
        allow_settled_absent: bool = False,
    ) -> bool:
        _ = (dedup_key, stop_dedup_key, allow_settled_absent)
        return True


class _FakeWorkspaces:
    def __init__(self) -> None:
        self.allocated: list[tuple[str, str, str]] = []
        self.released: list[str] = []
        self._seq = 0

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        self._seq += 1
        wt = f"wt-e2e-{self._seq}"
        self.allocated.append((repo, task_id, dedup_key))
        return wt

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
        _ = task_id
        self.released.append(worktree_id)
        return True

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
        _ = (dedup_key, task_id)
        return True


def test_shared_db_full_multi_round_pr_lifecycle_with_coordinator_and_supervisor_v2(
    tmp_path: Path,
) -> None:
    """Exercise TaskQueue + SupervisorV2 sharing one tasks.db across all 4 PR review legs."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    sup_id = "declared:review:reviewers"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=10.0,
        pickup_timeout_seconds=600.0,
        review_timeout_seconds=1800.0,
        prompt_builder=lambda task: format_lane_launch_prompt(task, supervisor_id=sup_id),
    )

    # Leg 1: Coordinator creates PR review task (same shape as emitter).
    created = queue.create(
        "Review PR #42",
        repo="forge.example/org/app",
        prompt="Perform PR review of org/app#42.",
        labels=["pr-review"],
        dedup_key="review-dispatch:org/app:42",
        exclusive_key="review-dispatch:org/app:42",
        source="recipe",
        origin_ref="review-emitter",
        require_verification=True,
        evaluator_ref="pr-review-verification",
        payload_inline=json.dumps({"kind": "pr-review", "repo": "org/app", "pr_number": 42, "head_sha": "aaa111"}),
        now=100.0,
    )
    assert isinstance(created, Task)
    task_id = created.id

    # SupervisorV2 claims, allocates workspace, launches on Bridge with task_id + worker_id framing.
    r1 = sup.run_cycle(now=105.0)
    assert r1.dispatched == [task_id]
    assert len(bridge.ensure_calls) == 1
    assert task_id in bridge.ensure_calls[0][2]
    assert sup_id in bridge.ensure_calls[0][2]
    coord_task = queue.get(task_id)
    assert coord_task is not None
    assert coord_task.status == "started"
    assert coord_task.owner == sup_id
    assert coord_task.owner_session_id == "v2-live-1"
    assert coord_task.generation == 1

    # Round 1 verdict posted; reviewer ends turn naturally -> auto-suspended & parked!
    bridge.sessions["v2-live-1"] = "idle"
    r_suspend = sup.run_cycle(now=120.0)
    assert r_suspend.auto_suspended == [task_id]
    assert r_suspend.parked_sessions == [task_id]
    assert bridge.sessions["v2-live-1"] == "stopped"
    assert store.count_active_slots(owner=sup_id, repo="forge.example/org/app") == 0

    # Leg 2: Author pushes head bbb222 -> coordinator submit_steer wakes parked session via task_inbox!
    queue.submit_steer(
        task_id,
        fields={"kind": "pr-review-candidate", "candidate": {"head_sha": "bbb222"}},
        sender="review-producer",
        wake_requested=True,
        wake_message="Author pushed bbb222; review delta.",
        now=200.0,
    )
    # Task is queued (preserving active attachment and generation) and inbox has steer.
    assert store.get_task(task_id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    r_resume = sup.run_cycle(now=205.0)
    assert r_resume.resumed_tasks == [task_id]
    assert bridge.resume_calls == ["v2-live-1"]
    assert len(bridge.message_calls) == 1
    assert "bbb222" in bridge.message_calls[0][1]
    assert queue.get(task_id).generation == 1  # type: ignore[union-attr]

    # Suppose reviewer prematurely calls complete while PR is open -> evaluator rejects submission!
    submitted = queue.complete(task_id, sup_id, result={"posted": True}, now=210.0)
    assert submitted.status == "submitted"
    rejected = queue.reject_submission(
        task_id,
        reason="PR remains open; suspend instead of submitting.",
        expected_generation=submitted.generation,
        expected_owner_session_id=submitted.owner_session_id,
        expected_completed_by=submitted.completed_by,
        expected_updated_at=submitted.updated_at,
        now=215.0,
    )
    assert rejected.task.status == "started"
    r_rej = sup.run_cycle(now=220.0)
    assert r_rej.delivered_steers == [task_id]
    assert "PR remains open" in bridge.message_calls[-1][1]

    # Round 2 finishes idle -> auto-suspended & parked again!
    bridge.sessions["v2-live-1"] = "idle"
    r_suspend2 = sup.run_cycle(now=240.0)
    assert r_suspend2.auto_suspended == [task_id]
    assert r_suspend2.parked_sessions == [task_id]

    # Leg 3: PR merges -> emitter relevance check marks obsolete -> wakes parked owner via task_inbox!
    snap = queue.relevance_snapshot(task_id)
    rel = queue.reconcile_task_relevance(
        task_id,
        request_id="rel-merge-42",
        scope=RelevanceScope(repo="forge.example/org/app", source="recipe", origin_ref="review-emitter"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR #42 merged",
        observation_ref="pr:42:merged",
        reporter="review-emitter",
        now=300.0,
    )
    assert rel["decision"] == "closeout_pending"
    assert rel["delivery"] == "pending"
    assert store.get_task(task_id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    r_close_wake = sup.run_cycle(now=305.0)
    assert r_close_wake.resumed_tasks == [task_id]
    assert "PR #42 merged" in bridge.message_calls[-1][1]

    # Worker submits -> evaluator confirms completion -> SupervisorV2 stops Bridge session & releases worktree!
    queue.complete(task_id, sup_id, result={"closed": True}, now=310.0)
    queue.confirm(task_id, actor="evaluator", now=315.0)
    r_cleanup = sup.run_cycle(now=320.0)
    assert "v2-live-1" in bridge.stop_calls
    assert "wt-e2e-1" in workspaces.released
    assert task_id in r_cleanup.cleaned_attachments
    assert store.count_active_slots(owner=sup_id, repo="forge.example/org/app") == 0
    store.close()


def test_can_run_local_headless_lane_v2_and_killswitch_override(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Verify eligibility rules and live overrides.json KillSwitch integration."""
    base_args = argparse.Namespace(
        pool="",
        embody_backend="headless",
        cli_label=[],
        script_label=[],
        restricted_worker=None,
        ci_repair_bindings=None,
        evaluator=None,
        url=None,
        shared=False,
        label=["pr-review"],
        idle_nudge_exempt_label=["pr-review"],
        disposable_cli_label=[],
        headless_agent="pr-reviewer",
        supervisor_id="declared:review:reviewers",
        max_concurrent=1,
        max_attempts=3,
        once=True,
        interval=5.0,
    )
    assert can_run_local_headless_lane_v2(base_args, environ={}) is True
    assert can_run_local_headless_lane_v2(base_args, environ={"AGENT_DISPATCH_CORE_V2": "0"}) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "pool": "host-a"}), environ={}
    ) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "embody_backend": "cli"}), environ={}
    ) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "shared": True}), environ={}
    ) is False

    # Exercise run_local_headless_lane_v2 with overrides.json KillSwitch enabled -> 0 claims.
    db_path = tmp_path / "tasks.db"
    override_file = tmp_path / "overrides.json"
    set_override(override_file, "declared:review:reviewers", disabled=True, reason="maintenance")
    queue = TaskQueue(db_path)
    queue.create("Paused PR", repo="forge.example/org/app", prompt="review", labels=["pr-review"])

    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    monkeypatch.setattr(
        "agent_dispatch.core_v2.lane_runner.create_supervisor_v2",
        lambda **kwargs: (
            TaskStoreV2(kwargs["db_path"]),
            SupervisorV2(
                store=TaskStoreV2(kwargs["db_path"]),
                bridge=bridge,
                workspaces=workspaces,
                supervisor_id=kwargs["supervisor_id"],
                repo=kwargs["repo"],
                target=kwargs["target"],
                labels=kwargs["labels"],
                max_concurrent=kwargs["max_concurrent"],
                paused=kwargs["paused"],
                auto_suspend_on_idle=kwargs["auto_suspend_on_idle"],
            ),
        ),
    )
    emitted: list[Any] = []

    def _capture_emit(payload: object) -> int:
        emitted.append(payload)
        return 0

    rc = run_local_headless_lane_v2(
        base_args,
        repo="forge.example/org/app",
        emit=_capture_emit,
        db_path=db_path,
        override_file=override_file,
    )
    assert rc == 0
    assert emitted and emitted[0]["mode"] == "core_v2"
    assert emitted[0]["spawned"] == []
    assert bridge.ensure_calls == []
