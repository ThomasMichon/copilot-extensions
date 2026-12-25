"""Regression tests covering Round 3 review findings for default-on ``core_v2``."""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path
from typing import Any

from agent_dispatch import early_cli
from agent_dispatch.core_v2 import (
    BridgeSessionRef,
    BridgeSessionStatus,
    SupervisorV2,
    TaskStoreV2,
    can_run_local_headless_lane_v2,
    run_local_headless_lane_v2,
)
from agent_dispatch.core_v2.admission import (
    make_lane_paused_predicate,
    make_task_admission_filter,
)
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_relevance import RelevanceScope


class _FakeBridge:
    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.ensure_calls: list[tuple[str, str | None, str]] = []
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
        sid = f"v2-r4-{self._seq}"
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
        self.released: list[str] = []
        self._seq = 0

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        _ = (repo, task_id, dedup_key)
        self._seq += 1
        return f"wt-r4-{self._seq}"

    def release_workspace(
        self, worktree_id: str, *, task_id: str, repo: str | None = None
    ) -> bool:
        _ = (task_id, repo)
        self.released.append(worktree_id)
        return True

    def release_workspace_by_dedup_key(
        self, dedup_key: str, *, task_id: str, repo: str | None = None
    ) -> bool:
        _ = (dedup_key, task_id, repo)
        return True


def test_detached_suspended_v2_task_steer_recovers_via_replacement_launch(
    tmp_path: Path,
) -> None:
    """Finding [1]: detach -> coordinator steer -> queued V2 recovery -> replacement session."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"

    t = queue.create("PR 1", repo=repo, prompt="review", labels=["pr-review"], now=10.0)
    assert isinstance(t, Task)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="lane:1",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    assert sup.run_cycle(now=15.0).dispatched == [t.id]
    first_att = store.active_attachment(t.id)
    assert first_att is not None

    # Session goes idle -> auto-suspended -> permanently disappears from Bridge (404).
    bridge.sessions[first_att.bridge_session_id] = "idle"
    assert sup.run_cycle(now=20.0).auto_suspended == [t.id]
    del bridge.sessions[first_att.bridge_session_id]
    sup.run_cycle(now=400.0)
    assert store.active_attachment(t.id) is None
    assert queue.get(t.id).owner_session_id is None  # type: ignore[union-attr]

    # Coordinator steer on attachment-less V2 task must wake to QUEUED, NOT owner-less STARTED!
    steered = queue.submit_steer(
        t.id,
        fields={"head_sha": "abc123"},
        sender="emitter",
        wake_requested=True,
        wake_message="New commit pushed.",
        now=410.0,
    )
    assert steered.status == "queued"
    assert steered.owner is None
    assert len(store.peek_unconsumed_inbox(t.id)) == 1

    # Supervisor claims and launches a replacement Bridge session!
    r_replace = sup.run_cycle(now=420.0)
    assert r_replace.dispatched == [t.id]
    new_att = store.active_attachment(t.id)
    assert new_att is not None and new_att.bridge_session_id != first_att.bridge_session_id
    store.close()


def test_submitted_obsolete_closeout_executes_valid_abandon_and_preserves_ordinary_delivery(
    tmp_path: Path,
) -> None:
    """Findings [2] and [7]: submitted closeout command executes cleanly & isolates ordinary delivery."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:closeout"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
    )

    t = queue.create(
        "PR 2",
        repo=repo,
        prompt="review pr 2",
        labels=["pr-review"],
        source="recipe",
        origin_ref="review-emitter",
        require_verification=True,
        evaluator_ref="eval-1",
        now=10.0,
    )
    assert isinstance(t, Task)
    assert sup.run_cycle(now=15.0).dispatched == [t.id]
    att = store.active_attachment(t.id)
    assert att is not None

    # Simulate an ordinary steer whose pending_delivery_key survived submission!
    ord_entry = store.post_inbox(t.id, body="ordinary goal steer", kind="steer", sender="op", now=18.0)
    store.record_pending_delivery(
        t.id,
        sup_id,
        expected_attempt=1,
        delivery_key="dispatch-steer:ord:1",
        delivery_prompt="DO NOT REPLAY AS CLOSEOUT",
        inbox_ids=(ord_entry.id,),
        now=19.0,
    )

    queue.complete(t.id, sup_id, result={"verdict": "ok"}, now=20.0)
    snap = queue.relevance_snapshot(t.id)
    rel = queue.reconcile_task_relevance(
        t.id,
        request_id="rel-obs-sub-2",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR merged",
        observation_ref="pr:2:merged",
        reporter="review-emitter",
        now=25.0,
    )
    assert rel["decision"] == "closeout_pending"

    r_close = sup.run_cycle(now=30.0)
    assert r_close.delivered_steers == [t.id]
    delivered_sid, delivered_text, _ = bridge.message_calls[-1]
    assert delivered_sid == att.bridge_session_id
    assert "DO NOT REPLAY AS CLOSEOUT" not in delivered_text
    assert f"agent-dispatch abandon {t.id} --permit" in delivered_text
    # Uncertain ordinary pending_delivery_key is preserved untouched!
    rec = store.get_task(t.id)
    assert rec is not None and rec.pending_delivery_key == "dispatch-steer:ord:1"

    # Actually parse and execute the generated abandon command against TaskQueue!
    match = re.search(r"`(agent-dispatch abandon [^`]+)`", delivered_text)
    assert match is not None
    argv = shlex.split(match.group(1))
    assert argv[:3] == ["agent-dispatch", "abandon", t.id]
    assert "--permit" in argv
    assert "--worker-id" not in argv
    reason_idx = argv.index("--reason")
    abandoned = queue.abandon(
        t.id,
        permitted=True,
        reason=argv[reason_idx + 1],
        now=35.0,
    )
    assert abandoned.status == "abandoned"

    # Next supervisor cycle tears down the Bridge session and releases the workspace!
    r_clean = sup.run_cycle(now=40.0)
    assert r_clean.cleaned_attachments == [t.id]
    assert att.bridge_session_id in bridge.stop_calls
    assert att.worktree_id is not None and att.worktree_id in workspaces.released
    store.close()


def test_paused_started_closeout_does_not_leak_ordinary_steers_or_persisted_delivery(
    tmp_path: Path,
) -> None:
    """Finding [6]: closeout-only bypass under pause/hold leaves ordinary steers untouched."""
    db_path = tmp_path / "tasks.db"
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    paused_flag = [False]
    sup_id = "lane:paused-closeout"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        paused=lambda: paused_flag[0],
    )
    created = store.create_task(repo=repo, prompt="work", labels=["pr-review"], now=10.0)
    tid = created.task.id
    assert sup.run_cycle(now=15.0).dispatched == [tid]

    # Persist an ordinary steer delivery AND enqueue another ordinary steer + a closeout, then pause!
    ord1 = store.post_inbox(tid, body="ordinary-1", kind="steer", sender="op", now=20.0)
    store.record_pending_delivery(
        tid,
        sup_id,
        expected_attempt=1,
        delivery_key="dispatch-steer:ord-hold:1",
        delivery_prompt="ORDINARY HELD PAYLOAD",
        inbox_ids=(ord1.id,),
        now=21.0,
    )
    store.post_inbox(tid, body="ordinary-2", kind="steer", sender="op", now=22.0)
    store.post_inbox(tid, body="STOP NOW: obsolete", kind="closeout", sender="emitter", now=23.0)
    # Mark session idle so persisted ordinary delivery must NOT settle while paused.
    att = store.active_attachment(tid)
    assert att is not None
    bridge.sessions[att.bridge_session_id] = "idle"
    paused_flag[0] = True

    r = sup.run_cycle(now=25.0)
    assert r.delivered_steers == [tid]
    assert len(bridge.message_calls) == 1
    assert "STOP NOW: obsolete" in bridge.message_calls[0][1]
    assert "ordinary-1" not in bridge.message_calls[0][1]
    assert "ordinary-2" not in bridge.message_calls[0][1]
    assert "ORDINARY HELD PAYLOAD" not in bridge.message_calls[0][1]
    remaining = store.peek_unconsumed_inbox(tid)
    assert [e.kind for e in remaining] == ["steer", "steer"]
    after = store.get_task(tid)
    assert after is not None and after.pending_delivery_key == "dispatch-steer:ord-hold:1"
    store.close()


def test_reclaim_timed_out_round_clears_legacy_custody_and_unblocks_obsolete_abandon(
    tmp_path: Path,
) -> None:
    """Finding [5]: reclaim_timed_out_round clears owner_session_id & lease_expires_at."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"

    t = queue.create(
        "PR 5",
        repo=repo,
        prompt="review",
        labels=["pr-review"],
        source="recipe",
        origin_ref="review-emitter",
        now=10.0,
    )
    assert isinstance(t, Task)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="lane:reclaim",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        review_timeout_seconds=60.0,
    )
    assert sup.run_cycle(now=15.0).dispatched == [t.id]
    assert queue.get(t.id).owner_session_id is not None  # type: ignore[union-attr]

    # Round times out -> reclaimed cleanly; legacy owner_session_id & lease_expires_at cleared!
    r_to = sup.run_cycle(now=200.0)
    assert r_to.timed_out_rounds == [t.id]
    after = queue.get(t.id)
    assert after is not None
    assert after.status == "queued"
    assert after.owner_session_id is None
    assert after.lease_expires_at is None

    # Becoming obsolete during retry abandons cleanly instead of stranding in closeout_pending!
    snap = queue.relevance_snapshot(t.id)
    rel = queue.reconcile_task_relevance(
        t.id,
        request_id="rel-retry-obs-5",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR closed",
        observation_ref="pr:5:closed",
        reporter="review-emitter",
        now=205.0,
    )
    assert rel["decision"] == "abandoned"
    assert queue.get(t.id).status == "abandoned"  # type: ignore[union-attr]
    store.close()


def test_rejection_resumes_stopped_retained_submitting_session(tmp_path: Path) -> None:
    """Finding [8]: rejection against a stopped retained submitting session resumes same conversation."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:stopped-rej"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        review_timeout_seconds=1800.0,
    )
    t = queue.create(
        "PR 8",
        repo=repo,
        prompt="review pr 8",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=10.0,
    )
    assert isinstance(t, Task)
    assert sup.run_cycle(now=15.0).dispatched == [t.id]
    att = store.active_attachment(t.id)
    assert att is not None
    orig_sid = att.bridge_session_id

    sub = queue.complete(t.id, sup_id, result={"ok": True}, now=20.0)
    # Retained submitting session becomes stopped while awaiting verification!
    bridge.sessions[orig_sid] = "stopped"
    queue.reject_submission(
        t.id,
        reason="Need fresh check",
        expected_generation=sub.generation,
        expected_owner_session_id=orig_sid,
        expected_completed_by=sup_id,
        expected_updated_at=sub.updated_at,
        now=500.0,
    )

    r_rec = sup.run_cycle(now=505.0)
    assert r_rec.requeued_lost_sessions == []
    assert r_rec.delivered_steers == [t.id]
    assert orig_sid in bridge.resume_calls
    assert len(bridge.ensure_calls) == 1  # No replacement session created!
    assert bridge.message_calls[-1][0] == orig_sid
    assert "Need fresh check" in bridge.message_calls[-1][1]
    store.close()


def test_authority_managed_scope_retained_legacy_work_and_paged_claim(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Findings [3], [4], [9], and [11]: authority, retained legacy fallback, managed scope, paged claim."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    repo = "forge.example/org/app"

    args = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="declared:test:reviewers",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
    )

    # Finding [3]: AGENT_DISPATCH_TASK_AUTHORITY=central disables local V2 runner.
    assert (
        can_run_local_headless_lane_v2(
            args,
            environ={"AGENT_DISPATCH_TASK_AUTHORITY": "central"},
            repo=repo,
            db_path=db_path,
        )
        is False
    )
    assert (
        can_run_local_headless_lane_v2(
            args,
            environ={"AGENT_DISPATCH_URL": "http://remote.example:9847"},
            repo=repo,
            db_path=db_path,
        )
        is False
    )
    args_local = argparse.Namespace(**{**args.__dict__, "local": True})
    assert (
        can_run_local_headless_lane_v2(
            args_local,
            environ={"AGENT_DISPATCH_TASK_AUTHORITY": "central"},
            repo=repo,
            db_path=db_path,
        )
        is True
    )

    # Finding [4]: retained legacy cold/suspended task keeps default-on lane on legacy,
    # while an unrelated label lane is unaffected.
    leg = queue.create("Legacy cold", repo=repo, prompt="leg", labels=["pr-review"], now=10.0)
    assert isinstance(leg, Task)
    queue.claim_one("legacy-w", repo=repo, task_id=leg.id, now=12.0)
    queue.start(leg.id, "legacy-w", owner_session_id="leg-s1", now=13.0)
    queue.suspend(leg.id, "legacy-w", reason="cold", now=14.0)

    assert (
        can_run_local_headless_lane_v2(
            args, environ={}, repo=repo, db_path=db_path, machine="host-a"
        )
        is False
    )
    other_args = argparse.Namespace(**{**args.__dict__, "label": ["other-lane"]})
    assert (
        can_run_local_headless_lane_v2(
            other_args, environ={}, repo=repo, db_path=db_path, machine="host-a"
        )
        is True
    )

    # Finding [9]: managed local lane honors --instance holds and AGENT_DISPATCH_POOL_ALLOCATION=0,
    # and stays on legacy when a configured pool cohort is published in DB.
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy"))
    clean_db = tmp_path / "managed.db"
    clean_queue = TaskQueue(clean_db)
    t_m = clean_queue.create(
        "Managed task", repo=repo, prompt="m", labels=["pr-review"], target_machine="host-a", now=10.0
    )
    assert isinstance(t_m, Task)
    managed_scope = ("host-a", "linux")
    inst = ("declared:test:reviewers", "host-a", "linux")
    assert (
        can_run_local_headless_lane_v2(
            args, environ={}, repo=repo, db_path=clean_db, managed_scope=managed_scope
        )
        is True
    )

    assert early_cli.dispatch(["actions", "hold", "--instance", *inst, "--reason", "drain"]) == 0
    paused_pred = make_lane_paused_predicate(
        inst[0], override_file=tmp_path / "overrides.json", agents=("acp", "pr-reviewer"), instance=inst
    )
    task_pred = make_task_admission_filter(inst[0], agents=("acp", "pr-reviewer"), instance=inst)
    clean_store = TaskStoreV2(clean_db)
    t_m_v2 = clean_store.get_task(t_m.id)
    assert t_m_v2 is not None
    assert paused_pred() is True
    assert task_pred(t_m_v2) is False

    assert early_cli.dispatch(["actions", "resume", "--instance", *inst]) == 0
    assert paused_pred() is False
    monkeypatch.setenv("AGENT_DISPATCH_POOL_ALLOCATION", "0")
    assert paused_pred() is True
    assert task_pred(t_m_v2) is False
    monkeypatch.delenv("AGENT_DISPATCH_POOL_ALLOCATION", raising=False)
    clean_store.close()

    # Verify managed_scope flows through run_local_headless_lane_v2 cleanly.
    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()

    def _inject(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = bridge
        kwargs["workspaces"] = workspaces
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _inject)
    emitted: list[object] = []

    def _cap(obj: object) -> int:
        emitted.append(obj)
        return 0

    assert (
        run_local_headless_lane_v2(
            args,
            repo=repo,
            emit=_cap,
            db_path=clean_db,
            override_file=tmp_path / "overrides.json",
            managed_scope=managed_scope,
        )
        == 0
    )
    assert isinstance(emitted[0], dict) and emitted[0]["spawned"] == [t_m.id]

    # Published configured cohort keeps managed lane on legacy allocator path.
    with clean_queue._connect() as conn:
        conn.execute("UPDATE pool_catalog_clock SET cohort_revision = 1 WHERE singleton = 1")
        conn.commit()
    assert (
        can_run_local_headless_lane_v2(
            args, environ={}, repo=repo, db_path=clean_db, managed_scope=managed_scope
        )
        is False
    )

    # Finding [11]: Paged lazy claim skips >16 mismatched-machine tasks and claims the 20th!
    paged_db = tmp_path / "paged.db"
    paged_store = TaskStoreV2(paged_db)
    for idx in range(19):
        paged_store.create_task(
            repo=repo,
            prompt=f"other-{idx}",
            labels=["pr-review"],
            target_machine="other-host",
            now=100.0 + idx,
        )
    wanted = paged_store.create_task(
        repo=repo,
        prompt="local-20",
        labels=["pr-review"],
        target_machine="host-a",
        now=150.0,
    ).task
    got = paged_store.claim_next(
        "sup-paged", repo=repo, labels=["pr-review"], machine="host-a", now=200.0
    )
    assert got is not None and got.id == wanted.id
    paged_store.close()


def test_coordinator_resume_and_cooldown_reconcile_route_through_v2_queued_resume(
    tmp_path: Path,
) -> None:
    """Finding [10]: explicit queue.resume() and cooldown wakes resume V2 sessions with fresh round_started_at."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:resume"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
        review_timeout_seconds=1800.0,
    )

    # Case A: Auto-suspended V2 task (owner=None) resumed explicitly via queue.resume().
    t_auto = queue.create("Auto susp", repo=repo, prompt="a", labels=["pr-review"], now=10.0)
    assert isinstance(t_auto, Task)
    assert sup.run_cycle(now=15.0).dispatched == [t_auto.id]
    att_a = store.active_attachment(t_auto.id)
    assert att_a is not None
    bridge.sessions[att_a.bridge_session_id] = "idle"
    assert sup.run_cycle(now=20.0).auto_suspended == [t_auto.id]

    resumed_a = queue.resume(
        t_auto.id, sup_id, wake_requested=True, wake_message="Explicit resume.", now=5000.0
    )
    assert resumed_a.status == "queued"
    assert store.active_attachment(t_auto.id) is not None
    r_a = sup.run_cycle(now=5005.0)
    assert r_a.resumed_tasks == [t_auto.id]
    assert r_a.timed_out_rounds == []
    assert att_a.bridge_session_id in bridge.resume_calls
    rec_a = store.get_task(t_auto.id)
    assert rec_a is not None and rec_a.round_started_at == 5005.0
    queue.complete(t_auto.id, sup_id, result={"ok": True}, now=5010.0)
    sup.run_cycle(now=5015.0)

    # Case B: Worker-suspended V2 task with cooldown monitor elapsed -> reconcile_cooldowns() wakes it
    # and clears old round_started_at so a long suspension does NOT trip review_timeout!
    t_cd = queue.create("Cooldown susp", repo=repo, prompt="b", labels=["pr-review"], now=100.0)
    assert isinstance(t_cd, Task)
    assert sup.run_cycle(now=105.0).dispatched == [t_cd.id]
    att_b = store.active_attachment(t_cd.id)
    assert att_b is not None
    queue.suspend(t_cd.id, sup_id, reason="wait-ci", cooldown_seconds=60.0, now=110.0)
    bridge.sessions[att_b.bridge_session_id] = "stopped"

    woken = queue.reconcile_cooldowns(now=9000.0)
    assert woken == 1
    assert queue.get(t_cd.id).status == "queued"  # type: ignore[union-attr]
    rec_b_queued = store.get_task(t_cd.id)
    assert rec_b_queued is not None and rec_b_queued.round_started_at is None

    r_b = sup.run_cycle(now=9005.0)
    assert r_b.resumed_tasks == [t_cd.id]
    assert r_b.timed_out_rounds == []
    assert att_b.bridge_session_id in bridge.resume_calls
    rec_b = store.get_task(t_cd.id)
    assert rec_b is not None and rec_b.round_started_at == 9005.0
    store.close()


def test_parked_wake_respects_max_concurrent_and_submitted_session_retains_slot(
    tmp_path: Path,
) -> None:
    """Round 4 Findings [1] and [5]: parked wake capacity gate & retained submitted slot."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    repo = "forge.example/org/app"
    sup_id = "lane:cap1"
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id=sup_id,
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )

    # Finding [1]: Park task A, launch task B, steer A -> A must wait until B finishes!
    t_a = queue.create("Task A", repo=repo, prompt="a", labels=["pr-review"], now=10.0)
    t_b = queue.create("Task B", repo=repo, prompt="b", labels=["pr-review"], now=11.0)
    assert isinstance(t_a, Task) and isinstance(t_b, Task)
    assert sup.run_cycle(now=15.0).dispatched == [t_a.id]
    att_a = store.active_attachment(t_a.id)
    assert att_a is not None
    bridge.sessions[att_a.bridge_session_id] = "idle"
    r_park = sup.run_cycle(now=20.0)
    assert r_park.auto_suspended == [t_a.id]
    assert r_park.parked_sessions == [t_a.id]
    assert r_park.dispatched == [t_b.id]

    # Coordinator wake steer on parked A preserves parked_at so A cannot bypass max_concurrent=1!
    queue.submit_steer(
        t_a.id, fields={"n": 1}, sender="op", wake_requested=True, wake_message="Wake A", now=25.0
    )
    rec_a_q = store.get_task(t_a.id)
    assert rec_a_q is not None and rec_a_q.status.value == "queued" and rec_a_q.parked_at is not None
    r_busy = sup.run_cycle(now=30.0)
    assert r_busy.resumed_tasks == []
    assert r_busy.dispatched == []

    # Complete B -> teardown frees the slot -> A resumes cleanly and clears parked_at!
    queue.complete(t_b.id, sup_id, result={"ok": True}, now=35.0)
    r_free = sup.run_cycle(now=40.0)
    assert r_free.cleaned_attachments == [t_b.id]
    assert r_free.resumed_tasks == [t_a.id]
    rec_a_resumed = store.get_task(t_a.id)
    assert rec_a_resumed is not None and rec_a_resumed.parked_at is None
    queue.complete(t_a.id, sup_id, result={"ok": True}, now=45.0)
    sup.run_cycle(now=50.0)

    # Retained submitted session parks cold without stalling max_concurrent=1;
    # rejection resumes through capacity-gated admission once a slot opens.
    t_v1 = queue.create(
        "Verified 1",
        repo=repo,
        prompt="v1",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=60.0,
    )
    t_v2 = queue.create(
        "Verified 2",
        repo=repo,
        prompt="v2",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=61.0,
    )
    assert isinstance(t_v1, Task) and isinstance(t_v2, Task)
    assert sup.run_cycle(now=65.0).dispatched == [t_v1.id]
    att_v1 = store.active_attachment(t_v1.id)
    assert att_v1 is not None
    bridge.sessions[att_v1.bridge_session_id] = "idle"
    sub1 = queue.complete(t_v1.id, sup_id, result={"ok": True}, now=70.0)
    assert store.count_active_slots(owner=sup_id, repo=repo, target="pr-reviewer", labels=["pr-review"]) == 1
    r_sub = sup.run_cycle(now=75.0)
    assert r_sub.parked_sessions == [t_v1.id]
    assert r_sub.dispatched == [t_v2.id]  # Lane is NOT stalled once t_v1 parks cold!

    # Reject t_v1 while t_v2 is actively occupying the 1 slot -> t_v1 waits for capacity!
    queue.reject_submission(
        t_v1.id,
        reason="Retry",
        expected_generation=sub1.generation,
        expected_owner_session_id=sub1.owner_session_id,
        expected_completed_by=sup_id,
        expected_updated_at=sub1.updated_at,
        now=80.0,
    )
    r_wait = sup.run_cycle(now=85.0)
    assert r_wait.delivered_steers == []
    assert r_wait.dispatched == []

    # Once t_v2 submits and parks cold, t_v1 resumes its exact retained session via capacity-gated admission!
    att_v2 = store.active_attachment(t_v2.id)
    assert att_v2 is not None
    bridge.sessions[att_v2.bridge_session_id] = "idle"
    queue.complete(t_v2.id, sup_id, result={"ok": True}, now=90.0)
    r_rej = sup.run_cycle(now=95.0)
    assert r_rej.parked_sessions == [t_v2.id]
    assert r_rej.delivered_steers == [t_v1.id]

    queue.complete(t_v1.id, sup_id, result={"ok": True}, now=100.0)
    queue.confirm(t_v1.id, actor="eval-1", now=105.0)
    queue.confirm(t_v2.id, actor="eval-1", now=106.0)
    r_next = sup.run_cycle(now=110.0)
    assert set(r_next.cleaned_attachments) == {t_v1.id, t_v2.id}
    store.close()


