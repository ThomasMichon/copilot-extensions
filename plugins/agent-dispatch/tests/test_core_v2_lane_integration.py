"""End-to-end integration tests for shared-DB TaskQueue <-> core_v2 SupervisorV2 lane wiring."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from agent_dispatch import supervisor_lane_status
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
from agent_dispatch.core_v2 import lane_runner, runtime
from agent_dispatch.epoch_task_queue import EpochTaskQueue
from agent_dispatch.overrides import set_override
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_relevance import RelevanceScope
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused, advance_writer_epoch
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore


class _SharedDbFakeBridge:
    """In-memory KeyedBridgeClient supporting create, park, resume, and idempotent messages."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.keyed_sessions: dict[str, str] = {}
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

    def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
        _ = (dedup_key, if_quiescent)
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
        _ = (stop_dedup_key, allow_settled_absent)
        sid = self.keyed_sessions.get(dedup_key)
        if sid is not None:
            self.stop_session(sid, dedup_key=stop_dedup_key)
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux queue writer epoch custody")
@pytest.mark.parametrize("classic", [False, True])
@pytest.mark.parametrize("changed_store", [0, 1, 2])
def test_selected_supervisor_dispatches_only_while_all_epochs_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, classic: bool, changed_store: int,
) -> None:
    repo = "forge.example/org/app"
    database, steering, relay = (tmp_path / name for name in (
        "tasks.db", "worktree-steers.sqlite3", "worktree-status-relay.sqlite3",
    ))
    paths = (database, steering, relay)
    with closing(TaskQueue(database)) as queue:
        first = queue.create("first", repo=repo, prompt="first")
        assert isinstance(first, Task)
    WorktreeSteerStore(steering).post_worktree_steer("fixture", repo=repo, machine="fixture", card={"title": "first"})
    WorktreeStatusRelayStore(relay).put(repo, "fixture", {"status": "first"}, fetched_at=1, poll_interval_seconds=10)
    for path in paths:
        advance_writer_epoch(path, previous=None, successor=1)

    class CheckedBridge(_SharedDbFakeBridge):
        def ensure_session(self, **kwargs: Any) -> BridgeSessionRef:
            for path in paths:
                with pytest.raises(WriterEpochRefused, match="custody"):
                    advance_writer_epoch(path, previous=1, successor=2)
            return super().ensure_session(**kwargs)

    bridge, workspaces = CheckedBridge(), _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner, "create_supervisor_v2",
        lambda **kw: runtime.create_supervisor_v2(**kw, bridge=bridge, workspaces=workspaces),
    )
    second_ids: list[str] = []
    ticks: list[int] = []

    def bounded_cycles(stop: Event) -> list[tuple[int, Any]]:
        def after_cycle(_interval: float) -> bool:
            ticks.append(len(bridge.ensure_calls))
            if len(ticks) == 1:
                assert ticks == [1]
                with closing(EpochTaskQueue(QueueWriterEpoch(database, 1))) as queue:
                    second = queue.create("second", repo=repo, prompt="must stay queued")
                    assert isinstance(second, Task)
                    second_ids.append(second.id)
                advance_writer_epoch(paths[changed_store], previous=1, successor=2)
                return False
            stop.set()
            return True

        monkeypatch.setattr(stop, "wait", after_cycle)
        return []

    monkeypatch.setattr(lane_runner, "_install_stop_handlers", bounded_cycles)
    if classic:
        monkeypatch.setenv(supervisor_lane_status.PROFILE_ENV, str(tmp_path / "profile.env"))
        monkeypatch.setattr(
            supervisor_lane_status, "serve_classic",
            lambda adapter, interval, _profile, _generation, on_cycle: adapter.serve(
                interval=interval, on_cycle=on_cycle,
            ),
        )
    assert run_local_headless_lane_v2(
        argparse.Namespace(local=True, writer_epoch=1, once=False, max_concurrent=2, interval=0.5),
        repo=repo, emit=lambda _: 0, db_path=database, machine="fixture", override_file=tmp_path / "overrides.json",
    ) == 0
    assert ticks == [1, 1] and len(workspaces.allocated) == 1
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as observed:
        assert observed.execute("SELECT status FROM tasks WHERE id=?", (first.id,)).fetchone() == ("started",)
        assert observed.execute("SELECT status FROM tasks WHERE id=?", (second_ids[0],)).fetchone() == ("queued",)
    for index, path in enumerate(paths):
        if index != changed_store:
            advance_writer_epoch(path, previous=1, successor=2)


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
    assert f"show {task_id}" in bridge.ensure_calls[0][2]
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

    # Suppose reviewer prematurely calls complete while PR is open -> a supervisor cycle
    # running BEFORE verification resolves MUST retain the session (not stop/delete it)!
    submitted = queue.complete(task_id, sup_id, result={"posted": True}, now=210.0)
    assert submitted.status == "submitted"
    sup.run_cycle(now=212.0)
    assert bridge.stop_calls == []
    assert bridge.sessions["v2-live-1"] != "ended"
    assert store.active_attachment(task_id) is not None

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

    # Eligibility rejects unsupported --reject-label, --label-max-attempts, and multi-label lanes,
    # while accepting single-label --charter lanes.
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "reject_label": ["skip"]}), environ={}
    ) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "label_max_attempts": ["pr-review=5"]}), environ={}
    ) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "label": ["pr-review", "maintenance"]}), environ={}
    ) is False
    assert can_run_local_headless_lane_v2(
        argparse.Namespace(**{**vars(base_args), "charter": "pr-reviewer"}), environ={}
    ) is True


