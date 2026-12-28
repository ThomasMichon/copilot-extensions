"""Read one managed controller without interpreting an attached process as a turn."""

from __future__ import annotations

from typing import Any

from .bridge_native_activity import activity_instant, activity_stamp
from .events import is_nested_event_data
from .session_activity import SessionQuiescence
from .session_status import SessionStatus


def _activity_at(session: Any) -> float | None:
    log = getattr(session, "event_log", None)
    snapshot = getattr(log, "snapshot_window", None)
    if not callable(snapshot):
        return None
    _, _, events = snapshot(after=None, limit=64)
    for event in reversed(events):
        if event.event in {"host_launch_bound", "host_child_retired", "host_child_exit"}:
            break
        if event.data.get("history_replay") is True or is_nested_event_data(event.data):
            continue
        if event.event in {
            "session_state_changed", "native_turn_started", "native_turn_ended", "user_message",
            "turn_complete", "turn_error", "tool_call_start", "tool_call_update",
            "permission_request", "ask_user_request", "agent_message", "agent_thought",
        }:
            return activity_instant(event.timestamp)
    return None


def managed_turn_activity(
    session: Any, status: SessionStatus, q: SessionQuiescence, *, stopping: bool,
) -> dict[str, Any]:
    sid = getattr(session, "acp_session_id", None)
    client = getattr(session, "client", None)
    if (
        not isinstance(sid, str) or not sid or client is None
        or getattr(client, "acp_session_id", None) != sid
        or getattr(client, "is_running", None) is not True
        or getattr(client, "_loading_session", False) or stopping
        or getattr(session, "resume_queued", False) or q.reattach_pending or q.adopted_turn
        or {"disconnected", "starting", "stopping"}.intersection(q.busy_reasons)
        or status not in (SessionStatus.RUNNING, SessionStatus.IDLE)
    ):
        return {}
    # v2 views with an ACP client come from the in-memory actor, not the saved
    # record; a disconnected actor's compatibility `status` can read as idle.
    if getattr(session, "engine_kind", None) == "core_v2" and (
        getattr(session, "launch_id", None) is None
        or getattr(getattr(session, "state", None), "value", None) not in {"idle", "running"}
    ):
        return {}
    tracker = getattr(client, "_activity", None)
    positive = bool(
        getattr(tracker, "has_any_active", False) or q.active_subscriptions
    )
    known = q.subscriptions_known and getattr(tracker, "complete_waiter_history", False) is True
    return {
        "turn_state": (
            "busy" if status == SessionStatus.RUNNING
            or getattr(client, "_prompt_in_flight", False) or q.out_of_turn_continuation
            else "idle"
        ),
        "turn_state_source": "managed",
        "last_activity_at": activity_stamp(_activity_at(session)),
        "waiting": True if positive else False if known else None,
    }
