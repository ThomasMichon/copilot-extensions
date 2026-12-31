"""Submitted-task parking, obsolete closeout recovery, and capacity-gated rejection admission for ``SupervisorV2``."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from .models import (
    BridgeAdapterError,
    BridgeDeliveryTerminalError,
    BridgePreAdmissionError,
    BridgeSessionNotFoundError,
    BridgeSessionResumePendingError,
)
from .store import LeaseOwnershipError, TaskRecordV2, TaskStatusV2
from .supervisor_types import (
    BridgeSessionStatus,
    CycleReport,
    format_inbox_prompt,
    park_dedup_key_for,
    session_dedup_key_for,
)
from .worktree_adapter import (
    WorkspaceCreationTerminalError,
)

if TYPE_CHECKING:
    from .supervisor import SupervisorV2

log = logging.getLogger("agent-dispatch.core-v2.supervisor")

_TERMINAL_BRIDGE_STATES = frozenset({"ended", "failed"})


class _SupervisorSubmittedMixin:
    """Submitted attachment reconciliation, rejected-submission admission, and unattached launch cleanup."""

    def _reconcile_submitted_attachment(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> None:
        """Reconcile a submitted task awaiting verification: park cold, deliver closeout, or recover lost session."""
        sup = cast("SupervisorV2", self)
        has_closeout = (
            task.pending_closeout_delivery_key is not None
            and task.pending_closeout_delivery_prompt is not None
        ) or any(
            entry.kind == "closeout" for entry in sup._store.peek_unconsumed_inbox(task.id)
        )
        # Honor error backoff BEFORE any closeout or parking probe so a Bridge outage
        # never triggers repeated blocking status probes every cycle.
        if sup._park_failures.get(att_id, 0) > 0 and ts < sup._suspended_next_probe.get(att_id, 0.0):
            return
        if not has_closeout:
            if task.parked_at is not None:
                next_probe = sup._suspended_next_probe.get(
                    att_id, task.parked_at + sup._suspended_probe_interval_seconds
                )
                if ts < next_probe:
                    return
                sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            elif ts < sup._suspended_next_probe.get(att_id, 0.0):
                return
        try:
            status = sup._bridge.get_session_status(bridge_session_id)
        except Exception as exc:
            fails = sup._park_failures.get(att_id, 0) + 1
            sup._park_failures[att_id] = fails
            backoff = min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
            sup._suspended_next_probe[att_id] = ts + backoff
            log.debug("Submitted status probe deferred for %s: %s", task.id, exc)
            report.errors.append(f"probe:{task.id}:{exc}")
            return
        if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            if has_closeout:
                sup._store.reconcile_lost_submitted_closeout(
                    task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    now=ts,
                )
            else:
                sup._store.reconcile_lost_submitted_attachment(
                    task.id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    now=ts,
                )
            return
        state = status.state.lower()
        is_parked = task.parked_at is not None
        if is_parked and state != "stopped":
            # A parked submitted session was resumed directly through Bridge:
            # clear stale parked_at before admission so count_active_slots()
            # accounts for this live worker and an idle session can re-park.
            if not sup._store.clear_submitted_parked(
                task.id,
                expected_attempt=task.attempt,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                now=ts,
            ):
                sup._park_failures.pop(att_id, None)
                sup._suspended_next_probe.pop(att_id, None)
                return
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            is_parked = False
        if has_closeout:
            sup._park_failures.pop(att_id, None)
            # Capacity-gate a NEW closeout resume on a parked submitted task so
            # resuming it never exceeds max_concurrent; allow an already-persisted
            # closeout delivery (already counted in count_active_slots) to settle.
            if (
                is_parked
                and task.pending_closeout_delivery_key is None
                and sup._active_held_count() >= sup._max_concurrent
            ):
                return
            sup._deliver_closeout_only_inbox(
                task, att_id, bridge_session_id, ts=ts, report=report, bridge_status=status
            )
            return
        if state == "stopping":
            sup._suspended_next_probe[att_id] = ts + sup._park_retry_base_seconds
            return
        if state == "stopped":
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            if not is_parked:
                sup._store.mark_submitted_parked(task.id, expected_attempt=task.attempt, now=ts)
            return
        if state == "idle":
            queue_state = sup._has_pending_receiver_work(bridge_session_id, status)
            # Recheck current DB state AFTER both Bridge probes so a concurrent
            # evaluator rejection/resume or closeout is never force-parked.
            fresh = sup._store.get_task(task.id)
            fresh_att = sup._store.active_attachment(task.id)
            if (
                fresh is None
                or fresh.status is not TaskStatusV2.SUBMITTED
                or not fresh.require_verification
                or fresh.attempt != task.attempt
                or fresh_att is None
                or fresh_att.id != att_id
                or fresh_att.bridge_session_id != bridge_session_id
                or fresh.pending_closeout_delivery_key is not None
                or any(e.kind == "closeout" for e in sup._store.peek_unconsumed_inbox(task.id))
            ):
                return
            if queue_state is True:
                return
            if queue_state is None:
                fails = sup._park_failures.get(att_id, 0) + 1
                sup._park_failures[att_id] = fails
                backoff = min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
                sup._suspended_next_probe[att_id] = ts + backoff
                report.errors.append(f"probe:{task.id}:receiver_queue_unavailable")
                return
            park_fn = getattr(sup._bridge, "park_session", None)
            if callable(park_fn):
                try:
                    park_fn(
                        bridge_session_id,
                        dedup_key=park_dedup_key_for(task.id, bridge_session_id, task.attempt),
                    )
                    sup._store.mark_submitted_parked(
                        task.id, expected_attempt=task.attempt, now=ts
                    )
                    sup._park_failures.pop(att_id, None)
                    sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
                    report.parked_sessions.append(task.id)
                except Exception as exc:
                    fails = sup._park_failures.get(att_id, 0) + 1
                    sup._park_failures[att_id] = fails
                    backoff = min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
                    sup._suspended_next_probe[att_id] = ts + backoff
                    log.warning(
                        "Failed to park submitted session %s for %s (attempt %d, backoff %.1fs): %s",
                        bridge_session_id,
                        task.id,
                        fails,
                        backoff,
                        exc,
                    )
                    report.errors.append(f"park:{task.id}:{exc}")

    def _admit_parked_rejected_submissions(
        self,
        *,
        active_count: int,
        ts: float,
        report: CycleReport,
    ) -> int:
        """Resume capacity-gated rejected submissions (``started`` with ``parked_at IS NOT NULL``)."""
        sup = cast("SupervisorV2", self)
        submit_fn = getattr(sup._bridge, "submit_prompt", None)
        if not callable(submit_fn):
            return active_count
        tasks = sorted(
            sup._store.list_parked_started_tasks(
                repo=sup._repo,
                target=sup._scope_target,
                machine=sup._machine,
                labels=sup._labels,
                reject_labels=sup._reject_labels,
                allow_owner=sup._supervisor_id,
            ),
            key=lambda t: (0 if t.pending_launch_attempted else 1, t.updated_at, t.id),
        )
        for task in tasks:
            already_reserved = bool(task.pending_launch_attempted)
            if not already_reserved and active_count >= sup._max_concurrent:
                break
            if task.hold_reason is not None or not sup._can_admit_task(task):
                continue
            expired = task.lease_until is not None and task.lease_until <= ts
            if task.owner != sup._supervisor_id and not expired:
                continue
            if not already_reserved and not sup._governance_ready("pre-mutation:admit"):
                report.paused = True
                break
            att = sup._store.active_attachment(task.id)
            if att is None:
                continue
            if already_reserved:
                deadline_reason = (
                    sup._resume_deadline_reason(task, ts=ts)
                    if task.resume_started_at is not None
                    else None
                )
                exhausted = (
                    sup._max_attempts is not None and task.failure_count >= sup._max_attempts
                )
                if deadline_reason is not None or exhausted:
                    if sup._store.reclaim_timed_out_round(
                        task.id,
                        supervisor_id=sup._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        reason=deadline_reason or "resume_max_attempts",
                        max_attempts=sup._max_attempts,
                        now=ts,
                    ):
                        report.timed_out_rounds.append(task.id)
                    continue
                if task.not_before is not None and ts < task.not_before:
                    continue
            has_persisted = (
                task.pending_delivery_key is not None and task.pending_delivery_prompt is not None
            )
            pending_inbox = sup._store.peek_unconsumed_inbox(task.id)
            if not has_persisted and not pending_inbox:
                continue
            if has_persisted:
                assert task.pending_delivery_key is not None
                assert task.pending_delivery_prompt is not None
                steer_key = task.pending_delivery_key
                steer_text = task.pending_delivery_prompt
                steer_ids = task.pending_delivery_inbox_ids
            else:
                steer_text = sup._apply_cli_authority_flag(
                    format_inbox_prompt(pending_inbox, "")
                )
                steer_ids = tuple(entry.id for entry in pending_inbox)
                steer_key = f"dispatch-steer:{task.id}:{steer_ids[0]}-{steer_ids[-1]}"
            if not steer_key or not steer_text or ts < sup._steer_next_retry.get(steer_key, 0.0):
                continue
            eff_key = steer_key
            slot_reserved_now = already_reserved
            adopted = task
            try:
                status = sup._bridge.get_session_status(att.bridge_session_id)
                if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
                    if sup._store.reconcile_lost_attachment(
                        task.id,
                        supervisor_id=sup._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        detach_reason="session_gone",
                        note="bridge_session_gone",
                        now=ts,
                    ):
                        report.requeued_lost_sessions.append(task.id)
                    continue
                if sup._heartbeat or task.owner != sup._supervisor_id:
                    adopted = sup._store.adopt_or_renew_lease(
                        task.id,
                        sup._supervisor_id,
                        lease_seconds=sup._lease_seconds,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        expected_attachment_id=att.id,
                        now=ts,
                    )
                sup._require_idempotent_delivery_support()
                sup._require_resume_support(status.state)
                # Durably reserve the execution slot (pending_launch_attempted=1) and
                # recovery deadline start (resume_started_at) BEFORE resuming/delivering.
                persisted = sup._store.record_pending_delivery(
                    adopted.id,
                    sup._supervisor_id,
                    expected_attempt=adopted.attempt,
                    delivery_key=steer_key,
                    delivery_prompt=steer_text,
                    inbox_ids=steer_ids,
                    mark_launch_attempted=True,
                    now=ts,
                )
                adopted = persisted
                if not slot_reserved_now:
                    active_count += 1
                    slot_reserved_now = True
                eff_key = persisted.pending_delivery_key or steer_key
                eff_text = persisted.pending_delivery_prompt or steer_text
                effective_sid, returned_sid = sup._deliver_with_receipt_reconciliation(
                    att.bridge_session_id,
                    status.state.lower(),
                    eff_text,
                    delivery_key=eff_key,
                    caller_id=eff_key,
                )
                sup._store.complete_pending_delivery(
                    adopted.id,
                    sup._supervisor_id,
                    expected_attempt=adopted.attempt,
                    expected_delivery_key=eff_key,
                    expected_attachment_id=att.id,
                    next_bridge_session_id=returned_sid or effective_sid,
                    now=ts,
                )
                sup._steer_failures.pop(eff_key, None)
                sup._steer_next_retry.pop(eff_key, None)
                report.delivered_steers.append(adopted.id)
            except BridgeSessionResumePendingError as exc:
                log.info("Parked steer resume queued for %s (%s); deferring to next cycle", adopted.id, exc)
                if slot_reserved_now:
                    deadline_reason = (
                        sup._resume_deadline_reason(adopted, ts=ts)
                        if adopted.resume_started_at is not None
                        else None
                    )
                    if deadline_reason is not None and sup._store.reclaim_timed_out_round(
                        adopted.id,
                        supervisor_id=sup._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=adopted.attempt,
                        expected_owner=adopted.owner,
                        reason=deadline_reason,
                        max_attempts=sup._max_attempts,
                        now=ts,
                    ):
                        report.timed_out_rounds.append(adopted.id)
            except BridgeSessionNotFoundError:
                sup._steer_failures.pop(eff_key, None)
                sup._steer_next_retry.pop(eff_key, None)
                if sup._store.reconcile_lost_attachment(
                    adopted.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att.id,
                    expected_bridge_session_id=att.bridge_session_id,
                    expected_attempt=adopted.attempt,
                    expected_owner=adopted.owner,
                    detach_reason="session_gone",
                    note="bridge_session_gone",
                    now=ts,
                ):
                    report.requeued_lost_sessions.append(adopted.id)
            except BridgeDeliveryTerminalError as exc:
                sup._steer_failures.pop(eff_key, None)
                sup._steer_next_retry.pop(eff_key, None)
                report.errors.append(f"delivery_terminal:{adopted.id}:{exc}")
                sup._store.reclaim_timed_out_round(
                    adopted.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att.id,
                    expected_bridge_session_id=att.bridge_session_id,
                    expected_attempt=adopted.attempt,
                    expected_owner=adopted.owner,
                    reason="delivery_terminal_undelivered",
                    max_attempts=sup._max_attempts,
                    now=ts,
                )
            except LeaseOwnershipError:
                continue
            except Exception as exc:
                report.errors.append(f"steer:{adopted.id}:{exc}")
                if slot_reserved_now:
                    deadline_reason = (
                        sup._resume_deadline_reason(adopted, ts=ts)
                        if adopted.resume_started_at is not None
                        else None
                    )
                    exhausted = (
                        sup._max_attempts is not None
                        and (adopted.failure_count + 1) >= sup._max_attempts
                    )
                    if deadline_reason is not None or exhausted:
                        sup._steer_failures.pop(eff_key, None)
                        sup._steer_next_retry.pop(eff_key, None)
                        if sup._store.reclaim_timed_out_round(
                            adopted.id,
                            supervisor_id=sup._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=adopted.attempt,
                            expected_owner=adopted.owner,
                            reason=deadline_reason or "resume_max_attempts",
                            max_attempts=sup._max_attempts,
                            now=ts,
                        ):
                            report.timed_out_rounds.append(adopted.id)
                        continue
                    backoff = min(
                        300.0,
                        sup._steer_retry_base_seconds * (2 ** min(max(adopted.failure_count, 0), 5)),
                    )
                    sup._store.record_parked_delivery_failure(
                        adopted.id,
                        sup._supervisor_id,
                        expected_attempt=adopted.attempt,
                        retry_after=backoff,
                        now=ts,
                    )
                    sup._steer_next_retry[eff_key] = ts + backoff
                else:
                    fails = sup._steer_failures.get(eff_key, 0) + 1
                    sup._steer_failures[eff_key] = fails
                    backoff = min(300.0, sup._steer_retry_base_seconds * (2 ** min(fails - 1, 5)))
                    sup._steer_next_retry[eff_key] = ts + backoff
        return active_count

    def _reconcile_unattached_submitted_and_launches(
        self,
        *,
        ts: float,
        report: CycleReport,
    ) -> None:
        """Reconcile unattached obsolete submissions and timed-out/exhausted pending launches."""
        sup = cast("SupervisorV2", self)
        for obs_sub in sup._store.list_unattached_obsolete_submitted(
            repo=sup._repo,
            target=sup._scope_target,
            machine=sup._machine,
            labels=sup._labels,
            reject_labels=sup._reject_labels,
            allow_owner=sup._supervisor_id,
        ):
            sup._store.reconcile_lost_submitted_closeout(
                obs_sub.id, supervisor_id=sup._supervisor_id, now=ts
            )
        for pending_task in sup._store.list_pending_unattached_launches(
            repo=sup._repo,
            target=sup._scope_target,
            machine=sup._machine,
            labels=sup._labels,
            reject_labels=sup._reject_labels,
            allow_owner=sup._supervisor_id,
            supervisor_id=sup._supervisor_id,
            now=ts,
        ):
            deadline_reason = sup._resume_deadline_reason(pending_task, ts=ts)
            exhausted = (
                sup._max_attempts is not None and pending_task.failure_count >= sup._max_attempts
            )
            if deadline_reason is not None or exhausted:
                reclaimed = sup._store.reclaim_timed_out_unattached_launch(
                    pending_task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attempt=pending_task.attempt,
                    reason=deadline_reason or "launch_max_attempts",
                    max_attempts=sup._max_attempts,
                    now=ts,
                )
                if reclaimed:
                    report.timed_out_rounds.append(pending_task.id)

    def _maybe_nudge_idle_worker(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        status: BridgeSessionStatus,
        ts: float,
        report: CycleReport,
    ) -> None:
        """Apply bounded idle-confirm nudges to non-exempt unfinished workers before reclaiming."""
        sup = cast("SupervisorV2", self)
        if task.hold_reason is not None or sup._is_paused() or not sup._can_admit_task(task):
            return
        if not callable(getattr(sup._bridge, "submit_prompt", None)):
            return
        anchor = max(task.round_started_at or 0.0, sup._idle_nudge_last.get(task.id, 0.0))
        if (ts - anchor) < sup._idle_nudge_cooldown_seconds:
            return
        if sup._has_pending_receiver_work(bridge_session_id, status) is not False:
            return
        if not sup._governance_ready("pre-mutation:idle-nudge"):
            return
        key = (task.id, task.attempt)
        sent = sup._idle_nudge_counts.get(key, 0)
        if sent >= sup._max_idle_nudges:
            reclaimed = sup._store.reclaim_timed_out_round(
                task.id,
                supervisor_id=sup._supervisor_id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                expected_attempt=task.attempt,
                expected_owner=task.owner,
                reason="idle_unresponsive",
                max_attempts=sup._max_attempts,
                now=ts,
            )
            if reclaimed:
                sup._idle_nudge_counts.pop(key, None)
                sup._idle_nudge_last.pop(task.id, None)
                report.timed_out_rounds.append(task.id)
            return
        from ..idle_confirm import idle_confirm_message

        nudge_num = sent + 1
        nudge_key = f"dispatch-idle-nudge:{task.id}:{task.attempt}:{nudge_num}"
        nudge_text = sup._apply_cli_authority_flag(
            idle_confirm_message({"id": task.id, "owner": task.owner, "title": task.title})
        )
        try:
            sup._require_idempotent_delivery_support()
            sup._require_resume_support(status.state)
            effective_sid, returned_sid = sup._deliver_with_receipt_reconciliation(
                bridge_session_id,
                status.state.lower(),
                nudge_text,
                delivery_key=nudge_key,
                caller_id=nudge_key,
            )
            next_sid = returned_sid or effective_sid
            if next_sid and next_sid != bridge_session_id:
                sup._store.update_attachment_session_id(
                    task.id,
                    sup._supervisor_id,
                    expected_attempt=task.attempt,
                    expected_attachment_id=att_id,
                    next_bridge_session_id=next_sid,
                    now=ts,
                )
            sup._idle_nudge_counts[key] = nudge_num
            sup._idle_nudge_last[task.id] = ts
            report.delivered_steers.append(task.id)
        except BridgeSessionNotFoundError:
            if sup._store.reconcile_lost_attachment(
                task.id,
                supervisor_id=sup._supervisor_id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                expected_attempt=task.attempt,
                expected_owner=task.owner,
                detach_reason="session_gone",
                note="bridge_session_gone",
                now=ts,
            ):
                report.requeued_lost_sessions.append(task.id)
        except BridgeDeliveryTerminalError as exc:
            report.errors.append(f"idle_nudge_terminal:{task.id}:{exc}")
            sup._store.reclaim_timed_out_round(
                task.id,
                supervisor_id=sup._supervisor_id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                expected_attempt=task.attempt,
                expected_owner=task.owner,
                reason="delivery_terminal_undelivered",
                max_attempts=sup._max_attempts,
                now=ts,
            )
        except Exception as exc:
            # Apply cooldown on failed idle-nudge attempts without incrementing the
            # successful nudge count so persistent Bridge failures back off cleanly.
            sup._idle_nudge_last[task.id] = ts
            report.errors.append(f"idle_nudge:{task.id}:{exc}")

    def _handle_launch_failure(
        self,
        claimed: TaskRecordV2,
        exc: Exception,
        *,
        dedup_key: str,
        exec_project: str | None,
        freshly_allocated_wt: str | None,
        workspace_attempted: bool,
        launch_attempted: bool,
        consumes_new_slot: bool,
        ts: float,
        report: CycleReport,
    ) -> bool:
        """Reconcile a failed keyed launch (reclaim on exhaustion/deadline or yield with backoff).

        Returns ``True`` when the failed launch still holds an active execution slot.
        """
        sup = cast("SupervisorV2", self)
        log.warning("Keyed dispatch failed for task %s: %s", claimed.id, exc)
        report.errors.append(f"dispatch:{claimed.id}:{exc}")
        if freshly_allocated_wt is not None:
            sup._store.enqueue_unadopted_workspace_cleanup(
                freshly_allocated_wt,
                task_id=claimed.id,
                repo=exec_project or claimed.repo,
                target=claimed.target or sup._target,
                now=ts,
            )
        pre_admission = isinstance(exc, BridgePreAdmissionError)
        uncertain_remote = bool(claimed.pending_launch_attempted) or (
            launch_attempted and not pre_admission
        )
        deadline_reason = sup._resume_deadline_reason(claimed, ts=ts)
        exhausted = (
            sup._max_attempts is not None
            and (claimed.failure_count + 1) >= sup._max_attempts
        )
        launched = launch_attempted or bool(claimed.pending_launch_attempted)
        workspace_terminal = isinstance(exc, WorkspaceCreationTerminalError) and not launched
        if (
            workspace_terminal
            or (launched and (deadline_reason is not None or exhausted))
            or (not launched and exhausted and not isinstance(exc, BridgeAdapterError))
        ):
            ws_key_cleanup = (
                not workspace_terminal
                and sup._workspaces is not None
                and (
                    workspace_attempted
                    or bool(claimed.pending_launch_attempted)
                    or dedup_key != session_dedup_key_for(claimed)
                )
            )
            reclaimed = sup._store.reclaim_timed_out_unattached_launch(
                claimed.id,
                supervisor_id=sup._supervisor_id,
                expected_attempt=claimed.attempt,
                reason=(
                    "workspace_creation_terminal"
                    if workspace_terminal
                    else (deadline_reason or "launch_max_attempts")
                ),
                max_attempts=sup._max_attempts,
                enqueue_session_cleanup=uncertain_remote,
                enqueue_workspace_key_cleanup=ws_key_cleanup,
                now=ts,
            )
            if reclaimed:
                report.timed_out_rounds.append(claimed.id)
                return bool(uncertain_remote and consumes_new_slot)
            return False
        backoff = min(300.0, 15.0 * (2 ** min(max(claimed.failure_count, 0), 5)))
        preserve_key = (
            uncertain_remote or workspace_attempted or bool(claimed.pending_worktree_id)
        )
        yielded = sup._store.yield_claimed_attempt(
            claimed.id,
            sup._supervisor_id,
            expected_attempt=claimed.attempt,
            note=f"dispatch_error:{type(exc).__name__}",
            retry_after=backoff,
            preserve_pending=preserve_key,
            launch_attempted=uncertain_remote,
            clear_launch_attempted=pre_admission and not uncertain_remote,
            count_failure=True,
            now=ts,
        )
        return bool(yielded and uncertain_remote and consumes_new_slot)

    def _prepare_launch_request_form(
        self,
        claimed: TaskRecordV2,
        *,
        worktree_id: str | None,
        exec_repo: str,
        eff_target: str | None,
        launch_attempted: bool,
        ensure_params: Mapping[str, inspect.Parameter],
        ensure_kwargs: dict[str, Any],
    ) -> str | None:
        """Negotiate Bridge capabilities and select/preserve the creation request form."""
        sup = cast("SupervisorV2", self)
        target_dir_override: str | None = None
        if worktree_id is None and "target_dir" in ensure_params:
            raw_dir = claimed.payload.get("target_dir") if isinstance(claimed.payload, dict) else None
            if isinstance(raw_dir, str) and raw_dir.strip():
                target_dir_override = raw_dir.strip()
                ensure_kwargs["target_dir"] = target_dir_override
        persisted_wt_dir = (
            claimed.pending_launch_worktree_dir.strip()
            if (
                launch_attempted
                and worktree_id is not None
                and isinstance(claimed.pending_launch_worktree_dir, str)
                and claimed.pending_launch_worktree_dir.strip()
            )
            else None
        )
        is_remote = bool(eff_target and eff_target != "local")
        check_ws = getattr(sup._bridge, "require_workspace_creation_support", None)
        if callable(check_ws):
            check_ws(
                require_directory_creation=bool(target_dir_override or persisted_wt_dir),
                remote_target=is_remote if target_dir_override else False,
                replay_only=launch_attempted,
                target=eff_target,
                worktree_id=worktree_id,
                task_id=claimed.id,
            )
        elif target_dir_override is not None:
            check_dir = getattr(sup._bridge, "require_directory_creation_support", None)
            if callable(check_dir):
                check_params = inspect.signature(check_dir).parameters
                check_kw: dict[str, Any] = {}
                if "replay_only" in check_params:
                    check_kw["replay_only"] = launch_attempted
                if "remote_target" in check_params:
                    check_kw["remote_target"] = is_remote
                check_dir(**check_kw)
        launch_worktree_dir: str | None = None
        if worktree_id is not None:
            if launch_attempted:
                if persisted_wt_dir is not None:
                    launch_worktree_dir = persisted_wt_dir
                    if "worktree_dir" in ensure_params:
                        ensure_kwargs["worktree_dir"] = persisted_wt_dir
                else:
                    launch_worktree_dir = ""
            else:
                supports_wt_dir = getattr(
                    sup._bridge, "supports_worktree_directory_creation", None
                )
                if callable(supports_wt_dir):
                    wt_params = inspect.signature(supports_wt_dir).parameters
                    wt_kw: dict[str, Any] = {}
                    if "target" in wt_params:
                        wt_kw["target"] = eff_target
                    if "project" in wt_params:
                        wt_kw["project"] = ensure_kwargs.get("project")
                    can_use_wt_dir = bool(supports_wt_dir(**wt_kw))
                else:
                    can_use_wt_dir = True
                if (
                    can_use_wt_dir
                    and "worktree_dir" in ensure_params
                    and sup._workspaces is not None
                ):
                    resolve_wt_path = getattr(sup._workspaces, "resolve_workspace_path", None)
                    raw_wt_path = (
                        resolve_wt_path(worktree_id, repo=exec_repo)
                        if callable(resolve_wt_path)
                        else None
                    )
                    if isinstance(raw_wt_path, str) and raw_wt_path.strip():
                        launch_worktree_dir = raw_wt_path.strip()
                        ensure_kwargs["worktree_dir"] = launch_worktree_dir
                        if "require_worktree_dir" in ensure_params:
                            ensure_kwargs["require_worktree_dir"] = True
                    else:
                        launch_worktree_dir = ""
                else:
                    launch_worktree_dir = ""
        if (
            (target_dir_override is not None or ensure_kwargs.get("worktree_dir"))
            and launch_attempted
            and "replay_only" in ensure_params
        ):
            ensure_kwargs["replay_only"] = True
        return launch_worktree_dir

