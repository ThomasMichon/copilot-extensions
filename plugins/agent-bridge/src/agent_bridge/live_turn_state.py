"""Pure SDK event ownership and parent-turn folding."""

from __future__ import annotations

from typing import Any


def subagent_id(event: dict[str, Any]) -> str | None:
    """The sub-agent instance id that owns a raw SDK event, else None.

    The Copilot CLI stamps a sub-agent's events with ``agentId`` on the event
    envelope (absent for the main agent and session-level events); the legacy
    ``data.agentId`` placement is still honored.
    """
    agent_id = event.get("agentId")
    if not agent_id:
        data = event.get("data")
        agent_id = data.get("agentId") if isinstance(data, dict) else None
    return agent_id if isinstance(agent_id, str) and agent_id else None


def is_subagent_event(event: dict[str, Any]) -> bool:
    """Whether a raw SDK event belongs to a sub-agent, not the main agent.

    Recognizes the envelope ``agentId`` plus the legacy ``data.agentId`` and
    ``data.parentToolCallId`` markers (the same ownership rule the CLI applies).
    """
    if subagent_id(event):
        return True
    data = event.get("data")
    return isinstance(data, dict) and bool(data.get("parentToolCallId"))


_TURN_ACTIVITY_TYPES = frozenset({
    "user.message",
    "assistant.turn_start",
    "assistant.message",
    "assistant.reasoning",
    "tool.execution_start",
    "tool.execution_complete",
    "permission.requested",
    "permission.completed",
})
_TURN_END_TYPE = "assistant.turn_end"
_TURN_IDLE_TYPES = frozenset({"assistant.idle", "session.idle"})
_TURN_TERMINAL_SETTLE_TYPES = frozenset({
    "abort",
    "session.error",
    "session.autopilot_stopped",
})
_TURN_SETTLE_TYPES = _TURN_IDLE_TYPES | _TURN_TERMINAL_SETTLE_TYPES | {_TURN_END_TYPE}


def _permission_key(event: dict[str, Any]) -> str | None:
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    req_id = data.get("requestId")
    if isinstance(req_id, str) and req_id:
        return f"req:{req_id}"
    req = data.get("permissionRequest")
    tool_id = data.get("toolCallId") or (
        req.get("toolCallId") if isinstance(req, dict) else None
    )
    if isinstance(tool_id, str) and tool_id:
        return f"tool:{tool_id}"
    return None


def _last_root_turn_type(raw_events: list[dict[str, Any]]) -> str | None:
    last_type: str | None = None
    for event in raw_events:
        if is_subagent_event(event):
            continue
        etype = event.get("type")
        if etype in _TURN_SETTLE_TYPES or etype in _TURN_ACTIVITY_TYPES:
            last_type = etype
    return last_type


def settled_by_terminal_event(raw_events: list[dict[str, Any]]) -> bool:
    """True when the last root turn signal in *raw_events* is an explicit terminal settle."""
    return _last_root_turn_type(raw_events) in _TURN_TERMINAL_SETTLE_TYPES


def _has_open_root_permission_before_turn_end(log: Any) -> bool:
    """True when a root permission_request remains unresolved across intermediate turn-ends."""
    from .events import is_nested_event_data

    open_by_key: dict[str, Any] = {}
    unkeyed = 0
    for ev in log.get_events(0):
        data = ev.data if isinstance(ev.data, dict) else {}
        if is_nested_event_data(data):
            continue
        kind = ev.event
        if kind in {"user_message", "error", "autopilot_stopped"} or (
            kind == "turn_complete"
            and str(data.get("stop_reason") or "").lower()
            in {"cancelled", "canceled", "interrupted", "autopilot_stopped"}
        ):
            open_by_key.clear()
            unkeyed = 0
            continue
        raw_obs = data.get("observation_key")
        obs_key = f"perm:{raw_obs}" if isinstance(raw_obs, str) and raw_obs else ""
        tool_id = data.get("tool_call_id") or data.get("toolCallId")
        tkey = str(tool_id) if isinstance(tool_id, str) and tool_id else ""
        if kind == "permission_request":
            if obs_key:
                open_by_key[obs_key] = tkey
            elif tkey:
                open_by_key[f"tool:{tkey}"] = tkey
            else:
                unkeyed += 1
        elif kind == "permission_resolved":
            if obs_key:
                open_by_key.pop(obs_key, None)
            elif tkey:
                for k, v in list(open_by_key.items()):
                    if v == tkey:
                        open_by_key.pop(k, None)
            elif unkeyed > 0:
                unkeyed -= 1
        elif kind in {"tool_call_start", "tool_call_update"} and tkey:
            for k, v in list(open_by_key.items()):
                if v == tkey:
                    open_by_key.pop(k, None)
    return bool(open_by_key) or unkeyed > 0