def test_coordinator_terminal_cleanup_blocks_until_stop_succeeds_and_unmanaged_cohort_fence(
    tmp_path: Path,
) -> None:
    """Round 4 Findings [2] and [4]: failed stop preserves slot/exclusive_key; cohort blocks unmanaged lanes."""
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    store = TaskStoreV2(db_path)
    repo = "forge.example/org/app"

    class _FlakyStopBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_stop = True

        def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
            if self.fail_stop:
                raise RuntimeError("bridge stop 503")
            super().stop_session(bridge_session_id, dedup_key=dedup_key)

    bridge = _FlakyStopBridge()
    workspaces = _FakeWorkspaces()
    sup_id = "lane:stop-guard"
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
    t1 = queue.create(
        "Excl 1", repo=repo, prompt="e1", labels=["pr-review"], exclusive_key="pr:99", now=10.0
    )
    assert isinstance(t1, Task)
    assert sup.run_cycle(now=15.0).dispatched == [t1.id]

    # Coordinator completes t1 (unverified -> completed) while stop_session fails!
    queue.complete(t1.id, sup_id, result={"ok": True}, now=20.0)
    t2 = queue.create(
        "Excl 2", repo=repo, prompt="e2", labels=["pr-review"], exclusive_key="pr:99", now=21.0
    )
    assert isinstance(t2, Task)
    # Trigger atomically inserted a blocks_claim=1 cleanup row, so t2 CANNOT launch while stop fails!
    r_fail = sup.run_cycle(now=25.0)
    assert r_fail.dispatched == []
    assert any("session_cleanup" in e or "cleanup" in e for e in r_fail.errors)

    # Once stop succeeds, cleanup clears and t2 launches!
    bridge.fail_stop = False
    r_ok = sup.run_cycle(now=30.0)
    assert r_ok.cleaned_attachments == [t1.id]
    assert r_ok.dispatched == [t2.id]

    # Finding [2]: Published cohort blocks unmanaged local lanes AND in-transaction claim_next!
    t3 = queue.create("Post-cohort", repo=repo, prompt="p3", labels=["pr-review"], now=35.0)
    assert isinstance(t3, Task)
    with queue._connect() as conn:
        conn.execute("UPDATE pool_catalog_clock SET cohort_revision = 1 WHERE singleton = 1")
        conn.commit()
    unmanaged_args = argparse.Namespace(
        label=["pr-review"],
        supervisor_id="ad-hoc",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        once=True,
    )
    assert (
        can_run_local_headless_lane_v2(
            unmanaged_args, environ={}, repo=repo, db_path=db_path, managed_scope=None
        )
        is False
    )
    assert store.claim_next(sup_id, repo=repo, labels=["pr-review"], now=40.0) is None
    store.close()


def test_local_authority_override_prompts_policy_snapshot_and_durable_task_hold(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Round 4 Findings [6], [7], and [8]: --local prompts, once-per-pass hold snapshot, task hold_reason."""
    from agent_dispatch.core_v2 import admission as admission_mod, lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy"))
    monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", "central")
    db_path = tmp_path / "tasks.db"
    queue = TaskQueue(db_path)
    repo = "forge.example/org/app"
    t = queue.create(
        "Local override task",
        repo=repo,
        prompt="work",
        labels=["pr-review"],
        source="recipe",
        origin_ref="review-emitter",
        now=10.0,
    )
    assert isinstance(t, Task)

    bridge = _FakeBridge()
    workspaces = _FakeWorkspaces()
    captured: dict[str, Any] = {}

    def _inject(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = bridge
        kwargs["workspaces"] = workspaces
        s, sup = real_create(**kwargs)
        captured["store"] = s
        captured["sup"] = sup
        return s, sup

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _inject)
    args = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:local-override",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        local=True,
        charter=None,
    )
    assert (
        run_local_headless_lane_v2(
            args,
            repo=repo,
            emit=lambda _o: 0,
            db_path=db_path,
            override_file=tmp_path / "overrides.json",
            machine="host-a",
        )
        == 0
    )
    # Finding [6]: launch prompt carries explicit --local under central default!
    assert len(bridge.ensure_calls) == 1
    assert "`agent-dispatch --local`" in bridge.ensure_calls[0][2]

    # Finding [8]: enqueue wake steer + closeout, then apply durable set_hold -> NEITHER delivers!
    store = TaskStoreV2(db_path)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=workspaces,
        supervisor_id="lane:local-override",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        cli_authority_flag="--local",
    )
    queue.submit_steer(
        t.id, fields={"k": "v"}, sender="op", wake_requested=True, wake_message="Steer msg", now=15.0
    )
    snap = queue.relevance_snapshot(t.id)
    queue.reconcile_task_relevance(
        t.id,
        request_id="rel-hold-8",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR closed",
        observation_ref="pr:8:closed",
        reporter="review-emitter",
        now=16.0,
    )
    queue.set_hold(t.id, reason="operator hold", actor="operator", now=17.0)
    r_held = sup.run_cycle(now=20.0)
    assert r_held.delivered_steers == []
    assert bridge.message_calls == []

    # Clear hold -> closeout + steer deliver with explicit --local CLI command!
    queue.clear_hold(t.id, actor="operator", now=22.0)
    r_clear = sup.run_cycle(now=25.0)
    assert t.id in r_clear.delivered_steers
    assert any("`agent-dispatch --local complete" in msg for _, msg, _ in bridge.message_calls)

    # Finding [7]: task_filter snapshots holds ONCE per claim_next() across many blocked candidates!
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    assert early_cli.dispatch(["actions", "hold", "--label", "blocked", "--reason", "pause"]) == 0
    for idx in range(10):
        store.create_task(
            repo=repo, prompt=f"b-{idx}", labels=["pr-review", "blocked"], now=30.0 + idx
        )
    from agent_dispatch.admission_holds import read_holds as real_read_holds

    read_calls = 0

    def _counting_read(path: Path) -> dict[str, dict[str, str]]:
        nonlocal read_calls
        read_calls += 1
        return real_read_holds(path)

    monkeypatch.setattr(admission_mod, "read_holds", _counting_read)
    filt = make_task_admission_filter("lane:snap", agents=("acp", "pr-reviewer"))
    assert store.claim_next("lane:snap", repo=repo, labels=["pr-review"], task_filter=filt, now=50.0) is None
    assert read_calls == 1
    store.close()


def test_v2_serving_loops_enforce_governance_at_boundary_and_pre_mutation(
    tmp_path: Path,
) -> None:
    """Round 4 Finding [3]: both V2 serving modes enforce LoopGovernance for maintenance & generation change."""
    import threading

    from agent_dispatch.core_v2 import run_supervisor_v2_loop
    from agent_dispatch.core_v2.lane_runner import _ClassicStatusAdapter
    from agent_dispatch.loop_governance import LoopGovernance

    repo = "forge.example/org/app"
    for status, reason in (
        ("backoff", "maintenance-active"),
        ("revalidation-required", "generation-changed"),
    ):
        store = TaskStoreV2(tmp_path / f"v2-gov-{status}.db")
        store.create_task(repo=repo, prompt="work", labels=["pr-review"], now=10.0)
        bridge = _FakeBridge()

        # 1. Standard V2 loop: iteration-boundary backoff skips cycle with zero dispatch.
        gov1 = LoopGovernance()
        calls1: list[str] = []

        def _recheck_boundary(
            checkpoint: str,
            *,
            _status: str = status,
            _reason: str = reason,
            _calls: list[str] = calls1,
        ) -> dict[str, Any]:
            _calls.append(checkpoint)
            return {"status": _status, "reason": _reason, "checkpoint": checkpoint}

        gov1.set_recheck_fn(_recheck_boundary)
        sup1 = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="v2:gov:std",
            repo=repo,
            target="local",
            labels=["pr-review"],
            governance=gov1,
        )
        reports = run_supervisor_v2_loop(
            sup1, poll_interval=0.05, max_cycles=1, sleep_fn=lambda _d: None
        )
        assert len(reports) == 1 and reports[0].paused is True and reports[0].dispatched == []
        assert calls1 == ["iteration-boundary"]
        assert bridge.ensure_calls == []

        # 2. Classic profile adapter serve(): iteration-boundary and pre-mutation block admission.
        stop_ev = threading.Event()
        calls2: list[str] = []
        states2 = iter([
            {"status": status, "reason": reason, "checkpoint": "iteration-boundary"},
            {"status": "ready", "reason": "current", "checkpoint": "iteration-boundary"},
            {"status": status, "reason": reason, "checkpoint": "pre-mutation:admit"},
        ])
        gov2 = LoopGovernance()

        def _recheck_classic(
            checkpoint: str,
            *,
            _calls: list[str] = calls2,
            _states: Any = states2,
            _stop: threading.Event = stop_ev,
        ) -> dict[str, Any]:
            _calls.append(checkpoint)
            nxt: dict[str, Any] = next(_states)
            if len(_calls) >= 3:
                _stop.set()
            return nxt

        gov2.set_recheck_fn(_recheck_classic)
        sup2 = SupervisorV2(
            store=store,
            bridge=bridge,
            supervisor_id="v2:gov:classic",
            repo=repo,
            target="local",
            labels=["pr-review"],
            governance=gov2,
        )
        cycles: list[list[str]] = []
        adapter = _ClassicStatusAdapter(sup2, stop_event=stop_ev, governance=gov2)
        adapter.serve(interval=0.05, on_cycle=lambda spawned: cycles.append(list(spawned)))
        assert calls2 == ["iteration-boundary", "iteration-boundary", "pre-mutation:admit"]
        assert cycles == [[]]
        assert bridge.ensure_calls == []
        store.close()


def test_round6_opt_out_guard_cold_start_coordinator_yield_local_auth_and_mid_alloc_governance(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Round 5 Findings [1]-[5]: opt-out guard, supervisor-first cold start, yield teardown, local auth, pre-launch governance."""
    import sqlite3

    import pytest

    from agent_dispatch.core_v2 import lane_runner
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create
    from agent_dispatch.loop_governance import LoopGovernance
    from agent_dispatch.queue_records import TaskError

    repo = "forge.example/org/app"

    # --- Finding [2] + Finding [4]: Supervisor-first cold start on a brand-new DB + AGENT_DISPATCH_TASK_AUTHORITY=local ---
    cold_db = tmp_path / "cold-start" / "tasks.db"
    cold_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy"))
    monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", "local")
    bridge_cold = _FakeBridge()
    ws_cold = _FakeWorkspaces()

    def _inject_cold(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = bridge_cold
        kwargs["workspaces"] = ws_cold
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _inject_cold)
    args_cold = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:cold",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
    )
    assert (
        run_local_headless_lane_v2(
            args_cold,
            repo=repo,
            emit=lambda _o: 0,
            db_path=cold_db,
            override_file=tmp_path / "overrides.json",
            machine="host-a",
        )
        == 0
    )
    # Full coordinator schema exists on the brand-new DB (including task_attachments.session_id/machine).
    raw = sqlite3.connect(str(cold_db))
    att_cols = {r[1] for r in raw.execute("PRAGMA table_info(task_attachments)")}
    task_cols = {r[1] for r in raw.execute("PRAGMA table_info(tasks)")}
    raw.close()
    assert {"session_id", "machine", "bridge_session_id"}.issubset(att_cols)
    assert {"owner_session_id", "generation", "core_v2_managed"}.issubset(task_cols)

    # Task created after supervisor-first init gets explicit --local under AGENT_DISPATCH_TASK_AUTHORITY=local!
    q_cold = TaskQueue(cold_db)
    t_loc = q_cold.create("Local env task", repo=repo, prompt="go", labels=["pr-review"], now=10.0)
    assert isinstance(t_loc, Task)
    assert (
        run_local_headless_lane_v2(
            args_cold,
            repo=repo,
            emit=lambda _o: 0,
            db_path=cold_db,
            override_file=tmp_path / "overrides.json",
            machine="host-a",
        )
        == 0
    )
    assert len(bridge_cold.ensure_calls) == 1
    assert "`agent-dispatch --local`" in bridge_cold.ensure_calls[0][2]
    # And shared-DB owner_session_id was synced on the very first cycle!
    synced_row = q_cold.get(t_loc.id)
    assert synced_row is not None and synced_row.owner_session_id == "v2-r4-1"
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)

    # --- Finding [1]: Park -> opt-out -> steer blocks conflicting legacy reserve_spawn ---
    db_opt = tmp_path / "optout.db"
    q_opt = TaskQueue(db_opt)
    s_opt = TaskStoreV2(db_opt)
    b_opt = _FakeBridge()
    w_opt = _FakeWorkspaces()
    sup_opt = SupervisorV2(
        store=s_opt,
        bridge=b_opt,
        workspaces=w_opt,
        supervisor_id="lane:opt",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    t_park = q_opt.create("Parked V2", repo=repo, prompt="p", labels=["pr-review"], now=10.0)
    assert isinstance(t_park, Task)
    assert sup_opt.run_cycle(now=15.0).dispatched == [t_park.id]
    att_p = s_opt.active_attachment(t_park.id)
    assert att_p is not None
    b_opt.sessions[att_p.bridge_session_id] = "idle"
    assert sup_opt.run_cycle(now=20.0).parked_sessions == [t_park.id]

    # Operator opts out (AGENT_DISPATCH_CORE_V2=0) and steers parked V2 task.
    assert (
        can_run_local_headless_lane_v2(
            args_cold, environ={"AGENT_DISPATCH_CORE_V2": "0"}, repo=repo, db_path=db_opt
        )
        is False
    )
    steered = q_opt.submit_steer(
        t_park.id, fields={"k": "v"}, sender="op", wake_requested=True, wake_message="resume", now=25.0
    )
    assert steered.status == "queued" and steered.owner is None
    # Legacy reserve_spawn MUST refuse to allocate a second workspace/session for retained V2 task!
    with pytest.raises(TaskError, match="retains active core_v2"):
        q_opt.reserve_spawn(t_park.id, reserved_by="legacy-sup", now=30.0)
    # Re-enabling V2 resumes the ORIGINAL session cleanly!
    assert sup_opt.run_cycle(now=35.0).resumed_tasks == [t_park.id]
    assert att_p.bridge_session_id in b_opt.resume_calls
    s_opt.close()

    # --- Finding [3]: Coordinator TaskQueue.yield_task() records blocking cleanup until stop succeeds ---
    db_y = tmp_path / "yield.db"
    q_y = TaskQueue(db_y)
    s_y = TaskStoreV2(db_y)

    class _FlakyStopBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_stop = True

        def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
            if self.fail_stop:
                raise RuntimeError("stop 503")
            super().stop_session(bridge_session_id, dedup_key=dedup_key)

    b_y = _FlakyStopBridge()
    w_y = _FakeWorkspaces()
    sup_y = SupervisorV2(
        store=s_y,
        bridge=b_y,
        workspaces=w_y,
        supervisor_id="lane:yield",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
    )
    t_y = q_y.create("Yieldable", repo=repo, prompt="y", labels=["pr-review"], now=10.0)
    assert isinstance(t_y, Task)
    assert sup_y.run_cycle(now=15.0).dispatched == [t_y.id]
    orig_att_y = s_y.active_attachment(t_y.id)
    assert orig_att_y is not None and orig_att_y.worktree_id is not None

    # Public coordinator yield_task() detaches & atomically records blocking session + workspace cleanups!
    q_y.yield_task(t_y.id, "lane:yield", note="blocked", now=20.0)
    assert s_y.list_session_cleanups(repo=repo, target="pr-reviewer", labels=["pr-review"]) != []
    # While stop_session fails, NO replacement launch may start and workspace is NOT released!
    r_y_fail = sup_y.run_cycle(now=25.0)
    assert r_y_fail.dispatched == []
    assert orig_att_y.worktree_id not in w_y.released

    # Once stop_session succeeds, session stops, workspace releases, and replacement launches cleanly!
    b_y.fail_stop = False
    r_y_ok = sup_y.run_cycle(now=30.0)
    assert orig_att_y.bridge_session_id in b_y.stop_calls
    assert orig_att_y.worktree_id in w_y.released
    assert r_y_ok.dispatched == [t_y.id]
    s_y.close()

    # --- Finding [5]: Governance change during workspace allocation defers launch safely ---
    db_g = tmp_path / "gov-alloc.db"
    s_g = TaskStoreV2(db_g)
    b_g = _FakeBridge()
    w_g = _FakeWorkspaces()
    gov_g = LoopGovernance()
    gov_calls: list[str] = []
    gov_states = iter([
        {"status": "ready", "reason": "current", "checkpoint": "pre-mutation:admit"},
        {"status": "backoff", "reason": "maintenance-active", "checkpoint": "pre-mutation:launch"},
    ])

    def _gov_alloc(checkpoint: str) -> dict[str, Any]:
        gov_calls.append(checkpoint)
        return next(gov_states)

    gov_g.set_recheck_fn(_gov_alloc)
    sup_g = SupervisorV2(
        store=s_g,
        bridge=b_g,
        workspaces=w_g,
        supervisor_id="lane:gov-alloc",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
        governance=gov_g,
    )
    t_g1 = s_g.create_task(repo=repo, prompt="g1", labels=["pr-review"], now=10.0).task
    s_g.create_task(repo=repo, prompt="g2", labels=["pr-review"], now=11.0)
    r_g = sup_g.run_cycle(now=15.0)
    assert r_g.paused is True
    assert r_g.dispatched == []
    assert b_g.ensure_calls == []
    assert gov_calls == ["pre-mutation:admit", "pre-mutation:launch"]
    # Deferred claim preserves allocated workspace cleanly without marking launch attempted!
    deferred = s_g.get_task(t_g1.id)
    assert deferred is not None
    assert deferred.status.value == "queued"
    assert deferred.pending_worktree_id == "wt-r4-1"
    assert deferred.pending_launch_attempted is False
    s_g.close()


def test_round8_title_only_prompt_governed_skip_closeout_recovery_takeover_and_resume_fence(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 6 Round 7 review findings end-to-end."""
    import json
    import sqlite3
    import pytest
    from agent_dispatch.core_v2 import format_lane_launch_prompt, lane_runner
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler
    from agent_dispatch.queue_records import TaskError

    repo = "forge.example/org/app"

    # --- Finding [1]: Title-only task launch prompt includes title + agent-dispatch show <id> ---
    db1 = tmp_path / "r8-main.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    t_title = q1.create("Fix the build", repo=repo, labels=["pr-review"], now=10.0)
    assert isinstance(t_title, Task)
    rec_title = s1.get_task(t_title.id)
    assert rec_title is not None and rec_title.prompt == ""
    framed_title = format_lane_launch_prompt(rec_title, supervisor_id="sup-1", cli_authority_flag="--local")
    assert "Fix the build" in framed_title
    assert f"agent-dispatch --local show {t_title.id}" in framed_title
    assert "owner" in framed_title

    # --- Finding [3]: Yielded legacy task with governed task_relationship is skipped by V2 ---
    t_gov = q1.create("Governed legacy", repo=repo, prompt="gov", labels=["pr-review"], now=11.0)
    t_plain = q1.create("Plain V2", repo=repo, prompt="plain", labels=["pr-review"], now=12.0)
    assert isinstance(t_gov, Task) and isinstance(t_plain, Task)
    with sqlite3.connect(str(db1)) as conn:
        conn.execute(
            "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note, task_relationship) "
            "VALUES (?, ?, 'queued', 'claimed', 'gov-worker', 'claim', ?)",
            (t_gov.id, 11.5, json.dumps({"state": "bound", "request": {"generation": 1}})),
        )
        conn.commit()
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r8",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=4,
    )
    r1 = sup1.run_cycle(now=15.0)
    assert t_gov.id not in r1.dispatched
    assert t_plain.id in r1.dispatched
    assert not any("task relationship" in e for e in r1.errors)

    # --- Finding [4]: Detached closeout task can be claimed for closeout-only recovery ---
    t_close = q1.create(
        "Closeout recovery PR",
        repo=repo,
        prompt="ORIGINAL GOAL DO NOT RESTART",
        labels=["pr-review"],
        source="recipe",
        origin_ref="emitter-1",
        now=20.0,
    )
    assert isinstance(t_close, Task)
    assert t_close.id in sup1.run_cycle(now=22.0).dispatched
    att_c = s1.active_attachment(t_close.id)
    assert att_c is not None
    q1.suspend(t_close.id, "lane:r8", reason="awaiting author", now=24.0)
    snap = q1.relevance_snapshot(t_close.id)
    rel = q1.reconcile_task_relevance(
        t_close.id,
        request_id="rel-r8-1",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="emitter-1"),
        expected_generation=snap["generation"],
        expected_revision=snap["revision"],
        verdict="obsolete",
        reason="PR merged",
        observation_ref="pr:99:merged",
        reporter="emitter-1",
        now=26.0,
    )
    assert rel["decision"] == "closeout_pending"
    # Simulate lost Bridge session during resume: detaches, requeues, and recovers with closeout-only prompt!
    b1.sessions.pop(att_c.bridge_session_id, None)
    r_rec = sup1.run_cycle(now=28.0)
    assert t_close.id in r_rec.dispatched
    new_att_c = s1.active_attachment(t_close.id)
    assert new_att_c is not None and new_att_c.bridge_session_id != att_c.bridge_session_id
    relaunch_prompt = b1.ensure_calls[-1][2]
    assert "PR merged" in relaunch_prompt
    assert "ORIGINAL GOAL DO NOT RESTART" not in relaunch_prompt

    # --- Finding [6]: resume() with expected_generation checks expected_owner_session_id=None ---
    t_fence = q1.create("Fence check", repo=repo, prompt="fence", labels=["pr-review"], now=40.0)
    assert isinstance(t_fence, Task)
    assert t_fence.id in sup1.run_cycle(now=42.0).dispatched
    q1.suspend(t_fence.id, "lane:r8", reason="wait", now=44.0)
    susp_row = q1.get(t_fence.id)
    assert susp_row is not None and susp_row.owner_session_id is not None
    with pytest.raises(TaskError, match="owner_session_id changed"):
        q1.resume(
            t_fence.id,
            "lane:r8",
            expected_generation=susp_row.generation,
            expected_owner_session_id=None,
            now=45.0,
        )
    s1.close()

    # --- Finding [5]: Takeover replays persisted creation prompt without creation_conflict ---
    db5 = tmp_path / "r8-takeover.db"
    q5 = TaskQueue(db5)
    s5 = TaskStoreV2(db5)
    t_tk = q5.create("Takeover PR", repo=repo, prompt="review takeover", labels=["pr-review"], now=10.0)
    assert isinstance(t_tk, Task)

    class _StrictKeyBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.bound_prompts: dict[str, tuple[str, str]] = {}
            self.drop_first = True

        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
        ) -> BridgeSessionRef:
            existing = self.bound_prompts.get(dedup_key)
            if existing is not None:
                prev_prompt, prev_sid = existing
                if prev_prompt != prompt:
                    raise RuntimeError("creation_conflict: prompt mismatch for dedup_key")
                self.ensure_calls.append((dedup_key, worktree_id, prompt))
                return BridgeSessionRef(session_id=prev_sid, worktree_id=worktree_id)
            ref = super().ensure_session(
                dedup_key=dedup_key, target=target, worktree_id=worktree_id, prompt=prompt, task_id=task_id
            )
            self.bound_prompts[dedup_key] = (prompt, ref.session_id)
            if self.drop_first:
                self.drop_first = False
                raise RuntimeError("lost response after Bridge accepted create")
            return ref

    b5 = _StrictKeyBridge()
    w5 = _FakeWorkspaces()
    sup_a = SupervisorV2(
        store=s5,
        bridge=b5,
        workspaces=w5,
        supervisor_id="sup-a",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
        prompt_builder=lambda t: f"supervisor=sup-a task={t.id}\n{t.prompt}",
    )
    sup_b = SupervisorV2(
        store=s5,
        bridge=b5,
        workspaces=w5,
        supervisor_id="sup-b",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=1,
        prompt_builder=lambda t: f"supervisor=sup-b task={t.id}\n{t.prompt}",
    )
    # sup-a creates session in Bridge, loses response -> yields preserving pending key & prompt.
    r_a = sup_a.run_cycle(now=12.0)
    assert r_a.dispatched == [] and r_a.errors
    mid = s5.get_task(t_tk.id)
    assert mid is not None and mid.pending_launch_prompt is not None
    # sup-b takes over after backoff -> replays persisted prompt verbatim (NO creation_conflict!).
    r_b = sup_b.run_cycle(now=100.0)
    assert r_b.dispatched == [t_tk.id] and r_b.errors == []
    assert b5.ensure_calls[-1][2] == b5.ensure_calls[0][2]
    assert s5.active_attachment(t_tk.id) is not None
    s5.close()

    # --- Finding [2]: Mixed-engine restart preserves V2 reconciliation during legacy fallback ---
    db2 = tmp_path / "r8-mixed.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    t_v2 = q2.create("Parked V2 PR", repo=repo, prompt="v2 work", labels=["pr-review"], now=10.0)
    t_leg = q2.create("Retained legacy PR", repo=repo, prompt="legacy work", labels=["pr-review"], now=11.0)
    assert isinstance(t_v2, Task) and isinstance(t_leg, Task)
    sup_init = SupervisorV2(
        store=s2,
        bridge=b2,
        workspaces=w2,
        supervisor_id="lane:mixed",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    # Give t_leg an active legacy spawn reservation and claim/park t_v2 under V2.
    q2.reserve_spawn(t_leg.id, reserved_by="legacy-sup", now=12.5)
    assert sup_init.run_cycle(now=14.0).dispatched == [t_v2.id]
    q2.suspend(t_v2.id, "lane:mixed", reason="wait", now=16.0)
    q2.submit_steer(t_v2.id, fields={"round": 2}, wake_requested=True, wake_message="Wake V2", now=18.0)
    s2.close()

    args = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:mixed",
        headless_agent="pr-reviewer",
        max_concurrent=4,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    # Default-on lane falls back to legacy because t_leg has retained legacy work.
    assert not can_run_local_headless_lane_v2(
        args, environ={}, repo=repo, db_path=db2, machine="host-a"
    )
    from agent_dispatch.core_v2 import runtime as core_v2_runtime

    real_create = core_v2_runtime.create_supervisor_v2

    def _spy_mixed(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b2
        kwargs["workspaces"] = w2
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_mixed)
    with mixed_v2_reconciler(
        args,
        repo=repo,
        db_path=db2,
        override_file=tmp_path / "ov.json",
        machine="host-a",
        environ={},
    ) as (v2_tick, cap_gate):
        assert cap_gate is not None
        assert cap_gate({}) is True
        rep = v2_tick()
    assert rep is not None
    assert rep.resumed_tasks == [t_v2.id]
    assert "Wake V2" in b2.message_calls[-1][1]


def test_round9_suspended_release_combined_cap_closeout_owner_selectors_and_legacy_transfer(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 5 Round 8 review findings end-to-end."""
    from agent_dispatch.core_v2 import bridge_sync, lane_runner, runtime as core_v2_runtime
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler

    repo = "forge.example/org/app"

    # --- Finding [1]: release_suspended() records session + workspace cleanups & detaches ---
    db1 = tmp_path / "r9-rel.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r9",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=4,
    )
    t_rel = q1.create("Release suspended", repo=repo, prompt="rel", labels=["pr-review"], now=10.0)
    assert isinstance(t_rel, Task)
    assert sup1.run_cycle(now=12.0).dispatched == [t_rel.id]
    att_rel = s1.active_attachment(t_rel.id)
    assert att_rel is not None
    q1.suspend(t_rel.id, "lane:r9", reason="wait", now=14.0)
    q1.release_suspended(t_rel.id, "lane:r9", reason="operator release", now=16.0)
    assert s1.active_attachment(t_rel.id) is None
    assert any(
        tid == t_rel.id and sid == att_rel.bridge_session_id
        for _, tid, sid in s1.list_session_cleanups(repo=repo)
    )
    assert any(
        wt == att_rel.worktree_id and tid == t_rel.id
        for wt, tid in s1.list_workspace_cleanups(repo=repo)
    )

    # --- Finding [4]: V2 claim_next() honors requires/excludes local machine & repo selectors ---
    t_req_ok = q1.create(
        "Req host-a",
        repo=repo,
        prompt="ok",
        labels=["pr-review"],
        requires=["machine:host-a"],
        excludes=["machine:host-b"],
        now=20.0,
    )
    t_req_other = q1.create(
        "Req host-b",
        repo=repo,
        prompt="nope",
        labels=["pr-review"],
        requires=["machine:host-b"],
        now=21.0,
    )
    t_exc_self = q1.create(
        "Exc host-a",
        repo=repo,
        prompt="nope",
        labels=["pr-review"],
        excludes=["machine:host-a"],
        now=22.0,
    )
    assert isinstance(t_req_ok, Task) and isinstance(t_req_other, Task) and isinstance(t_exc_self, Task)
    r_sel = sup1.run_cycle(now=25.0)
    assert t_req_ok.id in r_sel.dispatched
    assert t_req_other.id not in r_sel.dispatched
    assert t_exc_self.id not in r_sel.dispatched

    # --- Finding [3]: format_closeout_inbox_body resolves current owner via show (no stale ID) ---
    closeout_text = bridge_sync.format_closeout_inbox_body(
        t_req_ok.id,
        owner="old-sup-a",
        reason="PR merged",
        observation_ref="pr:5:merged",
        task_status="started",
    )
    assert "old-sup-a" not in closeout_text
    assert f"show {t_req_ok.id}" in closeout_text
    assert f"complete {t_req_ok.id} <owner>" in closeout_text

    # --- Finding [5]: Legacy claim_one() on resource-free V2 task atomically clears core_v2_managed ---
    t_xfer = q1.create("Transfer ownership", repo=repo, prompt="xfer", labels=["pr-review"], now=30.0)
    assert isinstance(t_xfer, Task)
    assert t_xfer.id in sup1.run_cycle(now=32.0).dispatched
    att_x = s1.active_attachment(t_xfer.id)
    assert att_x is not None
    q1.yield_task(t_xfer.id, "lane:r9", note="yield", now=34.0)
    # Drain V2 cleanups so task is resource-free and queued (still core_v2_managed=1).
    sup1_paused = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r9",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=4,
        paused=True,
    )
    sup1_paused.run_cycle(now=36.0)
    claimed_leg = q1.claim_one("legacy-worker", task_id=t_xfer.id, now=38.0)
    assert isinstance(claimed_leg, Task)
    with q1._connect() as conn:
        assert not bridge_sync.is_core_v2_managed_task(conn, t_xfer.id)
    s1.close()

    # --- Finding [2]: Mixed-engine fallback capacity_gate counts both legacy + V2 active slots ---
    db2 = tmp_path / "r9-cap.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    t_v2_live = q2.create("Live V2", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    t_leg_live = q2.create("Live legacy", repo=repo, prompt="leg", labels=["pr-review"], now=11.0)
    assert isinstance(t_v2_live, Task) and isinstance(t_leg_live, Task)
    q2.reserve_spawn(t_leg_live.id, reserved_by="legacy-sup", now=12.0)
    sup2 = SupervisorV2(
        store=s2,
        bridge=b2,
        workspaces=w2,
        supervisor_id="lane:cap",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
    )
    assert sup2.run_cycle(now=14.0).dispatched == [t_v2_live.id]
    s2.close()

    args2 = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:cap",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    real_create = core_v2_runtime.create_supervisor_v2

    def _spy_cap(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b2
        kwargs["workspaces"] = w2
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_cap)
    with mixed_v2_reconciler(
        args2,
        repo=repo,
        db_path=db2,
        override_file=tmp_path / "ov2.json",
        machine="host-a",
        environ={},
    ) as (_v2_tick, combined_gate):
        assert combined_gate is not None
        # 1 live V2 worker + 1 live legacy reservation == max_concurrent (2) -> legacy MUST block 3rd!
        assert combined_gate({"id": "third-task"}) is False


