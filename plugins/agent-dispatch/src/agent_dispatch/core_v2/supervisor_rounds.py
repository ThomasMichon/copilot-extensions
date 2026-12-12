"""Multi-round delivery, suspension parking, resume, and receiver-queue helpers for ``SupervisorV2``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import inspect
import logging
import re
from typing import TYPE_CHECKING, Any, cast

from .models import (
    BridgeAdapterError,
    BridgeDeliveryTerminalError,
    BridgeSessionNotFoundError,
)
from .store import (
    LeaseOwnershipError,
    TaskRecordV2,
    TaskStatusV2,
)
from .supervisor_types import (
    BridgeSessionRef,
    BridgeSessionStatus,
    CycleReport,
    bridge_supports_idempotent_delivery,
    format_inbox_prompt,
    park_dedup_key_for,
    stop_dedup_key_for,
)

if TYPE_CHECKING:
    from .supervisor import SupervisorV2

log = logging.getLogger("agent-dispatch.core-v2.supervisor")

_LIVE_SESSION_STATES = frozenset({"created", "starting", "idle", "running", "disconnected"})
_NEEDS_RESUME_STATES = frozenset({"stopped", "disconnected"})
_TERMINAL_BRIDGE_STATES = frozenset({"ended", "failed"})
_TERMINAL_DELIVERY_STATES = frozenset({"removed", "target_changed"})
_BARE_CLI_CMD_RE = re.compile(r"`agent-dispatch\s+(?!--(?:local|shared|url)\b)")


class _SupervisorRoundsMixin:
    """Multi-round parking, resume, idempotent delivery, and receiver-queue inspection helpers."""

    def set_governance_recheck_fn(
        self,
        fn: Callable[[str], dict[str, Any]] | None,
    ) -> None:
        """Override the loop-governance recheck callback (tests)."""
        sup = cast("SupervisorV2", self)
        if sup._governance is not None:
            sup._governance.set_recheck_fn(fn)

    def _governance_ready(self, checkpoint: str) -> bool:
        sup = cast("SupervisorV2", self)
        if sup._governance is None:
            return True
        decision = sup._governance.recheck(checkpoint)
        if decision is not None and decision.get("status") != "ready":
            log.warning(
                "core_v2 supervisor backing off at %s: %s (%s)",
                decision.get("checkpoint", checkpoint),
                decision.get("reason"),
                decision.get("status"),
            )
            return False
        return True

    def _apply_cli_authority_flag(self, prompt: str) -> str:
        sup = cast("SupervisorV2", self)
        flag = sup._cli_authority_flag
        if not flag:
            return prompt
        return _BARE_CLI_CMD_RE.sub(f"`agent-dispatch {flag} ", prompt)

    def _drain_deferred_cleanups(self, *, ts: float, report: CycleReport) -> None:
        """Drain deferred session-teardown obligations first, then workspace cleanups."""
        sup = cast("SupervisorV2", self)
        stop_key_params = inspect.signature(sup._bridge.stop_session_by_dedup_key).parameters
        for pending_dk, tid, known_sid in sup._store.list_session_cleanups(
            repo=sup._repo, target=sup._scope_target, machine=sup._machine, labels=sup._labels
        ):
            try:
                if known_sid is not None:
                    sup._bridge.stop_session(
                        known_sid,
                        dedup_key=stop_dedup_key_for(tid, known_sid),
                    )
                    sup._store.complete_session_cleanup(pending_dk)
                else:
                    stop_kwargs: dict[str, Any] = {}
                    req_data = sup._store.get_session_cleanup_request(pending_dk)
                    if "creation_request" in stop_key_params and req_data is not None:
                        stop_kwargs["creation_request"] = req_data
                    if "project" in stop_key_params and sup._workspaces is not None:
                        resolve_fn = getattr(sup._workspaces, "resolve_project", None)
                        req_repo = (
                            str(req_data["repo"])
                            if isinstance(req_data, dict) and req_data.get("repo")
                            else sup._repo
                        )
                        if callable(resolve_fn) and req_repo:
                            stop_kwargs["project"] = str(resolve_fn(req_repo))
                    if "allow_settled_absent" in stop_key_params and isinstance(req_data, dict):
                        created_at = float(req_data.get("_created_at") or 0.0)
                        misses = sup._uncertain_cleanup_misses.get(pending_dk, 0)
                        if (
                            misses >= 1
                            and (ts - created_at) >= sup._uncertain_cleanup_settle_seconds
                        ):
                            stop_kwargs["allow_settled_absent"] = True
                    if sup._bridge.stop_session_by_dedup_key(
                        pending_dk,
                        stop_dedup_key=stop_dedup_key_for(tid, pending_dk),
                        **stop_kwargs,
                    ):
                        sup._uncertain_cleanup_misses.pop(pending_dk, None)
                        sup._store.complete_session_cleanup(pending_dk)
                    else:
                        sup._uncertain_cleanup_misses[pending_dk] = (
                            sup._uncertain_cleanup_misses.get(pending_dk, 0) + 1
                        )
            except Exception as exc:
                log.warning("Deferred session teardown failed for %s: %s", pending_dk, exc)
                report.errors.append(f"session_cleanup:{tid}:{exc}")

        if sup._workspaces is not None:
            for wt_id, tid, cleanup_repo in sup._store.list_workspace_cleanups_with_repo(
                repo=sup._repo, target=sup._scope_target, machine=sup._machine, labels=sup._labels
            ):
                try:
                    if sup._release_workspace_scoped(wt_id, task_id=tid, repo=cleanup_repo):
                        sup._store.complete_workspace_cleanup(wt_id)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred workspace release failed for %s: %s", wt_id, exc)
                    report.errors.append(f"workspace_cleanup:{tid}:{exc}")
            for ws_dk, tid, cleanup_repo in sup._store.list_workspace_key_cleanups_with_repo(
                repo=sup._repo, target=sup._scope_target, machine=sup._machine, labels=sup._labels
            ):
                try:
                    if sup._release_workspace_by_key_scoped(ws_dk, task_id=tid, repo=cleanup_repo):
                        sup._store.complete_workspace_key_cleanup(ws_dk)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred keyed workspace release failed for %s: %s", ws_dk, exc)
                    report.errors.append(f"workspace_key_cleanup:{tid}:{exc}")

    def _require_idempotent_delivery_support(self) -> None:
        """Fail closed before resuming or marking delivery if receiver-side deduplication is unavailable."""
        sup = cast("SupervisorV2", self)
        if not bridge_supports_idempotent_delivery(sup._bridge):
            raise BridgeAdapterError(
                "bridge client submit_prompt does not accept idempotency_key; "
                "refusing non-idempotent multi-round delivery"
            )
        check_mm = getattr(sup._bridge, "require_managed_messages_support", None)
        if callable(check_mm):
            check_mm()

    def _require_resume_support(self, bridge_state: str) -> None:
        """Fail closed before recording delivery if a stopped/disconnected session cannot be resumed."""
        sup = cast("SupervisorV2", self)
        state = bridge_state.lower()
        if state in _NEEDS_RESUME_STATES and not callable(
            getattr(sup._bridge, "resume_session", None)
        ):
            raise BridgeAdapterError(
                f"bridge client lacks resume_session; cannot recover {state!r} session"
            )

    def _ensure_live_transport_for_delivery(
        self,
        bridge_session_id: str,
        bridge_state: str,
    ) -> str:
        """Ensure the Bridge session's underlying client transport is connected before prompt delivery.

        Bridge can report ``idle`` while the client transport is disconnected; managed
        messages queue input without restarting a disconnected client. For ``stopped`` or
        ``disconnected`` sessions, ``resume_session`` must succeed unconditionally. For
        ``idle`` sessions, call ``resume_session(..., allow_already_active=True)`` when
        supported so disconnected-idle clients are recovered while already-connected
        clients proceed cleanly.
        """
        sup = cast("SupervisorV2", self)
        state = bridge_state.lower()
        if state not in _NEEDS_RESUME_STATES and state != "idle":
            return bridge_session_id
        self._require_resume_support(state)
        resume_fn = getattr(sup._bridge, "resume_session", None)
        if not callable(resume_fn):
            return bridge_session_id
        resumed: Any
        if state == "idle":
            params: Mapping[str, inspect.Parameter] = {}
            try:
                params = inspect.signature(resume_fn).parameters
            except (TypeError, ValueError):
                pass
            if "allow_already_active" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                resumed = resume_fn(bridge_session_id, allow_already_active=True)
            else:
                resumed = resume_fn(bridge_session_id)
        else:
            resumed = resume_fn(bridge_session_id)
        if isinstance(resumed, BridgeSessionRef) and resumed.session_id:
            return resumed.session_id
        return bridge_session_id

    def _submit_idempotent_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        delivery_key: str,
        caller_id: str,
    ) -> str | None:
        """Deliver a prompt with mandatory receiver-side deduplication; return effective session_id."""
        sup = cast("SupervisorV2", self)
        self._require_idempotent_delivery_support()
        submit_fn = getattr(sup._bridge, "submit_prompt")
        res = submit_fn(
            bridge_session_id,
            prompt,
            queue=True,
            caller_id=caller_id,
            idempotency_key=delivery_key,
        )
        if isinstance(res, dict):
            delivery_state = str(res.get("delivery_state") or "").lower()
            if delivery_state in _TERMINAL_DELIVERY_STATES:
                raise BridgeDeliveryTerminalError(
                    f"message {delivery_key!r} on {bridge_session_id!r} ended in "
                    f"terminal-undelivered state {delivery_state!r}"
                )
            raw_sid = res.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                return raw_sid.strip()
        return None

    def _has_pending_receiver_work(
        self,
        bridge_session_id: str,
        status: BridgeSessionStatus,
    ) -> bool | None:
        """Return ``True`` if Bridge has queued prompts, ``False`` if confirmed empty, ``None`` if unknown."""
        sup = cast("SupervisorV2", self)
        if status.pending_queue_count is not None and status.pending_queue_count > 0:
            return True
        check_fn = getattr(sup._bridge, "has_pending_receiver_work", None)
        if callable(check_fn):
            try:
                return bool(check_fn(bridge_session_id))
            except Exception as exc:
                log.debug("Receiver queue check deferred for %s: %s", bridge_session_id, exc)
                return None
        if status.pending_queue_count == 0:
            return False
        return None

    def _reconcile_suspended_attachment(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> None:
        sup = cast("SupervisorV2", self)
        if task.parked_at is not None:
            next_probe = sup._suspended_next_probe.get(
                att_id, task.parked_at + sup._suspended_probe_interval_seconds
            )
            if ts < next_probe:
                return
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
        else:
            next_retry = sup._suspended_next_probe.get(att_id, 0.0)
            if ts < next_retry:
                return

        try:
            status = sup._bridge.get_session_status(bridge_session_id)
        except Exception as exc:
            fails = sup._park_failures.get(att_id, 0) + 1
            sup._park_failures[att_id] = fails
            backoff = min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
            sup._suspended_next_probe[att_id] = ts + backoff
            log.debug("Suspended status probe deferred for %s: %s", task.id, exc)
            report.errors.append(f"probe:{task.id}:{exc}")
            return
        if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            sup._store.reconcile_lost_suspended_attachment(
                task.id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                now=ts,
            )
            return
        if status.state.lower() == "stopped":
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            if task.parked_at is None:
                sup._store.mark_suspended_parked(
                    task.id, expected_attempt=task.attempt, now=ts
                )
            return
        if status.state.lower() in _LIVE_SESSION_STATES:
            # Probe receiver queue BEFORE rechecking local suspension state so a
            # wake/resume racing either remote HTTP call is never force-parked.
            queue_state = self._has_pending_receiver_work(bridge_session_id, status)
            fresh = sup._store.get_task(task.id)
            fresh_att = sup._store.active_attachment(task.id)
            if (
                fresh is None
                or fresh.status is not TaskStatusV2.SUSPENDED
                or fresh.attempt != task.attempt
                or fresh_att is None
                or fresh_att.id != att_id
                or fresh_att.bridge_session_id != bridge_session_id
                or sup._store.peek_unconsumed_inbox(task.id)
            ):
                return
            if queue_state is True:
                if sup._store.restore_suspended_to_started(
                    task.id,
                    sup._supervisor_id,
                    expected_attempt=task.attempt,
                    lease_seconds=sup._lease_seconds,
                    now=ts,
                ):
                    sup._park_failures.pop(att_id, None)
                    sup._suspended_next_probe.pop(att_id, None)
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
                    sup._store.mark_suspended_parked(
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
                        "Failed to park suspended session %s for %s (attempt %d, backoff %.1fs): %s",
                        bridge_session_id,
                        task.id,
                        fails,
                        backoff,
                        exc,
                    )
                    report.errors.append(f"park:{task.id}:{exc}")

    def _resume_deadline_reason(self, task: TaskRecordV2, *, ts: float) -> str | None:
        sup = cast("SupervisorV2", self)
        anchor = (
            task.resume_started_at
            if task.resume_started_at is not None
            else (task.claimed_at if task.claimed_at is not None else task.created_at)
        )
        elapsed = ts - anchor
        if sup._pickup_timeout_seconds is not None and elapsed >= sup._pickup_timeout_seconds:
            return "pickup_timeout"
        if sup._review_timeout_seconds is not None and elapsed >= sup._review_timeout_seconds:
            return "review_timeout"
        return None

    def _resume_claimed_attachment(
        self,
        claimed: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> tuple[bool, bool]:
        """Resume a woken task on its existing Bridge session without creating a second session/worktree.

        Returns ``(resumed_ok, holds_slot)``. ``holds_slot`` is ``True`` both on success
        and when a transient failure leaves an uncertain resumed/delivered round in flight.
        """
        sup = cast("SupervisorV2", self)
        delivery_attempted = bool(claimed.pending_launch_attempted and claimed.pending_delivery_key)
        try:
            cur_status = sup._bridge.get_session_status(bridge_session_id)
            if cur_status is None or cur_status.state.lower() in _TERMINAL_BRIDGE_STATES:
                sup._store.detach_lost_resume_attachment(
                    claimed.id,
                    sup._supervisor_id,
                    expected_attempt=claimed.attempt,
                    expected_attachment_id=att_id,
                    retry_after=0.0,
                    now=ts,
                )
                return False, False
            # Verify receiver-side deduplication and recovery support BEFORE marking the
            # attempt or resuming the parked child so unsupported peers never launch a child.
            self._require_idempotent_delivery_support()
            self._require_resume_support(cur_status.state)
            if claimed.pending_delivery_key is not None and claimed.pending_delivery_prompt is not None:
                delivery_key = claimed.pending_delivery_key
                wake_prompt = claimed.pending_delivery_prompt
                delivery_inbox_ids = claimed.pending_delivery_inbox_ids
            else:
                pending_inbox = sup._store.peek_unconsumed_inbox(claimed.id)
                wake_prompt = self._apply_cli_authority_flag(
                    format_inbox_prompt(pending_inbox, claimed.prompt)
                )
                delivery_inbox_ids = tuple(entry.id for entry in pending_inbox)
                inbox_sig = (
                    f"{delivery_inbox_ids[0]}-{delivery_inbox_ids[-1]}"
                    if delivery_inbox_ids
                    else f"attempt-{claimed.attempt}"
                )
                delivery_key = f"dispatch-resume:{claimed.id}:{inbox_sig}"
            persisted = sup._store.record_pending_delivery(
                claimed.id,
                sup._supervisor_id,
                expected_attempt=claimed.attempt,
                delivery_key=delivery_key,
                delivery_prompt=wake_prompt,
                inbox_ids=delivery_inbox_ids,
                mark_launch_attempted=True,
                now=ts,
            )
            delivery_attempted = True
            delivery_key = persisted.pending_delivery_key or delivery_key
            wake_prompt = persisted.pending_delivery_prompt or wake_prompt
            delivery_inbox_ids = persisted.pending_delivery_inbox_ids

            effective_sid = self._ensure_live_transport_for_delivery(
                bridge_session_id, cur_status.state
            )
            returned_sid = self._submit_idempotent_prompt(
                effective_sid,
                wake_prompt,
                delivery_key=delivery_key,
                caller_id=delivery_key,
            )
            sup._store.start_resumed_task(
                claimed.id,
                sup._supervisor_id,
                expected_attempt=claimed.attempt,
                expected_attachment_id=att_id,
                consumed_inbox_ids=delivery_inbox_ids,
                next_bridge_session_id=returned_sid or effective_sid,
                now=ts,
            )
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            report.dispatched.append(claimed.id)
            report.resumed_tasks.append(claimed.id)
            return True, True
        except BridgeSessionNotFoundError:
            sup._store.detach_lost_resume_attachment(
                claimed.id,
                sup._supervisor_id,
                expected_attempt=claimed.attempt,
                expected_attachment_id=att_id,
                retry_after=0.0,
                now=ts,
            )
            return False, False
        except BridgeDeliveryTerminalError as exc:
            log.warning("Terminal undelivered receipt on resume for %s: %s", claimed.id, exc)
            report.errors.append(f"delivery_terminal:{claimed.id}:{exc}")
            sup._store.reclaim_timed_out_round(
                claimed.id,
                supervisor_id=sup._supervisor_id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                expected_attempt=claimed.attempt,
                expected_owner=sup._supervisor_id,
                reason="delivery_terminal_undelivered",
                max_attempts=sup._max_attempts,
                now=ts,
            )
            return False, True
        except LeaseOwnershipError as exc:
            log.warning("Delayed resume rejected after takeover for %s: %s", claimed.id, exc)
            report.errors.append(f"stale_launch:{claimed.id}:{exc}")
            return False, False
        except Exception as exc:
            log.warning("Resume failed for task %s on %s: %s", claimed.id, bridge_session_id, exc)
            report.errors.append(f"resume:{claimed.id}:{exc}")
            deadline_reason = self._resume_deadline_reason(claimed, ts=ts)
            exhausted = (
                sup._max_attempts is not None and (claimed.failure_count + 1) >= sup._max_attempts
            )
            if deadline_reason is not None or (delivery_attempted and exhausted):
                reclaimed = sup._store.reclaim_timed_out_round(
                    claimed.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    expected_attempt=claimed.attempt,
                    expected_owner=sup._supervisor_id,
                    reason=deadline_reason or "resume_max_attempts",
                    max_attempts=sup._max_attempts,
                    now=ts,
                )
                if reclaimed:
                    report.timed_out_rounds.append(claimed.id)
                return False, bool(reclaimed)
            backoff = min(300.0, 15.0 * (2 ** min(max(claimed.failure_count, 0), 5)))
            yielded = sup._store.yield_claimed_attempt(
                claimed.id,
                sup._supervisor_id,
                expected_attempt=claimed.attempt,
                note=f"resume_error:{type(exc).__name__}",
                retry_after=backoff,
                preserve_pending=delivery_attempted,
                launch_attempted=delivery_attempted,
                count_failure=True,
                now=ts,
            )
            return False, bool(yielded and delivery_attempted)

    def _deliver_closeout_only_inbox(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
        bridge_status: BridgeSessionStatus | None = None,
    ) -> bool:
        """Deliver ONLY ``kind='closeout'`` inbox entries via isolated ``pending_closeout_delivery_*`` state.

        Never touches, overwrites, or replays an ordinary ``pending_delivery_key`` steer, and
        never consumes non-closeout inbox entries. Returns ``True`` when a closeout was delivered.
        """
        sup = cast("SupervisorV2", self)
        if task.hold_reason is not None:
            return False
        if not self._governance_ready("pre-mutation:closeout-deliver"):
            return False
        submit_fn = getattr(sup._bridge, "submit_prompt", None)
        if not callable(submit_fn):
            return False
        has_persisted_closeout = (
            task.pending_closeout_delivery_key is not None
            and task.pending_closeout_delivery_prompt is not None
        )
        pending_closeout = [
            entry
            for entry in sup._store.peek_unconsumed_inbox(task.id)
            if entry.kind == "closeout"
        ]
        if not has_persisted_closeout and not pending_closeout:
            return False
        if has_persisted_closeout:
            assert task.pending_closeout_delivery_key is not None
            assert task.pending_closeout_delivery_prompt is not None
            closeout_key = task.pending_closeout_delivery_key
            closeout_text = task.pending_closeout_delivery_prompt
            closeout_ids = task.pending_closeout_delivery_inbox_ids
        else:
            closeout_text = self._apply_cli_authority_flag(
                format_inbox_prompt(pending_closeout, "")
            )
            closeout_ids = tuple(entry.id for entry in pending_closeout)
            closeout_key = f"dispatch-closeout:{task.id}:{closeout_ids[0]}-{closeout_ids[-1]}"
        if not closeout_key or not closeout_text:
            return False
        if ts < sup._steer_next_retry.get(closeout_key, 0.0):
            return False
        eff_key = closeout_key
        try:
            status = (
                bridge_status
                if bridge_status is not None
                else sup._bridge.get_session_status(bridge_session_id)
            )
            if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
                return False
            self._require_idempotent_delivery_support()
            self._require_resume_support(status.state)
            persisted = sup._store.record_pending_closeout_delivery(
                task.id,
                sup._supervisor_id,
                expected_attempt=task.attempt,
                delivery_key=closeout_key,
                delivery_prompt=closeout_text,
                inbox_ids=closeout_ids,
                expected_attachment_id=att_id,
                now=ts,
            )
            eff_key = persisted.pending_closeout_delivery_key or closeout_key
            eff_text = persisted.pending_closeout_delivery_prompt or closeout_text
            effective_sid = self._ensure_live_transport_for_delivery(
                bridge_session_id, status.state
            )
            returned_sid = self._submit_idempotent_prompt(
                effective_sid,
                eff_text,
                delivery_key=eff_key,
                caller_id=eff_key,
            )
            sup._store.complete_pending_closeout_delivery(
                task.id,
                sup._supervisor_id,
                expected_attempt=task.attempt,
                expected_delivery_key=eff_key,
                expected_attachment_id=att_id,
                next_bridge_session_id=returned_sid or effective_sid,
                now=ts,
            )
            sup._steer_failures.pop(eff_key, None)
            sup._steer_next_retry.pop(eff_key, None)
            report.delivered_steers.append(task.id)
            return True
        except BridgeSessionNotFoundError:
            sup._steer_failures.pop(eff_key, None)
            sup._steer_next_retry.pop(eff_key, None)
            if task.status is TaskStatusV2.SUBMITTED and task.require_verification:
                sup._store.reconcile_lost_submitted_closeout(
                    task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    now=ts,
                )
            return False
        except LeaseOwnershipError:
            return False
        except Exception as exc:
            fails = sup._steer_failures.get(eff_key, 0) + 1
            sup._steer_failures[eff_key] = fails
            backoff = min(300.0, sup._steer_retry_base_seconds * (2 ** min(fails - 1, 5)))
            sup._steer_next_retry[eff_key] = ts + backoff
            log.warning(
                "Closeout-only delivery failed for %s (attempt %d, backoff %.1fs): %s",
                task.id,
                fails,
                backoff,
                exc,
            )
            report.errors.append(f"closeout:{task.id}:{exc}")
            return False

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
        if not has_closeout:
            if task.parked_at is not None:
                next_probe = sup._suspended_next_probe.get(
                    att_id, task.parked_at + sup._suspended_probe_interval_seconds
                )
                if ts < next_probe:
                    return
                sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            else:
                if ts < sup._suspended_next_probe.get(att_id, 0.0):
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
        if has_closeout:
            self._deliver_closeout_only_inbox(
                task, att_id, bridge_session_id, ts=ts, report=report, bridge_status=status
            )
            return
        state = status.state.lower()
        if state == "stopped":
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            if task.parked_at is None:
                sup._store.mark_submitted_parked(task.id, expected_attempt=task.attempt, now=ts)
            return
        if state in _LIVE_SESSION_STATES and task.parked_at is None:
            queue_state = self._has_pending_receiver_work(bridge_session_id, status)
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
            if not already_reserved and not self._governance_ready("pre-mutation:admit"):
                report.paused = True
                break
            att = sup._store.active_attachment(task.id)
            if att is None:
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
                steer_text = self._apply_cli_authority_flag(
                    format_inbox_prompt(pending_inbox, "")
                )
                steer_ids = tuple(entry.id for entry in pending_inbox)
                steer_key = f"dispatch-steer:{task.id}:{steer_ids[0]}-{steer_ids[-1]}"
            if not steer_key or not steer_text or ts < sup._steer_next_retry.get(steer_key, 0.0):
                continue
            eff_key = steer_key
            slot_reserved_now = already_reserved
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
                adopted = task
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
                self._require_idempotent_delivery_support()
                self._require_resume_support(status.state)
                # Durably reserve the execution slot (pending_launch_attempted=1) BEFORE
                # resuming/delivering so an accepted-but-response-lost failure keeps the slot
                # reserved across retries and restarts.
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
                if not slot_reserved_now:
                    active_count += 1
                    slot_reserved_now = True
                eff_key = persisted.pending_delivery_key or steer_key
                eff_text = persisted.pending_delivery_prompt or steer_text
                effective_sid = self._ensure_live_transport_for_delivery(
                    att.bridge_session_id, status.state.lower()
                )
                returned_sid = self._submit_idempotent_prompt(
                    effective_sid,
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
            except BridgeSessionNotFoundError:
                sup._steer_failures.pop(eff_key, None)
                sup._steer_next_retry.pop(eff_key, None)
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
            except BridgeDeliveryTerminalError as exc:
                sup._steer_failures.pop(eff_key, None)
                sup._steer_next_retry.pop(eff_key, None)
                report.errors.append(f"delivery_terminal:{task.id}:{exc}")
                sup._store.reclaim_timed_out_round(
                    task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att.id,
                    expected_bridge_session_id=att.bridge_session_id,
                    expected_attempt=task.attempt,
                    expected_owner=task.owner,
                    reason="delivery_terminal_undelivered",
                    max_attempts=sup._max_attempts,
                    now=ts,
                )
            except LeaseOwnershipError:
                continue
            except Exception as exc:
                fails = sup._steer_failures.get(eff_key, 0) + 1
                sup._steer_failures[eff_key] = fails
                backoff = min(300.0, sup._steer_retry_base_seconds * (2 ** min(fails - 1, 5)))
                sup._steer_next_retry[eff_key] = ts + backoff
                report.errors.append(f"steer:{task.id}:{exc}")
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
            repo=sup._repo, target=sup._scope_target, machine=sup._machine, labels=sup._labels
        ):
            sup._store.reconcile_lost_submitted_closeout(
                obs_sub.id, supervisor_id=sup._supervisor_id, now=ts
            )
        for pending_task in sup._store.list_pending_unattached_launches(
            repo=sup._repo,
            target=sup._scope_target,
            machine=sup._machine,
            labels=sup._labels,
            supervisor_id=sup._supervisor_id,
            now=ts,
        ):
            deadline_reason = self._resume_deadline_reason(pending_task, ts=ts)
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