def test_migrated_legacy_task_not_misidentified_as_v2_and_admission_filters_enforced(
    tmp_path: Path,
) -> None:
    """Legacy migrated rows keep core_v2_managed=0 and claim_next honors coordinator admission gates."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)

    # Create a legacy suspended task with an attachment BEFORE opening TaskStoreV2.
    legacy = queue.create("Legacy task", repo="forge.example/org/app", prompt="legacy", labels=["pr-review"])
    assert isinstance(legacy, Task)
    queue.claim_one("legacy-worker", repo="forge.example/org/app", task_id=legacy.id)
    queue.start(legacy.id, "legacy-worker", owner_session_id="legacy-sess-1")
    queue.suspend(legacy.id, "legacy-worker", reason="wait")

    # Migrate schema with TaskStoreV2 (copies session_id -> bridge_session_id, core_v2_managed stays 0).
    store = TaskStoreV2(db_path)
    steered = queue.submit_steer(
        legacy.id, fields={"note": "ping"}, sender="operator", wake_requested=True
    )
    # Legacy behavior preserved: status='started', owner='legacy-worker', no task_inbox row!
    assert steered.status == "started"
    assert steered.owner == "legacy-worker"
    assert store.peek_unconsumed_inbox(legacy.id) == []

    # Admission filters: held, awaiting_steer, standing, coordination, and requires tasks are NOT claimed.
    held_task = queue.create("Held", repo="forge.example/org/app", prompt="h", labels=["pr-review"])
    assert isinstance(held_task, Task)
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET hold_reason = 'maintenance' WHERE id = ?", (held_task.id,))

    cap_task = queue.create(
        "GPU task", repo="forge.example/org/app", prompt="g", labels=["pr-review"], requires=["gpu"]
    )
    assert isinstance(cap_task, Task)

    coord_task = queue.create(
        "Coord task",
        repo="forge.example/org/app",
        prompt="c",
        labels=["pr-review"],
        execution_mode="coordination",
    )
    assert isinstance(coord_task, Task)

    awaiting_task = queue.create(
        "Awaiting steer", repo="forge.example/org/app", prompt="w", labels=["pr-review"]
    )
    assert isinstance(awaiting_task, Task)
    with queue._connect() as conn:
        conn.execute("UPDATE tasks SET awaiting_steer = 1 WHERE id = ?", (awaiting_task.id,))

    pinned_wt = queue.create(
        "Pinned worktree",
        repo="forge.example/org/app",
        prompt="p",
        labels=["pr-review"],
        target_worktree="wt-pinned",
    )
    assert isinstance(pinned_wt, Task)

    ordinary = queue.create(
        "Ordinary", repo="forge.example/org/app", prompt="ok", labels=["pr-review"]
    )
    assert isinstance(ordinary, Task)

    claimed = store.claim_next("sup-1", repo="forge.example/org/app", labels=["pr-review"])
    assert claimed is not None
    assert claimed.id == ordinary.id
    # No other ineligible task is claimed.
    assert store.claim_next("sup-1", repo="forge.example/org/app", labels=["pr-review"]) is None
    store.close()


def test_concurrent_rejection_nowake_steer_receipts_framing_and_classic_serve(
    tmp_path: Path,
) -> None:
    """Covers concurrent rejection, no-wake steer gating, V2 wake receipts, prompt framing, and serve()."""
    import threading

    from agent_dispatch.core_v2.lane_runner import _ClassicStatusAdapter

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
        max_concurrent=2,
        prompt_builder=lambda task: format_lane_launch_prompt(task, supervisor_id=sup_id),
    )

    # Prompt already containing task_id (without worker_id) MUST still get framed!
    t1 = queue.create(
        "PR 1",
        repo="forge.example/org/app",
        prompt="Initial prompt",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=10.0,
    )
    t2 = queue.create(
        "PR 2",
        repo="forge.example/org/app",
        prompt="Second PR",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=11.0,
    )
    assert isinstance(t1, Task) and isinstance(t2, Task)
    t1_rec = store.get_task(t1.id)
    assert t1_rec is not None
    t1_with_id = type(t1_rec)(**{**t1_rec.__dict__, "prompt": f"Review {t1.id} thoroughly."})
    framed = format_lane_launch_prompt(t1_with_id, supervisor_id=sup_id)
    assert f"show {t1.id}" in framed
    assert format_lane_launch_prompt(
        type(t1_rec)(**{**t1_rec.__dict__, "prompt": framed}), supervisor_id=sup_id
    ) == framed

    # Launch BOTH concurrent tasks under the same supervisor_id.
    r = sup.run_cycle(now=15.0)
    assert set(r.dispatched) == {t1.id, t2.id}

    # No-wake steer on active t1 stores steer WITHOUT enqueueing into task_inbox.
    queue.submit_steer(
        t1.id,
        fields={"note": "fyi"},
        sender="operator",
        wake_requested=False,
        idempotency_key="req-nowake-1",
        now=20.0,
    )
    assert store.peek_unconsumed_inbox(t1.id) == []
    nowake_receipt = queue.steer_receipt(t1.id, "req-nowake-1")
    assert nowake_receipt is not None
    assert nowake_receipt["wake_status"] == "not_requested"

    # Wake steer on active t1 produces V2 wake receipt: pending -> delivered!
    queue.submit_steer(
        t1.id,
        fields={"note": "urgent"},
        sender="operator",
        wake_requested=True,
        wake_message="Please check urgent note.",
        idempotency_key="req-wake-1",
        now=25.0,
    )
    pending_receipt = queue.steer_receipt(t1.id, "req-wake-1")
    assert pending_receipt is not None
    assert pending_receipt["wake_status"] == "pending"
    r_del = sup.run_cycle(now=30.0)
    assert r_del.delivered_steers == [t1.id]
    delivered_receipt = queue.steer_receipt(t1.id, "req-wake-1")
    assert delivered_receipt is not None
    assert delivered_receipt["wake_status"] == "delivered"
    assert delivered_receipt["consumed_at"] is None
    assert queue.take_steer(t1.id, sup_id, now=31.0) is not None
    assert queue.take_steer(t1.id, sup_id, now=32.0) is not None
    taken_receipt = queue.steer_receipt(t1.id, "req-wake-1")
    assert taken_receipt is not None
    assert taken_receipt["wake_status"] == "delivered"
    assert taken_receipt["consumed_at"] is not None

    # Concurrent rejection: t1 submits while t2 is still STARTED under the SAME supervisor_id.
    sub1 = queue.complete(t1.id, sup_id, result={"posted": True}, now=35.0)
    sup.run_cycle(now=36.0)  # Must retain t1's session while verification is pending!
    assert "v2-live-1" not in bridge.stop_calls
    rej1 = queue.reject_submission(
        t1.id,
        reason="Still open",
        expected_generation=sub1.generation,
        expected_owner_session_id=sub1.owner_session_id,
        expected_completed_by=sub1.completed_by,
        expected_updated_at=sub1.updated_at,
        now=40.0,
    )
    assert rej1.task.status == "started"
    assert sup.run_cycle(now=45.0).delivered_steers == [t1.id]

    # Classic profile adapter implements serve() with start/cycle/failure callbacks.
    events: list[str] = []
    stop_ev = threading.Event()
    calls = 0

    class _FakeSup:
        def run_cycle(self) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            stop_ev.set()
            return type("R", (), {"dispatched": ["t-x"]})()

    adapter = _ClassicStatusAdapter(_FakeSup(), stop_event=stop_ev)
    adapter.serve(
        interval=0.05,
        on_cycle_start=lambda: events.append("start"),
        on_cycle=lambda s: events.append(f"cycle:{s}"),
        on_cycle_failure=lambda: events.append("fail"),
    )
    assert events == ["start", "fail", "start", "cycle:['t-x']"]
    store.close()


def test_lane_runner_honors_env_db_path_max_attempts_zero_and_machine_placement(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers Findings [1], [5], and [6]: AGENT_DISPATCH_DB, machine_matches, --max-attempts 0."""
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    env_db = tmp_path / "custom-env" / "tasks.db"
    env_db.parent.mkdir(parents=True, exist_ok=True)
    queue = TaskQueue(env_db)
    t_local = queue.create(
        "Local host task",
        repo="forge.example/org/app",
        prompt="run locally",
        labels=["pr-review"],
        target_machine="host-a",
        now=10.0,
    )
    t_remote = queue.create(
        "Remote host task",
        repo="forge.example/org/app",
        prompt="run remotely",
        labels=["pr-review"],
        target_machine="host-b",
        now=11.0,
    )
    t_any = queue.create(
        "Unpinned task",
        repo="forge.example/org/app",
        prompt="run anywhere",
        labels=["pr-review"],
        now=12.0,
    )
    assert isinstance(t_local, Task) and isinstance(t_remote, Task) and isinstance(t_any, Task)

    captured_kwargs: dict[str, Any] = {}
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()

    def _spy_create(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        captured_kwargs.update(kwargs)
        kwargs["bridge"] = bridge
        kwargs["workspaces"] = workspaces
        return real_create(**kwargs)

    monkeypatch.setenv("AGENT_DISPATCH_DB", str(env_db))
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy"))
    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_create)
    monkeypatch.setattr(lane_runner, "resolve_machine", lambda: "HOST-A")

    args = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:host-a",
        headless_agent="pr-reviewer",
        max_concurrent=4,
        max_attempts=0,
        once=True,
        charter=None,
    )
    emitted: list[object] = []

    def _emit_capture(obj: object) -> int:
        emitted.append(obj)
        return 0

    rc = run_local_headless_lane_v2(
        args,
        repo="forge.example/org/app",
        emit=_emit_capture,
        override_file=tmp_path / "overrides.json",
    )
    assert rc == 0
    assert Path(captured_kwargs["db_path"]) == env_db
    assert captured_kwargs["max_attempts"] is None
    assert captured_kwargs["target"] == "pr-reviewer"
    assert captured_kwargs["machine"] == "HOST-A"
    assert len(emitted) == 1
    payload = emitted[0]
    assert isinstance(payload, dict)
    assert set(payload["spawned"]) == {t_local.id, t_any.id}
    assert t_remote.id not in payload["spawned"]

    # Confirm max_attempts=None (from --max-attempts 0) retries rather than dead-lettering.
    store = TaskStoreV2(env_db)
    t_retry = queue.create(
        "Retry forever",
        repo="forge.example/org/app",
        prompt="fail once",
        labels=["pr-review"],
        target_machine="host-a",
        now=20.0,
    )
    assert isinstance(t_retry, Task)

    class _FailOnceBridge(_SharedDbFakeBridge):
        def ensure_session(self, **kwargs: Any) -> BridgeSessionRef:
            raise RuntimeError("transient bridge error")

    sup_unlimited = SupervisorV2(
        store=store,
        bridge=_FailOnceBridge(),
        workspaces=_FakeWorkspaces(),
        supervisor_id="lane:host-a",
        repo="forge.example/org/app",
        target="pr-reviewer",
        machine="HOST-A",
        labels=["pr-review"],
        max_concurrent=4,
        max_attempts=captured_kwargs["max_attempts"],
    )
    sup_unlimited.run_cycle(now=25.0)
    after_fail = store.get_task(t_retry.id)
    assert after_fail is not None
    assert after_fail.status is TaskStatusV2.QUEUED
    store.close()