def test_round10_governed_fallback_mixed_governance_target_machine_idem_and_exclusive_key(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 4 Round 9 review findings end-to-end."""
    import json
    import sqlite3
    import pytest
    from agent_dispatch.core_v2 import IdempotencyConflictError, lane_runner, runtime as core_v2_runtime
    from agent_dispatch.core_v2.admission import has_retained_legacy_work
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler
    from agent_dispatch.loop_governance import LoopGovernance
    from agent_dispatch.queue_records import TaskError

    repo = "forge.example/org/app"

    # --- Finding [1]: Settled yielded task with governed relationship history keeps legacy fallback ---
    db1 = tmp_path / "r10-gov-rel.db"
    q1 = TaskQueue(db1)
    t_gov = q1.create("Yielded governed", repo=repo, prompt="gov", labels=["pr-review"], now=10.0)
    assert isinstance(t_gov, Task)
    with sqlite3.connect(str(db1)) as conn:
        conn.execute(
            "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note, task_relationship) "
            "VALUES (?, ?, 'queued', 'claimed', 'gov-w', 'claim', ?)",
            (t_gov.id, 11.0, json.dumps({"state": "closed", "request": {"generation": 1}})),
        )
        conn.commit()
    assert has_retained_legacy_work(db1, repo=repo, labels=["pr-review"], machine="host-a") is True
    args1 = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:r10-rel",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    assert not can_run_local_headless_lane_v2(
        args1, environ={}, repo=repo, db_path=db1, machine="host-a"
    )

    # --- Finding [3]: create_task request_id fingerprint includes normalized target_machine ---
    s3 = TaskStoreV2(tmp_path / "r10-idem.db")
    c_a = s3.create_task(
        repo=repo, prompt="work", request_id="req-pin-1", target_machine="host-a", now=10.0
    )
    # Exact replay with same target_machine succeeds idempotently.
    c_a_dup = s3.create_task(
        repo=repo, prompt="work", request_id="req-pin-1", target_machine="host-a", now=11.0
    )
    assert c_a_dup.task.id == c_a.task.id and not c_a_dup.created
    # Reusing request_id with a different target_machine raises IdempotencyConflictError!
    with pytest.raises(IdempotencyConflictError):
        s3.create_task(
            repo=repo, prompt="work", request_id="req-pin-1", target_machine="host-b", now=12.0
        )
    # Reusing request_id omitting target_machine also conflicts.
    with pytest.raises(IdempotencyConflictError):
        s3.create_task(
            repo=repo, prompt="work", request_id="req-pin-1", target_machine=None, now=13.0
        )
    s3.close()

    # --- Finding [4]: Legacy reserve_spawn(B) blocked while V2 task A holds same exclusive_key ---
    db4 = tmp_path / "r10-excl.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    t_a = q4.create(
        "V2 holder A",
        repo=repo,
        prompt="a",
        labels=["pr-review"],
        exclusive_key="shared-pr:42",
        now=10.0,
    )
    t_b = q4.create(
        "Legacy contender B",
        repo=repo,
        prompt="b",
        labels=["legacy-lane"],
        exclusive_key="shared-pr:42",
        now=11.0,
    )
    assert isinstance(t_a, Task) and isinstance(t_b, Task)
    sup4 = SupervisorV2(
        store=s4,
        bridge=b4,
        workspaces=w4,
        supervisor_id="lane:r10-excl",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    assert sup4.run_cycle(now=12.0).dispatched == [t_a.id]
    with pytest.raises(TaskError, match="exclusive_key"):
        q4.reserve_spawn(t_b.id, reserved_by="legacy-sup", now=14.0)
    # After A completes and cleans up, B can be reserved cleanly.
    q4.complete(t_a.id, "lane:r10-excl", result={"ok": True}, now=16.0)
    sup4.run_cycle(now=18.0)
    q4.reserve_spawn(t_b.id, reserved_by="legacy-sup", now=20.0)
    s4.close()

    # --- Finding [2]: Mixed-fallback V2 reconciler honors shared LoopGovernance backoff ---
    db2 = tmp_path / "r10-gov-mixed.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    t_v2 = q2.create("Parked V2", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    t_leg = q2.create("Retained legacy", repo=repo, prompt="leg", labels=["pr-review"], now=11.0)
    assert isinstance(t_v2, Task) and isinstance(t_leg, Task)
    q2.reserve_spawn(t_leg.id, reserved_by="legacy-sup", now=12.0)
    sup_init = SupervisorV2(
        store=s2,
        bridge=b2,
        workspaces=w2,
        supervisor_id="lane:r10-gov",
        repo=repo,
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    assert sup_init.run_cycle(now=14.0).dispatched == [t_v2.id]
    q2.suspend(t_v2.id, "lane:r10-gov", reason="wait", now=16.0)
    q2.submit_steer(t_v2.id, fields={"round": 2}, wake_requested=True, wake_message="Wake", now=18.0)
    s2.close()

    shared_gov = LoopGovernance()
    shared_gov.set_recheck_fn(
        lambda checkpoint: {"status": "backoff", "reason": "maintenance-active", "checkpoint": checkpoint}
    )
    real_create = core_v2_runtime.create_supervisor_v2

    def _spy_gov(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b2
        kwargs["workspaces"] = w2
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_gov)
    args2 = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:r10-gov",
        headless_agent="pr-reviewer",
        max_concurrent=4,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    with mixed_v2_reconciler(
        args2,
        repo=repo,
        db_path=db2,
        override_file=tmp_path / "ov3.json",
        machine="host-a",
        environ={},
        governance=shared_gov,
    ) as (v2_tick, _gate):
        rep = v2_tick()
    assert rep is not None
    assert rep.paused is True
    assert rep.resumed_tasks == []
    assert rep.dispatched == []


def test_round11_v2_excludes_legacy_exclusive_holders_and_scopes_cleanups_by_machine(
    tmp_path: Path,
) -> None:
    """Covers both Round 10 review findings end-to-end."""
    repo = "forge.example/org/app"

    # --- Finding [1]: V2 claim_next() skips task when an older queued task holds a legacy reservation for same exclusive_key ---
    db1 = tmp_path / "r11-excl.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    t_leg = q1.create(
        "Legacy holder",
        repo=repo,
        prompt="legacy",
        labels=["legacy-lane"],
        exclusive_key="shared-pr:77",
        now=10.0,
    )
    t_v2 = q1.create(
        "V2 contender",
        repo=repo,
        prompt="v2",
        labels=["pr-review"],
        exclusive_key="shared-pr:77",
        now=11.0,
    )
    assert isinstance(t_leg, Task) and isinstance(t_v2, Task)
    res, _ = q1.reserve_spawn(t_leg.id, reserved_by="legacy-sup", now=12.0)
    sup1 = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r11-excl",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
    )
    assert sup1.run_cycle(now=14.0).dispatched == []
    # Once legacy reservation releases, V2 contender claims cleanly!
    q1.settle_spawn(res.key, detail="done", now=16.0)
    assert sup1.run_cycle(now=18.0).dispatched == [t_v2.id]
    s1.close()

    # --- Finding [2]: Deferred session & workspace cleanups respect machine scope ---
    db2 = tmp_path / "r11-machine-cleanup.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    t_host_b = q2.create(
        "Host-B task",
        repo=repo,
        prompt="on b",
        labels=["pr-review"],
        target_machine="host-b",
        now=10.0,
    )
    assert isinstance(t_host_b, Task)
    s2.enqueue_session_cleanup(
        "conclude-stop:host-b:sess-b",
        task_id=t_host_b.id,
        bridge_session_id="sess-b",
        repo=repo,
        target="pr-reviewer",
        now=12.0,
    )
    s2.enqueue_workspace_cleanup(
        "wt-host-b",
        task_id=t_host_b.id,
        repo=repo,
        target="pr-reviewer",
        now=12.0,
    )
    b_a = _FakeBridge()
    w_a = _FakeWorkspaces()
    sup_a = SupervisorV2(
        store=s2,
        bridge=b_a,
        workspaces=w_a,
        supervisor_id="lane:host-a",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
    )
    # host-a supervisor MUST NOT touch host-b's deferred session or workspace cleanups!
    sup_a.run_cycle(now=15.0)
    assert b_a.stop_calls == []
    assert w_a.released == []
    assert len(s2.list_session_cleanups(repo=repo, target="pr-reviewer")) == 1
    assert len(s2.list_workspace_cleanups(repo=repo, target="pr-reviewer")) == 1

    # host-b supervisor drains them cleanly!
    b_b = _FakeBridge()
    w_b = _FakeWorkspaces()
    sup_b = SupervisorV2(
        store=s2,
        bridge=b_b,
        workspaces=w_b,
        supervisor_id="lane:host-b",
        repo=repo,
        target="pr-reviewer",
        machine="host-b",
        labels=["pr-review"],
        max_concurrent=2,
    )
    sup_b.run_cycle(now=20.0)
    assert "sess-b" in b_b.stop_calls
    assert "wt-host-b" in w_b.released
    assert s2.list_session_cleanups(repo=repo, target="pr-reviewer") == []
    assert s2.list_workspace_cleanups(repo=repo, target="pr-reviewer") == []
    s2.close()


def test_round12_inbox_guard_no_heartbeat_changed_options_upgrade_backfill_and_v2_rejection(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 5 Round 11 review findings end-to-end."""
    import sqlite3
    import pytest
    from agent_dispatch.core_v2 import bridge_sync, lane_runner, runtime as core_v2_runtime
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler
    from agent_dispatch.queue_records import TaskError

    repo = "forge.example/org/app"

    # --- Finding [1]: Queued V2 task with unconsumed inbox is protected from legacy claim_one() ---
    db1 = tmp_path / "r12-inbox.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r12",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=4,
    )
    t_inb = q1.create("Pending inbox V2", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    assert isinstance(t_inb, Task)
    assert sup1.run_cycle(now=12.0).dispatched == [t_inb.id]
    att_inb = s1.active_attachment(t_inb.id)
    assert att_inb is not None
    # Detach session cleanly (simulate lost suspended session) and enqueue V2 inbox update.
    q1.suspend(t_inb.id, "lane:r12", reason="wait", now=14.0)
    b1.sessions.pop(att_inb.bridge_session_id, None)
    sup1.run_cycle(now=16.0)
    assert s1.active_attachment(t_inb.id) is None
    q1.submit_steer(t_inb.id, fields={"round": 2}, wake_requested=True, wake_message="New push", now=18.0)
    assert q1.claim_one("legacy-poller", now=20.0) is None
    with pytest.raises(TaskError, match="core_v2"):
        q1.claim_one("legacy-manual", task_id=t_inb.id, now=20.5)

    # --- Finding [2]: heartbeat=False skips periodic lease renewal while keeping reconciliation ---
    t_hb = q1.create("No-heartbeat task", repo=repo, prompt="hb", labels=["pr-review"], now=22.0)
    assert isinstance(t_hb, Task)
    sup_no_hb = SupervisorV2(
        store=s1,
        bridge=b1,
        workspaces=w1,
        supervisor_id="lane:r12-nohb",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=4,
        lease_seconds=100.0,
        heartbeat=False,
    )
    assert t_hb.id in sup_no_hb.run_cycle(now=25.0).dispatched
    first_lease = s1.get_task(t_hb.id)
    assert first_lease is not None and first_lease.lease_until == 125.0
    # Next cycle at t=50 MUST NOT extend lease_until when heartbeat=False!
    sup_no_hb.run_cycle(now=50.0)
    after_lease = s1.get_task(t_hb.id)
    assert after_lease is not None and after_lease.lease_until == 125.0

    # --- Finding [5]: V2 reject_submission ignores inactive legacy reservation history ---
    t_rej = q1.create(
        "V2 reject with legacy history",
        repo=repo,
        prompt="rej",
        labels=["pr-review"],
        require_verification=True,
        evaluator_ref="eval-1",
        now=60.0,
    )
    assert isinstance(t_rej, Task)
    old_res, _ = q1.reserve_spawn(t_rej.id, reserved_by="old-legacy-sup", now=61.0)
    q1.fail_spawn(old_res.key, detail="legacy failed", now=62.0)
    assert t_rej.id in sup1.run_cycle(now=65.0).dispatched
    q1.complete(t_rej.id, "lane:r12", result={"verdict": "ok"}, now=68.0)
    sub = q1.get(t_rej.id)
    assert sub is not None
    rejected = q1.reject_submission(
        t_rej.id,
        reason="Missing check",
        expected_generation=sub.generation,
        expected_owner_session_id=sub.owner_session_id,
        expected_completed_by=sub.completed_by,
        expected_updated_at=sub.updated_at,
        now=70.0,
    )
    assert rejected.task.status == "started"
    s1.close()

    # --- Finding [3]: Restarting with second label + --evaluator still reconciles retained V2 work ---
    db3 = tmp_path / "r12-opts.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    b3 = _FakeBridge()
    w3 = _FakeWorkspaces()
    t_opt = q3.create("Retained V2 before opts change", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    assert isinstance(t_opt, Task)
    sup3 = SupervisorV2(
        store=s3,
        bridge=b3,
        workspaces=w3,
        supervisor_id="lane:r12-opts",
        repo=repo,
        target="pr-reviewer",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
    )
    assert sup3.run_cycle(now=12.0).dispatched == [t_opt.id]
    q3.suspend(t_opt.id, "lane:r12-opts", reason="wait", now=14.0)
    q3.submit_steer(t_opt.id, fields={"round": 2}, wake_requested=True, wake_message="Wake opts", now=16.0)
    s3.close()

    args_changed = argparse.Namespace(
        label=["pr-review", "extra-label"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:r12-opts",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
        evaluator="eval.yaml",
        local=True,
    )
    real_create = core_v2_runtime.create_supervisor_v2

    def _spy_opts(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b3
        kwargs["workspaces"] = w3
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_opts)
    with mixed_v2_reconciler(
        args_changed,
        repo=repo,
        db_path=db3,
        override_file=tmp_path / "ov4.json",
        machine="host-a",
        environ={},
    ) as (v2_tick, _gate):
        rep = v2_tick()
    assert rep is not None and rep.resumed_tasks == [t_opt.id]

    # --- Finding [4]: Upgrading shared coordinator DB backfills core_v2_managed for V2 rows only ---
    db4 = tmp_path / "r12-upgrade.db"
    q4 = TaskQueue(db4)
    t_up_v2 = q4.create("Pre-upgrade V2", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    t_up_leg = q4.create("Pre-upgrade legacy", repo=repo, prompt="leg", labels=["pr-review"], now=11.0)
    assert isinstance(t_up_v2, Task) and isinstance(t_up_leg, Task)
    # Simulate an earlier V2 runner's shared DB (has lease_expires_at + lease_until + execution_key, no core_v2_managed).
    with sqlite3.connect(str(db4)) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL")
        conn.execute("ALTER TABLE tasks ADD COLUMN execution_key TEXT")
        conn.execute("ALTER TABLE task_attachments ADD COLUMN bridge_session_id TEXT")
        conn.execute(
            "UPDATE tasks SET status = 'started', owner = 'sup-v2', execution_key = 'exec-1', "
            "lease_until = 999.0 WHERE id = ?",
            (t_up_v2.id,),
        )
        conn.execute(
            "INSERT INTO task_attachments (task_id, session_id, bridge_session_id, attached_at) "
            "VALUES (?, 'sess-up-1', 'sess-up-1', 12.0)",
            (t_up_v2.id,),
        )
        conn.execute(
            "UPDATE tasks SET status = 'started', owner = 'leg-w' WHERE id = ?",
            (t_up_leg.id,),
        )
        conn.commit()
    s4 = TaskStoreV2(db4)
    with q4._connect() as conn:
        assert bridge_sync.is_core_v2_managed_task(conn, t_up_v2.id) is True
        assert bridge_sync.is_core_v2_managed_task(conn, t_up_leg.id) is False
    assert [a.task_id for a in s4.list_active_attachments(repo=repo)] == [t_up_v2.id]
    s4.close()


def test_round13_pre_marker_startup_probe_target_change_and_deduped_lane_budget(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 3 Round 12 review findings end-to-end."""
    import sqlite3
    from agent_dispatch.core_v2 import lane_runner, runtime as core_v2_runtime
    from agent_dispatch.core_v2.admission import has_retained_legacy_work, has_retained_v2_work
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler

    repo = "forge.example/org/app"

    # --- Finding [1]: Startup probes migrate pre-marker V2 DB before engine selection ---
    db1 = tmp_path / "r13-premarker.db"
    q1 = TaskQueue(db1)
    t_v2 = q1.create("Pre-marker V2", repo=repo, prompt="v2", labels=["pr-review"], now=10.0)
    assert isinstance(t_v2, Task)
    with sqlite3.connect(str(db1)) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL")
        conn.execute("ALTER TABLE tasks ADD COLUMN execution_key TEXT")
        conn.execute("ALTER TABLE task_attachments ADD COLUMN bridge_session_id TEXT")
        conn.execute(
            "UPDATE tasks SET status = 'started', owner = 'sup-v2', execution_key = 'ek-1', "
            "lease_until = 999.0 WHERE id = ?",
            (t_v2.id,),
        )
        conn.execute(
            "INSERT INTO task_attachments (task_id, session_id, bridge_session_id, attached_at) "
            "VALUES (?, 'sess-pm-1', 'sess-pm-1', 12.0)",
            (t_v2.id,),
        )
        conn.commit()
    # Without ever constructing TaskStoreV2 first, startup probes MUST classify this as V2, NOT legacy!
    assert has_retained_legacy_work(db1, repo=repo, labels=["pr-review"], machine="host-a") is False
    assert has_retained_v2_work(db1, repo=repo, labels=["pr-review"], machine="host-a") is True
    args1 = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:pm",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    assert can_run_local_headless_lane_v2(args1, environ={}, repo=repo, db_path=db1, machine="host-a") is True

    # --- Finding [2]: Restarting with a different --headless-agent still reconciles retained V2 work ---
    db2 = tmp_path / "r13-target.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    t_old_agent = q2.create("Old agent PR", repo=repo, prompt="old", labels=["pr-review"], now=10.0)
    assert isinstance(t_old_agent, Task)
    sup_old = SupervisorV2(
        store=s2,
        bridge=b2,
        workspaces=w2,
        supervisor_id="lane:tgt",
        repo=repo,
        target="agent-v1",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
        reconcile_any_target=True,
    )
    assert sup_old.run_cycle(now=12.0).dispatched == [t_old_agent.id]
    att_old = s2.active_attachment(t_old_agent.id)
    assert att_old is not None
    # Complete task, then restart lane with a DIFFERENT --headless-agent ("agent-v2")!
    q2.complete(t_old_agent.id, "lane:tgt", result={"ok": True}, now=14.0)
    sup_new = SupervisorV2(
        store=s2,
        bridge=b2,
        workspaces=w2,
        supervisor_id="lane:tgt",
        repo=repo,
        target="agent-v2",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
        reconcile_any_target=True,
    )
    r_retire = sup_new.run_cycle(now=16.0)
    assert r_retire.cleaned_attachments == [t_old_agent.id]
    assert att_old.bridge_session_id in b2.stop_calls
    s2.close()

    # --- Finding [3]: One deduplicated lane-wide capacity budget across disjoint & overlapping labels ---
    db3 = tmp_path / "r13-budget.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    b3 = _FakeBridge()
    w3 = _FakeWorkspaces()
    # Two disjoint-label V2 tasks (A and B) parked & woken, plus one overlapping (A, B) task.
    t_a = q3.create("Label A", repo=repo, prompt="a", labels=["label-a"], now=10.0)
    t_b = q3.create("Label B", repo=repo, prompt="b", labels=["label-b"], now=11.0)
    assert isinstance(t_a, Task) and isinstance(t_b, Task)
    sup_a0 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:bud", repo=repo,
        target="pr-reviewer", machine="host-a", labels=["label-a"], max_concurrent=2,
    )
    sup_b0 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:bud", repo=repo,
        target="pr-reviewer", machine="host-a", labels=["label-b"], max_concurrent=2,
    )
    assert sup_a0.run_cycle(now=12.0).dispatched == [t_a.id]
    assert sup_b0.run_cycle(now=13.0).dispatched == [t_b.id]
    q3.suspend(t_a.id, "lane:bud", reason="wait", now=14.0)
    q3.suspend(t_b.id, "lane:bud", reason="wait", now=15.0)
    sup_a0.run_cycle(now=16.0)
    sup_b0.run_cycle(now=16.0)
    q3.submit_steer(t_a.id, fields={"r": 2}, wake_requested=True, wake_message="wake a", now=18.0)
    q3.submit_steer(t_b.id, fields={"r": 2}, wake_requested=True, wake_message="wake b", now=19.0)
    s3.close()

    real_create = core_v2_runtime.create_supervisor_v2

    def _spy_bud(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b3
        kwargs["workspaces"] = w3
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_bud)
    # Restart with --label label-a --label label-b --max-concurrent 1: MUST resume at most ONE!
    args3 = argparse.Namespace(
        label=["label-a", "label-b"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:bud",
        headless_agent="pr-reviewer",
        max_concurrent=1,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    with mixed_v2_reconciler(
        args3, repo=repo, db_path=db3, override_file=tmp_path / "ov5.json", machine="host-a", environ={}
    ) as (v2_tick, cap_gate):
        rep3 = v2_tick()
        assert rep3 is not None and len(rep3.resumed_tasks) == 1
        assert cap_gate is not None and cap_gate({"id": "extra"}) is False

    # Overlapping labels (A + B on one task) MUST count as 1 slot (not 2) under max_concurrent=2!
    db4 = tmp_path / "r13-overlap.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    t_both = q4.create("Both A and B", repo=repo, prompt="ab", labels=["label-a", "label-b"], now=10.0)
    assert isinstance(t_both, Task)
    sup_ab = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:ov", repo=repo,
        target="pr-reviewer", machine="host-a", labels=["label-a"], max_concurrent=2,
    )
    assert sup_ab.run_cycle(now=12.0).dispatched == [t_both.id]
    s4.close()

    def _spy_ov(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b4
        kwargs["workspaces"] = w4
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _spy_ov)
    args4 = argparse.Namespace(
        label=["label-a", "label-b"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="lane:ov",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
        local=True,
    )
    with mixed_v2_reconciler(
        args4, repo=repo, db_path=db4, override_file=tmp_path / "ov6.json", machine="host-a", environ={}
    ) as (_v2_tick, cap_gate4):
        assert cap_gate4 is not None and cap_gate4({"id": "second-slot"}) is True


def test_round14_legacy_att_migration_releasing_capacity_venue_project_and_persisted_agent_hold(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Covers all 4 Round 13 review findings end-to-end."""
    import sqlite3
    from agent_dispatch.core_v2 import bridge_sync
    from agent_dispatch.core_v2.admission import has_retained_legacy_work

    repo = "forge.example/org/source-only"

    # --- Finding [1]: Pre-marker shared DB migration must NOT classify legacy attachment as V2 ---
    db1 = tmp_path / "r14-legacy-att.db"
    q1 = TaskQueue(db1)
    t_leg = q1.create("Legacy attached", repo=repo, prompt="leg", labels=["pr-review"], now=10.0)
    t_v2 = q1.create("True V2", repo=repo, prompt="v2", labels=["pr-review"], now=11.0)
    assert isinstance(t_leg, Task) and isinstance(t_v2, Task)
    with sqlite3.connect(str(db1)) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL")
        conn.execute("ALTER TABLE tasks ADD COLUMN execution_key TEXT")
        conn.execute(
            "UPDATE tasks SET status = 'started', owner = 'leg-worker', owner_session_id = 'native-1' WHERE id = ?",
            (t_leg.id,),
        )
        conn.execute(
            "INSERT INTO task_attachments (task_id, session_id, attached_at) VALUES (?, 'native-1', 12.0)",
            (t_leg.id,),
        )
        conn.execute(
            "UPDATE tasks SET status = 'started', owner = 'sup-v2', execution_key = 'ek-v2', lease_until = 999.0 WHERE id = ?",
            (t_v2.id,),
        )
        conn.commit()
    assert has_retained_legacy_work(db1, repo=repo, labels=["pr-review"], machine="host-a") is True
    with q1._connect() as conn:
        assert bridge_sync.is_core_v2_managed_task(conn, t_leg.id) is False
        assert bridge_sync.is_core_v2_managed_task(conn, t_v2.id) is True

    # --- Finding [2]: count_active_slots counts releasing & native_release_pending legacy reservations ---
    db2 = tmp_path / "r14-releasing.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    t_rel = q2.create("Releasing legacy", repo=repo, prompt="rel", labels=["pr-review"], now=10.0)
    t_pend = q2.create("Pending release legacy", repo=repo, prompt="pend", labels=["pr-review"], now=11.0)
    assert isinstance(t_rel, Task) and isinstance(t_pend, Task)
    r_rel, _ = q2.reserve_spawn(t_rel.id, reserved_by="leg-sup", now=12.0)
    r_pend, _ = q2.reserve_spawn(t_pend.id, reserved_by="leg-sup", now=13.0)
    with sqlite3.connect(str(db2)) as conn:
        conn.execute("UPDATE spawn_reservations SET state = 'releasing' WHERE key = ?", (r_rel.key,))
        conn.execute(
            "UPDATE spawn_reservations SET state = 'settled', native_release_pending = 1 WHERE key = ?",
            (r_pend.key,),
        )
        conn.commit()
    assert (
        s2.count_active_slots(owner="lane:r14", repo=repo, target=None, machine="host-a", labels=["pr-review"])
        == 2
    )
    s2.close()

    # --- Finding [3]: Bridge venue's registered execution project is resolved, retained & used for cleanup ---
    db3 = tmp_path / "r14-venue.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    t_ven = q3.create("Separate harness PR", repo=repo, prompt="fix", labels=["pr-review"], now=10.0)
    assert isinstance(t_ven, Task)

    class _ProjectTrackingBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.projects: list[str | None] = []

        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
            project: str | None = None,
        ) -> BridgeSessionRef:
            self.projects.append(project)
            return super().ensure_session(
                dedup_key=dedup_key, target=target, worktree_id=worktree_id, prompt=prompt, task_id=task_id
            )

    class _ProjectTrackingWorkspaces(_FakeWorkspaces):
        def __init__(self) -> None:
            super().__init__()
            self.allocated_repos: list[str] = []
            self.release_repos: list[str | None] = []

        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            self.allocated_repos.append(repo)
            return super().ensure_workspace(repo=repo, task_id=task_id, dedup_key=dedup_key)

        def resolve_project(self, repo: str | None) -> str:
            return str(repo or "")

        def release_workspace(self, worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            self.release_repos.append(repo)
            return super().release_workspace(worktree_id, task_id=task_id)

    b3 = _ProjectTrackingBridge()
    w3 = _ProjectTrackingWorkspaces()
    sup3 = SupervisorV2(
        store=s3,
        bridge=b3,
        workspaces=w3,
        supervisor_id="lane:venue",
        repo=repo,
        target="separate-harness-venue",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
        execution_project_resolver=lambda _r, ag: "harness-project" if ag == "separate-harness-venue" else None,
    )
    assert sup3.run_cycle(now=12.0).dispatched == [t_ven.id]
    assert w3.allocated_repos == ["harness-project"]
    assert b3.projects == ["harness-project"]
    rec_ven = s3.get_task(t_ven.id)
    assert rec_ven is not None and rec_ven.execution_project == "harness-project"
    q3.complete(t_ven.id, "lane:venue", result={"ok": True}, now=14.0)
    assert sup3.run_cycle(now=16.0).cleaned_attachments == [t_ven.id]
    assert w3.release_repos == ["harness-project"]
    s3.close()

    # --- Finding [4]: Persisted task target honors agent holds even after lane restarts on agent-b ---
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "policy-r14"))
    db4 = tmp_path / "r14-hold.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    t_h = q4.create("Parked on agent-a", repo=repo, prompt="h", labels=["pr-review"], now=10.0)
    assert isinstance(t_h, Task)
    sup_a = SupervisorV2(
        store=s4,
        bridge=b4,
        workspaces=w4,
        supervisor_id="lane:r14-hold",
        repo=repo,
        target="agent-a",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
        reconcile_any_target=True,
        task_admission_check=make_task_admission_filter("lane:r14-hold", agents=("acp", "agent-a")),
    )
    assert sup_a.run_cycle(now=12.0).dispatched == [t_h.id]
    q4.suspend(t_h.id, "lane:r14-hold", reason="wait", now=14.0)
    sup_a.run_cycle(now=15.0)
    q4.submit_steer(t_h.id, fields={"r": 2}, wake_requested=True, wake_message="wake", now=16.0)
    # Hold agent-a, then restart lane configured on agent-b: MUST NOT resume agent-a's task!
    assert early_cli.dispatch(["actions", "hold", "--agent", "agent-a", "--reason", "hold a"]) == 0
    sup_b = SupervisorV2(
        store=s4,
        bridge=b4,
        workspaces=w4,
        supervisor_id="lane:r14-hold",
        repo=repo,
        target="agent-b",
        machine="host-a",
        labels=["pr-review"],
        max_concurrent=2,
        reconcile_any_target=True,
        task_admission_check=make_task_admission_filter("lane:r14-hold", agents=("acp", "agent-b")),
    )
    r_held = sup_b.run_cycle(now=20.0)
    assert r_held.resumed_tasks == [] and r_held.dispatched == []
    # Resuming agent-a allows the persisted task to resume!
    assert early_cli.dispatch(["actions", "resume", "--agent", "agent-a"]) == 0
    r_ok = sup_b.run_cycle(now=25.0)
    assert r_ok.resumed_tasks == [t_h.id]
    s4.close()


def test_round15_retained_legacy_resources_detected_on_concluded_tasks(
    tmp_path: Path,
) -> None:
    """Round 14 Finding [1]: active legacy reservations on concluded tasks keep classic supervisor on restart."""
    import sqlite3

    from agent_dispatch.core_v2.admission import has_retained_legacy_work

    repo = "forge.example/org/app"
    args = argparse.Namespace(
        label=["pr-review"],
        idle_nudge_exempt_label=[],
        disposable_cli_label=[],
        supervisor_id="declared:test:reviewers",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        max_attempts=3,
        once=True,
        charter=None,
    )

    for task_status, res_state, pending_rel in (
        ("submitted", "spawned", 0),
        ("completed", "releasing", 0),
        ("abandoned", "spawned", 0),
        ("completed", "settled", 1),
    ):
        db_path = tmp_path / f"r15-{task_status}-{res_state}-{pending_rel}.db"
        q = TaskQueue(db_path)
        t = q.create(
            f"Concluded legacy {task_status}",
            repo=repo,
            prompt="work",
            labels=["pr-review"],
            require_verification=False,
            now=10.0,
        )
        assert isinstance(t, Task)
        res, _ = q.reserve_spawn(t.id, reserved_by="legacy-sup", now=11.0)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, require_verification = 0 WHERE id = ?",
                (task_status, t.id),
            )
            conn.execute(
                "UPDATE spawn_reservations SET state = ?, native_release_pending = ? WHERE key = ?",
                (res_state, pending_rel, res.key),
            )
            conn.commit()

        # On restart, default engine selection MUST keep classic supervisor active to retire the reservation!
        assert has_retained_legacy_work(db_path, repo=repo, labels=["pr-review"], machine="host-a") is True
        assert (
            can_run_local_headless_lane_v2(
                args, environ={}, repo=repo, db_path=db_path, machine="host-a"
            )
            is False
        )

        # Once the classic supervisor releases the reservation, default engine switches cleanly to V2!
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE spawn_reservations SET state = 'settled', native_release_pending = 0 WHERE key = ?",
                (res.key,),
            )
            conn.commit()
        assert has_retained_legacy_work(db_path, repo=repo, labels=["pr-review"], machine="host-a") is False
        assert (
            can_run_local_headless_lane_v2(
                args, environ={}, repo=repo, db_path=db_path, machine="host-a"
            )
            is True
        )


def test_round16_pending_native_release_blocks_same_and_cross_task_claims(
    tmp_path: Path,
) -> None:
    """Round 15 Finding [1]: failed/settled reservations with native_release_pending block same-task and exclusive_key claims."""
    import sqlite3

    repo = "forge.example/org/app"

    for res_state in ("failed", "settled"):
        db_path = tmp_path / f"r16-{res_state}.db"
        q = TaskQueue(db_path)
        s = TaskStoreV2(db_path)
        t_leg = q.create(
            f"Legacy retiring {res_state}",
            repo=repo,
            prompt="leg",
            labels=["pr-review"],
            exclusive_key="pr:r16",
            now=10.0,
        )
        t_other = q.create(
            f"Same exclusive key {res_state}",
            repo=repo,
            prompt="other",
            labels=["pr-review"],
            exclusive_key="pr:r16",
            now=11.0,
        )
        assert isinstance(t_leg, Task) and isinstance(t_other, Task)
        res, _ = q.reserve_spawn(t_leg.id, reserved_by="legacy-sup", now=12.0)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE spawn_reservations SET state = ?, native_release_pending = 1 WHERE key = ?",
                (res_state, res.key),
            )
            conn.commit()

        # With spare capacity (max_concurrent=4), NEITHER the same task NOR a sibling sharing
        # exclusive_key may be claimed while native_release_pending=1!
        sup = SupervisorV2(
            store=s,
            bridge=_FakeBridge(),
            workspaces=_FakeWorkspaces(),
            supervisor_id="lane:r16",
            repo=repo,
            target="pr-reviewer",
            labels=["pr-review"],
            max_concurrent=4,
        )
        assert sup.run_cycle(now=15.0).dispatched == []
        assert s.claim_next("lane:r16", repo=repo, labels=["pr-review"], now=16.0) is None

        # Once native release completes (native_release_pending=0), claim succeeds normally.
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                "UPDATE spawn_reservations SET native_release_pending = 0 WHERE key = ?",
                (res.key,),
            )
            conn.commit()
        claimed = s.claim_next("lane:r16", repo=repo, labels=["pr-review"], now=20.0)
        assert claimed is not None and claimed.id == t_leg.id
        s.close()