def derive_turn_state(
    raw_events: list[dict[str, Any]], *, prior_state: str | None = None
) -> tuple[str | None, bool]:
    """Fold a batch of raw SDK events into a coarse ``turn_state``.

    Returns ``(turn_state, saw_activity)`` where ``turn_state`` is ``"running"``
    (a turn is in progress), ``"idle"`` (the last turn ended), or ``prior_state``
    if the batch carried no turn signal. ``saw_activity`` is True when any
    activity event was seen (used to refresh ``last_activity_at``). Pure and
    order-sensitive: the *last* turn signal in the batch wins, except an
    intermediate ``assistant.turn_end`` never false-idles while a root tool call
    or permission request opened earlier in the batch is still open. Explicit
    idle and terminal control events (``assistant.idle``, ``session.idle``,
    ``abort``, ``session.error``, ``session.autopilot_stopped``) always settle
    the turn cleanly.

    A sub-agent's events (``is_subagent_event``) are skipped: a background
    sub-agent busy in a long wait must neither mark the parent running nor feed
    its stall clock.
    """
    state = prior_state
    saw_activity = False
    open_tools: set[str] = set()
    open_unkeyed_tools = 0
    open_permissions: set[str] = set()
    open_unkeyed_permissions = 0
    for event in raw_events:
        if is_subagent_event(event):
            continue
        etype = event.get("type")
        data = event.get("data")
        data = data if isinstance(data, dict) else {}
        if etype in _TURN_IDLE_TYPES or etype in _TURN_TERMINAL_SETTLE_TYPES:
            open_tools.clear()
            open_unkeyed_tools = 0
            open_permissions.clear()
            open_unkeyed_permissions = 0
            state = "idle"
        elif etype == _TURN_END_TYPE:
            if not (open_tools or open_unkeyed_tools or open_permissions or open_unkeyed_permissions):
                state = "idle"
        elif etype in _TURN_ACTIVITY_TYPES:
            if etype == "tool.execution_start":
                tc_id = data.get("toolCallId")
                if isinstance(tc_id, str) and tc_id:
                    open_tools.add(tc_id)
                else:
                    open_unkeyed_tools += 1
            elif etype == "tool.execution_complete":
                tc_id = data.get("toolCallId")
                if isinstance(tc_id, str) and tc_id:
                    open_tools.discard(tc_id)
                elif open_unkeyed_tools > 0:
                    open_unkeyed_tools -= 1
            elif etype == "permission.requested":
                pkey = _permission_key(event)
                if pkey is not None:
                    open_permissions.add(pkey)
                else:
                    open_unkeyed_permissions += 1
            elif etype == "permission.completed":
                pkey = _permission_key(event)
                if pkey is not None:
                    open_permissions.discard(pkey)
                elif open_unkeyed_permissions > 0:
                    open_unkeyed_permissions -= 1
            state = "running"
            saw_activity = True
    return state, saw_activity


def snapshot_seen_ids(store: Any, session_id: str) -> frozenset[str]:
    """Snapshot already-ingested SDK event IDs for *session_id* before ingest."""
    seen_map = getattr(store, "_seen_ids", None)
    if not isinstance(seen_map, dict):
        return frozenset()
    lock = getattr(store, "_lock", None)
    if lock is not None:
        with lock:
            return frozenset(seen_map.get(session_id) or ())
    return frozenset(seen_map.get(session_id) or ())


def saw_turn_end(
    raw_events: list[dict[str, Any]],
    *,
    already_seen: frozenset[str] = frozenset(),
) -> bool:
    """True when any newly observed non-subagent event in *raw_events* ended a model turn."""
    for event in raw_events:
        if is_subagent_event(event) or event.get("type") != _TURN_END_TYPE:
            continue
        eid = event.get("id")
        if isinstance(eid, str) and eid and eid in already_seen:
            continue
        return True
    return False