def test_global_worker_admission_and_scoped_holds_gate_v2_while_preserving_cleanup(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers Finding [2]: global worker-admission inhibition and scoped label/agent holds."""
    from agent_dispatch import early_cli
    from agent_dispatch.core_v2.admission import (
        make_lane_paused_predicate,
        make_task_admission_filter,
    )

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy"))
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    sup_id = "lane:holds"
    agents = ("acp", "pr-reviewer")

    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=4,
        paused=make_lane_paused_predicate(
            sup_id, override_file=tmp_path / "overrides.json", agents=agents
        ),
        task_admission_check=make_task_admission_filter(sup_id, agents=agents),
    )

    # First launch a task, complete it, then inhibit worker-admission: cleanup must still run!
    t_done = queue.create(
        "Concluding task", repo="forge.example/org/app", prompt="done", labels=["pr-review"], now=10.0
    )
    assert isinstance(t_done, Task)
    assert sup.run_cycle(now=12.0).dispatched == [t_done.id]
    queue.complete(t_done.id, sup_id, result={"ok": True}, now=14.0)

    t_blocked = queue.create(
        "Blocked label task",
        repo="forge.example/org/app",
        prompt="blocked",
        labels=["pr-review", "paused-area"],
        now=15.0,
    )
    t_open = queue.create(
        "Open task",
        repo="forge.example/org/app",
        prompt="open",
        labels=["pr-review"],
        now=16.0,
    )
    assert isinstance(t_blocked, Task) and isinstance(t_open, Task)

    assert early_cli.dispatch(["actions", "inhibit", "worker-admission", "--reason", "maint"]) == 0
    r_inhibited = sup.run_cycle(now=20.0)
    assert r_inhibited.paused is True
    assert r_inhibited.dispatched == []
    assert r_inhibited.cleaned_attachments == [t_done.id]

    assert early_cli.dispatch(["actions", "clear", "worker-admission"]) == 0
    assert early_cli.dispatch(["actions", "hold", "--label", "paused-area", "--reason", "pause"]) == 0
    r_label_hold = sup.run_cycle(now=25.0)
    assert r_label_hold.paused is False
    assert r_label_hold.dispatched == [t_open.id]
    assert store.get_task(t_blocked.id) is not None
    assert store.get_task(t_blocked.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    assert early_cli.dispatch(["actions", "resume", "--label", "paused-area"]) == 0
    assert early_cli.dispatch(["actions", "hold", "--agent", "pr-reviewer", "--reason", "drain"]) == 0
    r_agent_hold = sup.run_cycle(now=30.0)
    assert r_agent_hold.paused is True
    assert r_agent_hold.dispatched == []

    assert early_cli.dispatch(["actions", "resume", "--agent", "pr-reviewer"]) == 0
    r_resumed = sup.run_cycle(now=35.0)
    assert r_resumed.dispatched == [t_blocked.id]
    store.close()


def test_claim_next_enforces_producer_fences_and_execution_admission_closures(
    tmp_path: Path,
) -> None:
    """Covers Finding [3]: protected-label producer fences & execution-admission closures in V2."""
    from agent_dispatch.execution_effect_adapter import EffectRevocation, ExecutionScope

    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    repo = "forge.example/org/app"
    source = "review-emitter"
    protected_label = "protected-review"

    handoff = queue.handoff_producer_scope(
        repo,
        source,
        producer_id="emitter-1",
        expected_generation=0,
        required_label=protected_label,
    )
    cap = handoff.producer_capability
    assert cap is not None

    valid_task = queue.create(
        "Valid fenced task",
        repo=repo,
        prompt="valid",
        labels=[protected_label],
        source=source,
        producer_scope={"repo": repo, "source": source},
        producer_id="emitter-1",
        producer_generation=1,
        producer_request_id="req-valid-1",
        producer_capability=cap,
        now=10.0,
    )
    assert isinstance(valid_task, Task)

    # Inject an unfenced row carrying the protected label directly into SQLite (bypassing create).
    with queue._connect() as conn:
        conn.execute(
            "INSERT INTO tasks (id, title, prompt, status, repo, labels, source, created_at, updated_at, not_before) "
            "VALUES ('forged-1', 'Forged', 'bad', 'queued', ?, ?, ?, 5.0, 5.0, 0.0)",
            (repo, json.dumps([protected_label]), source),
        )
        conn.commit()

    store = TaskStoreV2(db_path)
    # Must skip the older unfenced row and claim the valid fenced task!
    claimed = store.claim_next("sup-1", repo=repo, labels=[protected_label], now=20.0)
    assert claimed is not None
    assert claimed.id == valid_task.id
    # Forged row remains unclaimable.
    assert store.claim_next("sup-1", repo=repo, labels=[protected_label], now=21.0) is None

    # Now close execution admission for (repo, source): new fenced tasks MUST NOT be claimed!
    valid_after_close = queue.create(
        "After closure",
        repo=repo,
        prompt="closed",
        labels=[protected_label],
        source=source,
        producer_scope={"repo": repo, "source": source},
        producer_id="emitter-1",
        producer_generation=1,
        producer_request_id="req-valid-2",
        producer_capability=cap,
        now=25.0,
    )
    assert isinstance(valid_after_close, Task)
    with queue._connect() as conn:
        coord_id = str(
            conn.execute(
                "SELECT identity FROM workspace_queue_identity WHERE singleton = 1"
            ).fetchone()["identity"]
        )
    scope = ExecutionScope(
        installation="local",
        coordinator=coord_id,
        repository=repo,
        producer_registration="reg-1",
    )
    queue.close_execution_admission(
        EffectRevocation(
            operation_id="close-1",
            scope=scope,
            retiring_mode="automatic",
            destination_mode="manual",
            generation=1,
        ),
        source=source,
        expected_producer_generation=1,
        now=26.0,
    )
    assert store.claim_next("sup-1", repo=repo, labels=[protected_label], now=30.0) is None
    store.close()


def test_v2_reconciliation_ignores_legacy_owned_tasks_and_reservations(tmp_path: Path) -> None:
    """Covers Finding [4]: V2 never parks, cleans up, expires, or claims legacy-owned tasks."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    repo = "forge.example/org/app"

    legacy_susp = queue.create("Legacy suspended", repo=repo, prompt="ls", labels=["pr-review"], now=10.0)
    legacy_held = queue.create("Legacy held", repo=repo, prompt="lh", labels=["pr-review"], now=11.0)
    legacy_reserved = queue.create("Legacy reserved", repo=repo, prompt="lr", labels=["pr-review"], now=12.0)
    assert isinstance(legacy_susp, Task) and isinstance(legacy_held, Task) and isinstance(legacy_reserved, Task)

    queue.claim_one("legacy-w1", repo=repo, task_id=legacy_susp.id, now=15.0)
    queue.start(legacy_susp.id, "legacy-w1", owner_session_id="legacy-sess-susp", now=16.0)
    queue.suspend(legacy_susp.id, "legacy-w1", reason="waiting", now=17.0)

    queue.claim_one("legacy-w2", repo=repo, task_id=legacy_held.id, now=15.0, lease_seconds=5)
    queue.start(legacy_held.id, "legacy-w2", owner_session_id="legacy-sess-held", now=16.0)

    queue.reserve_spawn(legacy_reserved.id, reserved_by="legacy-sup", now=18.0)

    # Open V2 on the shared DB (migration backfills bridge_session_id, leaves core_v2_managed=0).
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    bridge.sessions["legacy-sess-susp"] = "idle"
    bridge.sessions["legacy-sess-held"] = "ended"
    workspaces = _FakeWorkspaces()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="v2-sup",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
    )

    report = sup.run_cycle(now=100.0)
    assert report.dispatched == []
    assert report.parked_sessions == []
    assert report.cleaned_attachments == []
    assert report.expired_leases == []
    assert bridge.park_calls == []
    assert bridge.stop_calls == []
    assert workspaces.released == []
    assert store.list_active_attachments(repo=repo, labels=["pr-review"]) == []
    # Active legacy workers (legacy_held started + legacy_reserved reserving) count against capacity.
    assert store.count_active_slots(owner="v2-sup", repo=repo, labels=["pr-review"]) == 2
    susp_row = queue.get(legacy_susp.id)
    held_row = queue.get(legacy_held.id)
    res_row = queue.get(legacy_reserved.id)
    assert susp_row is not None and susp_row.status == "suspended"
    assert held_row is not None and held_row.status == "started"
    assert res_row is not None and res_row.status == "queued"
    store.close()