def test_round17_launch_args_replay_no_pair_failure_budget_label_restart_and_obsolete_submitted(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Round 16 Findings [1]-[6]: copilot_args replay, --no-pair, failure_count, label-change count, obsolete submitted."""
    from collections.abc import Sequence

    from agent_dispatch.core_v2 import lane_runner, runtime as runtime_mod
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler

    repo = "forge.example/org/app"

    # --- Finding [1]: Persist & replay launch copilot_args across charter change AND removal (empty []) ---
    class _CharterReplayBridge(_FakeBridge):
        def __init__(self, args: Sequence[str] = ()) -> None:
            super().__init__()
            self._copilot_args = tuple(args)
            self.fail_once = False
            self.seen_args: list[tuple[str, tuple[str, ...]]] = []

        @property
        def copilot_args(self) -> tuple[str, ...]:
            return self._copilot_args

        def ensure_session(
            self,
            *,
            dedup_key: str,
            target: str | None,
            worktree_id: str | None,
            prompt: str,
            task_id: str,
            copilot_args: Sequence[str] | None = None,
        ) -> BridgeSessionRef:
            eff = tuple(copilot_args) if copilot_args is not None else self._copilot_args
            self.seen_args.append((dedup_key, eff))
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("response lost after Bridge accepted creation")
            return super().ensure_session(
                dedup_key=dedup_key, target=target, worktree_id=worktree_id, prompt=prompt, task_id=task_id
            )

    for orig_args, restart_args in (
        (("--agent", "charter-a"), ("--agent", "charter-b")),
        (("--agent", "charter-a"), ()),
        ((), ("--agent", "charter-new")),
    ):
        db1 = tmp_path / f"r17-args-{len(orig_args)}-{len(restart_args)}.db"
        s1 = TaskStoreV2(db1)
        t1 = s1.create_task(repo=repo, prompt="launch", labels=["pr-review"], now=10.0).task
        b1 = _CharterReplayBridge(orig_args)
        b1.fail_once = True
        w1 = _FakeWorkspaces()
        sup1 = SupervisorV2(
            store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:args",
            repo=repo, target="pr-reviewer", labels=["pr-review"],
        )
        sup1.run_cycle(now=12.0)
        persisted = s1.get_task(t1.id)
        assert persisted is not None and persisted.pending_launch_copilot_args == orig_args
        # Restart with changed/removed/added --charter -> MUST replay orig_args identically!
        b1_restarted = _CharterReplayBridge(restart_args)
        sup1_restarted = SupervisorV2(
            store=s1, bridge=b1_restarted, workspaces=w1, supervisor_id="lane:args",
            repo=repo, target="pr-reviewer", labels=["pr-review"],
        )
        assert sup1_restarted.run_cycle(now=40.0).dispatched == [t1.id]
        assert b1_restarted.seen_args[-1][1] == orig_args
        s1.close()

    # --- Finding [2]: --no-pair propagated to WorktreesWorkspaceAuthority in both V2 and mixed lanes ---
    captured_no_pair: list[bool] = []
    real_create = runtime_mod.create_supervisor_v2

    def _capture_create(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        captured_no_pair.append(bool(kwargs.get("workspace_no_pair")))
        kwargs["bridge"] = _FakeBridge()
        kwargs["workspaces"] = _FakeWorkspaces()
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _capture_create)
    db2 = tmp_path / "r17-nopair.db"
    TaskQueue(db2)
    for no_pair_flag in (False, True):
        args_np = argparse.Namespace(
            label=["pr-review"], idle_nudge_exempt_label=[], disposable_cli_label=[],
            supervisor_id="lane:np", headless_agent="pr-reviewer", max_concurrent=1,
            max_attempts=3, once=True, no_pair=no_pair_flag, charter=None,
        )
        assert run_local_headless_lane_v2(
            args_np, repo=repo, emit=lambda _o: 0, db_path=db2,
            override_file=tmp_path / "ov.json", machine="host-a",
        ) == 0
    assert captured_no_pair == [False, True]
    monkeypatch.setattr(lane_runner, "create_supervisor_v2", real_create)

    # --- Finding [3]: Successful rounds do not consume max_attempts retry budget ---
    db3 = tmp_path / "r17-budget.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)

    class _FailOnceResumeBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_resumes = 0

        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            if self.fail_resumes > 0:
                self.fail_resumes -= 1
                raise RuntimeError("transient 503 during resume")
            return super().submit_prompt(
                bridge_session_id,
                prompt,
                queue=queue,
                caller_id=caller_id,
                idempotency_key=idempotency_key,
            )

    b3 = _FailOnceResumeBridge()
    w3 = _FakeWorkspaces()
    sup3 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:budget",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_attempts=3,
    )
    t3 = q3.create("Multi-round PR", repo=repo, prompt="r1", labels=["pr-review"], now=10.0)
    assert isinstance(t3, Task)
    assert sup3.run_cycle(now=12.0).dispatched == [t3.id]
    # Perform 3 successful suspend/resume rounds -> attempt reaches 4 (> max_attempts=3), failure_count=0!
    for rnd in range(1, 4):
        ts_base = 20.0 * rnd
        q3.suspend(t3.id, "lane:budget", reason=f"r{rnd}", now=ts_base)
        sup3.run_cycle(now=ts_base + 1.0)
        q3.submit_steer(t3.id, fields={"r": rnd + 1}, sender="op", wake_requested=True, wake_message=f"round {rnd + 1}", now=ts_base + 2.0)
        assert sup3.run_cycle(now=ts_base + 3.0).resumed_tasks == [t3.id]
        q3.take_steer(t3.id, "lane:budget", now=ts_base + 4.0)
    rec3 = s3.get_task(t3.id)
    assert rec3 is not None and rec3.attempt >= 4 and rec3.failure_count == 0

    # Now hit 1 transient resume failure -> MUST retry (NOT dead-letter!), then succeed!
    q3.suspend(t3.id, "lane:budget", reason="r4", now=100.0)
    sup3.run_cycle(now=101.0)
    q3.submit_steer(t3.id, fields={"r": 5}, sender="op", wake_requested=True, wake_message="round 5", now=102.0)
    b3.fail_resumes = 1
    r_fail = sup3.run_cycle(now=103.0)
    assert r_fail.timed_out_rounds == []
    rec3_after_fail = s3.get_task(t3.id)
    assert rec3_after_fail is not None and rec3_after_fail.status.value == "queued"
    assert rec3_after_fail.failure_count == 1
    assert sup3.run_cycle(now=130.0).resumed_tasks == [t3.id]
    s3.close()

    # --- Finding [4]: Label-changing restart without explicit supervisor_id counts prior V2 worker ---
    db4 = tmp_path / "r17-label-restart.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    t_live = q4.create("Live A", repo=repo, prompt="a", labels=["label-a"], now=10.0)
    t_leg = q4.create("Legacy B", repo=repo, prompt="b", labels=["label-b"], now=11.0)
    assert isinstance(t_live, Task) and isinstance(t_leg, Task)
    # Previous lane (--label label-a) had generated supervisor_id for ["label-a"] and owns t_live.
    sup_prev = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="generated-sup-label-a",
        repo=repo, target="pr-reviewer", machine="host-a", labels=["label-a"], max_concurrent=1,
    )
    assert sup_prev.run_cycle(now=12.0).dispatched == [t_live.id]
    # Add a retained legacy task so mixed reconciler is built on restart with --label label-a --label label-b.
    q4.reserve_spawn(t_leg.id, reserved_by="legacy-sup", now=13.0)
    s4.close()
    args_restarted = argparse.Namespace(
        label=["label-a", "label-b"], idle_nudge_exempt_label=[], disposable_cli_label=[],
        supervisor_id=None, headless_agent="pr-reviewer", max_concurrent=1,
        max_attempts=3, once=False, no_pair=False, charter=None,
    )
    mixed_no_pair: list[bool] = []

    def _capture_mixed(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        mixed_no_pair.append(bool(kwargs.get("workspace_no_pair")))
        kwargs["bridge"] = b4
        kwargs["workspaces"] = w4
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _capture_mixed)
    with mixed_v2_reconciler(
        args_restarted, repo=repo, db_path=db4,
        override_file=tmp_path / "ov4.json", machine="host-a",
    ) as (_reconcile_fn, cap_gate):
        assert cap_gate is not None
        # Active count MUST see t_live (1 >= max_concurrent=1) even though generated supervisor_id changed!
        assert cap_gate(t_leg) is False
    assert mixed_no_pair and all(v is False for v in mixed_no_pair)
    monkeypatch.setattr(lane_runner, "create_supervisor_v2", real_create)

    # --- Finding [6]: Obsolete submitted task with 404 or terminal session closes out without discarding worktree ---
    for missing_state in (None, "ended", "failed"):
        db6 = tmp_path / f"r17-obs-{missing_state or '404'}.db"
        q6 = TaskQueue(db6)
        s6 = TaskStoreV2(db6)
        b6 = _FakeBridge()
        w6 = _FakeWorkspaces()
        sup6 = SupervisorV2(
            store=s6, bridge=b6, workspaces=w6, supervisor_id="lane:obs",
            repo=repo, target="pr-reviewer", labels=["pr-review"],
        )
        t6 = q6.create(
            "Submitted obsolete", repo=repo, prompt="rev", labels=["pr-review"],
            require_verification=True, evaluator_ref="eval-1",
            source="recipe", origin_ref="review-emitter", now=10.0,
        )
        assert isinstance(t6, Task)
        assert sup6.run_cycle(now=12.0).dispatched == [t6.id]
        att6 = s6.active_attachment(t6.id)
        assert att6 is not None and att6.worktree_id is not None
        q6.complete(t6.id, "lane:obs", result={"ok": True}, now=14.0)
        snap6 = q6.relevance_snapshot(t6.id)
        q6.reconcile_task_relevance(
            t6.id,
            request_id=f"rel-obs-{missing_state or '404'}",
            scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
            expected_generation=snap6["generation"],
            expected_revision=snap6["revision"],
            verdict="obsolete",
            reason="PR merged",
            observation_ref="pr:6:merged",
            reporter="review-emitter",
            now=16.0,
        )
        if missing_state is None:
            b6.sessions.pop(att6.bridge_session_id, None)
        else:
            b6.sessions[att6.bridge_session_id] = missing_state
        sup6.run_cycle(now=20.0)
        rec6 = s6.get_task(t6.id)
        assert rec6 is not None and rec6.status.value == "dead_letter"
        assert s6.active_attachment(t6.id) is None
        assert s6.peek_unconsumed_inbox(t6.id) == []
        # Retained workspace MUST NOT be discarded!
        assert att6.worktree_id not in w6.released
        assert s6.list_workspace_cleanups(repo=repo) == []
        s6.close()


def test_round18_no_default_review_cutoff_park_race_uncertain_rejection_backoff_and_marked_legacy_res(
    tmp_path: Path,
) -> None:
    """Round 17 Findings [1]-[5]: default review cutoff disabled, submitted park race, uncertain rejection slot, submitted backoff, V2-marked legacy reservation."""
    import sqlite3

    from agent_dispatch.core_v2.lane_runner import DEFAULT_REVIEW_TIMEOUT_SECONDS

    repo = "forge.example/org/app"

    # --- Finding [1]: Default review cutoff is disabled so healthy long-running workers are never stopped on time alone ---
    assert DEFAULT_REVIEW_TIMEOUT_SECONDS is None
    db1 = tmp_path / "r18-cutoff.db"
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:long",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        review_timeout_seconds=DEFAULT_REVIEW_TIMEOUT_SECONDS,
    )
    t1 = s1.create_task(repo=repo, prompt="long review", labels=["pr-review"], now=10.0).task
    assert sup1.run_cycle(now=12.0).dispatched == [t1.id]
    # 2 hours later, healthy running session is NOT timed out or requeued!
    r_long = sup1.run_cycle(now=7212.0)
    assert r_long.timed_out_rounds == []
    rec1 = s1.get_task(t1.id)
    assert rec1 is not None and rec1.status.value == "started"
    s1.close()

    # --- Finding [2]: Concurrent rejection+resume during submitted probe never force-parks newly active round ---
    db2 = tmp_path / "r18-park-race.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    w2 = _FakeWorkspaces()

    class _RaceOnProbeBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.race_fired = False
            self.park_attempts = 0
            self.target_task_id = ""
            self.sub_rec: Task | None = None

        def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
            self.park_attempts += 1
            super().park_session(bridge_session_id, dedup_key=dedup_key, if_quiescent=if_quiescent)

        def has_pending_receiver_work(self, bridge_session_id: str) -> bool:
            if not self.race_fired and self.sub_rec is not None:
                self.race_fired = True
                # Simulate evaluator rejecting & another reconciler resuming mid-probe!
                q2.reject_submission(
                    self.target_task_id,
                    reason="Fix now",
                    expected_generation=self.sub_rec.generation,
                    expected_owner_session_id=self.sub_rec.owner_session_id,
                    expected_completed_by="lane:race",
                    expected_updated_at=self.sub_rec.updated_at,
                    now=21.0,
                )
            return False

    b2 = _RaceOnProbeBridge()
    sup2 = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2, supervisor_id="lane:race",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t2 = q2.create(
        "Race PR", repo=repo, prompt="r", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t2, Task)
    assert sup2.run_cycle(now=12.0).dispatched == [t2.id]
    att2 = s2.active_attachment(t2.id)
    assert att2 is not None
    b2.sessions[att2.bridge_session_id] = "idle"
    sub2 = q2.complete(t2.id, "lane:race", result={"ok": True}, now=15.0)
    b2.target_task_id = t2.id
    b2.sub_rec = sub2
    r_race = sup2.run_cycle(now=22.0)
    assert b2.race_fired is True
    assert r_race.parked_sessions == []
    assert b2.park_attempts == 0
    assert b2.sessions[att2.bridge_session_id] != "stopped"
    s2.close()

    # --- Finding [3]: Accepted-but-response-lost rejection keeps slot durably reserved across same cycle & restart ---
    db3 = tmp_path / "r18-uncertain-rej.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    w3 = _FakeWorkspaces()

    class _DropRejectionResponseBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.drop_next = False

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
                bridge_session_id, prompt, queue=queue, caller_id=caller_id, idempotency_key=idempotency_key
            )
            if self.drop_next:
                self.drop_next = False
                raise RuntimeError("HTTP response lost after Bridge accepted rejection prompt")
            return res

    b3 = _DropRejectionResponseBridge()
    sup3 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:urej",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1,
    )
    t3a = q3.create(
        "Rej A", repo=repo, prompt="a", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t3a, Task)
    assert sup3.run_cycle(now=12.0).dispatched == [t3a.id]
    att3 = s3.active_attachment(t3a.id)
    assert att3 is not None
    b3.sessions[att3.bridge_session_id] = "idle"
    sub3 = q3.complete(t3a.id, "lane:urej", result={"ok": True}, now=14.0)
    assert sup3.run_cycle(now=15.0).parked_sessions == [t3a.id]

    q3.reject_submission(
        t3a.id,
        reason="Need revision",
        expected_generation=sub3.generation,
        expected_owner_session_id=sub3.owner_session_id,
        expected_completed_by="lane:urej",
        expected_updated_at=sub3.updated_at,
        now=18.0,
    )
    t3b = q3.create("Queued B", repo=repo, prompt="b", labels=["pr-review"], now=19.0)
    assert isinstance(t3b, Task)
    b3.drop_next = True
    r_drop = sup3.run_cycle(now=20.0)
    # Slot MUST stay reserved so t3b does NOT launch alongside the running rejected worker!
    assert r_drop.dispatched == []
    assert s3.count_active_slots(owner="lane:urej", repo=repo, target="pr-reviewer", labels=["pr-review"]) == 1
    # Restart a fresh supervisor instance -> STILL counts the reserved slot and blocks t3b!
    sup3_restarted = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:urej",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1,
    )
    r_replay = sup3_restarted.run_cycle(now=40.0)
    assert r_replay.delivered_steers == [t3a.id]
    assert r_replay.dispatched == []
    s3.close()

    # --- Finding [4]: Submitted probe/park failures apply bounded per-attachment backoff when parked_at is null ---
    db4 = tmp_path / "r18-backoff.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    w4 = _FakeWorkspaces()

    class _FlakyProbeBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_status = False
            self.status_calls = 0

        def get_session_status(self, bridge_session_id: str) -> Any:
            self.status_calls += 1
            if self.fail_status:
                raise RuntimeError("bridge timeout")
            return super().get_session_status(bridge_session_id)

    b4 = _FlakyProbeBridge()
    sup4 = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:bo",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t4 = q4.create(
        "Submitted BO", repo=repo, prompt="x", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t4, Task)
    assert sup4.run_cycle(now=12.0).dispatched == [t4.id]
    q4.complete(t4.id, "lane:bo", result={"ok": True}, now=14.0)
    b4.fail_status = True
    b4.status_calls = 0
    sup4.run_cycle(now=15.0)
    assert b4.status_calls == 1
    # Immediate next poll at t=16 MUST back off without calling Bridge again!
    sup4.run_cycle(now=16.0)
    assert b4.status_calls == 1
    s4.close()

    # --- Finding [5]: Active legacy reservation on a core_v2_managed=1 task still counts in combined capacity ---
    db5 = tmp_path / "r18-marked-legacy.db"
    q5 = TaskQueue(db5)
    s5 = TaskStoreV2(db5)
    t5 = q5.create("V2-marked legacy res", repo=repo, prompt="m", labels=["pr-review"], now=10.0)
    assert isinstance(t5, Task)
    with sqlite3.connect(str(db5)) as conn:
        conn.execute("UPDATE tasks SET core_v2_managed = 1 WHERE id = ?", (t5.id,))
        conn.commit()
    q5.reserve_spawn(t5.id, reserved_by="legacy-sup", now=12.0)
    assert s5.count_active_slots(owner=None, repo=repo, labels=["pr-review"]) == 1
    s5.close()


def test_round19_local_flag_unparked_slot_terminal_closeout_rej_budget_held_closeout_and_backoff(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Round 18 Findings [1]-[6]: unconditional --local, unparked submitted slot, terminal closeout, rejection retry budget, deferred held closeout, closeout probe backoff."""
    from agent_dispatch.core_v2 import lane_runner, runtime as runtime_mod
    from agent_dispatch.core_v2.models import BridgeDeliveryTerminalError

    repo = "forge.example/org/app"

    # --- Finding [1]: Local-DB runner emits --local unconditionally even with AUTHORITY env unset ---
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    db1 = tmp_path / "r19-local.db"
    q1 = TaskQueue(db1)
    t1 = q1.create("Local default", repo=repo, prompt="work", labels=["pr-review"], now=10.0)
    assert isinstance(t1, Task)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    real_create = runtime_mod.create_supervisor_v2

    def _inject1(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        kwargs["bridge"] = b1
        kwargs["workspaces"] = w1
        return real_create(**kwargs)

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", _inject1)
    args1 = argparse.Namespace(
        label=["pr-review"], idle_nudge_exempt_label=[], disposable_cli_label=[],
        supervisor_id="lane:r19-loc", headless_agent="pr-reviewer", max_concurrent=1,
        max_attempts=3, once=True, no_pair=False, charter=None,
    )
    assert run_local_headless_lane_v2(
        args1, repo=repo, emit=lambda _o: 0, db_path=db1,
        override_file=tmp_path / "ov1.json", machine="host-a",
    ) == 0
    assert len(b1.ensure_calls) == 1
    assert "`agent-dispatch --local`" in b1.ensure_calls[0][2]
    monkeypatch.setattr(lane_runner, "create_supervisor_v2", real_create)

    # --- Finding [2]: Failed park on submitted task keeps slot occupied so max_concurrent=1 blocks overlapping worker ---
    db2 = tmp_path / "r19-park-fail.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)

    class _FailParkBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_park = True

        def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
            if self.fail_park:
                raise RuntimeError("bridge park 503")
            super().park_session(bridge_session_id, dedup_key=dedup_key, if_quiescent=if_quiescent)

    b2 = _FailParkBridge()
    w2 = _FakeWorkspaces()
    sup2 = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2, supervisor_id="lane:pf",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1,
    )
    t2a = q2.create(
        "Sub A", repo=repo, prompt="a", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    t2b = q2.create("Queued B", repo=repo, prompt="b", labels=["pr-review"], now=11.0)
    assert isinstance(t2a, Task) and isinstance(t2b, Task)
    assert sup2.run_cycle(now=12.0).dispatched == [t2a.id]
    att2 = s2.active_attachment(t2a.id)
    assert att2 is not None
    b2.sessions[att2.bridge_session_id] = "idle"
    q2.complete(t2a.id, "lane:pf", result={"ok": True}, now=14.0)
    # Park fails -> slot stays occupied -> t2b MUST NOT launch!
    r_pf = sup2.run_cycle(now=15.0)
    assert r_pf.parked_sessions == []
    assert r_pf.dispatched == []
    # Once park succeeds (after backoff expires), slot frees and t2b launches!
    b2.fail_park = False
    r_ok = sup2.run_cycle(now=60.0)
    assert r_ok.parked_sessions == [t2a.id]
    assert r_ok.dispatched == [t2b.id]
    s2.close()

    # --- Finding [3] + Finding [6]: Terminal undelivered closeout terminates cleanly & probe error backs off even with closeout ---
    db3 = tmp_path / "r19-closeout-term.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)

    class _CloseoutProbeAndTerminalBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_probe = True
            self.probe_calls = 0

        def get_session_status(self, bridge_session_id: str) -> Any:
            self.probe_calls += 1
            if self.fail_probe:
                raise RuntimeError("bridge unavailable")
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
            raise BridgeDeliveryTerminalError("delivery removed")

    b3 = _CloseoutProbeAndTerminalBridge()
    w3 = _FakeWorkspaces()
    sup3 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:ct",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t3 = q3.create(
        "Sub Obs", repo=repo, prompt="rev", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1",
        source="recipe", origin_ref="review-emitter", now=10.0,
    )
    assert isinstance(t3, Task)
    b3.fail_probe = False
    assert sup3.run_cycle(now=12.0).dispatched == [t3.id]
    att3 = s3.active_attachment(t3.id)
    assert att3 is not None
    q3.complete(t3.id, "lane:ct", result={"ok": True}, now=14.0)
    snap3 = q3.relevance_snapshot(t3.id)
    q3.reconcile_task_relevance(
        t3.id,
        request_id="rel-ct",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap3["generation"],
        expected_revision=snap3["revision"],
        verdict="obsolete",
        reason="PR closed",
        observation_ref="pr:3:closed",
        reporter="review-emitter",
        now=15.0,
    )
    # Finding [6]: Probe failure sets backoff even while closeout is pending!
    b3.fail_probe = True
    b3.probe_calls = 0
    sup3.run_cycle(now=20.0)
    assert b3.probe_calls == 1
    sup3.run_cycle(now=21.0)
    assert b3.probe_calls == 1
    # Finding [3]: Once Bridge returns, terminal undelivered closeout transitions cleanly to dead_letter without discarding workspace!
    b3.fail_probe = False
    sup3.run_cycle(now=60.0)
    rec3 = s3.get_task(t3.id)
    assert rec3 is not None and rec3.status.value == "dead_letter"
    assert s3.active_attachment(t3.id) is None
    assert att3.worktree_id not in w3.released
    s3.close()

    # --- Finding [4]: Rejected submission retry budget/deadline enforced durably across restarts ---
    db4 = tmp_path / "r19-rej-budget.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)

    class _AlwaysFailSubmitBridge(_FakeBridge):
        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            raise RuntimeError("bridge delivery 503")

    b4 = _AlwaysFailSubmitBridge()
    w4 = _FakeWorkspaces()
    sup4 = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:rb",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1, max_attempts=2,
    )
    t4 = q4.create(
        "Rej Budget", repo=repo, prompt="rev", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t4, Task)
    assert sup4.run_cycle(now=12.0).dispatched == [t4.id]
    att4 = s4.active_attachment(t4.id)
    assert att4 is not None
    b4.sessions[att4.bridge_session_id] = "idle"
    sub4 = q4.complete(t4.id, "lane:rb", result={"ok": True}, now=14.0)
    assert sup4.run_cycle(now=15.0).parked_sessions == [t4.id]
    q4.reject_submission(
        t4.id,
        reason="Retry",
        expected_generation=sub4.generation,
        expected_owner_session_id=sub4.owner_session_id,
        expected_completed_by="lane:rb",
        expected_updated_at=sub4.updated_at,
        now=18.0,
    )
    # Attempt 1 fails -> durable failure_count=1 and resume_started_at persisted!
    sup4.run_cycle(now=20.0)
    r4_mid = s4.get_task(t4.id)
    assert r4_mid is not None and r4_mid.failure_count == 1 and r4_mid.resume_started_at == 20.0
    # Restart a fresh supervisor instance -> attempt 2 exhausts max_attempts=2 and reclaims via deferred cleanup!
    sup4_restarted = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:rb",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1, max_attempts=2,
    )
    r4_dead = sup4_restarted.run_cycle(now=60.0)
    assert r4_dead.timed_out_rounds == [t4.id]
    r4_final = s4.get_task(t4.id)
    assert r4_final is not None and r4_final.status.value == "dead_letter"
    s4.close()

    # --- Finding [5]: Deferred V2 closeout on held auto-suspended task flushes & wakes on clear_hold() ---
    db5 = tmp_path / "r19-held-closeout.db"
    q5 = TaskQueue(db5)
    s5 = TaskStoreV2(db5)
    b5 = _FakeBridge()
    w5 = _FakeWorkspaces()
    sup5 = SupervisorV2(
        store=s5, bridge=b5, workspaces=w5, supervisor_id="lane:hc",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        auto_suspend_on_idle=True, idle_suspend_grace_seconds=0.0,
    )
    t5 = q5.create(
        "Held Suspend Obs", repo=repo, prompt="rev", labels=["pr-review"],
        source="recipe", origin_ref="review-emitter", now=10.0,
    )
    assert isinstance(t5, Task)
    assert sup5.run_cycle(now=12.0).dispatched == [t5.id]
    att5 = s5.active_attachment(t5.id)
    assert att5 is not None
    b5.sessions[att5.bridge_session_id] = "idle"
    assert sup5.run_cycle(now=15.0).auto_suspended == [t5.id]
    q5.set_hold(t5.id, reason="operator pause", actor="operator", now=18.0)
    snap5 = q5.relevance_snapshot(t5.id)
    rel_res = q5.reconcile_task_relevance(
        t5.id,
        request_id="rel-held-5",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap5["generation"],
        expected_revision=snap5["revision"],
        verdict="obsolete",
        reason="PR merged while held",
        observation_ref="pr:5:merged",
        reporter="review-emitter",
        now=20.0,
    )
    assert rel_res["delivery"] == "held"
    assert s5.peek_unconsumed_inbox(t5.id) == []
    rec5_held = s5.get_task(t5.id)
    assert rec5_held is not None and rec5_held.status.value == "suspended"
    # Clearing hold MUST enqueue the deferred V2 closeout and wake the task to queued!
    q5.clear_hold(t5.id, actor="operator", now=25.0)
    rec5_unheld = s5.get_task(t5.id)
    assert rec5_unheld is not None and rec5_unheld.status.value == "queued"
    inbox5 = s5.peek_unconsumed_inbox(t5.id)
    assert len(inbox5) == 1 and inbox5[0].kind == "closeout"
    assert sup5.run_cycle(now=30.0).resumed_tasks == [t5.id]
    s5.close()


