"""Idle unfinished headless workers: confirm done, do not auto-suspend."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from .admission_holds import supervisor_resume_inhibited
from .client_errors import DispatchError
from .queue_records import SpawnState, Status
from .spawn_factories import (
    _parse_fleet_body_handle,
    _parse_local_body_handle,
    _worktree_from_reservation,
)

log = logging.getLogger("agent-dispatch.supervisor")

IdleConfirmNudgeFn = Callable[[str, dict[str, Any]], bool]
IDLE_CONFIRM_COOLDOWN = 60.0


def idle_confirm_message(task: dict[str, Any]) -> str:
    """Work-bearing idle nudge: the session went idle while the task did not.

    Composed from the task's own recorded objective (``goal``/``prompt``) and
    ``done_criteria`` rather than a fixed generic sentence, so the worker is
    re-oriented on *its actual assignment*, not a template that may not
    describe it. Never suggests a steering card: that is a separate,
    consciously-chosen resolution some task types may not have -- confirmed
    live that suggesting it universally can strand a task for hours behind an
    unanswered human-input gate.
    """
    tid = task.get("id") or "unknown"
    title = str(task.get("title") or "").strip()
    named = f"task {tid}" + (f" ({title})" if title else "")
    objective = str(task.get("goal") or task.get("prompt") or title).strip()
    objective_line = f"\nYour assignment: {objective}" if objective else ""
    criteria = str(task.get("done_criteria") or "").strip()
    criteria_line = f"\nDone-criteria: {criteria}" if criteria else ""
    completion_clause = (
        "if the done-criteria are genuinely met"
        if criteria
        else "if the assignment is genuinely, fully complete"
    )
    return (
        f"Your session went idle while {named} is still in progress."
        f"{objective_line}{criteria_line}\n"
        f"Re-read the task and continue from its recorded state. Only run "
        f"`agent-dispatch complete "
        f"{tid}` {completion_clause}; do not complete just "
        "to clear this nudge. If the assignment is genuinely blocked, use "
        "whatever resolution your own task's instructions already define for "
        "that case (for example `agent-dispatch suspend`) -- do not invent one."
    )


def default_idle_confirm_nudge(target: str, task: dict[str, Any]) -> bool:
    """Resume the idle session with a real prompt (not a notify-kind nudge)."""
    from . import bridge

    host = task.get("_idle_host")
    host_s = host.strip() if isinstance(host, str) and host.strip() else None
    custom_message = task.get("_idle_message")
    message = (
        custom_message
        if isinstance(custom_message, str) and custom_message.strip()
        else idle_confirm_message(task)
    )
    return bridge.resume_session(
        target, message, host=host_s, wait=False
    )


def nudge_idle_headless_tasks(supervisor: Any, *, now: float) -> int:
    """Idle is not done. Re-check STARTED headless bodies once per interval.

    Skips tasks carrying a label in ``supervisor.idle_nudge_exempt_labels`` or
    resting in an obvious legit-blocking state (e.g., unanswered steering card,
    explicit hold, submitted awaiting verification). When the pool or emitter
    supplies ``supervisor.wake_filter_fn``, consults it programmatically before
    waking the worker so domain-specific waiting states can suppress the wake
    or supply a tailored reminder message.
    """
    from .wake_filter import DEFAULT_WAKE_FILTER_CYCLE_BUDGET, legitimate_blocking_reason

    nudged = 0
    exempt = getattr(supervisor, "idle_nudge_exempt_labels", None) or ()
    raw_interval = getattr(supervisor, "idle_nudge_interval", None)
    cooldown = float(raw_interval) if raw_interval is not None else IDLE_CONFIRM_COOLDOWN
    wake_filter_fn = getattr(supervisor, "wake_filter_fn", None)
    filter_budget = float(
        getattr(supervisor, "wake_filter_cycle_budget", DEFAULT_WAKE_FILTER_CYCLE_BUDGET)
    )
    pending_cleanup = getattr(supervisor, "_pending_wake_filter_cleanup", None)
    if pending_cleanup is not None:
        try:
            pending_cleanup.retry_cleanup(
                deadline=time.monotonic() + min(2.0, max(0.5, filter_budget))
            )
        except Exception:
            log.warning(
                "retained wake-filter cleanup remains unsettled; deferring idle filter launches",
                exc_info=True,
            )
            return 0
        supervisor._pending_wake_filter_cleanup = None
    filter_elapsed = 0.0
    reservations = list(supervisor._pool_reservations(state=SpawnState.SPAWNED))
    reservations.sort(
        key=lambda r: float(supervisor._last_idle_nudge.get(str(r.get("task_id") or ""), 0.0))
    )
    for res in reservations:
        try:
            task = supervisor.client.get(res["task_id"])
        except DispatchError:
            continue
        if (
            not supervisor._matches_pool(task)
            or task.get("status") != Status.STARTED
            or not task.get("owner")
        ):
            continue
        if exempt and set(task.get("labels") or ()).intersection(exempt):
            continue
        if blocking_reason := legitimate_blocking_reason(task, res):
            log.debug(
                "skipping idle re-check for task %s (%s)",
                task.get("id"),
                blocking_reason,
            )
            continue
        activity = None
        fleet = _parse_fleet_body_handle(res.get("session_handle"))
        local_sid = _parse_local_body_handle(res.get("session_handle"))
        try:
            if fleet is not None:
                activity = supervisor.fleet_activity_fn(*fleet)
            elif local_sid is not None:
                activity = supervisor.local_body_activity_fn(local_sid)
        except Exception:
            log.exception(
                "failed to read headless turn state for task %s",
                task.get("id"),
            )
            continue
        if activity != "IDLE":
            continue
        tid = str(task["id"])
        last = supervisor._last_idle_nudge.get(tid, 0.0)
        if (now - last) < cooldown:
            continue
        owner = task.get("owner")
        target = (
            str(task.get("owner_session_id") or "").strip()
            or _worktree_from_reservation(res, owner)
            or local_sid
            or (fleet[1] if fleet is not None else None)
        )
        if not target or supervisor_resume_inhibited(supervisor, task, res):
            continue
        payload = dict(task)
        if fleet is not None:
            payload["_idle_host"] = fleet[0]
        filter_evaluated = False
        if callable(wake_filter_fn):
            from agent_procutil.owned_process import OwnedCleanupError

            if filter_elapsed >= filter_budget:
                log.info(
                    "wake filter cycle budget (%.1fs) reached; deferring remaining idle re-checks",
                    filter_budget,
                )
                break
            started = time.monotonic()
            try:
                decision = wake_filter_fn(task, res)
            except OwnedCleanupError as cleanup_err:
                supervisor._pending_wake_filter_cleanup = cleanup_err
                log.warning(
                    "wake filter cleanup unresolved for task %s; retaining custody before further launches",
                    tid,
                )
                return nudged
            except Exception:
                filter_elapsed += time.monotonic() - started
                log.exception("wake filter raised for task %s; suppressing wake this interval", tid)
                supervisor._last_idle_nudge[tid] = now
                continue
            filter_elapsed += time.monotonic() - started
            filter_evaluated = True
            if not getattr(decision, "wake", False):
                supervisor._last_idle_nudge[tid] = now
                log.info(
                    "wake filter suppressed idle re-check for task %s (%s)",
                    tid,
                    getattr(decision, "reason", "") or "suppressed",
                )
                continue
            custom_msg = getattr(decision, "message", None)
            if isinstance(custom_msg, str) and custom_msg.strip():
                payload["_idle_message"] = custom_msg.strip()
        try:
            if not supervisor.idle_nudge_fn(target, payload):
                if filter_evaluated:
                    supervisor._last_idle_nudge[tid] = now
                continue
            supervisor._last_idle_nudge[tid] = now
            try:
                supervisor.client.set_activity(tid, "IDLE", reservation_key=res["key"])
            except DispatchError:
                log.exception("failed to record idle activity for task %s", tid)
            nudged += 1
            log.info("nudged idle unfinished headless worker for task %s", tid)
        except Exception:
            if filter_evaluated:
                supervisor._last_idle_nudge[tid] = now
            log.exception("idle-confirm nudge failed for task %s", tid)
    return nudged