def test_active_handoff_mirrors_owner_session_submitted_closeout_and_delayed_rejection(
    tmp_path: Path,
) -> None:
    """Covers Findings [7], [8], and [9]: active handoff sync, submitted closeout, delayed rejection."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    class _HandoffBridge(_SharedDbFakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.handoff_on_next_submit: str | None = None

        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            res = super().submit_prompt(
                bridge_session_id,
                prompt,
                queue=queue,
                caller_id=caller_id,
                idempotency_key=idempotency_key,
            )
            if self.handoff_on_next_submit:
                successor = self.handoff_on_next_submit
                self.handoff_on_next_submit = None
                self.sessions[successor] = "running"
                res["session_id"] = successor
            return res

    bridge = _HandoffBridge()
    workspaces = _FakeWorkspaces()
    sup_id = "lane:round3"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=4,
        review_timeout_seconds=1800.0,
        pickup_timeout_seconds=600.0,
    )

    # --- Finding [7] + Finding [9]: Active steer handoff sync + delayed rejection (>30m) ---
    t_rej = queue.create(
        "Delayed rejection PR",
        repo=repo,
        prompt="review pr 10",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=100.0,
    )
    assert isinstance(t_rej, Task)
    assert sup.run_cycle(now=105.0).dispatched == [t_rej.id]

    bridge.handoff_on_next_submit = "v2-handoff-successor-2"
    queue.submit_steer(
        t_rej.id,
        fields={"note": "handoff check"},
        sender="operator",
        wake_requested=True,
        wake_message="Continue on successor.",
        now=120.0,
    )
    r_handoff = sup.run_cycle(now=125.0)
    assert r_handoff.delivered_steers == [t_rej.id]
    # Both V2 active attachment and coordinator tasks.owner_session_id reflect successor!
    att_after = store.active_attachment(t_rej.id)
    assert att_after is not None and att_after.bridge_session_id == "v2-handoff-successor-2"
    coord_after = queue.get(t_rej.id)
    assert coord_after is not None and coord_after.owner_session_id == "v2-handoff-successor-2"

    # Worker submits at t=200.0; verification rejects AFTER 40 minutes (past 1800s review_timeout)!
    sub = queue.complete(t_rej.id, sup_id, result={"ok": True}, now=200.0)
    assert sub.owner_session_id == "v2-handoff-successor-2"
    rej = queue.reject_submission(
        t_rej.id,
        reason="Missing verification check",
        expected_generation=sub.generation,
        expected_owner_session_id="v2-handoff-successor-2",
        expected_completed_by=sup_id,
        expected_updated_at=sub.updated_at,
        now=2500.0,
    )
    assert rej.task.status == "started"
    rec_after_rej = store.get_task(t_rej.id)
    assert rec_after_rej is not None
    assert rec_after_rej.round_started_at == 2500.0
    assert rec_after_rej.pickup_confirmed_at is None
    assert rec_after_rej.claimed_at is None

    # Next cycle delivers rejection rather than tripping review_timeout!
    bridge.sessions["v2-handoff-successor-2"] = "idle"
    r_delayed = sup.run_cycle(now=2505.0)
    assert r_delayed.timed_out_rounds == []
    assert r_delayed.delivered_steers == [t_rej.id]
    assert bridge.message_calls[-1][0] == "v2-handoff-successor-2"
    assert "Missing verification check" in bridge.message_calls[-1][1]

    # --- Finding [8]: Obsolete while submitted awaiting verification delivers closeout-only ---
    t_obs = queue.create(
        "Obsolete while submitted PR",
        repo=repo,
        prompt="review pr 11",
        labels=["pr-review"],
        source="recipe",
        origin_ref="review-emitter",
        require_verification=True,
        evaluator_ref="eval-1",
        now=2600.0,
    )
    assert isinstance(t_obs, Task)
    assert sup.run_cycle(now=2605.0).dispatched == [t_obs.id]
    obs_att = store.active_attachment(t_obs.id)
    assert obs_att is not None
    queue.complete(t_obs.id, sup_id, result={"posted": True}, now=2610.0)

    # Non-closeout inbox entry while submitted MUST NOT be delivered by closeout-only path.
    store.post_inbox(t_obs.id, body="ordinary steer", kind="steer", sender="op", now=2612.0)
    r_no_closeout = sup.run_cycle(now=2615.0)
    assert t_obs.id not in r_no_closeout.delivered_steers
    assert obs_att.bridge_session_id not in bridge.stop_calls

    # Mark task obsolete while still submitted; even a stopped submitting session resumes for closeout!
    bridge.sessions[obs_att.bridge_session_id] = "stopped"
    snap = queue.relevance_snapshot(t_obs.id)
    rel = queue.reconcile_task_relevance(
        t_obs.id,
        request_id="rel-sub-obs-1",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR merged externally",
        observation_ref="pr:11:merged",
        reporter="review-emitter",
        now=2620.0,
    )
    assert rel["decision"] == "closeout_pending"
    assert rel["delivery"] == "pending"

    r_closeout = sup.run_cycle(now=2625.0)
    assert t_obs.id in r_closeout.delivered_steers
    assert obs_att.bridge_session_id in bridge.resume_calls
    assert bridge.message_calls[-1][0] == obs_att.bridge_session_id
    assert "PR merged externally" in bridge.message_calls[-1][1]
    remaining = store.peek_unconsumed_inbox(t_obs.id)
    assert [e.kind for e in remaining] == ["steer"]
    store.close()


def test_round7_legacy_claim_excludes_retained_v2_tasks(tmp_path: Path) -> None:
    """Woken/retained V2 tasks cannot be stolen by polling or targeted legacy claim_one()."""
    import pytest
    from agent_dispatch.queue_records import TaskError

    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:r7-claim"

    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
    )

    t_v2 = queue.create("Retained V2 PR", repo=repo, prompt="review 1", labels=["pr-review"], now=10.0)
    t_other = queue.create("Other V2 PR", repo=repo, prompt="review 2", labels=["pr-review"], now=11.0)
    assert isinstance(t_v2, Task) and isinstance(t_other, Task)

    assert sup.run_cycle(now=12.0).dispatched == [t_v2.id]
    att = store.active_attachment(t_v2.id)
    assert att is not None

    # Suspend t_v2 and fill V2 capacity with t_other, then wake t_v2 back to queued.
    queue.suspend(t_v2.id, sup_id, reason="awaiting author", now=13.0)
    assert sup.run_cycle(now=14.0).dispatched == [t_other.id]
    queue.submit_steer(t_v2.id, fields={"round": 2}, wake_requested=True, wake_message="New push", now=15.0)
    queued_v2 = queue.get(t_v2.id)
    assert queued_v2 is not None and queued_v2.status == "queued"
    orig_gen = queued_v2.generation

    # Polling legacy worker skips retained V2 task completely; targeted claim raises TaskError.
    assert queue.claim_one("legacy-poller", now=16.0) is None
    with pytest.raises(TaskError, match="core_v2"):
        queue.claim_one("legacy-manual", task_id=t_v2.id, now=16.5)

    # An unrelated non-V2 legacy task is still claimable normally.
    t_legacy = queue.create("Plain legacy", repo=repo, prompt="legacy", labels=["other"], now=17.0)
    assert isinstance(t_legacy, Task)
    claimed = queue.claim_one("legacy-poller", now=18.0)
    assert isinstance(claimed, Task) and claimed.id == t_legacy.id

    # Retained V2 task stays untouched with original attachment intact.
    still_v2 = queue.get(t_v2.id)
    assert still_v2 is not None and still_v2.status == "queued" and still_v2.generation == orig_gen
    assert store.active_attachment(t_v2.id) is not None
    store.close()


def test_round7_pre_attachment_abandon_records_pending_cleanups(tmp_path: Path) -> None:
    """Coordinator abandon while ensure_session() is in flight atomically retains pending cleanups."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:r7-abandon"

    t = queue.create("In-flight launch PR", repo=repo, prompt="review", labels=["pr-review"], now=10.0)
    assert isinstance(t, Task)
    claimed = store.claim_next(sup_id, repo=repo, target="pr-reviewer", labels=["pr-review"], now=11.0)
    assert claimed is not None and claimed.id == t.id
    assert claimed.pending_dedup_key is not None
    dk = claimed.pending_dedup_key
    store.record_pending_workspace(
        t.id, sup_id, expected_attempt=claimed.attempt, worktree_id="wt-inflight-1", now=12.0
    )
    store.record_pending_launch_attempted(t.id, sup_id, expected_attempt=claimed.attempt, now=12.5)

    # Coordinator abandons before bind_attachment() runs.
    queue.abandon(t.id, reason="PR closed mid-launch", permitted=True, now=13.0)
    after = store.get_task(t.id)
    assert after is not None and after.status is TaskStatusV2.ABANDONED
    assert after.pending_dedup_key is None and after.pending_worktree_id is None
    assert not after.pending_launch_attempted

    # Pending session cleanup + workspace cleanup were atomically retained by the trigger.
    assert any(row[0] == dk and row[1] == t.id for row in store.list_session_cleanups(repo=repo))
    assert any(wt == "wt-inflight-1" and tid == t.id for wt, tid in store.list_workspace_cleanups(repo=repo))

    # Next supervisor cycle drains the keyed session cleanup and releases the workspace.
    bridge.keyed_sessions[dk] = "sess-late-1"
    bridge.sessions["sess-late-1"] = "running"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    sup.run_cycle(now=15.0)
    assert "sess-late-1" in bridge.stop_calls
    assert "wt-inflight-1" in workspaces.released
    assert store.list_session_cleanups(repo=repo) == []
    assert store.list_workspace_cleanups(repo=repo) == []
    store.close()