def test_round20_idle_nudges_lost_session_rejection_running_closeout_and_unparked_hold_rejection(
    tmp_path: Path,
) -> None:
    """Round 19 Findings [1]-[4]: bounded idle nudges, rejection after submitted session loss, running closeout not force-parked, unparked rejection keeps slot under hold."""
    repo = "forge.example/org/app"

    # --- Finding [1]: Non-exempt idle worker receives bounded idle-confirm nudges, then reclaims ---
    db1 = tmp_path / "r20-idle-nudge.db"
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:nudge",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        auto_suspend_on_idle=False, max_attempts=2,
    )
    t1 = s1.create_task(repo=repo, prompt="finish", labels=["pr-review"], now=10.0).task
    assert sup1.run_cycle(now=12.0).dispatched == [t1.id]
    att1 = s1.active_attachment(t1.id)
    assert att1 is not None
    b1.sessions[att1.bridge_session_id] = "idle"
    # Before 180s cooldown, no premature nudge.
    assert sup1.run_cycle(now=100.0).delivered_steers == []
    # 3 bounded nudges across 3 cooldown intervals, then 4th interval reclaims idle_unresponsive!
    assert sup1.run_cycle(now=200.0).delivered_steers == [t1.id]
    b1.sessions[att1.bridge_session_id] = "idle"
    assert sup1.run_cycle(now=400.0).delivered_steers == [t1.id]
    b1.sessions[att1.bridge_session_id] = "idle"
    assert sup1.run_cycle(now=600.0).delivered_steers == [t1.id]
    b1.sessions[att1.bridge_session_id] = "idle"
    r_reclaim = sup1.run_cycle(now=800.0)
    assert r_reclaim.timed_out_rounds == [t1.id]
    rec1 = s1.get_task(t1.id)
    assert rec1 is not None and rec1.status.value == "queued"
    s1.close()

    # --- Finding [2]: Evaluator rejection after submitted Bridge session loss dead-letters while preserving workspace ---
    db2 = tmp_path / "r20-lost-sub-rej.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    sup2 = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2, supervisor_id="lane:lsr",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t2 = q2.create(
        "Sub Lost", repo=repo, prompt="rev", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t2, Task)
    assert sup2.run_cycle(now=12.0).dispatched == [t2.id]
    att2 = s2.active_attachment(t2.id)
    assert att2 is not None and att2.worktree_id is not None
    sub2 = q2.complete(t2.id, "lane:lsr", result={"ok": True}, now=14.0)
    # Bridge session vanishes before evaluator rejects!
    b2.sessions.pop(att2.bridge_session_id, None)
    sup2.run_cycle(now=16.0)
    assert s2.active_attachment(t2.id) is None
    # Evaluator rejects -> transitions cleanly to dead_letter without discarding retained workspace!
    rej_out = q2.reject_submission(
        t2.id,
        reason="Missing tests",
        expected_generation=sub2.generation,
        expected_owner_session_id=sub2.owner_session_id,
        expected_completed_by="lane:lsr",
        expected_updated_at=sub2.updated_at,
        now=20.0,
    )
    assert rej_out.task.status == "dead_letter"
    assert att2.worktree_id not in w2.released
    assert s2.list_workspace_cleanups(repo=repo) == []
    s2.close()

    # --- Finding [3]: Submitted closeout running across multiple polls is NOT force-parked until idle ---
    db3 = tmp_path / "r20-run-closeout.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    b3 = _FakeBridge()
    w3 = _FakeWorkspaces()
    sup3 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:rc",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t3 = q3.create(
        "Run Closeout", repo=repo, prompt="rev", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1",
        source="recipe", origin_ref="review-emitter", now=10.0,
    )
    assert isinstance(t3, Task)
    assert sup3.run_cycle(now=12.0).dispatched == [t3.id]
    att3 = s3.active_attachment(t3.id)
    assert att3 is not None
    q3.complete(t3.id, "lane:rc", result={"ok": True}, now=14.0)
    snap3 = q3.relevance_snapshot(t3.id)
    q3.reconcile_task_relevance(
        t3.id,
        request_id="rel-rc",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap3["generation"],
        expected_revision=snap3["revision"],
        verdict="obsolete",
        reason="PR merged",
        observation_ref="pr:3:merged",
        reporter="review-emitter",
        now=15.0,
    )
    # Deliver closeout; Bridge session stays running across multiple polls -> MUST NOT be parked!
    assert sup3.run_cycle(now=16.0).delivered_steers == [t3.id]
    b3.sessions[att3.bridge_session_id] = "running"
    assert sup3.run_cycle(now=18.0).parked_sessions == []
    assert sup3.run_cycle(now=20.0).parked_sessions == []
    assert b3.sessions[att3.bridge_session_id] == "running"
    # Once session finishes and becomes idle, parking succeeds cleanly.
    b3.sessions[att3.bridge_session_id] = "idle"
    assert sup3.run_cycle(now=22.0).parked_sessions == [t3.id]
    s3.close()

    # --- Finding [4]: Rejection before parking preserves parked_at=None so a hold cannot free the occupied slot ---
    db4 = tmp_path / "r20-unparked-rej-hold.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    sup4 = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:urh",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1,
    )
    t4a = q4.create(
        "Unparked A", repo=repo, prompt="a", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    t4b = q4.create("Queued B", repo=repo, prompt="b", labels=["pr-review"], now=11.0)
    assert isinstance(t4a, Task) and isinstance(t4b, Task)
    assert sup4.run_cycle(now=12.0).dispatched == [t4a.id]
    sub4 = q4.complete(t4a.id, "lane:urh", result={"ok": True}, now=14.0)
    # Reject BEFORE parking has run -> parked_at MUST stay None!
    q4.reject_submission(
        t4a.id,
        reason="Need fix",
        expected_generation=sub4.generation,
        expected_owner_session_id=sub4.owner_session_id,
        expected_completed_by="lane:urh",
        expected_updated_at=sub4.updated_at,
        now=15.0,
    )
    rec4a = s4.get_task(t4a.id)
    assert rec4a is not None and rec4a.parked_at is None
    # Hold t4a to delay delivery -> t4a STILL holds its slot so t4b CANNOT launch!
    q4.set_hold(t4a.id, reason="pause", actor="operator", now=16.0)
    assert s4.count_active_slots(owner="lane:urh", repo=repo, target="pr-reviewer", labels=["pr-review"]) == 1
    assert sup4.run_cycle(now=18.0).dispatched == []
    s4.close()


def test_round21_safe_closeout_cmd_failover_authority_namespace_resolve_parked_closeout_and_nudge_handoff(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    """Round 20 Findings [1]-[6]: shell-safe closeout cmd, failover authority, namespace resolve, parked closeout capacity, idle nudge successor persistence & failure cooldown."""
    import contextlib
    import json

    from agent_dispatch import bridge_namespace_cli
    from agent_dispatch.core_v2.bridge_sync import format_closeout_inbox_body

    repo = "forge.example/org/app"

    # --- Finding [1]: Submitted closeout command uses fixed static --reason without shell substitution ---
    malicious = "$(touch /tmp/pwn) `id`"
    body = format_closeout_inbox_body(
        "task-123",
        owner="sup",
        reason=malicious,
        observation_ref="pr:1:merged",
        task_status="submitted",
        cli_authority_flag="--local",
    )
    assert '`agent-dispatch --local abandon task-123 --permit --reason "obsolete"`' in body
    assert malicious in body  # Detailed reason retained in explanatory prose only.

    # --- Finding [2]: Unqualified failover-capable lanes stay off local V2 unless --local is explicit ---
    db_fo = tmp_path / "r21-fo.db"
    TaskQueue(db_fo)
    args_unq = argparse.Namespace(
        label=["pr-review"], idle_nudge_exempt_label=[], disposable_cli_label=[],
        supervisor_id=None, headless_agent="pr-reviewer", max_concurrent=1,
        max_attempts=3, once=True, no_pair=False, charter=None,
    )
    assert can_run_local_headless_lane_v2(
        args_unq, environ={"AGENT_DISPATCH_SHARED_URL": "http://shared:9847"}, repo=repo, db_path=db_fo
    ) is False
    assert can_run_local_headless_lane_v2(
        args_unq, environ={"AGENT_DISPATCH_FAILOVER_MACHINE": "peer-host"}, repo=repo, db_path=db_fo
    ) is False
    args_loc = argparse.Namespace(**{**args_unq.__dict__, "local": True})
    assert can_run_local_headless_lane_v2(
        args_loc, environ={"AGENT_DISPATCH_SHARED_URL": "http://shared:9847"}, repo=repo, db_path=db_fo
    ) is True

    # --- Finding [3]: bridge_namespace_cli resolves V2 supervisor-owned task via active attachment + persisted execution_project ---
    db_ns = tmp_path / "r21-ns.db"
    q_ns = TaskQueue(db_ns)
    s_ns = TaskStoreV2(db_ns)
    b_ns = _FakeBridge()
    w_ns = _FakeWorkspaces()
    sup_ns = SupervisorV2(
        store=s_ns, bridge=b_ns, workspaces=w_ns,
        supervisor_id="core_v2:forge.example/org/app:pr-review",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        execution_project_resolver=lambda _r, _t: "separate-harness-proj",
    )
    t_ns = q_ns.create("NS Task", repo=repo, prompt="work", labels=["pr-review"], now=10.0)
    assert isinstance(t_ns, Task)
    assert sup_ns.run_cycle(now=12.0).dispatched == [t_ns.id]
    att_ns = s_ns.active_attachment(t_ns.id)
    assert att_ns is not None and att_ns.worktree_id is not None

    class _FakeNSClient:
        def get(self, tid: str) -> dict[str, Any]:
            import dataclasses

            rec = q_ns.get(tid)
            assert rec is not None
            return dict(dataclasses.asdict(rec))

        def attachments(self, tid: str) -> list[dict[str, Any]]:
            import dataclasses

            return [dict(dataclasses.asdict(a)) for a in q_ns.attachment_history(tid)]

        def list_reservations(self, **_kw: Any) -> list[dict[str, Any]]:
            return []

    class _FakeCore:
        @staticmethod
        def _client(_args: Any) -> Any:
            return contextlib.nullcontext(_FakeNSClient())

        @staticmethod
        def _split_owner(owner: str) -> tuple[str | None, str | None]:
            head, sep, tail = owner.partition("/")
            return (head, tail) if sep else (None, owner)

    monkeypatch.setattr(bridge_namespace_cli, "_core", lambda: _FakeCore())
    from agent_dispatch.identity import resolve_machine

    monkeypatch.setattr(bridge_namespace_cli, "_local_machine_name", lambda: resolve_machine())
    capsys.readouterr()
    rc = bridge_namespace_cli._cmd_namespace_resolve(argparse.Namespace(name=t_ns.id))
    assert rc == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["type"] == "worktree"
    assert resolved["worktree_id"] == att_ns.worktree_id
    assert resolved["project"] == "separate-harness-proj"
    assert resolved["venue"]["task"]["execution_project"] == "separate-harness-proj"
    s_ns.close()

    # --- Finding [4]: Parked submitted closeout waits when lane is full (max_concurrent=1) ---
    db4 = tmp_path / "r21-parked-closeout.db"
    q4 = TaskQueue(db4)
    s4 = TaskStoreV2(db4)
    b4 = _FakeBridge()
    w4 = _FakeWorkspaces()
    sup4 = SupervisorV2(
        store=s4, bridge=b4, workspaces=w4, supervisor_id="lane:pc",
        repo=repo, target="pr-reviewer", labels=["pr-review"], max_concurrent=1,
    )
    t4a = q4.create(
        "Sub A", repo=repo, prompt="a", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1",
        source="recipe", origin_ref="review-emitter", now=10.0,
    )
    t4b = q4.create("Running B", repo=repo, prompt="b", labels=["pr-review"], now=11.0)
    assert isinstance(t4a, Task) and isinstance(t4b, Task)
    assert sup4.run_cycle(now=12.0).dispatched == [t4a.id]
    att4a = s4.active_attachment(t4a.id)
    assert att4a is not None
    b4.sessions[att4a.bridge_session_id] = "idle"
    q4.complete(t4a.id, "lane:pc", result={"ok": True}, now=14.0)
    # A parks cold and B occupies the 1 slot.
    r_ab = sup4.run_cycle(now=15.0)
    assert r_ab.parked_sessions == [t4a.id] and r_ab.dispatched == [t4b.id]
    # Mark A obsolete while B is running -> A MUST NOT resume while lane is full!
    snap4a = q4.relevance_snapshot(t4a.id)
    q4.reconcile_task_relevance(
        t4a.id,
        request_id="rel-pc-a",
        scope=RelevanceScope(repo=repo, source="recipe", origin_ref="review-emitter"),
        expected_generation=snap4a["generation"],
        expected_revision=snap4a["revision"],
        verdict="obsolete",
        reason="PR merged",
        observation_ref="pr:4a:merged",
        reporter="review-emitter",
        now=16.0,
    )
    r_full = sup4.run_cycle(now=18.0)
    assert r_full.delivered_steers == []
    # Once B completes and frees the slot, A's parked closeout resumes & delivers!
    q4.complete(t4b.id, "lane:pc", result={"ok": True}, now=20.0)
    r_free = sup4.run_cycle(now=22.0)
    assert r_free.cleaned_attachments == [t4b.id]
    assert r_free.delivered_steers == [t4a.id] or sup4.run_cycle(now=24.0).delivered_steers == [t4a.id]
    s4.close()

    # --- Finding [5] + Finding [6]: Idle nudge persists successor session ID & backs off on failure ---
    db5 = tmp_path / "r21-nudge-handoff.db"
    q5 = TaskQueue(db5)
    s5 = TaskStoreV2(db5)

    class _HandoffAndFlakyNudgeBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_nudge = True
            self.submit_calls = 0

        def submit_prompt(
            self,
            bridge_session_id: str,
            prompt: str,
            *,
            queue: bool = True,
            caller_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            self.submit_calls += 1
            if self.fail_nudge:
                raise RuntimeError("transient nudge 503")
            successor = f"{bridge_session_id}-succ"
            self.sessions[successor] = "running"
            self.message_calls.append((successor, prompt, idempotency_key))
            return {"status": "sent", "session_id": successor}

    b5 = _HandoffAndFlakyNudgeBridge()
    w5 = _FakeWorkspaces()
    sup5 = SupervisorV2(
        store=s5, bridge=b5, workspaces=w5, supervisor_id="lane:nh",
        repo=repo, target="pr-reviewer", labels=["pr-review"], auto_suspend_on_idle=False,
    )
    t5 = q5.create("Idle Nudge Handoff", repo=repo, prompt="work", labels=["pr-review"], now=10.0)
    assert isinstance(t5, Task)
    assert sup5.run_cycle(now=12.0).dispatched == [t5.id]
    att5 = s5.active_attachment(t5.id)
    assert att5 is not None
    orig_sid = att5.bridge_session_id
    b5.sessions[orig_sid] = "idle"
    # Finding [6]: Failed idle nudge backs off for 180s without incrementing nudge count!
    sup5.run_cycle(now=200.0)
    assert b5.submit_calls == 1
    sup5.run_cycle(now=210.0)
    assert b5.submit_calls == 1  # Cooldown respected!
    # Finding [5]: After cooldown, successful nudge hands off to successor -> persisted on attachment & owner_session_id!
    b5.fail_nudge = False
    assert sup5.run_cycle(now=400.0).delivered_steers == [t5.id]
    att5_new = s5.active_attachment(t5.id)
    assert att5_new is not None and att5_new.bridge_session_id == f"{orig_sid}-succ"
    q5_rec = q5.get(t5.id)
    assert q5_rec is not None and q5_rec.owner_session_id == f"{orig_sid}-succ"
    s5.close()


def test_round22_attachment_machine_resolved_outside_transaction(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Round 21 Finding [1]: resolve_machine() is resolved and cached before BEGIN IMMEDIATE."""
    from agent_dispatch import identity as identity_mod

    db_path = tmp_path / "r22-machine.db"
    q = TaskQueue(db_path)
    s = TaskStoreV2(db_path)
    calls: list[bool] = []

    def _assert_not_in_tx() -> str:
        calls.append(bool(s._conn.in_transaction))
        assert s._conn.in_transaction is False, "resolve_machine() called inside SQLite write tx!"
        return "cached-host"

    monkeypatch.setattr(identity_mod, "resolve_machine", _assert_not_in_tx)
    t = q.create("Tx check", repo="forge.example/org/app", prompt="go", labels=["pr-review"], now=10.0)
    assert isinstance(t, Task)
    claimed = s.claim_next("lane:tx", repo="forge.example/org/app", labels=["pr-review"], now=11.0)
    assert claimed is not None
    _, att = s.bind_attachment_and_start(
        claimed.id, "lane:tx", expected_attempt=claimed.attempt,
        bridge_session_id="s-1", worktree_id="wt-1", now=12.0,
    )
    assert s.update_attachment_session_id(
        claimed.id, "lane:tx", expected_attempt=claimed.attempt,
        expected_attachment_id=att.id, next_bridge_session_id="s-2", now=13.0,
    ) is True
    # Resolved once outside any transaction and cached for subsequent handoffs.
    assert calls == [False]
    hist = q.attachment_history(claimed.id)
    assert hist and hist[0].machine == "cached-host"
    s.close()


def test_round25_pre_alloc_project_persistence_and_ownerless_retained_v2_namespace_resolve(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    """Round 24 Findings [1]-[2]: execution_project persisted before ensure_workspace() & namespace resolve preserves project across suspended/submitted/queued."""
    import contextlib
    import dataclasses
    import json

    from agent_dispatch import bridge_namespace_cli
    from agent_dispatch.identity import resolve_machine

    repo = "forge.example/org/app"

    # --- Finding [1]: Accepted ensure_workspace() whose response is lost replays in original project after restart & venue change ---
    db1 = tmp_path / "r25-pre-alloc.db"
    s1 = TaskStoreV2(db1)
    t1 = s1.create_task(repo=repo, prompt="alloc", labels=["pr-review"], now=10.0).task

    class _LostAllocWorkspaces(_FakeWorkspaces):
        def __init__(self) -> None:
            super().__init__()
            self.fail_once = True
            self.seen_repos: list[str] = []

        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            self.seen_repos.append(repo)
            wt = super().ensure_workspace(repo=repo, task_id=task_id, dedup_key=dedup_key)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("response lost after workspace created")
            return wt

    w1 = _LostAllocWorkspaces()
    b1 = _FakeBridge()
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:pa",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        execution_project_resolver=lambda _r, _t: "orig-harness-proj",
    )
    sup1.run_cycle(now=12.0)
    persisted = s1.get_task(t1.id)
    assert persisted is not None and persisted.execution_project == "orig-harness-proj"
    # Restart with a DIFFERENT venue project -> MUST replay orig-harness-proj, NOT new-harness-proj!
    sup1_restarted = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:pa",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        execution_project_resolver=lambda _r, _t: "new-harness-proj",
    )
    assert sup1_restarted.run_cycle(now=40.0).dispatched == [t1.id]
    assert w1.seen_repos == ["orig-harness-proj", "orig-harness-proj"]
    s1.close()

    # --- Finding [2]: Retained V2 task preserves spec['project'] in suspended, queued (woken), and submitted states (owner=None) ---
    db2 = tmp_path / "r25-ns-states.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    sup2 = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2,
        supervisor_id="core_v2:forge.example/org/app:pr-review",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        execution_project_resolver=lambda _r, _t: "retained-proj",
    )
    t2 = q2.create(
        "NS Lifecycle", repo=repo, prompt="work", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t2, Task)
    assert sup2.run_cycle(now=12.0).dispatched == [t2.id]
    att2 = s2.active_attachment(t2.id)
    assert att2 is not None and att2.worktree_id is not None

    class _FakeNSClient2:
        def get(self, tid: str) -> dict[str, Any]:
            rec = q2.get(tid)
            assert rec is not None
            return dict(dataclasses.asdict(rec))

        def attachments(self, tid: str) -> list[dict[str, Any]]:
            return [dict(dataclasses.asdict(a)) for a in q2.attachment_history(tid)]

        def list_reservations(self, **_kw: Any) -> list[dict[str, Any]]:
            return []

    class _FakeCore2:
        @staticmethod
        def _client(_args: Any) -> Any:
            return contextlib.nullcontext(_FakeNSClient2())

        @staticmethod
        def _split_owner(owner: str) -> tuple[str | None, str | None]:
            head, sep, tail = owner.partition("/")
            return (head, tail) if sep else (None, owner)

    monkeypatch.setattr(bridge_namespace_cli, "_core", lambda: _FakeCore2())
    monkeypatch.setattr(bridge_namespace_cli, "_local_machine_name", lambda: resolve_machine())

    def _assert_resolved_project(expected_status: str) -> None:
        rec = q2.get(t2.id)
        assert rec is not None and rec.status == expected_status and rec.owner is None
        capsys.readouterr()
        assert bridge_namespace_cli._cmd_namespace_resolve(argparse.Namespace(name=t2.id)) == 0
        spec = json.loads(capsys.readouterr().out)
        assert spec["type"] == "worktree"
        assert spec["worktree_id"] == att2.worktree_id
        assert spec["project"] == "retained-proj"

    # 1. Suspended via V2 auto-suspend (owner=None)
    s2.suspend_task(t2.id, "core_v2:forge.example/org/app:pr-review", reason="wait", now=14.0)
    _assert_resolved_project("suspended")
    # 2. Queued / woken (owner=None)
    q2.submit_steer(t2.id, fields={"r": 2}, sender="op", wake_requested=True, wake_message="wake", now=16.0)
    _assert_resolved_project("queued")
    # 3. Resume -> Submitted awaiting verification (owner=None)
    assert sup2.run_cycle(now=18.0).resumed_tasks == [t2.id]
    q2.complete(t2.id, "core_v2:forge.example/org/app:pr-review", result={"ok": True}, now=20.0)
    _assert_resolved_project("submitted")
    s2.close()


def test_round26_external_resume_clears_stale_submitted_parked_at_and_reparks(tmp_path: Path) -> None:
    """Externally resuming a parked submitted session clears parked_at before admission and allows re-parking."""
    repo = "forge.example/org/app"

    class _FailParkOnceBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_park = False

        def park_session(self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False) -> None:
            if self.fail_next_park:
                self.fail_next_park = False
                raise RuntimeError("transient park failure")
            super().park_session(bridge_session_id, dedup_key=dedup_key)

    # Case 1: Parked submitted session externally resumed to running -> blocks admission past max_concurrent,
    # then once it turns idle on the next cycle, re-parks promptly and allows the queued task to admit.
    db1 = tmp_path / "r26-ext-running.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    b1 = _FailParkOnceBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:r26",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        max_concurrent=1, suspended_probe_interval_seconds=60.0,
    )
    t1 = q1.create(
        "Submitted 1", repo=repo, prompt="p1", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t1, Task)
    assert sup1.run_cycle(now=12.0).dispatched == [t1.id]
    att1 = s1.active_attachment(t1.id)
    assert att1 is not None
    q1.complete(t1.id, "lane:r26", result={"ok": True}, now=14.0)
    b1.sessions[att1.bridge_session_id] = "idle"
    rep_park = sup1.run_cycle(now=16.0)
    assert rep_park.parked_sessions == [t1.id]
    rec1 = s1.get_task(t1.id)
    assert rec1 is not None and rec1.parked_at is not None
    assert s1.count_active_slots(owner="lane:r26", repo=repo, target="pr-reviewer", labels=["pr-review"]) == 0

    # External Bridge resume brings the parked session back to running while a second task waits in queue.
    b1.sessions[att1.bridge_session_id] = "running"
    t2 = s1.create_task(repo=repo, prompt="p2", labels=["pr-review"], now=70.0).task
    rep_running = sup1.run_cycle(now=80.0)
    assert rep_running.dispatched == []  # stale parked_at cleared BEFORE admission -> slot held!
    rec1_live = s1.get_task(t1.id)
    assert rec1_live is not None and rec1_live.parked_at is None
    assert s1.count_active_slots(owner="lane:r26", repo=repo, target="pr-reviewer", labels=["pr-review"]) == 1

    # On the very next cycle (no 60s wait because probe timer was cleared), session turns idle -> re-parks & t2 admits!
    b1.sessions[att1.bridge_session_id] = "idle"
    rep_repark = sup1.run_cycle(now=82.0)
    assert rep_repark.parked_sessions == [t1.id]
    assert rep_repark.dispatched == [t2.id]
    rec1_reparked = s1.get_task(t1.id)
    assert rec1_reparked is not None and rec1_reparked.parked_at is not None

    # Case 2: Parked submitted session externally resumed directly to idle -> clears stale parked_at and re-parks;
    # if park_session fails, parked_at remains cleared so count_active_slots() blocks over-admission.
    s1.complete_task(t2.id, worker="lane:r26", result={"ok": True}, now=90.0)
    sup1.run_cycle(now=92.0)  # cleans up t2
    b1.sessions[att1.bridge_session_id] = "idle"
    b1.fail_next_park = True
    t3 = s1.create_task(repo=repo, prompt="p3", labels=["pr-review"], now=150.0).task
    rep_fail = sup1.run_cycle(now=160.0)
    assert rep_fail.dispatched == []  # park failed, parked_at stayed cleared -> slot held!
    rec1_after_fail = s1.get_task(t1.id)
    assert rec1_after_fail is not None and rec1_after_fail.parked_at is None
    assert s1.count_active_slots(owner="lane:r26", repo=repo, target="pr-reviewer", labels=["pr-review"]) == 1

    # After backoff, re-park succeeds and t3 admits.
    rep_ok = sup1.run_cycle(now=200.0)
    assert rep_ok.parked_sessions == [t1.id]
    assert rep_ok.dispatched == [t3.id]
    rec1_final = s1.get_task(t1.id)
    assert rec1_final is not None and rec1_final.parked_at is not None

    # Case 3: Attachment/attempt/status guard on clear_submitted_parked.
    assert not s1.clear_submitted_parked(
        t1.id, expected_attempt=rec1_final.attempt + 1,
        expected_attachment_id=att1.id, expected_bridge_session_id=att1.bridge_session_id, now=205.0,
    )
    assert not s1.clear_submitted_parked(
        t1.id, expected_attempt=rec1_final.attempt,
        expected_attachment_id=att1.id + 999, expected_bridge_session_id=att1.bridge_session_id, now=205.0,
    )
    assert not s1.clear_submitted_parked(
        t1.id, expected_attempt=rec1_final.attempt,
        expected_attachment_id=att1.id, expected_bridge_session_id="wrong-sid", now=205.0,
    )
    # Concurrent evaluator rejection (status='started' with parked_at retained) must NOT be cleared.
    sub_row = q1.get(t1.id)
    assert sub_row is not None
    q1.reject_submission(
        t1.id,
        reason="rework",
        expected_generation=sub_row.generation,
        expected_owner_session_id=sub_row.owner_session_id,
        expected_completed_by=sub_row.completed_by,
        expected_updated_at=sub_row.updated_at,
        now=206.0,
    )
    assert not s1.clear_submitted_parked(
        t1.id, expected_attempt=rec1_final.attempt,
        expected_attachment_id=att1.id, expected_bridge_session_id=att1.bridge_session_id, now=207.0,
    )
    rec1_rej = s1.get_task(t1.id)
    assert rec1_rej is not None and rec1_rej.status.value == "started" and rec1_rej.parked_at is not None
    s1.close()


def test_round27_v2_rejects_ci_repair_and_pool_assigned_tasks(tmp_path: Path) -> None:
    """Catch-all V2 lanes must reject source='ci-repair' (even with requires=[]) and pool-assigned tasks."""
    import sqlite3

    repo = "forge.example/org/app"
    db = tmp_path / "r27-ci-repair.db"
    q = TaskQueue(db)
    s = TaskStoreV2(db)
    b = _FakeBridge()
    w = _FakeWorkspaces()
    # Default-on catch-all lane (no label filter) must NOT steal ci-repair or pool-assigned tasks.
    sup = SupervisorV2(
        store=s, bridge=b, workspaces=w, supervisor_id="lane:catchall",
        repo=repo, target="worker", max_concurrent=4,
    )
    ci_task = q.create(
        "CI repair task", repo=repo, prompt="fix ci", source="ci-repair", requires=[], now=10.0
    )
    assert isinstance(ci_task, Task)
    pool_task = q.create("Pool-assigned task", repo=repo, prompt="pool work", now=11.0)
    assert isinstance(pool_task, Task)
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "INSERT INTO task_pool_assignments "
            "(task_id, registration_id, machine, env, reservation_key, task_generation, catalog_revision, assignment_released) "
            "VALUES (?, 'pool:reg-1', 'host-a', 'linux', 'res-1', 1, 1, 0)",
            (pool_task.id,),
        )
    normal_task = q.create("Ordinary task", repo=repo, prompt="normal work", now=12.0)
    assert isinstance(normal_task, Task)

    rep = sup.run_cycle(now=15.0)
    assert rep.dispatched == [normal_task.id]
    assert s.claim_next("lane:catchall", repo=repo, now=16.0) is None
    ci_after = q.get(ci_task.id)
    pool_after = q.get(pool_task.id)
    assert ci_after is not None and ci_after.status == "queued"
    assert pool_after is not None and pool_after.status == "queued"
    s.close()


def test_round28_label_hold_blocks_idle_nudges_and_reject_before_reconcile_preserves_workspace(
    tmp_path: Path,
) -> None:
    """Round 27 Findings [1]-[2]: label hold blocks idle nudges/reclaim; reject-before-reconcile preserves workspace."""
    repo = "forge.example/org/app"

    # --- Finding [1]: Label-scoped admission hold blocks idle nudges and prevents reclamation ---
    db1 = tmp_path / "r28-label-hold-nudge.db"
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    label_held = [False]
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:r28-nudge",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        auto_suspend_on_idle=False,
        task_admission_check=lambda _t: not label_held[0],
    )
    t1 = s1.create_task(repo=repo, prompt="finish", labels=["pr-review"], now=10.0).task
    assert sup1.run_cycle(now=12.0).dispatched == [t1.id]
    att1 = s1.active_attachment(t1.id)
    assert att1 is not None
    b1.sessions[att1.bridge_session_id] = "idle"
    label_held[0] = True
    # Across 4+ cooldown intervals while label is held, zero nudges sent and task is NEVER reclaimed!
    for ts in (200.0, 400.0, 600.0, 800.0, 1000.0):
        rep = sup1.run_cycle(now=ts)
        assert rep.delivered_steers == []
        assert rep.timed_out_rounds == []
    assert b1.message_calls == []
    rec1 = s1.get_task(t1.id)
    assert rec1 is not None and rec1.status.value == "started"
    # Once the label hold lifts, normal idle nudges resume cleanly.
    label_held[0] = False
    assert sup1.run_cycle(now=1200.0).delivered_steers == [t1.id]
    s1.close()

    # --- Finding [2a]: Reject-before-reconcile on UNPARKED submitted session dead-letters & preserves workspace ---
    db2 = tmp_path / "r28-rej-before-reconcile-unparked.db"
    q2 = TaskQueue(db2)
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()
    sup2 = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2, supervisor_id="lane:r28-unparked",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t2 = q2.create(
        "Unparked Reject Before Reconcile", repo=repo, prompt="orig goal", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t2, Task)
    assert sup2.run_cycle(now=12.0).dispatched == [t2.id]
    att2 = s2.active_attachment(t2.id)
    assert att2 is not None and att2.worktree_id is not None
    sub2 = q2.complete(t2.id, "lane:r28-unparked", result={"ok": True}, now=14.0)
    # Bridge loses the session BEFORE supervisor probes; evaluator rejects FIRST!
    b2.sessions.pop(att2.bridge_session_id)
    rej2 = q2.reject_submission(
        t2.id,
        reason="Missing proof",
        expected_generation=sub2.generation,
        expected_owner_session_id=sub2.owner_session_id,
        expected_completed_by="lane:r28-unparked",
        expected_updated_at=sub2.updated_at,
        now=16.0,
    )
    assert rej2.task.status == "started"
    # Supervisor now runs loss reconciliation -> MUST dead-letter WITHOUT releasing workspace or requeuing!
    sup2.run_cycle(now=20.0)
    sup2.run_cycle(now=25.0)
    rec2 = s2.get_task(t2.id)
    assert rec2 is not None and rec2.status.value == "dead_letter"
    assert att2.worktree_id not in w2.released
    assert s2.list_workspace_cleanups(repo=repo) == []
    assert len(b2.ensure_calls) == 1
    s2.close()

    # --- Finding [2b]: Reject-before-reconcile on PARKED submitted session dead-letters & preserves workspace ---
    db3 = tmp_path / "r28-rej-before-reconcile-parked.db"
    q3 = TaskQueue(db3)
    s3 = TaskStoreV2(db3)
    b3 = _FakeBridge()
    w3 = _FakeWorkspaces()
    sup3 = SupervisorV2(
        store=s3, bridge=b3, workspaces=w3, supervisor_id="lane:r28-parked",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t3 = q3.create(
        "Parked Reject Before Reconcile", repo=repo, prompt="orig goal", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t3, Task)
    assert sup3.run_cycle(now=12.0).dispatched == [t3.id]
    att3 = s3.active_attachment(t3.id)
    assert att3 is not None and att3.worktree_id is not None
    sub3 = q3.complete(t3.id, "lane:r28-parked", result={"ok": True}, now=14.0)
    b3.sessions[att3.bridge_session_id] = "idle"
    assert sup3.run_cycle(now=16.0).parked_sessions == [t3.id]
    # Bridge loses the parked session BEFORE supervisor's next probe; evaluator rejects FIRST!
    b3.sessions.pop(att3.bridge_session_id)
    rej3 = q3.reject_submission(
        t3.id,
        reason="Missing proof",
        expected_generation=sub3.generation,
        expected_owner_session_id=sub3.owner_session_id,
        expected_completed_by="lane:r28-parked",
        expected_updated_at=sub3.updated_at,
        now=18.0,
    )
    assert rej3.task.status == "started"
    # Supervisor runs _admit_parked_rejected_submissions -> MUST dead-letter & preserve workspace!
    sup3.run_cycle(now=20.0)
    sup3.run_cycle(now=25.0)
    rec3 = s3.get_task(t3.id)
    assert rec3 is not None and rec3.status.value == "dead_letter"
    assert att3.worktree_id not in w3.released
    assert s3.list_workspace_cleanups(repo=repo) == []
    assert len(b3.ensure_calls) == 1
    s3.close()


def test_round29_reject_handoff_s1_to_s2_session_loss_preserves_workspace(tmp_path: Path) -> None:
    """Round 28 Finding [1]: reject -> handoff (S1 -> S2) -> S2 loss follows handoff chain and preserves workspace."""
    repo = "forge.example/org/app"

    class _HandoffBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.handoff_target: str | None = None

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
            if self.handoff_target is not None:
                successor = self.handoff_target
                self.handoff_target = None
                self.sessions[successor] = "running"
                res["session_id"] = successor
            return res

    db = tmp_path / "r29-handoff-loss.db"
    q = TaskQueue(db)
    s = TaskStoreV2(db)
    b = _HandoffBridge()
    w = _FakeWorkspaces()
    sup = SupervisorV2(
        store=s, bridge=b, workspaces=w, supervisor_id="lane:r29",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
    )
    t = q.create(
        "Reject Handoff Loss", repo=repo, prompt="orig goal", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t, Task)
    assert sup.run_cycle(now=12.0).dispatched == [t.id]
    att1 = s.active_attachment(t.id)
    assert att1 is not None and att1.worktree_id is not None
    s1_id = att1.bridge_session_id
    sub = q.complete(t.id, "lane:r29", result={"ok": True}, now=14.0)

    # Evaluator rejects S1's submission; rejection delivery hands off S1 -> S2!
    q.reject_submission(
        t.id,
        reason="Add edge-case proof",
        expected_generation=sub.generation,
        expected_owner_session_id=s1_id,
        expected_completed_by="lane:r29",
        expected_updated_at=sub.updated_at,
        now=16.0,
    )
    s2_id = "v2-r29-handoff-s2"
    b.handoff_target = s2_id
    assert sup.run_cycle(now=18.0).delivered_steers == [t.id]
    att2 = s.active_attachment(t.id)
    assert att2 is not None and att2.bridge_session_id == s2_id
    assert att2.worktree_id == att1.worktree_id

    # Now S2 vanishes from Bridge -> supervisor MUST follow S2 -> S1 handoff lineage,
    # dead-letter without requeuing, and preserve the rejected worktree!
    b.sessions.pop(s2_id)
    sup.run_cycle(now=22.0)
    sup.run_cycle(now=25.0)
    rec = s.get_task(t.id)
    assert rec is not None and rec.status.value == "dead_letter"
    assert att1.worktree_id not in w.released
    assert s.list_workspace_cleanups(repo=repo) == []
    assert len(b.ensure_calls) == 1
    s.close()


def test_round30_clear_submitted_parked_preserves_updated_at_and_pre_launch_respects_max_attempts(
    tmp_path: Path,
) -> None:
    """Round 29 Findings: clear_submitted_parked preserves tasks.updated_at; pre-Bridge failures respect max_attempts."""
    repo = "forge.example/org/app"

    # --- Finding [1]: Clearing parked_at on externally resumed submitted task preserves tasks.updated_at ---
    db1 = tmp_path / "r30-updated-at.db"
    q1 = TaskQueue(db1)
    s1 = TaskStoreV2(db1)
    b1 = _FakeBridge()
    w1 = _FakeWorkspaces()
    sup1 = SupervisorV2(
        store=s1, bridge=b1, workspaces=w1, supervisor_id="lane:r30-ts",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        suspended_probe_interval_seconds=30.0,
    )
    t1 = q1.create(
        "Submitted TS", repo=repo, prompt="work", labels=["pr-review"],
        require_verification=True, evaluator_ref="eval-1", now=10.0,
    )
    assert isinstance(t1, Task)
    assert sup1.run_cycle(now=12.0).dispatched == [t1.id]
    att1 = s1.active_attachment(t1.id)
    assert att1 is not None
    sub1 = q1.complete(t1.id, "lane:r30-ts", result={"ok": True}, now=14.0)
    orig_updated_at = sub1.updated_at
    b1.sessions[att1.bridge_session_id] = "idle"
    assert sup1.run_cycle(now=16.0).parked_sessions == [t1.id]
    # External resume brings session back to running -> clear_submitted_parked runs at ts=60.0.
    b1.sessions[att1.bridge_session_id] = "running"
    sup1.run_cycle(now=60.0)
    rec1 = q1.get(t1.id)
    assert rec1 is not None and rec1.updated_at == orig_updated_at
    # In-flight verifier holding the original submission timestamp succeeds cleanly!
    confirmed = q1.confirm(
        t1.id,
        actor="eval-1",
        expected_generation=sub1.generation,
        expected_owner_session_id=sub1.owner_session_id,
        expected_updated_at=orig_updated_at,
        now=62.0,
    )
    assert confirmed.status == "completed"
    s1.close()

    # --- Finding [2]: Venue-resolution and workspace-allocation failures respect --max-attempts ---
    db2 = tmp_path / "r30-max-attempts.db"
    s2 = TaskStoreV2(db2)
    b2 = _FakeBridge()
    w2 = _FakeWorkspaces()

    def _broken_resolver(_r: str | None, _t: str | None) -> str | None:
        raise RuntimeError("venue unavailable")

    sup_venue = SupervisorV2(
        store=s2, bridge=b2, workspaces=w2, supervisor_id="lane:r30-venue",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        max_attempts=2, execution_project_resolver=_broken_resolver,
    )
    tv = s2.create_task(repo=repo, prompt="venue fail", labels=["pr-review"], now=10.0).task
    sup_venue.run_cycle(now=12.0)
    rv1 = s2.get_task(tv.id)
    assert rv1 is not None and rv1.status.value == "queued" and rv1.failure_count == 1
    sup_venue.run_cycle(now=60.0)
    rv2 = s2.get_task(tv.id)
    assert rv2 is not None and rv2.status.value == "dead_letter" and rv2.failure_count == 2
    assert s2.list_workspace_key_cleanups(repo=repo) == []

    class _BrokenWorkspaces(_FakeWorkspaces):
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            raise RuntimeError("worktree alloc failed")

    w3 = _BrokenWorkspaces()
    sup_ws = SupervisorV2(
        store=s2, bridge=b2, workspaces=w3, supervisor_id="lane:r30-ws",
        repo=repo, target="pr-reviewer", labels=["ws-fail"],
        max_attempts=2,
    )
    tw = s2.create_task(repo=repo, prompt="ws fail", labels=["ws-fail"], now=70.0).task
    sup_ws.run_cycle(now=72.0)
    rw1 = s2.get_task(tw.id)
    assert rw1 is not None and rw1.status.value == "queued" and rw1.failure_count == 1
    sup_ws.run_cycle(now=120.0)
    rw2 = s2.get_task(tw.id)
    assert rw2 is not None and rw2.status.value == "dead_letter" and rw2.failure_count == 2
    assert len(s2.list_workspace_key_cleanups(repo=repo)) == 1
    s2.close()


def test_explicit_core_v2_runs_on_retired_pool_cohort_db_while_protecting_active_allocators(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Explicit AGENT_DISPATCH_CORE_V2=1 without V1 pool env flags admits ordinary tasks on retired cohort DBs."""
    import argparse
    import sqlite3

    repo = "forge.example/org/app"
    db = tmp_path / "retired-cohort.db"
    q = TaskQueue(db)
    s = TaskStoreV2(db)
    with q._connect() as conn:
        conn.execute("UPDATE pool_catalog_clock SET cohort_revision = 5 WHERE singleton = 1")
        conn.commit()
    args = argparse.Namespace(
        label=["pr-review"],
        supervisor_id="declared:id:reviewers",
        headless_agent="pr-reviewer",
        max_concurrent=1,
        once=True,
    )
    # Default-on (unset AGENT_DISPATCH_CORE_V2) stays off historical cohort DBs.
    assert can_run_local_headless_lane_v2(args, environ={}, repo=repo, db_path=db) is False
    # Explicit V2 STILL refuses when V1 pool publication or allocation is configured in env.
    assert (
        can_run_local_headless_lane_v2(
            args,
            environ={"AGENT_DISPATCH_CORE_V2": "1", "AGENT_DISPATCH_POOL_PUBLICATION": "1"},
            repo=repo,
            db_path=db,
        )
        is False
    )
    assert (
        can_run_local_headless_lane_v2(
            args,
            environ={
                "AGENT_DISPATCH_CORE_V2": "1",
                "AGENT_DISPATCH_POOL_ALLOCATION": '{"registration_id":"declared:id:reviewers","machine":"h","env":"default"}',
            },
            repo=repo,
            db_path=db,
        )
        is False
    )
    # Explicit V2 with V1 pool env retired IS eligible!
    assert (
        can_run_local_headless_lane_v2(
            args,
            environ={"AGENT_DISPATCH_CORE_V2": "1"},
            repo=repo,
            db_path=db,
        )
        is True
    )
    # Claiming with allow_retired_cohort=True admits ordinary queued work while STILL
    # rejecting tasks that have a retained task_pool_assignments row!
    assigned = q.create("Pool assigned", repo=repo, prompt="assigned", labels=["pr-review"], now=10.0)
    assert isinstance(assigned, Task)
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "INSERT INTO task_pool_assignments "
            "(task_id, registration_id, machine, env, reservation_key, task_generation, catalog_revision, assignment_released) "
            "VALUES (?, 'declared:id:reviewers', 'h', 'default', 'res-1', 1, 5, 0)",
            (assigned.id,),
        )
    fresh = q.create("Fresh review", repo=repo, prompt="fresh", labels=["pr-review"], now=11.0)
    assert isinstance(fresh, Task)
    # Default claim_next still rejects both under cohort_revision=5.
    assert s.claim_next("sup", repo=repo, labels=["pr-review"], now=12.0) is None
    # With allow_retired_cohort=True, fresh is claimed while pool-assigned stays queued!
    b = _FakeBridge()
    w = _FakeWorkspaces()
    sup = SupervisorV2(
        store=s, bridge=b, workspaces=w, supervisor_id="sup",
        repo=repo, target="pr-reviewer", labels=["pr-review"],
        allow_retired_cohort=True,
    )
    assert sup.run_cycle(now=13.0).dispatched == [fresh.id]
    assert s.claim_next("sup", repo=repo, labels=["pr-review"], allow_retired_cohort=True, now=14.0) is None
    assigned_after = q.get(assigned.id)
    assert assigned_after is not None and assigned_after.status == "queued"

    # Restarting with two labels routes through mixed_v2_reconciler; passing explicit
    # AGENT_DISPATCH_CORE_V2=1 without V1 pool env flags must forward allow_retired_cohort
    # so unattached retained V2 work still recovers on a retired-cohort DB!
    from agent_dispatch.core_v2 import lane_runner as lr_mod
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler
    from agent_dispatch.core_v2.runtime import create_supervisor_v2 as real_create

    unattached_v2 = s.create_task(
        repo=repo, prompt="pending v2", labels=["pr-review"], now=15.0
    ).task
    two_label_args = argparse.Namespace(
        label=["pr-review", "extra-label"],
        supervisor_id="declared:id:reviewers",
        headless_agent="pr-reviewer",
        max_concurrent=2,
        once=True,
    )
    captured_allow: list[bool] = []

    def _capture_mixed_create(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        captured_allow.append(bool(kwargs.get("allow_retired_cohort", False)))
        kwargs["bridge"] = _FakeBridge()
        kwargs["workspaces"] = _FakeWorkspaces()
        return real_create(**kwargs)

    monkeypatch.setattr(lr_mod, "create_supervisor_v2", _capture_mixed_create)
    with mixed_v2_reconciler(
        two_label_args,
        repo=repo,
        db_path=db,
        override_file=tmp_path / "overrides.json",
        machine="h",
        environ={"AGENT_DISPATCH_CORE_V2": "1"},
    ) as (reconcile_fn, _gate):
        rep = reconcile_fn()
        assert rep is not None and unattached_v2.id in rep.dispatched
    assert captured_allow and all(captured_allow)
    s.close()


def test_worktree_backed_launch_forwards_resolved_worktree_dir_to_bridge_core_v2(
    tmp_path: Path,
) -> None:
    """Worktree-backed launches forward worktree_dir as target_dir alongside worktree_id for native core_v2."""
    import email.message
    import json
    import subprocess
    import urllib.error
    import urllib.parse
    import urllib.request

    from collections.abc import Sequence

    import pytest

    from agent_dispatch.core_v2.bridge_adapter import HttpKeyedBridgeClient
    from agent_dispatch.core_v2.worktree_adapter import WorkspaceAdapterError, WorktreesWorkspaceAuthority

    wt_path = str(tmp_path / "wt-native-v2")
    calls: list[list[str]] = []
    fail_list = [False]

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "create" in argv:
            return subprocess.CompletedProcess(
                list(argv),
                0,
                stdout=json.dumps({"worktree": {"id": "wt-v2-1", "path": wt_path}}),
                stderr="",
            )
        if "list" in argv:
            if fail_list[0]:
                return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="transient list fail")
            return subprocess.CompletedProcess(
                list(argv),
                0,
                stdout=json.dumps(
                    {
                        "worktrees": [
                            {"id": "wt-v2-1", "path": wt_path},
                            {"id": "wt-v2-2", "path": str(tmp_path / "wt-native-v2-second")},
                        ]
                    }
                ),
                stderr="",
            )
        if "finalize" in argv:
            return subprocess.CompletedProcess(
                list(argv), 0, stdout=json.dumps({"success": True, "status": "finalized"}), stderr=""
            )
        raise AssertionError(f"unexpected argv: {argv}")

    # 1. ensure_workspace caches path; resolve_workspace_path hits cache without spawning list.
    ws = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=_runner,
        project_map={"forge.example/org/app": "app"},
    )
    wt_id = ws.ensure_workspace(repo="forge.example/org/app", task_id="t1", dedup_key="dk-1")
    assert wt_id == "wt-v2-1"
    assert ws.resolve_workspace_path(wt_id, repo="forge.example/org/app") == wt_path
    assert len(calls) == 1

    # 2. Fresh instance (restart) falls back to list --json, caches result, and raises on CLI error.
    ws_restart = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=_runner,
        project_map={"forge.example/org/app": "app"},
    )
    fail_list[0] = True
    with pytest.raises(WorkspaceAdapterError, match="agent-worktrees list failed"):
        ws_restart.resolve_workspace_path(wt_id, repo="forge.example/org/app")
    fail_list[0] = False
    list_calls_before = sum(1 for c in calls if "list" in c)
    assert ws_restart.resolve_workspace_path(wt_id, repo="forge.example/org/app") == wt_path
    # Second worktree from the same cold-restart roster hits cache with no extra subprocess!
    assert ws_restart.resolve_workspace_path("wt-v2-2", repo="forge.example/org/app") == str(
        tmp_path / "wt-native-v2-second"
    )
    assert sum(1 for c in calls if "list" in c) == list_calls_before + 1

    # 3. SupervisorV2 + HttpKeyedBridgeClient sends BOTH worktree_id and target_dir=wt_path
    # when Bridge advertises directory_keyed_creation=1 and target resolves as local, and
    # persists pending_launch_worktree_dir before POST so lost-response retries replay the
    # exact same form even if core_v2 turns off.
    captured_bodies: list[dict[str, Any]] = []
    health_caps: dict[str, Any] = {"directory_keyed_creation": 1, "directory_keyed_creation_replay": 1}
    agent_types: dict[str, str] = {"pr-reviewer": "local", "ssh-reviewer": "ssh"}
    drop_next_post = [True]

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def close(self) -> None:
            return None

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def _opener(req: urllib.request.Request, _timeout: float) -> _FakeResp:
        if req.full_url.endswith("/health"):
            return _FakeResp(
                200,
                json.dumps(
                    {
                        "protocol_version": 52,
                        "min_protocol_version": 1,
                        "capabilities": dict(health_caps),
                    }
                ).encode(),
            )
        if req.get_method() == "GET" and "/api/v1/agents/" in req.full_url:
            name = urllib.parse.unquote(req.full_url.rsplit("/api/v1/agents/", 1)[1])
            target_type = agent_types.get(name)
            if target_type is None:
                raise urllib.error.HTTPError(
                    req.full_url, 404, "Not Found", email.message.Message(), None
                )
            return _FakeResp(200, json.dumps({"name": name, "target_type": target_type}).encode())
        if req.get_method() == "POST" and req.full_url.endswith("/workspace-creations"):
            assert isinstance(req.data, bytes)
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            if drop_next_post[0]:
                drop_next_post[0] = False
                raise OSError("lost response after Bridge accepted creation")
            return _FakeResp(200, json.dumps({"session_id": "v2-wt-native-1"}).encode())
        raise AssertionError(f"unexpected request: {req.get_method()} {req.full_url}")

    bridge = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=_opener, discovery_ttl_s=0.0
    )
    db = tmp_path / "wt-dir-forward.db"
    store = TaskStoreV2(db)
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        workspaces=ws,
        supervisor_id="lane:wt-v2",
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
    )
    t = store.create_task(repo="forge.example/org/app", prompt="review", labels=["pr-review"], now=10.0).task
    r_drop = sup.run_cycle(now=12.0)
    assert r_drop.dispatched == [] and r_drop.errors
    mid = store.get_task(t.id)
    assert mid is not None
    assert mid.pending_launch_attempted is True
    assert mid.pending_launch_worktree_dir == wt_path
    assert captured_bodies[0]["agent"] == "app@pr-reviewer"
    assert captured_bodies[0]["worktree_id"] == "wt-v2-1"
    assert captured_bodies[0]["target_dir"] == wt_path

    # Disable core_v2 on Bridge (keeps replay capability only): retry MUST still send target_dir=wt_path.
    health_caps.clear()
    health_caps["directory_keyed_creation_replay"] = 1
    assert sup.run_cycle(now=60.0).dispatched == [t.id]
    assert len(captured_bodies) == 2
    assert captured_bodies[1]["worktree_id"] == "wt-v2-1"
    assert captured_bodies[1]["target_dir"] == wt_path
    assert captured_bodies[1]["creation_key"] == captured_bodies[0]["creation_key"]

    # 4. Pre-upgrade lost-response regression: an existing pending_launch_attempted=1 row whose
    # pending_launch_worktree_dir is NULL (created worktree-only before upgrade) MUST retry
    # worktree-only even on a Linux core_v2 Bridge advertising directory_keyed_creation=1.
    health_caps.clear()
    health_caps["directory_keyed_creation"] = 1
    health_caps["directory_keyed_creation_replay"] = 1
    captured_bodies.clear()
    drop_next_post[0] = False
    db_up = tmp_path / "wt-pre-upgrade.db"
    store_up = TaskStoreV2(db_up)
    t_pre = store_up.create_task(
        repo="forge.example/org/app", prompt="pre-upgrade", labels=["pr-review"], now=10.0
    ).task
    claimed_pre = store_up.claim_next("lane:wt-v2", repo="forge.example/org/app", labels=["pr-review"], now=11.0)
    assert claimed_pre is not None
    store_up.record_pending_workspace(
        t_pre.id, "lane:wt-v2", expected_attempt=claimed_pre.attempt, worktree_id="wt-v2-1", now=11.5
    )
    store_up.record_pending_launch_attempted(
        t_pre.id, "lane:wt-v2", expected_attempt=claimed_pre.attempt, launch_prompt="pre-upgrade", now=12.0
    )
    store_up.yield_claimed_attempt(
        t_pre.id,
        "lane:wt-v2",
        expected_attempt=claimed_pre.attempt,
        note="pre_upgrade_lost_response",
        retry_after=0.0,
        preserve_pending=True,
        launch_attempted=True,
        now=12.5,
    )
    pre_row = store_up.get_task(t_pre.id)
    assert pre_row is not None
    assert pre_row.pending_launch_attempted is True
    assert pre_row.pending_launch_worktree_dir is None

    sup_up = SupervisorV2(
        store=store_up,
        bridge=bridge,
        workspaces=ws,
        supervisor_id="lane:wt-v2",
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
    )
    assert sup_up.run_cycle(now=20.0).dispatched == [t_pre.id]
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["worktree_id"] == "wt-v2-1"
    assert "target_dir" not in captured_bodies[0]

    # 5. When Bridge does NOT advertise directory_keyed_creation (e.g. non-Linux or CORE_V2=0),
    # initial launch omits target_dir and persists "" so even if core_v2 is later enabled before
    # a lost-response retry, the retry preserves the worktree-only request form.
    health_caps.clear()
    health_caps["remote_directory_keyed_creation"] = 1
    captured_bodies.clear()
    drop_next_post[0] = True
    t_leg = store_up.create_task(
        repo="forge.example/org/app", prompt="legacy-form", labels=["pr-review"], now=30.0
    ).task
    r_leg_drop = sup_up.run_cycle(now=32.0)
    assert r_leg_drop.dispatched == [] and r_leg_drop.errors
    mid_leg = store_up.get_task(t_leg.id)
    assert mid_leg is not None
    assert mid_leg.pending_launch_attempted is True
    assert mid_leg.pending_launch_worktree_dir == ""
    assert "target_dir" not in captured_bodies[0]

    health_caps["directory_keyed_creation"] = 1
    assert sup_up.run_cycle(now=90.0).dispatched == [t_leg.id]
    assert len(captured_bodies) == 2
    assert "target_dir" not in captured_bodies[1]
    assert captured_bodies[1]["worktree_id"] == "wt-v2-1"

    # 6. Capability drop during path resolution: if Bridge loses directory_keyed_creation
    # between supervisor preparation and ensure_session() POST, raise BridgePreAdmissionError
    # BEFORE sending any POST so pending_launch_attempted & pending_launch_worktree_dir clear
    # cleanly and the next cycle launches consistently in worktree-only form.
    health_caps.clear()
    health_caps["directory_keyed_creation"] = 1
    health_caps["directory_keyed_creation_replay"] = 1
    captured_bodies.clear()
    drop_next_post[0] = False

    class _DroppingCapWorkspaces:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            return "wt-race-1"

        def resolve_workspace_path(self, worktree_id: str, *, repo: str | None = None) -> str:
            health_caps.pop("directory_keyed_creation", None)
            return wt_path

        def release_workspace(self, worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            return True

        def release_workspace_by_dedup_key(
            self, dedup_key: str, *, task_id: str, repo: str | None = None
        ) -> bool:
            return True

    db_race = tmp_path / "wt-cap-race.db"
    store_race = TaskStoreV2(db_race)
    sup_race = SupervisorV2(
        store=store_race,
        bridge=bridge,
        workspaces=_DroppingCapWorkspaces(),
        supervisor_id="lane:wt-race",
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
    )
    t_race = store_race.create_task(
        repo="forge.example/org/app", prompt="race", labels=["pr-review"], now=10.0
    ).task
    r_race = sup_race.run_cycle(now=12.0)
    assert r_race.dispatched == []
    assert any("persisted worktree target_dir" in e for e in r_race.errors)
    assert captured_bodies == []  # NO POST sent with mismatched request form!
    mid_race = store_race.get_task(t_race.id)
    assert mid_race is not None
    assert mid_race.pending_launch_attempted is False
    assert mid_race.pending_launch_worktree_dir is None
    assert mid_race.pending_worktree_id == "wt-race-1"

    # Next cycle after backoff re-probes capabilities -> chooses worktree-only consistently!
    assert sup_race.run_cycle(now=60.0).dispatched == [t_race.id]
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["worktree_id"] == "wt-race-1"
    assert "target_dir" not in captured_bodies[0]
    store_race.close()

    # 7. SSH-backed registered agent and exact project@agent precedence on Linux core_v2 Bridge:
    # (a) bare ssh-reviewer -> omits target_dir;
    # (b) app@local-only-runner registered locally while bare local-only-runner is 404 -> sends target_dir;
    # (c) app@override-runner registered as SSH while bare override-runner is local -> omits target_dir!
    health_caps.clear()
    health_caps["directory_keyed_creation"] = 1
    health_caps["directory_keyed_creation_replay"] = 1
    agent_types["app@local-only-runner"] = "local"
    agent_types["override-runner"] = "local"
    agent_types["app@override-runner"] = "ssh"
    captured_bodies.clear()
    drop_next_post[0] = False
    for tgt_name, expect_dir in (
        ("ssh-reviewer", False),
        ("local-only-runner", True),
        ("override-runner", False),
    ):
        captured_bodies.clear()
        db_p = tmp_path / f"wt-prec-{tgt_name}.db"
        store_p = TaskStoreV2(db_p)
        sup_p = SupervisorV2(
            store=store_p,
            bridge=bridge,
            workspaces=ws,
            supervisor_id=f"lane:wt-{tgt_name}",
            repo="forge.example/org/app",
            target=tgt_name,
            labels=["pr-review"],
        )
        t_p = store_p.create_task(
            repo="forge.example/org/app", prompt=f"review-{tgt_name}", labels=["pr-review"], now=10.0
        ).task
        assert sup_p.run_cycle(now=12.0).dispatched == [t_p.id]
        assert len(captured_bodies) == 1
        assert captured_bodies[0]["agent"] == f"app@{tgt_name}"
        assert captured_bodies[0]["worktree_id"] == "wt-v2-1"
        if expect_dir:
            assert captured_bodies[0]["target_dir"] == wt_path
        else:
            assert "target_dir" not in captured_bodies[0]
        store_p.close()

    # 8. Target classification cache prevents duplicate agent-detail GETs across prep + POST
    # (2 GETs total for app@pr-reviewer -> pr-reviewer on first launch, 0 GETs on second launch).
    agent_get_paths: list[str] = []

    def _counting_opener(req: urllib.request.Request, timeout: float) -> _FakeResp:
        if req.get_method() == "GET" and "/api/v1/agents/" in req.full_url:
            agent_get_paths.append(urllib.parse.unquote(req.full_url.rsplit("/api/v1/agents/", 1)[1]))
        return _opener(req, timeout)

    cached_bridge = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865",
        token="tok",
        http_opener=_counting_opener,
        discovery_ttl_s=30.0,
    )
    captured_bodies.clear()
    drop_next_post[0] = False
    db_cache = tmp_path / "wt-target-cache.db"
    store_cache = TaskStoreV2(db_cache)
    sup_cache = SupervisorV2(
        store=store_cache,
        bridge=cached_bridge,
        workspaces=ws,
        supervisor_id="lane:wt-cache",
        repo="forge.example/org/app",
        target="pr-reviewer",
        labels=["pr-review"],
        max_concurrent=2,
    )
    t_c1 = store_cache.create_task(
        repo="forge.example/org/app", prompt="cache-1", labels=["pr-review"], now=10.0
    ).task
    assert sup_cache.run_cycle(now=12.0).dispatched == [t_c1.id]
    assert agent_get_paths == ["app@pr-reviewer", "pr-reviewer"]
    t_c2 = store_cache.create_task(
        repo="forge.example/org/app", prompt="cache-2", labels=["pr-review"], now=15.0
    ).task
    assert sup_cache.run_cycle(now=16.0).dispatched == [t_c2.id]
    assert agent_get_paths == ["app@pr-reviewer", "pr-reviewer"]
    store_cache.close()

    # 9. release_workspace evicts cached path entry.
    assert ws.release_workspace(wt_id, task_id="t1", repo="forge.example/org/app") is True
    assert ("app", wt_id) not in ws._path_map
    store.close()
    store_up.close()


