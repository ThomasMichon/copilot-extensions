"""Cooperative Pass-1 runtime & guidance refresh reconciliation for ``SupervisorV2``."""

from __future__ import annotations

import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from .models import BridgeSessionBusyError, TaskRecordV2
from .store_refresh import ACTIVE_REFRESH_PHASES
from .supervisor_types import CycleReport, park_dedup_key_for

if TYPE_CHECKING:
    from .supervisor import SupervisorV2

log = logging.getLogger("agent-dispatch.core-v2.supervisor")

_LIVE_SESSION_STATES = frozenset({"created", "starting", "idle", "running", "disconnected"})
_TERMINAL_BRIDGE_STATES = frozenset({"ended", "failed"})


class _SupervisorRefreshMixin:
    """Routes active Pass-1 cooperative refresh requests ahead of ordinary suspension."""

    def _reconcile_refresh_started(
        self,
        task: TaskRecordV2,
        att_id: int,
        *,
        ts: float,
    ) -> None:
        """Advance nudge-delivery, grace-expiry, and post-resume settlement for started tasks."""
        sup = cast("SupervisorV2", self)
        req = sup._store.get_refresh_request(task.id)
        if req is None or req.phase not in ACTIVE_REFRESH_PHASES:
            return
        if req.attachment_id != att_id or (
            req.phase != "resuming" and req.attempt != task.attempt
        ) or (req.phase == "resuming" and task.attempt < req.attempt):
            sup._store.cancel_refresh_request(
                task.id,
                reason="attachment_or_attempt_changed",
                expected_request_id=req.request_id,
                only_if_binding_mismatched=True,
                now=ts,
            )
            return
        pending_ids = {entry.id for entry in sup._store.peek_unconsumed_inbox(task.id)}
        if req.phase == "nudge_pending":
            if req.nudge_inbox_id is None or req.nudge_inbox_id not in pending_ids:
                sup._store.mark_refresh_nudge_delivered(
                    task.id, request_id=req.request_id, now=ts
                )
            return
        if req.phase == "nudge_sent":
            if req.grace_deadline_at is not None and ts >= req.grace_deadline_at:
                sup._store.expire_refresh_grace(task.id, request_id=req.request_id, now=ts)
            return
        if req.phase == "resuming":
            if req.resume_inbox_id is None or req.resume_inbox_id not in pending_ids:
                sup._store.mark_refresh_resumed(task.id, request_id=req.request_id, now=ts)

    def _reconcile_refresh_suspended(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        worktree_id: str | None,
        *,
        ts: float,
        report: CycleReport,
    ) -> bool:
        """Handle a ``SUSPENDED`` task carrying an active Pass-1 ``update`` refresh request.

        Returns ``True`` when refresh owns this suspended cycle (preventing ordinary
        suspended reconciliation from racing or waking the task); returns ``False``
        when no active refresh owns the task.
        """
        sup = cast("SupervisorV2", self)
        req = sup._store.get_refresh_request(task.id)
        if (
            req is None
            or req.phase not in {"awaiting_park", "syncing_worktree"}
            or task.monitor_kind != "update"
        ):
            return False
        if task.hold_reason is not None or sup._is_paused():
            return True
        if (
            req.attachment_id != att_id
            or req.bridge_session_id != bridge_session_id
            or req.attempt != task.attempt
        ):
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            sup._store.cancel_refresh_request(
                task.id,
                reason="attachment_or_attempt_changed",
                expected_request_id=req.request_id,
                only_if_binding_mismatched=True,
                now=ts,
            )
            return True

        next_retry = sup._suspended_next_probe.get(att_id, 0.0)
        if ts < next_retry:
            return True

        def _schedule_backoff() -> float:
            fails = sup._park_failures.get(att_id, 0) + 1
            sup._park_failures[att_id] = fails
            backoff = float(
                min(300.0, sup._park_retry_base_seconds * (2 ** min(fails - 1, 5)))
            )
            sup._suspended_next_probe[att_id] = ts + backoff
            return backoff

        try:
            status = sup._bridge.get_session_status(bridge_session_id)
        except Exception as exc:
            _schedule_backoff()
            log.debug("Refresh status probe deferred for %s: %s", task.id, exc)
            report.errors.append(f"refresh_probe:{task.id}:{exc}")
            return True

        if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
            sup._park_failures.pop(att_id, None)
            sup._suspended_next_probe.pop(att_id, None)
            sup._store.cancel_refresh_request(
                task.id,
                reason="bridge_session_gone",
                expected_request_id=req.request_id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                expected_attempt=task.attempt,
                now=ts,
            )
            sup._store.reconcile_lost_suspended_attachment(
                task.id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                now=ts,
            )
            return True

        state = status.state.lower()
        if state == "stopping":
            sup._suspended_next_probe[att_id] = ts + sup._park_retry_base_seconds
            return True

        park_claim_token: str | None = None
        if req.phase == "awaiting_park":
            # Always invoke reaping park_session (reap_host=true) even when status
            # already reports ``stopped``: Bridge's non-reaping detach() leaves
            # state == "stopped" while retaining the live child Host process.
            if state == "stopped" or state in _LIVE_SESSION_STATES:
                queue_state = sup._has_pending_receiver_work(bridge_session_id, status)
                if queue_state is not False or (
                    state != "stopped" and not status.is_quiescent_for_suspend
                ):
                    _schedule_backoff()
                    return True
                park_fn = getattr(sup._bridge, "park_session", None)
                if not callable(park_fn):
                    sup._park_failures.pop(att_id, None)
                    sup._suspended_next_probe.pop(att_id, None)
                    sup._store.hold_refresh_failure(
                        task.id,
                        request_id=req.request_id,
                        hold_reason="refresh-park-unsupported",
                        detail="bridge client lacks quiescent park_session for cooperative refresh",
                        now=ts,
                    )
                    return True
                # Revalidate request/attachment/attempt and claim exclusive park ownership
                # right after RPC probes so an overlapping supervisor that already resumed a
                # fresh child cannot have its new attempt parked by a stale snapshot.
                park_now = max(ts, time.time()) if ts >= time.time() - 86400.0 else ts
                park_claim_token = sup._store.claim_refresh_park(
                    task.id,
                    request_id=req.request_id,
                    owner=sup._supervisor_id,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    expected_attempt=task.attempt,
                    lease_seconds=60.0,
                    now=park_now,
                )
                if park_claim_token is None:
                    return True
                try:
                    sup._invoke_park_session(
                        park_fn,
                        bridge_session_id,
                        dedup_key=park_dedup_key_for(task.id, bridge_session_id, task.attempt),
                        if_quiescent=True,
                    )
                except BridgeSessionBusyError as exc:
                    sup._store.release_refresh_claim(
                        task.id, request_id=req.request_id, claim_token=park_claim_token, now=ts
                    )
                    _schedule_backoff()
                    log.info("Deferred refresh park for busy session %s (%s)", bridge_session_id, exc)
                    return True
                except Exception as exc:
                    sup._store.release_refresh_claim(
                        task.id, request_id=req.request_id, claim_token=park_claim_token, now=ts
                    )
                    _schedule_backoff()
                    log.warning("Refresh park failed for %s: %s", task.id, exc)
                    report.errors.append(f"refresh_park:{task.id}:{exc}")
                    return True
                # Positively confirm session entered ``stopped`` before allowing Git sync.
                try:
                    post = sup._bridge.get_session_status(bridge_session_id)
                except Exception as exc:
                    sup._store.release_refresh_claim(
                        task.id, request_id=req.request_id, claim_token=park_claim_token, now=ts
                    )
                    _schedule_backoff()
                    report.errors.append(f"refresh_probe_post_park:{task.id}:{exc}")
                    return True
                if post is None or post.state.lower() != "stopped":
                    sup._store.release_refresh_claim(
                        task.id, request_id=req.request_id, claim_token=park_claim_token, now=ts
                    )
                    sup._suspended_next_probe[att_id] = ts + sup._park_retry_base_seconds
                    return True
                state = post.state.lower()
                sup._park_failures.pop(att_id, None)
                sup._suspended_next_probe.pop(att_id, None)
                updated = sup._store.mark_refresh_parked(
                    task.id,
                    request_id=req.request_id,
                    expected_claim_token=park_claim_token,
                    expected_attachment_id=att_id,
                    expected_bridge_session_id=bridge_session_id,
                    expected_attempt=task.attempt,
                    now=ts,
                )
                if updated is None or updated.phase != "syncing_worktree":
                    sup._store.release_refresh_claim(
                        task.id, request_id=req.request_id, claim_token=park_claim_token, now=ts
                    )
                    return True
                req = updated
                report.parked_sessions.append(task.id)
            else:
                return True

        if req.phase == "syncing_worktree":
            if state != "stopped":
                sup._store.hold_refresh_failure(
                    task.id,
                    request_id=req.request_id,
                    hold_reason="refresh-session-not-stopped",
                    detail=f"refusing workspace sync while bridge session state is {state!r}",
                    now=ts,
                )
                return True
            # Acquire sync lease using a fresh wall clock (so earlier work in run_cycle
            # cannot eat into the lease) and size it to cover the configured sync timeout.
            sync_now = max(ts, time.time()) if ts >= time.time() - 86400.0 else ts
            raw_timeout = getattr(sup._workspaces, "_timeout_s", 60.0) if sup._workspaces else 60.0
            sync_timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) else 60.0
            claim_token = sup._store.claim_refresh_sync(
                task.id,
                request_id=req.request_id,
                owner=sup._supervisor_id,
                lease_seconds=max(120.0, sync_timeout + 60.0),
                existing_claim_token=park_claim_token,
                now=sync_now,
            )
            if claim_token is None:
                return True
            sync_res: dict[str, Any]
            effective_wt = worktree_id or req.worktree_id
            if effective_wt:
                sync_fn = getattr(sup._workspaces, "sync_workspace", None) if sup._workspaces else None
                if not callable(sync_fn):
                    sup._store.hold_refresh_failure(
                        task.id,
                        request_id=req.request_id,
                        hold_reason="refresh-sync-unsupported",
                        detail="workspace authority lacks sync_workspace capability",
                        expected_sync_claim_token=claim_token,
                        now=ts,
                    )
                    return True
                try:
                    if "repo" in inspect.signature(sync_fn).parameters:
                        sync_res = dict(
                            sync_fn(effective_wt, repo=task.execution_project or task.repo)
                        )
                    else:
                        sync_res = dict(sync_fn(effective_wt))
                except Exception as exc:
                    sup._store.hold_refresh_failure(
                        task.id,
                        request_id=req.request_id,
                        hold_reason="refresh-sync-error",
                        detail=str(exc),
                        expected_sync_claim_token=claim_token,
                        now=ts,
                    )
                    report.errors.append(f"refresh_sync:{task.id}:{exc}")
                    return True
                if not sync_res.get("ok"):
                    reason = str(sync_res.get("reason") or "sync-refused")
                    detail = str(sync_res.get("detail") or reason)
                    sup._store.hold_refresh_failure(
                        task.id,
                        request_id=req.request_id,
                        hold_reason=f"refresh-sync-blocked:{reason}",
                        detail=detail,
                        expected_sync_claim_token=claim_token,
                        now=ts,
                    )
                    return True
            else:
                sync_res = {
                    "ok": True,
                    "updated": False,
                    "reason": "no-worktree",
                    "detail": "",
                    "paired": False,
                }
            resume_msg = (
                f"Runtime and guidance refresh completed for task {task.id} "
                f"(refresh_id={req.request_id}; workspace sync: {sync_res.get('reason', 'ok')}). "
                "This session has been restarted on a fresh process. Re-read any updated "
                "instructions, charters, or skills in the worktree and continue the task "
                "from your recorded checkpoint."
            )
            woke = sup._store.complete_refresh_sync_and_wake(
                task.id,
                request_id=req.request_id,
                sync_result=sync_res,
                resume_message=resume_msg,
                expected_sync_claim_token=claim_token,
                now=ts,
            )
            if woke is not None:
                report.refreshed_tasks.append(task.id)
        return True