def test_round7_preserve_pending_yield_survives_shared_db_while_coordinator_yield_cleans(
    tmp_path: Path,
) -> None:
    """V2 yield(preserve_pending=True) keeps pending resources; coordinator yield records cleanups."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:r7-yield"

    # Case A: V2 preserve_pending=True retry on shared DB preserves creation key & workspace.
    t_retry = queue.create("Uncertain create", repo=repo, prompt="retry", labels=["pr-review"], now=10.0)
    assert isinstance(t_retry, Task)
    claimed = store.claim_next(sup_id, repo=repo, target="pr-reviewer", labels=["pr-review"], now=11.0)
    assert claimed is not None and claimed.pending_dedup_key is not None
    dk = claimed.pending_dedup_key
    store.record_pending_workspace(
        t_retry.id, sup_id, expected_attempt=claimed.attempt, worktree_id="wt-keep-1", now=12.0
    )
    store.record_pending_launch_attempted(t_retry.id, sup_id, expected_attempt=claimed.attempt, now=12.5)

    yielded = store.yield_task(t_retry.id, sup_id, preserve_pending=True, now=13.0)
    assert yielded.status is TaskStatusV2.QUEUED
    assert yielded.pending_dedup_key == dk
    assert yielded.pending_worktree_id == "wt-keep-1"
    assert yielded.pending_launch_attempted is True
    assert store.list_session_cleanups(repo=repo) == []
    assert store.list_workspace_cleanups(repo=repo) == []

    # Case B: Coordinator yield_task() on an attached V2 task records blocking cleanups and detaches.
    t_coord = queue.create("Coord yield", repo=repo, prompt="yield", labels=["pr-review"], now=20.0)
    assert isinstance(t_coord, Task)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    # Abandon t_retry first so sup focuses on t_coord.
    store.abandon_task(t_retry.id, note="done case A", now=21.0)
    bridge.keyed_sessions[dk] = "sess-case-a"
    bridge.sessions["sess-case-a"] = "running"
    sup.run_cycle(now=22.0)
    att = store.active_attachment(t_coord.id)
    assert att is not None

    queue.yield_task(t_coord.id, sup_id, note="coordinator yield", now=25.0)
    assert store.active_attachment(t_coord.id) is None
    assert any(
        tid == t_coord.id and sid == att.bridge_session_id
        for _, tid, sid in store.list_session_cleanups(repo=repo)
    )
    assert any(
        wt == att.worktree_id and tid == t_coord.id
        for wt, tid in store.list_workspace_cleanups(repo=repo)
    )
    store.close()


def test_round7_v2_submit_task_retains_attached_session_while_awaiting_verification(
    tmp_path: Path,
) -> None:
    """TaskStoreV2.submit_task() with require_verification=True must not stop the Bridge session."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:r7-submit"

    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    t = queue.create(
        "Verified V2 submit",
        repo=repo,
        prompt="review pr 42",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=10.0,
    )
    assert isinstance(t, Task)
    assert sup.run_cycle(now=12.0).dispatched == [t.id]
    att = store.active_attachment(t.id)
    assert att is not None

    # Submit via public TaskStoreV2.submit_task() API.
    submitted = store.submit_task(t.id, sup_id, result={"verdict": "approve"}, now=15.0)
    assert submitted.status is TaskStatusV2.SUBMITTED
    assert store.list_session_cleanups(repo=repo) == []

    # Supervisor cycle must retain session & workspace while awaiting verification.
    sup.run_cycle(now=18.0)
    assert att.bridge_session_id not in bridge.stop_calls
    assert att.worktree_id not in workspaces.released
    assert store.active_attachment(t.id) is not None

    # Verification rejection recovers in the exact same conversation!
    sub_row = queue.get(t.id)
    assert sub_row is not None
    queue.reject_submission(
        t.id,
        reason="Need one more check",
        expected_generation=sub_row.generation,
        expected_owner_session_id=sub_row.owner_session_id,
        expected_completed_by=sub_row.completed_by,
        expected_updated_at=sub_row.updated_at,
        now=20.0,
    )
    bridge.sessions[att.bridge_session_id] = "idle"
    r_rej = sup.run_cycle(now=22.0)
    assert r_rej.delivered_steers == [t.id]
    assert bridge.message_calls[-1][0] == att.bridge_session_id
    assert "Need one more check" in bridge.message_calls[-1][1]

    # Once finally completed, session and workspace are cleanly torn down.
    store.complete_task(t.id, worker=sup_id, result={"verdict": "approve"}, now=25.0)
    sup.run_cycle(now=28.0)
    assert att.bridge_session_id in bridge.stop_calls
    assert att.worktree_id in workspaces.released
    assert store.active_attachment(t.id) is None
    store.close()


def test_legacy_reconcile_liveness_excludes_core_v2_managed_workers(tmp_path: Path) -> None:
    """Round 22 Finding [1]: legacy reconcile_liveness() never probes or suspends healthy V2 workers even with slash-containing supervisor IDs."""
    db_path = tmp_path / "r23-liveness.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"

    # Custom slash-containing supervisor ID that would look like machine/worktree to legacy liveness!
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="local-host/review-lane",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    t_v2 = queue.create("Healthy V2 task", repo=repo, prompt="rev", labels=["pr-review"], now=10.0)
    t_leg = queue.create("Legacy dead task", repo=repo, prompt="leg", labels=["other"], now=11.0)
    assert isinstance(t_v2, Task) and isinstance(t_leg, Task)

    assert sup.run_cycle(now=12.0).dispatched == [t_v2.id]
    queue.claim_one("local-host/missing-wt", repo=repo, task_id=t_leg.id, now=13.0)
    queue.start(t_leg.id, "local-host/missing-wt", owner_session_id="leg-s1", now=14.0)

    probed_worktrees: list[str] = []

    def _always_gone(worktree: str, _machine: str | None, _sid: str | None) -> str:
        probed_worktrees.append(worktree)
        return queue.LIVENESS_GONE

    counts = queue.reconcile_liveness(resolver=_always_gone, now=30.0)
    assert counts["checked"] == 1
    assert probed_worktrees == ["missing-wt"]
    # Healthy V2 task MUST remain started with its owner and attachment completely untouched!
    v2_after = queue.get(t_v2.id)
    assert v2_after is not None and v2_after.status == "started"
    assert v2_after.owner == "local-host/review-lane"
    assert store.active_attachment(t_v2.id) is not None
    # Legacy dead task WAS still reconciled normally.
    leg_after = queue.get(t_leg.id)
    assert leg_after is not None and leg_after.status != "started"
    store.close()


