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
    BridgeSessionBusyError,
    BridgeSessionNotFoundError,
    BridgeSessionResumePendingError,
    BridgeSessionResumeRequiredError,
    TaskStoreError,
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
_NEEDS_RESUME_STATES = frozenset({"stopped", "stopping", "disconnected"})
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
            repo=sup._repo,
            target=sup._scope_target,
            machine=sup._machine,
            labels=sup._labels,
            reject_labels=sup._reject_labels,
            allow_owner=sup._supervisor_id,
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
                repo=sup._repo,
                target=sup._scope_target,
                machine=sup._machine,
                labels=sup._labels,
                reject_labels=sup._reject_labels,
                allow_owner=sup._supervisor_id,
            ):
                try:
                    if sup._release_workspace_scoped(wt_id, task_id=tid, repo=cleanup_repo):
                        sup._store.complete_workspace_cleanup(wt_id)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred workspace release failed for %s: %s", wt_id, exc)
                    report.errors.append(f"workspace_cleanup:{tid}:{exc}")
            ws_key_entries = sup._store.list_workspace_key_cleanups_with_repo(
                repo=sup._repo,
                target=sup._scope_target,
                machine=sup._machine,
                labels=sup._labels,
                reject_labels=sup._reject_labels,
                allow_owner=sup._supervisor_id,
            )
            active_keys = {ws_dk for ws_dk, _tid, _repo in ws_key_entries}
            for stale_dk in list(sup._ws_key_cleanup_failures):
                if stale_dk not in active_keys:
                    sup._ws_key_cleanup_failures.pop(stale_dk, None)
                    sup._ws_key_cleanup_next_retry.pop(stale_dk, None)
            due_entries = sorted(
                (e for e in ws_key_entries if ts >= sup._ws_key_cleanup_next_retry.get(e[0], 0.0)),
                key=lambda e: e[0],
            )
            after_cursor = [e for e in due_entries if e[0] > sup._ws_key_cleanup_cursor]
            ordered_due = after_cursor + [e for e in due_entries if e[0] <= sup._ws_key_cleanup_cursor]
            cleanup_start = sup._mono_clock()
            for ws_dk, tid, cleanup_repo in ordered_due[: sup._ws_key_cleanup_max_per_cycle]:
                remaining = sup._ws_key_cleanup_budget - max(0.0, sup._mono_clock() - cleanup_start)
                if remaining <= 0.0:
                    break
                sup._ws_key_cleanup_cursor = ws_dk
                try:
                    if sup._release_workspace_by_key_scoped(
                        ws_dk, task_id=tid, repo=cleanup_repo, timeout_budget_s=remaining,
                    ):
                        sup._ws_key_cleanup_failures.pop(ws_dk, None)
                        sup._ws_key_cleanup_next_retry.pop(ws_dk, None)
                        sup._store.complete_workspace_key_cleanup(ws_dk)
                        report.cleaned_attachments.append(tid)
                        continue
                except Exception as exc:
                    log.warning("Deferred keyed workspace release failed for %s: %s", ws_dk, exc)
                    report.errors.append(f"workspace_key_cleanup:{tid}:{exc}")
                done_ts = ts + max(0.0, sup._mono_clock() - cleanup_start)
                fails = sup._ws_key_cleanup_failures.get(ws_dk, 0) + 1
                sup._ws_key_cleanup_failures[ws_dk] = fails
                delay = min(300.0, sup._ws_key_cleanup_retry_base * (2 ** min(fails - 1, 5)))
                sup._ws_key_cleanup_next_retry[ws_dk] = done_ts + delay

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

        For ``stopped``, ``stopping``, or ``disconnected`` sessions, ``resume_session``
        must succeed unconditionally; when Bridge queues the resume behind an active
        stop (``resume_queued=True`` or state still ``stopping``/``stopped``), raises
        :class:`BridgeSessionResumePendingError` immediately so ``run_cycle()`` never
        blocks other tasks and retries delivery on the next cycle once accepting.
        """
        sup = cast("SupervisorV2", self)
        state = bridge_state.lower()
        has_pref_override = bool(getattr(sup._bridge, "_model", None) or getattr(sup._bridge, "_effort", None))
        if has_pref_override and (
            state == "stopping" or (state not in _NEEDS_RESUME_STATES and state != "idle")
        ):
            raise BridgeSessionResumePendingError(
                f"session {bridge_session_id!r} is {state!r}; deferring send until idle for model/effort verification",
                session_id=bridge_session_id,
            )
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
        effective_sid = (
            resumed.session_id
            if isinstance(resumed, BridgeSessionRef) and resumed.session_id
            else bridge_session_id
        )
        if isinstance(resumed, BridgeSessionRef) and (
            resumed.resume_queued or resumed.state in {"stopping", "stopped"}
        ):
            raise BridgeSessionResumePendingError(
                f"resume queued for {effective_sid!r}; deferring send until session accepts messages",
                session_id=effective_sid,
            )
        return effective_sid

    def _submit_idempotent_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        delivery_key: str,
        caller_id: str,
    ) -> str | None:
        """Deliver a prompt with mandatory receiver-side deduplication; return effective session_id.

        If ``agent-bridge`` rejects the send because the session is ``stopped`` or
        ``stopping`` (:class:`BridgeSessionResumeRequiredError`), react by calling
        ``resume_session``: if Bridge queues the resume behind an active stop, raise
        :class:`BridgeSessionResumePendingError` immediately so the supervisor retries
        on the next cycle without blocking other tasks; if Bridge resumes immediately,
        retry the send once right away with the exact same ``idempotency_key``.
        """
        sup = cast("SupervisorV2", self)
        self._require_idempotent_delivery_support()
        submit_fn = getattr(sup._bridge, "submit_prompt")
        current_sid = bridge_session_id
        try:
            res = submit_fn(
                current_sid,
                prompt,
                queue=True,
                caller_id=caller_id,
                idempotency_key=delivery_key,
            )
        except BridgeSessionResumeRequiredError as exc:
            resume_fn = getattr(sup._bridge, "resume_session", None)
            if not callable(resume_fn):
                raise
            log.info(
                "Send to %s rejected (%s); queuing resume before retrying send",
                current_sid,
                exc.state,
            )
            resumed = resume_fn(current_sid)
            if isinstance(resumed, BridgeSessionRef) and resumed.session_id:
                current_sid = resumed.session_id
            if isinstance(resumed, BridgeSessionRef) and (
                resumed.resume_queued or resumed.state in {"stopping", "stopped"}
            ):
                raise BridgeSessionResumePendingError(
                    f"resume queued for {current_sid!r} after {exc.state} send rejection",
                    session_id=current_sid,
                ) from exc
            try:
                res = submit_fn(
                    current_sid,
                    prompt,
                    queue=True,
                    caller_id=caller_id,
                    idempotency_key=delivery_key,
                )
            except BridgeSessionResumeRequiredError as exc2:
                raise BridgeSessionResumePendingError(
                    f"session {current_sid!r} still {exc2.state} after resume; deferring to next cycle",
                    session_id=current_sid,
                ) from exc2
        if isinstance(res, dict):
            delivery_state = str(res.get("delivery_state") or "").lower()
            if delivery_state in _TERMINAL_DELIVERY_STATES:
                raise BridgeDeliveryTerminalError(
                    f"message {delivery_key!r} on {current_sid!r} ended in "
                    f"terminal-undelivered state {delivery_state!r}"
                )
            raw_sid = res.get("session_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                return raw_sid.strip()
        return current_sid if current_sid != bridge_session_id else None

    def _deliver_with_receipt_reconciliation(
        self,
        bridge_session_id: str,
        bridge_state: str,
        prompt: str,
        *,
        delivery_key: str,
        caller_id: str,
    ) -> tuple[str, str | None]:
        """Reconcile an already-accepted receipt before gating new delivery on idle preference checks."""
        from .bridge_resume import reconcile_existing_delivery_receipt

        sup = cast("SupervisorV2", self)
        if getattr(sup._bridge, "_model", None) or getattr(sup._bridge, "_effort", None):
            found, receipt_sid = reconcile_existing_delivery_receipt(
                sup._bridge, bridge_session_id,
                delivery_key=delivery_key, prompt=prompt, caller_id=caller_id,
            )
            if found:
                resolved_sid = receipt_sid or bridge_session_id
                if bridge_state.lower() not in {"running", "busy", "starting"}:
                    resolved_sid = self._ensure_live_transport_for_delivery(resolved_sid, bridge_state)
                return resolved_sid, resolved_sid
        effective_sid = self._ensure_live_transport_for_delivery(bridge_session_id, bridge_state)
        returned_sid = self._submit_idempotent_prompt(
            effective_sid, prompt, delivery_key=delivery_key, caller_id=caller_id,
        )
        return effective_sid, returned_sid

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

    @staticmethod
    def _invoke_park_session(
        park_fn: Callable[..., Any],
        bridge_session_id: str,
        *,
        dedup_key: str,
        if_quiescent: bool,
    ) -> None:
        if if_quiescent:
            params: Mapping[str, inspect.Parameter] = {}
            try:
                params = inspect.signature(park_fn).parameters
            except (TypeError, ValueError):
                pass
            if "if_quiescent" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                park_fn(bridge_session_id, dedup_key=dedup_key, if_quiescent=True)
                return
            raise BridgeSessionBusyError(
                "Bridge adapter does not support conditional quiescence parking"
            )
        park_fn(bridge_session_id, dedup_key=dedup_key)

    def _try_auto_suspend_quiescent(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> None:
        """Auto-suspend a quiescent ``idle_turn`` task and conditionally park its session.

        If Bridge refuses to park because the session became non-quiescent (HTTP 409
        ``BridgeSessionBusyError``), immediately restore the task to ``STARTED`` so live
        turns, adopted hosts, background tasks/shells, schedules, or subscriptions are
        never stranded in ``SUSPENDED``.
        """
        sup = cast("SupervisorV2", self)
        try:
            sup._store.suspend_task(
                task.id,
                sup._supervisor_id,
                reason="idle_turn",
                expected_attempt=task.attempt,
                now=ts,
            )
        except (LeaseOwnershipError, TaskStoreError):
            return
        park_fn = getattr(sup._bridge, "park_session", None)
        if not callable(park_fn):
            report.auto_suspended.append(task.id)
            return
        fresh = sup._store.get_task(task.id)
        fresh_att = sup._store.active_attachment(task.id)
        if not (
            fresh is not None
            and fresh.status is TaskStatusV2.SUSPENDED
            and fresh.attempt == task.attempt
            and fresh_att is not None
            and fresh_att.id == att_id
            and fresh_att.bridge_session_id == bridge_session_id
            and not sup._store.peek_unconsumed_inbox(task.id)
        ):
            report.auto_suspended.append(task.id)
            return
        try:
            self._invoke_park_session(
                park_fn,
                bridge_session_id,
                dedup_key=park_dedup_key_for(task.id, bridge_session_id, task.attempt),
                if_quiescent=True,
            )
            sup._store.mark_suspended_parked(task.id, expected_attempt=task.attempt, now=ts)
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            report.auto_suspended.append(task.id)
            report.parked_sessions.append(task.id)
        except BridgeSessionBusyError as exc:
            log.info("Bridge refused to park busy session %s for %s (%s); restoring STARTED", bridge_session_id, task.id, exc)
            restored = sup._store.restore_suspended_to_started(
                task.id,
                sup._supervisor_id,
                expected_attempt=task.attempt,
                lease_seconds=sup._lease_seconds,
                now=ts,
            )
            if not restored:
                report.auto_suspended.append(task.id)
        except Exception:
            report.auto_suspended.append(task.id)

    def _maybe_dehydrate_parked_workspace(
        self,
        task: TaskRecordV2,
        att_id: int,
        worktree_id: str | None,
        *,
        ts: float,
    ) -> None:
        """Aggressively dehydrate a clean parked workspace once suspended past the grace window."""
        sup = cast("SupervisorV2", self)
        threshold = sup._suspended_dehydrate_after_seconds
        if threshold is None or not worktree_id or att_id in sup._dehydrated_attachments:
            return
        if sup._workspaces is None or not callable(getattr(sup._workspaces, "dehydrate_workspace", None)):
            return
        anchor = (
            task.parked_at
            if task.parked_at is not None
            else (task.suspended_at if task.suspended_at is not None else None)
        )
        if anchor is None or (ts - anchor) < threshold:
            return
        if ts < sup._dehydrate_next_retry.get(att_id, 0.0):
            return
        if sup._dehydrate_cycle_attempts >= sup._max_dehydrations_per_cycle:
            return
        remaining = sup._dehydrate_cycle_deadline - sup._mono_clock()
        if remaining <= 0.0:
            return
        sup._dehydrate_cycle_attempts += 1
        sup._dehydrate_cursor = att_id
        try:
            ok = sup._dehydrate_workspace_scoped(
                worktree_id,
                task_id=task.id,
                repo=task.execution_project or task.repo,
                timeout_budget_s=remaining,
            )
        except Exception as exc:
            ok = False
            log.debug("Suspended workspace dehydration deferred for %s (%s): %s", task.id, worktree_id, exc)
        if ok:
            sup._dehydrated_attachments.add(att_id)
            sup._dehydrate_failures.pop(att_id, None)
            sup._dehydrate_next_retry.pop(att_id, None)
            log.info(
                "Dehydrated long-suspended workspace %s for task %s (suspended %.0fs)",
                worktree_id,
                task.id,
                ts - anchor,
            )
        else:
            fails = sup._dehydrate_failures.get(att_id, 0) + 1
            sup._dehydrate_failures[att_id] = fails
            delay = min(1800.0, 60.0 * (2 ** min(fails - 1, 5)))
            sup._dehydrate_next_retry[att_id] = ts + delay

    def _reconcile_suspended_attachment(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        worktree_id: str | None = None,
        ts: float,
        report: CycleReport,
    ) -> None:
        sup = cast("SupervisorV2", self)
        if task.parked_at is not None:
            self._maybe_dehydrate_parked_workspace(task, att_id, worktree_id, ts=ts)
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
            sup._dehydrated_attachments.discard(att_id)
            sup._dehydrate_failures.pop(att_id, None)
            sup._dehydrate_next_retry.pop(att_id, None)
            sup._store.reconcile_lost_suspended_attachment(
                task.id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                now=ts,
            )
            return
        if status.state.lower() == "stopping":
            sup._suspended_next_probe[att_id] = ts + sup._park_retry_base_seconds
            return
        if status.state.lower() == "stopped":
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
            if task.parked_at is None:
                sup._store.mark_suspended_parked(
                    task.id, expected_attempt=task.attempt, now=ts
                )
            self._maybe_dehydrate_parked_workspace(task, att_id, worktree_id, ts=ts)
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
            if queue_state is True or (
                fresh.suspend_reason == "idle_turn" and not status.is_quiescent_for_suspend
            ):
                if sup._store.restore_suspended_to_started(
                    task.id,
                    sup._supervisor_id,
                    expected_attempt=task.attempt,
                    lease_seconds=sup._lease_seconds,
                    now=ts,
                ):
                    sup._park_failures.pop(att_id, None)
                    sup._suspended_next_probe.pop(att_id, None)
                    sup._dehydrated_attachments.discard(att_id)
                return
            if task.parked_at is not None:
                if not sup._store.clear_suspended_parked(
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
                sup._dehydrated_attachments.discard(att_id)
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
                    self._invoke_park_session(
                        park_fn,
                        bridge_session_id,
                        dedup_key=park_dedup_key_for(task.id, bridge_session_id, task.attempt),
                        if_quiescent=(fresh.suspend_reason == "idle_turn"),
                    )
                    sup._store.mark_suspended_parked(
                        task.id, expected_attempt=task.attempt, now=ts
                    )
                    sup._park_failures.pop(att_id, None)
                    sup._suspended_next_probe[att_id] = ts + sup._suspended_probe_interval_seconds
                    report.parked_sessions.append(task.id)
                except BridgeSessionBusyError as exc:
                    if fresh.suspend_reason == "idle_turn" and sup._store.restore_suspended_to_started(
                        task.id,
                        sup._supervisor_id,
                        expected_attempt=task.attempt,
                        lease_seconds=sup._lease_seconds,
                        now=ts,
                    ):
                        sup._park_failures.pop(att_id, None)
                        sup._suspended_next_probe.pop(att_id, None)
                        log.info("Restored busy idle_turn task %s to STARTED (%s)", task.id, exc)
                        return
                    fails = sup._park_failures.get(att_id, 0) + 1
                    sup._park_failures[att_id] = fails
                    backoff = min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
                    sup._suspended_next_probe[att_id] = ts + backoff
                    log.info("Deferred parking busy session %s for %s: %s", bridge_session_id, task.id, exc)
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

            effective_sid, returned_sid = self._deliver_with_receipt_reconciliation(
                bridge_session_id,
                cur_status.state,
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
            active_refresh = sup._store.get_refresh_request(claimed.id)
            if (
                active_refresh is not None
                and active_refresh.phase == "resuming"
                and (
                    active_refresh.resume_inbox_id is None
                    or active_refresh.resume_inbox_id in delivery_inbox_ids
                )
            ):
                sup._store.mark_refresh_resumed(
                    claimed.id, request_id=active_refresh.request_id, now=ts
                )
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            sup._dehydrated_attachments.discard(att_id)
            sup._dehydrate_failures.pop(att_id, None)
            sup._dehydrate_next_retry.pop(att_id, None)
            report.dispatched.append(claimed.id)
            report.resumed_tasks.append(claimed.id)
            return True, True
        except BridgeSessionResumePendingError as exc:
            log.info("Resume queued for %s (%s); deferring delivery to next cycle", claimed.id, exc)
            deadline_reason = self._resume_deadline_reason(claimed, ts=ts)
            if deadline_reason is not None:
                reclaimed = sup._store.reclaim_timed_out_round(
                    claimed.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    expected_attempt=claimed.attempt,
                    expected_owner=sup._supervisor_id,
                    reason=deadline_reason,
                    max_attempts=sup._max_attempts,
                    now=ts,
                )
                if reclaimed:
                    report.timed_out_rounds.append(claimed.id)
                return False, bool(reclaimed)
            yielded = sup._store.yield_claimed_attempt(
                claimed.id,
                sup._supervisor_id,
                expected_attempt=claimed.attempt,
                note="resume_queued_while_stopping",
                retry_after=1.0,
                preserve_pending=True,
                launch_attempted=True,
                count_failure=False,
                now=ts,
            )
            return False, bool(yielded)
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
            effective_sid, returned_sid = self._deliver_with_receipt_reconciliation(
                bridge_session_id,
                status.state,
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
        except BridgeSessionResumePendingError as exc:
            log.info("Closeout resume queued for %s (%s); deferring to next cycle", task.id, exc)
            return False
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
        except BridgeDeliveryTerminalError as exc:
            sup._steer_failures.pop(eff_key, None)
            sup._steer_next_retry.pop(eff_key, None)
            log.warning("Terminal undelivered closeout for %s: %s", task.id, exc)
            report.errors.append(f"closeout_terminal:{task.id}:{exc}")
            if task.status is TaskStatusV2.SUBMITTED and task.require_verification:
                sup._store.reconcile_lost_submitted_closeout(
                    task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    reason="closeout_delivery_terminal",
                    now=ts,
                )
            else:
                sup._store.reclaim_timed_out_round(
                    task.id,
                    supervisor_id=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    expected_attempt=task.attempt,
                    expected_owner=task.owner,
                    reason="closeout_delivery_terminal",
                    max_attempts=sup._max_attempts,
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
