"""Thin keyed supervisor over ``TaskStoreV2``, ``agent-bridge``, and ``agent-worktrees``.

Eliminates duplicate startup fencing, spawn-reservation custody, and remote
liveness/proof-of-death layers:

* Local atomic SQLite claims/leases live in :class:`TaskStoreV2`.
* Session creation, prompt delivery, and teardown call ``agent-bridge`` with
  stable per-task-attempt ``dedup_key`` values so duplicate/retried ticks
  converge on one session without duplicating workers.
* Workspace allocation and removal safety are delegated strictly to
  ``agent-worktrees`` via :class:`WorkspaceAuthority`.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from .models import (
    BridgeDeliveryTerminalError,
    BridgePreAdmissionError,
    BridgeSessionNotFoundError,
    TaskStoreError,
    normalize_labels,
)
from .store import (
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    LeaseOwnershipError,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreV2,
)
from .supervisor_rounds import _SupervisorRoundsMixin
from .supervisor_submitted import _SupervisorSubmittedMixin
from .supervisor_types import (
    BridgeSessionRef as BridgeSessionRef,
    BridgeSessionStatus as BridgeSessionStatus,
    CycleReport as CycleReport,
    KeyedBridgeClient as KeyedBridgeClient,
    WorkspaceAuthority as WorkspaceAuthority,
    format_inbox_prompt,
    park_dedup_key_for as park_dedup_key_for,
    session_dedup_key_for as session_dedup_key_for,
    stop_dedup_key_for as stop_dedup_key_for,
)

log = logging.getLogger("agent-dispatch.core-v2.supervisor")

_LIVE_SESSION_STATES = frozenset({"created", "starting", "idle", "running", "disconnected"})
_STARTING_SESSION_STATES = frozenset({"created", "starting"})
_TERMINAL_BRIDGE_STATES = frozenset({"ended", "failed"})


class SupervisorV2(_SupervisorSubmittedMixin, _SupervisorRoundsMixin):
    """Minimal poll-and-reconcile supervisor delegating sessions to ``agent-bridge``."""

    def __init__(
        self,
        *,
        store: TaskStoreV2,
        bridge: KeyedBridgeClient,
        supervisor_id: str,
        workspaces: WorkspaceAuthority | None = None,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        max_concurrent: int = 4,
        lease_seconds: float = 900.0,
        paused: bool | Callable[[], bool] = False,
        task_admission_check: Callable[[Any], bool] | None = None,
        cli_authority_flag: str | None = None,
        governance: Any | None = None,
        auto_suspend_on_idle: bool = False,
        idle_suspend_grace_seconds: float = 10.0,
        pickup_timeout_seconds: float | None = None,
        review_timeout_seconds: float | None = None,
        max_attempts: int | None = None,
        prompt_builder: Callable[[TaskRecordV2], str] | None = None,
        only_v2_managed: bool = False,
        heartbeat: bool = True,
        reconcile_any_target: bool = False,
        active_slots_fn: Callable[[], int] | None = None,
        execution_project_resolver: Callable[[str | None, str | None], str | None] | None = None,
        suspended_probe_interval_seconds: float = 300.0,
        park_retry_base_seconds: float = 15.0,
        steer_retry_base_seconds: float = 15.0,
        uncertain_cleanup_settle_seconds: float = 60.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self._store = store
        self._bridge = bridge
        self._supervisor_id = supervisor_id
        self._workspaces = workspaces
        self._repo = repo
        self._target = target
        self._machine = machine
        norm_labels = normalize_labels(labels)
        self._labels: tuple[str, ...] | None = norm_labels or None
        self._max_concurrent = max_concurrent
        self._lease_seconds = lease_seconds
        self._paused = paused
        self._task_admission_check = task_admission_check
        self._cli_authority_flag = cli_authority_flag.strip() if cli_authority_flag else None
        self._governance = governance
        self._auto_suspend_on_idle = bool(auto_suspend_on_idle)
        self._idle_suspend_grace_seconds = max(0.0, float(idle_suspend_grace_seconds))
        self._pickup_timeout_seconds = (
            float(pickup_timeout_seconds) if pickup_timeout_seconds is not None else None
        )
        self._review_timeout_seconds = (
            float(review_timeout_seconds) if review_timeout_seconds is not None else None
        )
        self._max_attempts = int(max_attempts) if max_attempts is not None else None
        self._prompt_builder = prompt_builder
        self._only_v2_managed = bool(only_v2_managed)
        self._heartbeat = bool(heartbeat)
        self._reconcile_any_target = bool(reconcile_any_target)
        self._scope_target: str | None = None if self._reconcile_any_target else target
        self._active_slots_fn = active_slots_fn
        self._execution_project_resolver = execution_project_resolver
        self._suspended_probe_interval_seconds = max(0.0, float(suspended_probe_interval_seconds))
        self._park_retry_base_seconds = max(0.0, float(park_retry_base_seconds))
        self._steer_retry_base_seconds = max(0.0, float(steer_retry_base_seconds))
        self._uncertain_cleanup_settle_seconds = max(0.0, float(uncertain_cleanup_settle_seconds))
        self._suspended_next_probe: dict[int, float] = {}
        self._park_failures: dict[int, int] = {}
        self._steer_next_retry: dict[str, float] = {}
        self._steer_failures: dict[str, int] = {}
        self._uncertain_cleanup_misses: dict[str, int] = {}
        self._idle_nudge_cooldown_seconds = 180.0
        self._max_idle_nudges = 3
        self._idle_nudge_last: dict[str, float] = {}
        self._idle_nudge_counts: dict[tuple[str, int], int] = {}

    def _is_paused(self) -> bool:
        return bool(self._paused()) if callable(self._paused) else bool(self._paused)

    def _can_admit_task(self, task: TaskRecordV2) -> bool:
        if self._task_admission_check is None:
            return True
        return bool(self._task_admission_check(task))

    def _active_held_count(self) -> int:
        if self._active_slots_fn is not None:
            return int(self._active_slots_fn())
        return self._store.count_active_slots(
            owner=None if self._reconcile_any_target else self._supervisor_id,
            repo=self._repo,
            target=self._scope_target,
            machine=self._machine,
            labels=self._labels,
        )

    def _release_workspace_scoped(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None,
    ) -> bool:
        assert self._workspaces is not None
        fn = self._workspaces.release_workspace
        if "repo" in inspect.signature(fn).parameters:
            return bool(fn(worktree_id, task_id=task_id, repo=repo))  # type: ignore[call-arg]
        return bool(fn(worktree_id, task_id=task_id))

    def _release_workspace_by_key_scoped(
        self,
        dedup_key: str,
        *,
        task_id: str,
        repo: str | None,
    ) -> bool:
        assert self._workspaces is not None
        fn = self._workspaces.release_workspace_by_dedup_key
        if "repo" in inspect.signature(fn).parameters:
            return bool(fn(dedup_key, task_id=task_id, repo=repo))  # type: ignore[call-arg]
        return bool(fn(dedup_key, task_id=task_id))

    def run_cycle(self, *, now: float | None = None) -> CycleReport:
        """Execute one idempotent reconcile + dispatch cycle."""
        ts = time.time() if now is None else float(now)
        report = CycleReport()

        # 1a/1b. Drain deferred session-teardown and workspace-cleanup obligations first.
        self._drain_deferred_cleanups(ts=ts, report=report)

        # 2. Reconcile active attachments in scope BEFORE expiring leases so a still-live
        # bridge session surviving a supervisor pause is adopted rather than duplicated.
        for att in self._store.list_active_attachments(
            repo=self._repo, target=self._scope_target, machine=self._machine, labels=self._labels
        ):
            task = self._store.get_task(att.task_id)
            if task is None:
                if att.worktree_id is not None:
                    if self._workspaces is None:
                        continue
                    self._store.enqueue_workspace_cleanup(
                        att.worktree_id, task_id=att.task_id, now=ts
                    )
                self._store.detach_active_attachment(
                    att.task_id,
                    reason="task_missing",
                    expected_attachment_id=att.id,
                    now=ts,
                )
                continue

            if task.status in CONCLUDED_STATUSES:
                awaiting_verification = (
                    task.status is TaskStatusV2.SUBMITTED and task.require_verification
                )
                if awaiting_verification:
                    self._reconcile_submitted_attachment(
                        task, att.id, att.bridge_session_id, ts=ts, report=report
                    )
                    continue
                try:
                    self._bridge.stop_session(
                        att.bridge_session_id,
                        dedup_key=stop_dedup_key_for(task.id, att.bridge_session_id),
                    )
                    self._store.complete_session_cleanup_for_session(task.id, att.bridge_session_id)
                    if att.worktree_id is not None:
                        if self._workspaces is None:
                            # Retain attachment until a workspace authority can adjudicate release.
                            continue
                        released = self._release_workspace_scoped(
                            att.worktree_id,
                            task_id=task.id,
                            repo=task.execution_project or task.repo,
                        )
                        if not released:
                            continue
                    if self._store.detach_active_attachment(
                        task.id,
                        reason="concluded",
                        expected_attachment_id=att.id,
                        now=ts,
                    ):
                        report.cleaned_attachments.append(task.id)
                except Exception as exc:
                    log.warning("Cleanup failed for concluded task %s: %s", task.id, exc)
                    report.errors.append(f"cleanup:{task.id}:{exc}")
                continue

            if task.status is TaskStatusV2.SUSPENDED:
                self._reconcile_suspended_attachment(
                    task, att.id, att.bridge_session_id, ts=ts, report=report
                )
                continue

            if task.status is TaskStatusV2.QUEUED and task.resume_started_at is not None:
                deadline_reason = self._resume_deadline_reason(task, ts=ts)
                exhausted = (
                    self._max_attempts is not None
                    and task.pending_launch_attempted
                    and task.failure_count >= self._max_attempts
                )
                if deadline_reason is not None or exhausted:
                    reclaimed = self._store.reclaim_timed_out_round(
                        task.id,
                        supervisor_id=self._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=None,
                        reason=deadline_reason or "resume_max_attempts",
                        max_attempts=self._max_attempts,
                        now=ts,
                    )
                    if reclaimed:
                        report.timed_out_rounds.append(task.id)
                continue

            if task.status in HELD_STATUSES:
                expired = task.lease_until is not None and task.lease_until <= ts
                if task.owner != self._supervisor_id and not expired:
                    continue

                if task.status is TaskStatusV2.STARTED and task.parked_at is not None:
                    # Rejected submission awaiting capacity-gated admission in Step 4.
                    if self._heartbeat and task.owner == self._supervisor_id:
                        with contextlib.suppress(LeaseOwnershipError):
                            self._store.adopt_or_renew_lease(
                                task.id, self._supervisor_id, lease_seconds=self._lease_seconds,
                                expected_attempt=task.attempt, expected_owner=task.owner,
                                expected_attachment_id=att.id, now=ts,
                            )
                    continue

                if task.status is TaskStatusV2.CLAIMED:
                    deadline_reason = self._resume_deadline_reason(task, ts=ts)
                    if deadline_reason is not None:
                        reclaimed = self._store.reclaim_timed_out_round(
                            task.id,
                            supervisor_id=self._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            reason=deadline_reason,
                            max_attempts=self._max_attempts,
                            now=ts,
                        )
                        if reclaimed:
                            report.timed_out_rounds.append(task.id)
                        continue
                    # Reconcile an interrupted CLAIMED resume BEFORE ordinary held handling
                    # so a parked/stopped session or an uncompleted resume after restart
                    # finishes resuming rather than being discarded or stranded.
                    try:
                        status = self._bridge.get_session_status(att.bridge_session_id)
                    except Exception as exc:
                        log.debug("Status probe deferred for %s: %s", task.id, exc)
                        report.errors.append(f"probe:{task.id}:{exc}")
                        continue
                    if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
                        reconciled = self._store.reconcile_lost_attachment(
                            task.id,
                            supervisor_id=self._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            detach_reason="session_gone",
                            note="bridge_session_gone",
                            now=ts,
                        )
                        if reconciled:
                            report.requeued_lost_sessions.append(task.id)
                        continue
                    adopted = task
                    if self._heartbeat or task.owner != self._supervisor_id:
                        try:
                            adopted = self._store.adopt_or_renew_lease(
                                task.id,
                                self._supervisor_id,
                                lease_seconds=self._lease_seconds,
                                expected_attempt=task.attempt,
                                expected_owner=task.owner,
                                expected_attachment_id=att.id,
                                now=ts,
                            )
                        except LeaseOwnershipError:
                            continue
                    if callable(getattr(self._bridge, "submit_prompt", None)) and (
                        adopted.pending_launch_attempted
                        or (
                            adopted.hold_reason is None
                            and not self._is_paused()
                            and self._can_admit_task(adopted)
                            and self._governance_ready("pre-mutation:resume-claim")
                        )
                    ):
                        self._resume_claimed_attachment(
                            adopted,
                            att.id,
                            att.bridge_session_id,
                            ts=ts,
                            report=report,
                        )
                    continue

                # Enforce durable review deadline BEFORE probing Bridge so persistent
                # probe outages can never extend a hung round indefinitely.
                if (
                    self._review_timeout_seconds is not None
                    and task.round_started_at is not None
                    and (ts - task.round_started_at) >= self._review_timeout_seconds
                ):
                    reclaimed = self._store.reclaim_timed_out_round(
                        task.id,
                        supervisor_id=self._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        reason="review_timeout",
                        max_attempts=self._max_attempts,
                        now=ts,
                    )
                    if reclaimed:
                        report.timed_out_rounds.append(task.id)
                    continue

                try:
                    status = self._bridge.get_session_status(att.bridge_session_id)
                except Exception as exc:
                    if (
                        self._pickup_timeout_seconds is not None
                        and task.pickup_confirmed_at is None
                        and task.round_started_at is not None
                        and (ts - task.round_started_at) >= self._pickup_timeout_seconds
                    ):
                        reclaimed = self._store.reclaim_timed_out_round(
                            task.id,
                            supervisor_id=self._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            reason="pickup_timeout",
                            max_attempts=self._max_attempts,
                            now=ts,
                        )
                        if reclaimed:
                            report.timed_out_rounds.append(task.id)
                        continue
                    log.debug("Status probe deferred for %s: %s", task.id, exc)
                    report.errors.append(f"probe:{task.id}:{exc}")
                    continue

                stopped_with_recovery = (
                    status is not None
                    and status.state.lower() == "stopped"
                    and (
                        task.pending_closeout_delivery_key is not None
                        or task.pending_delivery_key is not None
                        or any(
                            entry.kind in ("rejection", "closeout")
                            for entry in self._store.peek_unconsumed_inbox(task.id)
                        )
                    )
                )
                if status is None or (
                    status.state.lower() not in _LIVE_SESSION_STATES
                    and not stopped_with_recovery
                ):
                    reconciled = self._store.reconcile_lost_attachment(
                        task.id,
                        supervisor_id=self._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        detach_reason="session_gone",
                        note="bridge_session_gone",
                        now=ts,
                    )
                    if reconciled:
                        report.requeued_lost_sessions.append(task.id)
                else:
                    bridge_state = status.state.lower()
                    if (
                        bridge_state not in _STARTING_SESSION_STATES
                        and bridge_state != "stopped"
                        and task.pickup_confirmed_at is None
                    ):
                        self._store.mark_pickup_confirmed(
                            task.id, expected_attempt=task.attempt, now=ts
                        )
                    timeout_reason: str | None = None
                    if task.round_started_at is not None:
                        round_elapsed = ts - task.round_started_at
                        if (
                            self._pickup_timeout_seconds is not None
                            and bridge_state in _STARTING_SESSION_STATES
                            and round_elapsed >= self._pickup_timeout_seconds
                        ):
                            timeout_reason = "pickup_timeout"
                        elif (
                            self._review_timeout_seconds is not None
                            and round_elapsed >= self._review_timeout_seconds
                        ):
                            timeout_reason = "review_timeout"
                    if timeout_reason is not None:
                        reclaimed = self._store.reclaim_timed_out_round(
                            task.id,
                            supervisor_id=self._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            reason=timeout_reason,
                            max_attempts=self._max_attempts,
                            now=ts,
                        )
                        if reclaimed:
                            report.timed_out_rounds.append(task.id)
                        continue

                    # Adopt/renew the local lease only if attempt, owner, and attachment are unchanged.
                    if self._heartbeat or task.owner != self._supervisor_id:
                        with contextlib.suppress(LeaseOwnershipError):
                            task = self._store.adopt_or_renew_lease(
                                task.id,
                                self._supervisor_id,
                                lease_seconds=self._lease_seconds,
                                expected_attempt=task.attempt,
                                expected_owner=task.owner,
                                expected_attachment_id=att.id,
                                now=ts,
                            )

                    pending_inbox = self._store.peek_unconsumed_inbox(task.id)
                    paused_now = self._is_paused()
                    task_held = task.hold_reason is not None
                    admitted_now = not paused_now and not task_held and self._can_admit_task(task)
                    has_closeout = task.pending_closeout_delivery_key is not None or any(
                        entry.kind == "closeout" for entry in pending_inbox
                    )
                    if not task_held and has_closeout and (not admitted_now or task.pending_closeout_delivery_key is not None):
                        if self._deliver_closeout_only_inbox(
                            task,
                            att.id,
                            att.bridge_session_id,
                            ts=ts,
                            report=report,
                            bridge_status=status,
                        ):
                            fresh_after_closeout = self._store.get_task(task.id)
                            if fresh_after_closeout is not None:
                                task = fresh_after_closeout
                            fresh_att = self._store.active_attachment(task.id)
                            if fresh_att is not None:
                                att = fresh_att
                            pending_inbox = self._store.peek_unconsumed_inbox(task.id)

                    if task.pending_delivery_key is not None or pending_inbox:
                        can_deliver = admitted_now or (
                            not task_held
                            and task.pending_delivery_key is not None
                            and bridge_state not in {"stopped", "disconnected", "idle"}
                        )
                        submit_fn = getattr(self._bridge, "submit_prompt", None)
                        if can_deliver and callable(submit_fn) and self._governance_ready("pre-mutation:deliver-steer"):
                            if (
                                task.pending_delivery_key is not None
                                and task.pending_delivery_prompt is not None
                            ):
                                steer_key = task.pending_delivery_key
                                steer_text = task.pending_delivery_prompt
                                steer_ids = task.pending_delivery_inbox_ids
                            else:
                                steer_text = self._apply_cli_authority_flag(
                                    format_inbox_prompt(pending_inbox, "")
                                )
                                steer_ids = tuple(entry.id for entry in pending_inbox)
                                steer_key = (
                                    f"dispatch-steer:{task.id}:{steer_ids[0]}-{steer_ids[-1]}"
                                    if steer_ids
                                    else ""
                                )
                            if steer_key and steer_text and ts >= self._steer_next_retry.get(steer_key, 0.0):
                                eff_key = steer_key
                                try:
                                    self._require_idempotent_delivery_support()
                                    self._require_resume_support(bridge_state)
                                    persisted = self._store.record_pending_delivery(
                                        task.id,
                                        self._supervisor_id,
                                        expected_attempt=task.attempt,
                                        delivery_key=steer_key,
                                        delivery_prompt=steer_text,
                                        inbox_ids=steer_ids,
                                        mark_launch_attempted=False,
                                        now=ts,
                                    )
                                    eff_key = persisted.pending_delivery_key or steer_key
                                    eff_text = persisted.pending_delivery_prompt or steer_text
                                    effective_sid = self._ensure_live_transport_for_delivery(
                                        att.bridge_session_id, bridge_state
                                    )
                                    returned_sid = self._submit_idempotent_prompt(
                                        effective_sid,
                                        eff_text,
                                        delivery_key=eff_key,
                                        caller_id=eff_key,
                                    )
                                    self._store.complete_pending_delivery(
                                        task.id,
                                        self._supervisor_id,
                                        expected_attempt=task.attempt,
                                        expected_delivery_key=eff_key,
                                        expected_attachment_id=att.id,
                                        next_bridge_session_id=returned_sid or effective_sid,
                                        now=ts,
                                    )
                                    self._steer_failures.pop(eff_key, None)
                                    self._steer_next_retry.pop(eff_key, None)
                                    report.delivered_steers.append(task.id)
                                except BridgeSessionNotFoundError:
                                    self._steer_failures.pop(eff_key, None)
                                    self._steer_next_retry.pop(eff_key, None)
                                    reconciled = self._store.reconcile_lost_attachment(
                                        task.id,
                                        supervisor_id=self._supervisor_id,
                                        expected_attachment_id=att.id,
                                        expected_bridge_session_id=att.bridge_session_id,
                                        expected_attempt=task.attempt,
                                        expected_owner=task.owner,
                                        detach_reason="session_gone",
                                        note="bridge_session_gone",
                                        now=ts,
                                    )
                                    if reconciled:
                                        report.requeued_lost_sessions.append(task.id)
                                except BridgeDeliveryTerminalError as exc:
                                    self._steer_failures.pop(eff_key, None)
                                    self._steer_next_retry.pop(eff_key, None)
                                    log.warning("Terminal undelivered steer for %s: %s", task.id, exc)
                                    report.errors.append(f"delivery_terminal:{task.id}:{exc}")
                                    self._store.reclaim_timed_out_round(
                                        task.id,
                                        supervisor_id=self._supervisor_id,
                                        expected_attachment_id=att.id,
                                        expected_bridge_session_id=att.bridge_session_id,
                                        expected_attempt=task.attempt,
                                        expected_owner=task.owner,
                                        reason="delivery_terminal_undelivered",
                                        max_attempts=self._max_attempts,
                                        now=ts,
                                    )
                                except Exception as exc:
                                    fails = self._steer_failures.get(eff_key, 0) + 1
                                    self._steer_failures[eff_key] = fails
                                    backoff = min(
                                        300.0,
                                        self._steer_retry_base_seconds * (2 ** min(fails - 1, 5)),
                                    )
                                    self._steer_next_retry[eff_key] = ts + backoff
                                    log.warning(
                                        "Steer delivery failed for %s (attempt %d, backoff %.1fs): %s",
                                        task.id,
                                        fails,
                                        backoff,
                                        exc,
                                    )
                                    report.errors.append(f"steer:{task.id}:{exc}")
                    elif (
                        self._auto_suspend_on_idle
                        and bridge_state == "idle"
                        and (
                            task.round_started_at is None
                            or (ts - task.round_started_at) >= self._idle_suspend_grace_seconds
                        )
                        and self._has_pending_receiver_work(att.bridge_session_id, status) is False
                    ):
                        try:
                            self._store.suspend_task(
                                task.id,
                                self._supervisor_id,
                                reason="idle_turn",
                                expected_attempt=task.attempt,
                                now=ts,
                            )
                            report.auto_suspended.append(task.id)
                            park_fn = getattr(self._bridge, "park_session", None)
                            if callable(park_fn):
                                fresh = self._store.get_task(task.id)
                                fresh_att = self._store.active_attachment(task.id)
                                if (
                                    fresh is not None
                                    and fresh.status is TaskStatusV2.SUSPENDED
                                    and fresh.attempt == task.attempt
                                    and fresh_att is not None
                                    and fresh_att.id == att.id
                                    and fresh_att.bridge_session_id == att.bridge_session_id
                                    and not self._store.peek_unconsumed_inbox(task.id)
                                ):
                                    with contextlib.suppress(Exception):
                                        park_fn(
                                            att.bridge_session_id,
                                            dedup_key=park_dedup_key_for(
                                                task.id, att.bridge_session_id, task.attempt
                                            ),
                                        )
                                        self._store.mark_suspended_parked(
                                            task.id, expected_attempt=task.attempt, now=ts
                                        )
                                        self._park_failures.pop(att.id, None)
                                        self._suspended_next_probe[att.id] = (
                                            ts + self._suspended_probe_interval_seconds
                                        )
                                        report.parked_sessions.append(task.id)
                        except (LeaseOwnershipError, TaskStoreError):
                            pass
                    elif not self._auto_suspend_on_idle and bridge_state == "idle":
                        self._maybe_nudge_idle_worker(
                            task, att.id, att.bridge_session_id, status=status, ts=ts, report=report
                        )

        # 2a/2b. Reconcile unattached obsolete submissions and timed-out/exhausted launches.
        self._reconcile_unattached_submitted_and_launches(ts=ts, report=report)

        # 3. Reclaim remaining unattached expired local leases in scope (attached tasks
        # are already reconciled in step 2, so an inconclusive probe never duplicates them).
        report.expired_leases.extend(
            self._store.release_expired_leases(
                repo=self._repo,
                target=self._scope_target,
                machine=self._machine,
                labels=self._labels,
                exclude_attached=True,
                only_v2_managed=True,
                now=ts,
            )
        )

        # 4. Respect KillSwitch and loop governance before admitting new or resumed work.
        if self._is_paused() or not self._governance_ready("pre-mutation:admit"):
            report.paused = True
            return report

        # 4a. Retry due unresolved launches first (they already hold a concurrency slot),
        # then resume capacity-gated rejected submissions, then dispatch fresh queued tasks.
        active_count = self._admit_parked_rejected_submissions(
            active_count=self._active_held_count(), ts=ts, report=report
        )
        retrying_pending = True
        first_fresh_check = True
        while True:
            if retrying_pending:
                claimed = self._store.claim_next(
                    self._supervisor_id,
                    repo=self._repo,
                    target=self._scope_target,
                    default_target=self._target,
                    machine=self._machine,
                    labels=self._labels,
                    lease_seconds=self._lease_seconds,
                    pending_only=True,
                    only_v2_managed=self._only_v2_managed,
                    exclude_pending_cleanups=True,
                    task_filter=self._task_admission_check,
                    now=ts,
                )
                if claimed is None:
                    retrying_pending = False
                    continue
                consumes_new_slot = False
            else:
                if active_count >= self._max_concurrent:
                    break
                if not first_fresh_check and not self._governance_ready("pre-mutation:admit"):
                    report.paused = True
                    break
                first_fresh_check = False
                claimed = self._store.claim_next(
                    self._supervisor_id,
                    repo=self._repo,
                    target=self._scope_target,
                    default_target=self._target,
                    machine=self._machine,
                    labels=self._labels,
                    lease_seconds=self._lease_seconds,
                    only_v2_managed=self._only_v2_managed,
                    exclude_pending_cleanups=True,
                    task_filter=self._task_admission_check,
                    now=ts,
                )
                if claimed is None:
                    break
                consumes_new_slot = True

            existing_att = self._store.active_attachment(claimed.id)
            if existing_att is not None:
                _resumed, holds_slot = self._resume_claimed_attachment(
                    claimed,
                    existing_att.id,
                    existing_att.bridge_session_id,
                    ts=ts,
                    report=report,
                )
                if holds_slot and consumes_new_slot:
                    active_count += 1
                continue
            dedup_key = claimed.pending_dedup_key or session_dedup_key_for(claimed)
            eff_target = claimed.target or self._target
            freshly_allocated_wt: str | None = None
            workspace_attempted = False
            launch_attempted = bool(claimed.pending_launch_attempted)
            exec_project: str | None = claimed.execution_project
            try:
                if exec_project is None and self._execution_project_resolver is not None:
                    resolved = self._execution_project_resolver(claimed.repo, eff_target)
                    exec_project = resolved.strip() if isinstance(resolved, str) and resolved.strip() else None
                exec_repo = exec_project or claimed.repo
                workspace_project: str | None = None
                if self._workspaces is not None:
                    resolve_fn = getattr(self._workspaces, "resolve_project", None)
                    if callable(resolve_fn):
                        raw_wp = str(resolve_fn(exec_repo)).strip()
                        workspace_project = raw_wp or None
                persisted_project = workspace_project or exec_project
                worktree_id = claimed.pending_worktree_id
                if worktree_id is None and self._workspaces is not None:
                    if persisted_project is not None and claimed.execution_project is None:
                        self._store.record_pending_execution_project(
                            claimed.id,
                            self._supervisor_id,
                            expected_attempt=claimed.attempt,
                            execution_project=persisted_project,
                            now=ts,
                        )
                    workspace_attempted = True
                    worktree_id = self._workspaces.ensure_workspace(
                        repo=exec_repo,
                        task_id=claimed.id,
                        dedup_key=dedup_key,
                    )
                    freshly_allocated_wt = worktree_id
                    # Persist workspace allocation BEFORE invoking agent-bridge so an
                    # uncertain failure or subsequent abandon still cleans it up.
                    self._store.record_pending_workspace(
                        claimed.id,
                        self._supervisor_id,
                        expected_attempt=claimed.attempt,
                        worktree_id=worktree_id,
                        execution_project=persisted_project,
                        now=ts,
                    )
                    freshly_allocated_wt = None
                if not launch_attempted and not self._governance_ready("pre-mutation:launch"):
                    self._store.yield_claimed_attempt(
                        claimed.id,
                        self._supervisor_id,
                        expected_attempt=claimed.attempt,
                        note="governance_deferred",
                        retry_after=0.0,
                        preserve_pending=bool(worktree_id or claimed.pending_worktree_id),
                        launch_attempted=False,
                        now=ts,
                    )
                    report.paused = True
                    break
                ensure_params = inspect.signature(self._bridge.ensure_session).parameters
                ensure_kwargs: dict[str, Any] = {}
                if "project" in ensure_params:
                    ensure_kwargs["project"] = workspace_project
                target_dir_override: str | None = None
                if worktree_id is None and "target_dir" in ensure_params:
                    raw_dir = claimed.payload.get("target_dir") if isinstance(claimed.payload, dict) else None
                    if isinstance(raw_dir, str) and raw_dir.strip():
                        target_dir_override = raw_dir.strip()
                        ensure_kwargs["target_dir"] = target_dir_override
                # Negotiate Bridge protocol / capability support BEFORE marking a potentially
                # accepted launch so definitive pre-effect rejections (e.g. old protocol version
                # or unsupported directory creation) never reserve cleanup capacity or slots.
                is_remote = bool(eff_target and eff_target != "local")
                check_ws = getattr(self._bridge, "require_workspace_creation_support", None)
                if callable(check_ws):
                    check_ws(
                        require_directory_creation=bool(target_dir_override),
                        remote_target=is_remote,
                        replay_only=launch_attempted,
                        target=eff_target,
                        worktree_id=worktree_id,
                        task_id=claimed.id,
                    )
                elif target_dir_override is not None:
                    check_dir = getattr(self._bridge, "require_directory_creation_support", None)
                    if callable(check_dir):
                        check_params = inspect.signature(check_dir).parameters
                        check_kw: dict[str, Any] = {}
                        if "replay_only" in check_params:
                            check_kw["replay_only"] = launch_attempted
                        if "remote_target" in check_params:
                            check_kw["remote_target"] = is_remote
                        check_dir(**check_kw)
                if target_dir_override is not None and launch_attempted and "replay_only" in ensure_params:
                    ensure_kwargs["replay_only"] = True
                pre_launch_inbox_ids = (
                    ()
                    if launch_attempted
                    else tuple(
                        entry.id
                        for entry in self._store.peek_unconsumed_inbox(claimed.id)
                        if entry.body.strip() == claimed.prompt.strip()
                    )
                )
                launch_prompt = (
                    claimed.pending_launch_prompt
                    if claimed.pending_launch_prompt is not None
                    else (
                        self._prompt_builder(claimed)
                        if self._prompt_builder is not None
                        else claimed.prompt
                    )
                )
                raw_bridge_args = getattr(self._bridge, "copilot_args", None)
                current_copilot_args: tuple[str, ...] = (
                    tuple(str(a) for a in raw_bridge_args)
                    if isinstance(raw_bridge_args, (list, tuple))
                    else ()
                )
                launch_copilot_args = (
                    claimed.pending_launch_copilot_args
                    if claimed.pending_launch_copilot_args is not None
                    else current_copilot_args
                )
                if "copilot_args" in ensure_params:
                    ensure_kwargs["copilot_args"] = list(launch_copilot_args)
                self._store.record_pending_launch_attempted(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    included_inbox_ids=pre_launch_inbox_ids,
                    launch_prompt=launch_prompt,
                    launch_copilot_args=launch_copilot_args,
                    execution_project=persisted_project,
                    now=ts,
                )
                launch_attempted = True
                ref = self._bridge.ensure_session(
                    dedup_key=dedup_key,
                    target=claimed.target or self._target,
                    worktree_id=worktree_id,
                    prompt=launch_prompt,
                    task_id=claimed.id,
                    **ensure_kwargs,
                )
                self._store.bind_attachment_and_start(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    bridge_session_id=ref.session_id,
                    worktree_id=ref.worktree_id or worktree_id,
                    now=ts,
                )
                report.dispatched.append(claimed.id)
                if consumes_new_slot:
                    active_count += 1
            except LeaseOwnershipError as exc:
                log.warning("Delayed launch rejected after takeover for %s: %s", claimed.id, exc)
                report.errors.append(f"stale_launch:{claimed.id}:{exc}")
                if freshly_allocated_wt is not None:
                    self._store.enqueue_unadopted_workspace_cleanup(
                        freshly_allocated_wt,
                        task_id=claimed.id,
                        repo=exec_project or claimed.repo,
                        target=claimed.target or self._target,
                        now=ts,
                    )
                continue
            except Exception as exc:
                log.warning("Keyed dispatch failed for task %s: %s", claimed.id, exc)
                report.errors.append(f"dispatch:{claimed.id}:{exc}")
                pre_admission = isinstance(exc, BridgePreAdmissionError)
                uncertain_remote = bool(claimed.pending_launch_attempted) or (
                    launch_attempted and not pre_admission
                )
                deadline_reason = self._resume_deadline_reason(claimed, ts=ts)
                exhausted = (
                    self._max_attempts is not None
                    and (claimed.failure_count + 1) >= self._max_attempts
                )
                if (launch_attempted or claimed.pending_launch_attempted) and (
                    deadline_reason is not None or exhausted
                ):
                    reclaimed = self._store.reclaim_timed_out_unattached_launch(
                        claimed.id,
                        supervisor_id=self._supervisor_id,
                        expected_attempt=claimed.attempt,
                        reason=deadline_reason or "launch_max_attempts",
                        max_attempts=self._max_attempts,
                        enqueue_session_cleanup=uncertain_remote,
                        now=ts,
                    )
                    if reclaimed:
                        report.timed_out_rounds.append(claimed.id)
                        if uncertain_remote and consumes_new_slot:
                            active_count += 1
                    continue
                backoff = min(300.0, 15.0 * (2 ** min(max(claimed.failure_count, 0), 5)))
                preserve_key = (
                    uncertain_remote or workspace_attempted or bool(claimed.pending_worktree_id)
                )
                yielded = self._store.yield_claimed_attempt(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    note=f"dispatch_error:{type(exc).__name__}",
                    retry_after=backoff,
                    preserve_pending=preserve_key,
                    launch_attempted=uncertain_remote,
                    clear_launch_attempted=pre_admission and not uncertain_remote,
                    count_failure=True,
                    now=ts,
                )
                if yielded and uncertain_remote and consumes_new_slot:
                    active_count += 1
                continue

        return report