def test_mixed_v2_reconciler_honors_reject_labels_and_never_claims_recipe_reviewer(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Reproduces general-task-worker (--reject-label recipe:reviewer) stealing V2 reviewer tasks."""
    import argparse
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.admission import has_retained_v2_work

    db_path = tmp_path / "tasks.db"
    TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    # 1. Seed ONLY a V2-managed recipe:reviewer task + a workspace cleanup owned by it.
    reviewer_task = store.create_task(
        repo=repo,
        prompt="Review example/repo#42",
        labels=["review-lane", "recipe:reviewer"],
        now=100.0,
    ).task
    store.enqueue_workspace_cleanup("wt-reviewer-1", task_id=reviewer_task.id, repo=repo, now=101.0)

    assert has_retained_v2_work(
        db_path, repo=repo, labels=None, reject_labels=["recipe:reviewer"], machine="host-1"
    ) is False
    assert has_retained_v2_work(
        db_path, repo=repo, labels=["review-lane"], machine="host-1"
    ) is True

    # 2. Add an eligible general V2 task (no rejected labels) and a task with malformed labels JSON.
    general_task = store.create_task(
        repo=repo,
        prompt="General manual task",
        labels=["manual-work"],
        now=102.0,
    ).task
    malformed_task = store.create_task(
        repo=repo,
        prompt="Corrupt labels row",
        labels=[],
        now=103.0,
    ).task
    with store._lock:
        store._conn.execute("UPDATE tasks SET labels = '{not-json' WHERE id = ?", (malformed_task.id,))
        store._conn.commit()

    assert has_retained_v2_work(
        db_path, repo=repo, labels=None, reject_labels=["recipe:reviewer"], machine="host-1"
    ) is True

    bridge = _SharedDbFakeBridge()
    workspaces = _FakeWorkspaces()
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    def _patched_create(**kwargs: Any) -> Any:
        kwargs["bridge"] = bridge
        kwargs["workspaces"] = workspaces
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _patched_create)

    args = argparse.Namespace(
        url=None,
        shared=False,
        local=True,
        label=None,
        reject_label=["host-health", "host-maintenance", "recipe:reviewer"],
        idle_nudge_exempt_label=None,
        wake_filter_command=None,
        idle_nudge_interval=None,
        supervisor_id="declared:worker-pools:general-task-worker",
        headless_agent="task-worker",
        max_concurrent=2,
        max_attempts=3,
        no_heartbeat=False,
        no_pair=False,
        charter=None,
        model=None,
        reasoning_effort=None,
        machine="host-1",
    )

    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db_path, override_file=tmp_path / "ov.json", machine="host-1"
    ) as (reconcile_fn, _gate):
        rep = reconcile_fn()
        assert rep is not None
        assert rep.dispatched == [general_task.id]
        assert rep.cleaned_attachments == []

    # Reviewer task MUST remain completely untouched (queued, attempt=0, owner=None) and its
    # workspace cleanup MUST NOT have been drained by general-task-worker!
    rev_after = store.get_task(reviewer_task.id)
    assert rev_after is not None
    assert rev_after.status is TaskStatusV2.QUEUED
    assert rev_after.attempt == 0
    assert rev_after.owner is None
    assert store.list_workspace_cleanups(repo=repo) == [("wt-reviewer-1", reviewer_task.id)]
    # Malformed labels row MUST fail closed under reject_labels!
    mal_after = store.get_task(malformed_task.id)
    assert mal_after is not None and mal_after.status is TaskStatusV2.QUEUED
    # Make the rejected reviewer task hold an active slot under another lane, then assert BOTH
    # unfiltered (2 slots) and filtered (1 slot) counts so ignored reject_labels would fail.
    claimed_rev = store.claim_next("review-lane-worker", repo=repo, labels=["review-lane"], now=110.0)
    assert claimed_rev is not None and claimed_rev.id == reviewer_task.id
    store.attach_session(reviewer_task.id, bridge_session_id="sid-rev-1", worktree_id="wt-rev-live", now=111.0)
    store.start_task(reviewer_task.id, "review-lane-worker", now=112.0)
    assert store.count_active_slots(repo=repo, machine="host-1") == 2
    assert store.count_active_slots(
        repo=repo,
        machine="host-1",
        reject_labels=["recipe:reviewer"],
        allow_owner="declared:worker-pools:general-task-worker",
    ) == 1

    # Restart regression: if a lane already owns a STARTED V2 task whose label is later added
    # to --reject-label across a restart, mixed_v2_reconciler MUST still discover and settle
    # that owned task (and drain its cleanup upon completion) while refusing new rejected claims!
    db2 = tmp_path / "restart_owned.db"
    TaskQueue(db2)
    store2 = TaskStoreV2(db2)
    owned_sid = "declared:worker-pools:general-task-worker"
    t_owned = store2.create_task(
        repo=repo, prompt="Owned prior work", labels=["recipe:reviewer"], now=200.0
    ).task
    t_new_rejected = store2.create_task(
        repo=repo, prompt="New rejected work", labels=["review-lane", "recipe:reviewer"], now=201.0
    ).task
    claimed_owned = store2.claim_next(owned_sid, repo=repo, now=202.0)
    assert claimed_owned is not None and claimed_owned.id == t_owned.id
    store2.attach_session(t_owned.id, bridge_session_id="sid-owned-1", worktree_id="wt-owned-1", now=203.0)
    store2.start_task(t_owned.id, owned_sid, now=204.0)
    bridge2 = _SharedDbFakeBridge()
    bridge2.sessions["sid-owned-1"] = "running"
    workspaces2 = _FakeWorkspaces()

    def _patched_create_2(**kwargs: Any) -> Any:
        kwargs["bridge"] = bridge2
        kwargs["workspaces"] = workspaces2
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _patched_create_2)
    assert has_retained_v2_work(
        db2, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=owned_sid, machine="host-1"
    ) is True

    # While t_owned is STARTED, restarted lane monitors it (no new claim of t_new_rejected).
    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db2, override_file=tmp_path / "ov2.json", machine="host-1"
    ) as (reconcile_2, _gate_2):
        rep_live = reconcile_2()
        assert rep_live is not None
        assert rep_live.dispatched == []
        assert store2.get_task(t_new_rejected.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]

    # Once t_owned completes, the restarted lane settles its attachment and drains its workspace cleanup.
    store2.complete_task(t_owned.id, worker=owned_sid, result={"ok": True}, now=210.0)
    assert has_retained_v2_work(
        db2, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=owned_sid, machine="host-1"
    ) is True
    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db2, override_file=tmp_path / "ov2.json", machine="host-1"
    ) as (reconcile_3, _gate_3):
        rep_done = reconcile_3()
        assert rep_done is not None
        assert rep_done.dispatched == []
        assert rep_done.cleaned_attachments == [t_owned.id]
    assert store2.active_attachment(t_owned.id) is None
    assert store2.list_workspace_cleanups(repo=repo) == []
    assert store2.get_task(t_new_rejected.id).status is TaskStatusV2.QUEUED  # type: ignore[union-attr]
    store2.close()
    store.close()


def test_mixed_v2_reconciler_overlapping_label_and_reject_label_restart(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Restarting with ``--label review --reject-label review`` must still reconcile owned work and enforce capacity."""
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.admission import has_retained_v2_work
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    db_path = tmp_path / "overlap.db"
    TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"
    sup_id = "declared:worker-pools:review-lane"

    t_owned = store.create_task(repo=repo, prompt="Owned review", labels=["review"], now=100.0).task
    t_fresh = store.create_task(repo=repo, prompt="Fresh review", labels=["review"], now=101.0).task
    claimed = store.claim_next(sup_id, repo=repo, labels=["review"], now=102.0)
    assert claimed is not None and claimed.id == t_owned.id
    store.attach_session(t_owned.id, bridge_session_id="sid-ov-1", worktree_id="wt-ov-1", now=103.0)
    store.start_task(t_owned.id, sup_id, now=104.0)

    bridge = _SharedDbFakeBridge()
    bridge.sessions["sid-ov-1"] = "running"
    workspaces = _FakeWorkspaces()

    def _patched_create(**kwargs: Any) -> Any:
        kwargs["bridge"] = bridge
        kwargs["workspaces"] = workspaces
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _patched_create)

    args = argparse.Namespace(
        url=None,
        shared=False,
        local=True,
        label=["review"],
        reject_label=["review"],
        idle_nudge_exempt_label=None,
        wake_filter_command=None,
        idle_nudge_interval=None,
        supervisor_id=sup_id,
        headless_agent="task-worker",
        max_concurrent=1,
        max_attempts=3,
        no_heartbeat=False,
        no_pair=False,
        charter=None,
        model=None,
        reasoning_effort=None,
        machine="host-1",
    )

    assert has_retained_v2_work(
        db_path, repo=repo, labels=["review"], reject_labels=["review"], owner=sup_id, machine="host-1"
    ) is True

    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db_path, override_file=tmp_path / "ov.json", machine="host-1"
    ) as (reconcile_fn, gate_fn):
        # Capacity gate MUST account for the retained owned slot (1 >= max_concurrent=1).
        assert gate_fn is not None
        assert gate_fn(object()) is False
        rep_live = reconcile_fn()
        assert rep_live is not None
        assert rep_live.dispatched == []
        fresh_mid = store.get_task(t_fresh.id)
        assert fresh_mid is not None and fresh_mid.status is TaskStatusV2.QUEUED

    # After completion, the overlapping-label restart still tears down attachment & workspace cleanly.
    store.complete_task(t_owned.id, worker=sup_id, result={"ok": True}, now=110.0)
    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db_path, override_file=tmp_path / "ov.json", machine="host-1"
    ) as (reconcile_done, _gate_done):
        rep_done = reconcile_done()
        assert rep_done is not None
        assert rep_done.dispatched == []
        assert rep_done.cleaned_attachments == [t_owned.id]

    assert store.active_attachment(t_owned.id) is None
    assert workspaces.released == ["wt-ov-1"]
    fresh_after = store.get_task(t_fresh.id)
    assert fresh_after is not None and fresh_after.status is TaskStatusV2.QUEUED
    assert has_retained_v2_work(
        db_path, repo=repo, labels=["review"], reject_labels=["review"], owner=sup_id, machine="host-1"
    ) is False
    store.close()