def last_turn_end_timestamp(
    raw_events: list[dict[str, Any]],
    *,
    already_seen: frozenset[str] = frozenset(),
) -> float | None:
    """Return the latest finite timestamp on a newly observed non-subagent ``assistant.turn_end``."""
    import math

    found: float | None = None
    for event in raw_events:
        if is_subagent_event(event) or event.get("type") != _TURN_END_TYPE:
            continue
        eid = event.get("id")
        if isinstance(eid, str) and eid and eid in already_seen:
            continue
        ts = event.get("timestamp")
        if isinstance(ts, (int, float)) and math.isfinite(ts):
            found = float(ts)
    return found


def last_root_activity_timestamp(raw_events: list[dict[str, Any]]) -> float | None:
    """Return the latest finite timestamp across root activity or turn-end events."""
    import math

    found: float | None = None
    for event in raw_events:
        if is_subagent_event(event):
            continue
        etype = event.get("type")
        if etype not in _TURN_SETTLE_TYPES and etype not in _TURN_ACTIVITY_TYPES:
            continue
        ts = event.get("timestamp")
        if isinstance(ts, (int, float)) and math.isfinite(ts):
            found = float(ts)
    return found


def apply_replayed_turn_state(
    db: Any,
    store: Any,
    session_id: str,
    registration: dict[str, Any],
    raw: list[dict[str, Any]],
    *,
    accepted: bool | None,
) -> None:
    """Initialize unset ``turn_state`` / ``last_turn_completed_at`` from an accepted replay."""
    if not accepted:
        return
    completed_at = last_turn_end_timestamp(raw)
    if registration.get("turn_state") is None:
        replayed_state, _ = derive_turn_state(raw, prior_state=None)
        log = store.get(session_id) if store is not None else None
        if (
            replayed_state == "idle"
            and not settled_by_terminal_event(raw)
            and log is not None
            and (
                log.active_tool_call(include_nested=False) is not None
                or (
                    _last_root_turn_type(raw) == _TURN_END_TYPE
                    and _has_open_root_permission_before_turn_end(log)
                )
            )
        ):
            replayed_state = "running"
        if replayed_state is not None:
            activity_at = last_root_activity_timestamp(raw)
            db.init_live_turn_state_if_unset(
                session_id,
                turn_state=replayed_state,
                last_activity_at=activity_at,
                last_turn_completed_at=completed_at,
            )
    # Monotonically merge replayed completion timestamps into populated rows
    # (migrated v51 rows with null completion, or post-outage rows with stale T1 < T2)
    # without overwriting live turn_state or lowering a newer live timestamp.
    if completed_at is not None:
        db.merge_last_turn_completed_at(
            session_id,
            last_turn_completed_at=completed_at,
        )


def apply_live_turn_state(
    db: Any,
    store: Any,
    session_id: str,
    raw: list[dict[str, Any]],
    *,
    now: float,
    already_seen: frozenset[str] = frozenset(),
) -> None:
    """Fold a live event batch into ``turn_state``, ``last_activity_at``, and ``last_turn_completed_at``."""
    prior = (db.get_live_session(session_id) or {}).get("turn_state")
    new_state, saw_activity = derive_turn_state(raw, prior_state=prior)
    turn_ended = saw_turn_end(raw, already_seen=already_seen)
    log = store.get(session_id)
    if (
        new_state == "idle"
        and not settled_by_terminal_event(raw)
        and log is not None
        and (
            log.active_tool_call(include_nested=False) is not None
            or (
                _last_root_turn_type(raw) == _TURN_END_TYPE
                and _has_open_root_permission_before_turn_end(log)
            )
        )
    ):
        new_state = "running"
        saw_activity = True
    if new_state != prior or saw_activity or turn_ended:
        db.update_live_turn_state(
            session_id,
            turn_state=new_state,
            last_activity_at=now,
        )
    if turn_ended:
        event_ts = last_turn_end_timestamp(raw, already_seen=already_seen)
        db.merge_last_turn_completed_at(
            session_id,
            last_turn_completed_at=event_ts if event_ts is not None else now,
        )