def test_worktree_dir_capability_gating_through_bridge_receiving_route(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Verify Linux core_v2, CORE_V2=0, and non-Linux fallback through Bridge's real /health + workspace-creations route."""
    import asyncio
    import email.message
    import json
    import sys
    import types
    import urllib.error
    import urllib.parse
    import urllib.request
    from typing import cast

    from fastapi import HTTPException

    root = Path(__file__).resolve().parents[3]
    for pattern in ("plugins/*/src", "libs/*/src"):
        for cand in sorted(root.glob(pattern)):
            if cand.is_dir():
                monkeypatch.syspath_prepend(str(cand))

    from agent_bridge import workspace_creation
    from agent_bridge.acquisition_contract import AcquisitionRefused
    from agent_bridge.routes import agents as agents_route, health as health_route
    from agent_bridge.session_start_models import StartSessionRequest
    from agent_bridge.session_status import SessionStatus
    from agent_bridge.transport import SpawnTarget
    from agent_dispatch.core_v2.bridge_adapter import HttpKeyedBridgeClient

    wt_path = str(tmp_path / "wt-route-check")

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def close(self) -> None:
            return None

    for case_name, platform_name, core_v2_enabled, agent_host, agent_cwd, expect_v2 in (
        ("linux_core_v2_enabled", "linux", True, "", "/local/default", True),
        ("linux_core_v2_disabled", "linux", False, "", "/local/default", False),
        ("windows_core_v2_enabled", "win32", True, "", "/local/default", False),
        ("macos_core_v2_enabled", "darwin", True, "", "/local/default", False),
        ("linux_ssh_registered_agent", "linux", True, "remote-box", "/remote/workspace", False),
    ):
        monkeypatch.setattr(sys, "platform", platform_name)

        routes_hit: list[str] = []
        observed_targets: list[SpawnTarget] = []
        v2_keys: set[str] = set()
        agent_cfg = types.SimpleNamespace(
            name="pr-reviewer",
            display_name="PR Reviewer",
            aliases=[],
            description="",
            icon=None,
            managed=False,
            spawnable_as_target=True,
            host=agent_host,
            ssh_user=None,
            ssh_environment=None,
            cwd=agent_cwd,
            copilot_path=None,
            copilot_args=[],
            worktree_root=None,
            env={},
            project="app",
            auto_discovered=False,
            supports_worktrees=True,
        )

        class _FakeResolver:
            def get_agent_config(self, name: str) -> Any:
                return agent_cfg if name == "pr-reviewer" else None

            def _is_local_loopback_agent(self, _cfg: Any) -> bool:
                return False

        class _FakeManager:
            is_draining = False

            def __init__(self) -> None:
                self.core_v2_enabled = core_v2_enabled
                self._active_acquisitions = 0

            def has_core_v2_create_key(self, key: str) -> bool:
                return key in v2_keys

            async def start_keyed_v2_session(
                self, target: SpawnTarget, *, creation_key: str, **_kw: Any
            ) -> tuple[Any, dict[str, Any]]:
                assert target.explicit_cwd is True
                assert target.cwd == wt_path
                v2_keys.add(creation_key)
                observed_targets.append(target)
                routes_hit.append("core_v2")
                sess = types.SimpleNamespace(
                    session_id=f"v2-{case_name}",
                    name="reviewer",
                    status=SessionStatus.IDLE,
                    caller_session_id=None,
                )
                return sess, {"worktree": {"id": target.worktree_id, "path": target.cwd}}

        mgr = _FakeManager()

        async def _fake_legacy_start(
            manager: Any, target: SpawnTarget, *, key: str, **_kw: Any
        ) -> tuple[Any, dict[str, Any]]:
            # Exercise the real legacy explicit_cwd guard from workspace_creation.start().
            if target.type == "local" and (not target.project or target.explicit_cwd):
                raise AcquisitionRefused(
                    "creation_venue_unsupported",
                    "keyed creation requires a local worktree-backed target",
                    effect="not_started",
                )
            observed_targets.append(target)
            routes_hit.append("legacy")
            sess = types.SimpleNamespace(
                session_id=f"legacy-{case_name}",
                name="reviewer",
                status=SessionStatus.IDLE,
                caller_session_id=None,
            )
            return sess, {"worktree": {"id": target.worktree_id, "path": target.cwd}}

        monkeypatch.setattr(workspace_creation, "start", _fake_legacy_start)
        monkeypatch.setattr(
            health_route,
            "get_default_manager",
            lambda: types.SimpleNamespace(
                list_hosts=lambda: [],
                carrier_diagnostics=lambda: {},
            ),
        )
        monkeypatch.setattr(health_route, "observe_worktree_writer", lambda *_a, **_k: {})
        monkeypatch.setattr(health_route, "slot_descriptor", lambda *_a, **_k: {})

        fake_req = types.SimpleNamespace(
            app=types.SimpleNamespace(
                state=types.SimpleNamespace(
                    session_manager=mgr,
                    resolver=_FakeResolver(),
                    ready=True,
                    topology_ready=True,
                    credential_relay_ready=True,
                )
            )
        )

        def _route_opener(req: urllib.request.Request, _timeout: float) -> _FakeResp:
            if req.full_url.endswith("/health"):
                payload = asyncio.run(health_route.health(cast(Any, fake_req)))
                return _FakeResp(200, json.dumps(payload).encode())
            if req.get_method() == "GET" and "/api/v1/agents/" in req.full_url:
                name = urllib.parse.unquote(req.full_url.rsplit("/api/v1/agents/", 1)[1])
                try:
                    agent_payload = asyncio.run(agents_route.get_agent(name, cast(Any, fake_req)))
                except HTTPException as exc:
                    raise urllib.error.HTTPError(
                        req.full_url, exc.status_code, str(exc.detail), email.message.Message(), None
                    ) from exc
                return _FakeResp(200, json.dumps(agent_payload).encode())
            if req.get_method() == "POST" and req.full_url.endswith("/workspace-creations"):
                assert isinstance(req.data, bytes)
                raw = json.loads(req.data.decode("utf-8"))
                start_req = StartSessionRequest.model_validate(raw)
                # Mirror routes/sessions.py:698-702 target resolution + target_dir override.
                target = SpawnTarget(
                    type="ssh" if agent_host else "local",
                    host=agent_host or None,
                    project="app",
                    worktree_id=start_req.worktree_id,
                    cwd=agent_cwd,
                    explicit_cwd=False,
                )
                if start_req.target_dir:
                    target.cwd = start_req.target_dir
                    target.explicit_cwd = True
                resp = asyncio.run(
                    workspace_creation.start_request(
                        start_req,
                        cast(Any, mgr),
                        target,
                        agent_name=start_req.agent,
                        env={},
                        source="caller-settings",
                    )
                )
                assert resp is not None
                return _FakeResp(200, resp.model_dump_json().encode())
            raise AssertionError(f"unexpected request: {req.get_method()} {req.full_url}")

        client = HttpKeyedBridgeClient(
            base_url="http://127.0.0.1:45865",
            token="tok",
            http_opener=_route_opener,
            discovery_ttl_s=0.0,
        )
        ref = client.ensure_session(
            dedup_key=f"dk-{case_name}",
            target="pr-reviewer",
            project="app",
            worktree_id="wt-route-1",
            worktree_dir=wt_path,
            prompt="review",
            task_id=f"task-{case_name}",
        )
        expected_route = "core_v2" if expect_v2 else "legacy"
        assert routes_hit == [expected_route], f"{case_name}: got {routes_hit}"
        assert ref.session_id == f"{'v2' if expect_v2 else 'legacy'}-{case_name}"
        if agent_host:
            assert observed_targets[0].type == "ssh"
            assert observed_targets[0].cwd == "/remote/workspace"
            assert observed_targets[0].explicit_cwd is False