def test_mixed_v2_reconciler_owner_cleared_retained_resources_after_reject_label_restart(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Adding ``--reject-label`` on restart must keep suspended attachments, yielded cleanups, and failed pre-STARTED launches visible to their original supervisor without admitting fresh rejected work."""
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.admission import has_retained_v2_work
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    repo = "forge.example/org/app"
    sup_id = "declared:worker-pools:general-task-worker"

    def _make_args() -> argparse.Namespace:
        return argparse.Namespace(
            url=None,
            shared=False,
            local=True,
            label=None,
            reject_label=["recipe:reviewer"],
            idle_nudge_exempt_label=None,
            wake_filter_command=None,
            idle_nudge_interval=None,
            supervisor_id=sup_id,
            headless_agent="task-worker",
            max_concurrent=2,
            max_attempts=3,
            no_heartbeat=False,
            no_pair=False,
            charter=None,
            model=None,
            reasoning_effort=None,
            machine="host-1",
        )

    # 1. Suspended attachment (status='suspended', owner=None) is still discovered, counted, and parked.
    db_susp = tmp_path / "susp.db"
    TaskQueue(db_susp)
    st_susp = TaskStoreV2(db_susp)
    t_susp = st_susp.create_task(repo=repo, prompt="Suspended review", labels=["recipe:reviewer"], now=100.0).task
    t_susp_fresh = st_susp.create_task(repo=repo, prompt="Fresh review", labels=["recipe:reviewer"], now=101.0).task
    c_susp = st_susp.claim_next(sup_id, repo=repo, now=102.0)
    assert c_susp is not None and c_susp.id == t_susp.id
    st_susp.attach_session(t_susp.id, bridge_session_id="sid-susp-1", worktree_id="wt-susp-1", now=103.0)
    st_susp.start_task(t_susp.id, sup_id, now=104.0)
    st_susp.suspend_task(t_susp.id, sup_id, reason="waiting_ci", now=105.0)
    susp_row = st_susp.get_task(t_susp.id)
    assert susp_row is not None and susp_row.status is TaskStatusV2.SUSPENDED and susp_row.owner is None

    assert has_retained_v2_work(
        db_susp, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=sup_id, machine="host-1"
    ) is True
    assert st_susp.count_active_slots(
        repo=repo, machine="host-1", reject_labels=["recipe:reviewer"], allow_owner=sup_id
    ) == 1

    br_susp = _SharedDbFakeBridge()
    br_susp.sessions["sid-susp-1"] = "idle"
    ws_susp = _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner,
        "create_supervisor_v2",
        lambda **kw: real_create(**{**kw, "bridge": br_susp, "workspaces": ws_susp}),
    )
    with lane_runner.mixed_v2_reconciler(
        _make_args(), repo=repo, db_path=db_susp, override_file=tmp_path / "ov_s.json", machine="host-1"
    ) as (reconcile_s, _gate_s):
        rep_s = reconcile_s()
        assert rep_s is not None
        assert rep_s.parked_sessions == [t_susp.id]
        assert rep_s.dispatched == []
    assert br_susp.park_calls == ["sid-susp-1"]
    susp_fresh_after = st_susp.get_task(t_susp_fresh.id)
    assert susp_fresh_after is not None and susp_fresh_after.status is TaskStatusV2.QUEUED
    st_susp.close()

    # 2. Yielded cleanups (status='queued', owner=None) are drained without re-claiming the yielded or fresh task.
    db_yld = tmp_path / "yield.db"
    TaskQueue(db_yld)
    st_yld = TaskStoreV2(db_yld)
    t_yld = st_yld.create_task(repo=repo, prompt="Yielded review", labels=["recipe:reviewer"], now=200.0).task
    t_yld_fresh = st_yld.create_task(repo=repo, prompt="Fresh review", labels=["recipe:reviewer"], now=201.0).task
    c_yld = st_yld.claim_next(sup_id, repo=repo, now=202.0)
    assert c_yld is not None and c_yld.id == t_yld.id
    st_yld.attach_session(t_yld.id, bridge_session_id="sid-yld-1", worktree_id="wt-yld-1", now=203.0)
    st_yld.start_task(t_yld.id, sup_id, now=204.0)
    st_yld.yield_task(t_yld.id, sup_id, note="worker_yield", now=205.0)
    yld_row = st_yld.get_task(t_yld.id)
    assert yld_row is not None and yld_row.status is TaskStatusV2.QUEUED and yld_row.owner is None
    assert len(st_yld.list_workspace_cleanups(repo=repo)) == 1

    assert has_retained_v2_work(
        db_yld, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=sup_id, machine="host-1"
    ) is True

    br_yld = _SharedDbFakeBridge()
    br_yld.sessions["sid-yld-1"] = "running"
    ws_yld = _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner,
        "create_supervisor_v2",
        lambda **kw: real_create(**{**kw, "bridge": br_yld, "workspaces": ws_yld}),
    )
    with lane_runner.mixed_v2_reconciler(
        _make_args(), repo=repo, db_path=db_yld, override_file=tmp_path / "ov_y.json", machine="host-1"
    ) as (reconcile_y, _gate_y):
        rep_y = reconcile_y()
        assert rep_y is not None
        assert rep_y.dispatched == []
        assert rep_y.cleaned_attachments == [t_yld.id]
    assert br_yld.stop_calls == ["sid-yld-1"]
    assert ws_yld.released == ["wt-yld-1"]
    assert st_yld.list_workspace_cleanups(repo=repo) == []
    # Yielded task & fresh task MUST remain QUEUED and once cleanups drain, no retained work remains.
    yld_after = st_yld.get_task(t_yld.id)
    yld_fresh_after = st_yld.get_task(t_yld_fresh.id)
    assert yld_after is not None and yld_after.status is TaskStatusV2.QUEUED
    assert yld_fresh_after is not None and yld_fresh_after.status is TaskStatusV2.QUEUED
    assert has_retained_v2_work(
        db_yld, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=sup_id, machine="host-1"
    ) is False
    st_yld.close()

    # 3. Failed pre-STARTED launch (NO 'started' event; only 'claimed') keeps uncertain launch & cleanups visible.
    db_pre = tmp_path / "prestart.db"
    TaskQueue(db_pre)
    st_pre = TaskStoreV2(db_pre)
    t_uncertain = st_pre.create_task(repo=repo, prompt="Uncertain pre-start", labels=["recipe:reviewer"], now=300.0).task
    t_pre_cleanup = st_pre.create_task(repo=repo, prompt="Pre-start cleanup", labels=["recipe:reviewer"], now=301.0).task
    t_pre_fresh = st_pre.create_task(repo=repo, prompt="Fresh review", labels=["recipe:reviewer"], now=302.0).task

    c_unc = st_pre.claim_next(sup_id, repo=repo, now=303.0)
    assert c_unc is not None and c_unc.id == t_uncertain.id
    st_pre.record_pending_workspace(
        t_uncertain.id, sup_id, expected_attempt=c_unc.attempt, worktree_id="wt-unc-1", now=304.0
    )
    st_pre.record_pending_launch_attempted(t_uncertain.id, sup_id, expected_attempt=c_unc.attempt, now=305.0)
    st_pre.yield_claimed_attempt(
        t_uncertain.id,
        sup_id,
        expected_attempt=c_unc.attempt,
        note="uncertain_bridge_timeout",
        retry_after=10.0,
        preserve_pending=True,
        launch_attempted=True,
        now=306.0,
    )

    c_cln = st_pre.claim_next(sup_id, repo=repo, now=307.0)
    assert c_cln is not None and c_cln.id == t_pre_cleanup.id
    st_pre.record_pending_workspace(
        t_pre_cleanup.id, sup_id, expected_attempt=c_cln.attempt, worktree_id="wt-pre-cln-1", now=308.0
    )
    st_pre.yield_task(
        t_pre_cleanup.id,
        sup_id,
        note="pre_started_failure",
        now=309.0,
    )

    unc_row = st_pre.get_task(t_uncertain.id)
    cln_row = st_pre.get_task(t_pre_cleanup.id)
    assert unc_row is not None and unc_row.status is TaskStatusV2.QUEUED and unc_row.owner is None
    assert cln_row is not None and cln_row.status is TaskStatusV2.QUEUED and cln_row.owner is None
    # Verify neither pre-STARTED task has a 'started' event.
    assert not any(ev.to_status == "started" for ev in st_pre.list_events(t_uncertain.id))
    assert not any(ev.to_status == "started" for ev in st_pre.list_events(t_pre_cleanup.id))

    assert has_retained_v2_work(
        db_pre, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=sup_id, machine="host-1"
    ) is True
    assert [t.id for t in st_pre.list_pending_unattached_launches(
        repo=repo, machine="host-1", reject_labels=["recipe:reviewer"], allow_owner=sup_id, now=310.0
    )] == [t_uncertain.id]
    assert st_pre.count_active_slots(
        repo=repo, machine="host-1", reject_labels=["recipe:reviewer"], allow_owner=sup_id
    ) == 1

    br_pre = _SharedDbFakeBridge()
    ws_pre = _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner,
        "create_supervisor_v2",
        lambda **kw: real_create(**{**kw, "bridge": br_pre, "workspaces": ws_pre}),
    )
    with lane_runner.mixed_v2_reconciler(
        _make_args(), repo=repo, db_path=db_pre, override_file=tmp_path / "ov_p.json", machine="host-1"
    ) as (reconcile_p, _gate_p):
        rep_p = reconcile_p()
        assert rep_p is not None
        # Step 1 drains pre-STARTED failure cleanup and Step 2b reclaims the timed-out
        # uncertain pre-STARTED launch (enqueuing its teardown), without claiming fresh work.
        assert rep_p.dispatched == []
        assert rep_p.cleaned_attachments == [t_pre_cleanup.id]
        assert rep_p.timed_out_rounds == [t_uncertain.id]
        # Next cycle drains the reclaimed uncertain launch's session & workspace cleanups too.
        rep_p2 = reconcile_p()
        assert rep_p2 is not None
        assert rep_p2.dispatched == []
        assert rep_p2.cleaned_attachments == [t_uncertain.id]

    assert set(ws_pre.released) == {"wt-pre-cln-1", "wt-unc-1"}
    assert st_pre.list_workspace_cleanups(repo=repo) == []
    assert st_pre.list_session_cleanups(repo=repo) == []
    pre_unc_after = st_pre.get_task(t_uncertain.id)
    pre_cln_after = st_pre.get_task(t_pre_cleanup.id)
    pre_fresh_after = st_pre.get_task(t_pre_fresh.id)
    assert pre_unc_after is not None and pre_unc_after.status is TaskStatusV2.QUEUED
    assert pre_cln_after is not None and pre_cln_after.status is TaskStatusV2.QUEUED
    assert pre_fresh_after is not None and pre_fresh_after.status is TaskStatusV2.QUEUED
    assert has_retained_v2_work(
        db_pre, repo=repo, labels=None, reject_labels=["recipe:reviewer"], owner=sup_id, machine="host-1"
    ) is False
    st_pre.close()


def test_two_reject_only_lanes_without_explicit_supervisor_id_do_not_share_ownership(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Two reject-only lanes on the same repo without ``--supervisor-id`` must derive distinct identities."""
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    db_path = tmp_path / "two_lanes.db"
    TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    # Lane A rejects 'alpha' (so it owns 'beta' tasks); Lane B rejects 'beta' (so it rejects 'beta' tasks).
    t_beta_cleanup = store.create_task(repo=repo, prompt="Beta cleanup", labels=["beta"], now=100.0).task
    t_beta_uncertain = store.create_task(repo=repo, prompt="Beta uncertain", labels=["beta"], now=101.0).task

    def _lane_args(reject: str) -> argparse.Namespace:
        return argparse.Namespace(
            url=None,
            shared=False,
            local=True,
            label=None,
            reject_label=[reject],
            idle_nudge_exempt_label=None,
            wake_filter_command=None,
            idle_nudge_interval=None,
            supervisor_id=None,
            headless_agent="task-worker",
            max_concurrent=2,
            max_attempts=3,
            no_heartbeat=False,
            no_pair=False,
            charter=None,
            model=None,
            reasoning_effort=None,
            machine="host-1",
        )

    lane_a_id = lane_runner._default_supervisor_id(repo, [], ["alpha"])
    lane_b_id = lane_runner._default_supervisor_id(repo, [], ["beta"])
    assert lane_a_id != lane_b_id

    # Lane A claims & yields t_beta_cleanup (creating workspace cleanup) and creates an uncertain launch on t_beta_uncertain.
    c1 = store.claim_next(lane_a_id, repo=repo, reject_labels=["alpha"], now=102.0)
    assert c1 is not None and c1.id == t_beta_cleanup.id
    store.record_pending_workspace(t_beta_cleanup.id, lane_a_id, expected_attempt=c1.attempt, worktree_id="wt-a-1", now=103.0)
    store.yield_task(t_beta_cleanup.id, lane_a_id, note="lane_a_yield", retry_after=10.0, now=104.0)

    c2 = store.claim_next(lane_a_id, repo=repo, reject_labels=["alpha"], now=105.0)
    assert c2 is not None and c2.id == t_beta_uncertain.id
    store.record_pending_workspace(t_beta_uncertain.id, lane_a_id, expected_attempt=c2.attempt, worktree_id="wt-a-2", now=106.0)
    store.record_pending_launch_attempted(t_beta_uncertain.id, lane_a_id, expected_attempt=c2.attempt, now=107.0)
    store.yield_claimed_attempt(
        t_beta_uncertain.id,
        lane_a_id,
        expected_attempt=c2.attempt,
        note="uncertain",
        retry_after=0.0,
        preserve_pending=True,
        launch_attempted=True,
        now=108.0,
    )

    # Lane B (--reject-label beta, no --supervisor-id) MUST NOT see, count, retry, or drain Lane A's beta tasks!
    br_b = _SharedDbFakeBridge()
    ws_b = _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner,
        "create_supervisor_v2",
        lambda **kw: real_create(**{**kw, "bridge": br_b, "workspaces": ws_b}),
    )
    assert store.count_active_slots(
        repo=repo, machine="host-1", reject_labels=["beta"], allow_owner=lane_b_id
    ) == 0
    with lane_runner.mixed_v2_reconciler(
        _lane_args("beta"), repo=repo, db_path=db_path, override_file=tmp_path / "ov_b.json", machine="host-1"
    ) as (reconcile_b, _gate_b):
        assert reconcile_b() is None
    assert ws_b.released == []
    assert len(store.list_workspace_cleanups(repo=repo)) == 1
    assert [t.id for t in store.list_pending_unattached_launches(
        repo=repo, machine="host-1", reject_labels=["alpha"], allow_owner=lane_a_id, now=109.0
    )] == [t_beta_uncertain.id]
    store.close()


def test_wake_after_park_resumes_previously_owned_task_after_reject_label_restart(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """A task suspended, parked, and then woken after adding ``--reject-label`` must resume via capacity-gated claim without admitting fresh rejected work."""
    import time

    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    db_path = tmp_path / "wake_after_park.db"
    TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"
    sup_id = "declared:worker-pools:general-task-worker"
    now = time.time()

    t_owned = store.create_task(repo=repo, dedup_key="pr:wake-park", prompt="Owned review", labels=["recipe:reviewer"], now=now - 10.0).task
    t_fresh = store.create_task(repo=repo, prompt="Fresh review", labels=["recipe:reviewer"], now=now - 9.0).task

    c = store.claim_next(sup_id, repo=repo, now=now - 8.0)
    assert c is not None and c.id == t_owned.id
    store.attach_session(t_owned.id, bridge_session_id="sid-wp-1", worktree_id="wt-wp-1", now=now - 7.0)
    store.start_task(t_owned.id, sup_id, now=now - 6.0)
    store.suspend_task(t_owned.id, sup_id, reason="waiting_ci", now=now - 5.0)

    bridge = _SharedDbFakeBridge()
    bridge.sessions["sid-wp-1"] = "idle"
    workspaces = _FakeWorkspaces()
    monkeypatch.setattr(
        lane_runner,
        "create_supervisor_v2",
        lambda **kw: real_create(**{**kw, "bridge": bridge, "workspaces": workspaces}),
    )

    args = argparse.Namespace(
        url=None,
        shared=False,
        local=True,
        label=None,
        reject_label=["recipe:reviewer"],
        idle_nudge_exempt_label=None,
        wake_filter_command=None,
        idle_nudge_interval=None,
        supervisor_id=sup_id,
        headless_agent="task-worker",
        max_concurrent=1,
        max_attempts=3,
        no_heartbeat=False,
        no_pair=False,
        charter=None,
        model=None,
        reasoning_effort=None,
        machine="host-1",
    )

    # Restarted lane with --reject-label parks the suspended session first.
    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db_path, override_file=tmp_path / "ov_wp.json", machine="host-1"
    ) as (reconcile_park, _gate_park):
        rep_park = reconcile_park()
        assert rep_park is not None
        assert rep_park.parked_sessions == [t_owned.id]
    parked_row = store.get_task(t_owned.id)
    assert parked_row is not None and parked_row.parked_at is not None

    # External event wakes the parked suspended task (status='queued', parked_at preserved, pending_launch cleared).
    woke = store.update_or_wake_task(
        repo=repo,
        dedup_key="pr:wake-park",
        steer_body="New review comment arrived",
        sender="pr-master",
        now=time.time(),
    )
    assert woke is not None and woke.action == "woke_suspended"
    woken_row = store.get_task(t_owned.id)
    assert woken_row is not None and woken_row.status is TaskStatusV2.QUEUED and woken_row.parked_at is not None

    # Capacity-gated claim resumes t_owned's retained attachment, while t_fresh stays strictly rejected!
    with lane_runner.mixed_v2_reconciler(
        args, repo=repo, db_path=db_path, override_file=tmp_path / "ov_wp.json", machine="host-1"
    ) as (reconcile_wake, _gate_wake):
        rep_wake = reconcile_wake()
        assert rep_wake is not None
        assert rep_wake.resumed_tasks == [t_owned.id]
        assert rep_wake.dispatched == [t_owned.id]
        assert t_fresh.id not in rep_wake.dispatched

    resumed_row = store.get_task(t_owned.id)
    fresh_row = store.get_task(t_fresh.id)
    assert resumed_row is not None and resumed_row.status is TaskStatusV2.STARTED
    assert fresh_row is not None and fresh_row.status is TaskStatusV2.QUEUED
    assert bridge.resume_calls == ["sid-wp-1"]
    store.close()

