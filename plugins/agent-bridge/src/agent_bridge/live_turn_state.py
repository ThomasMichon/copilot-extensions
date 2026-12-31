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
})
_TURN_END_TYPE = "assistant.turn_end"
_TURN_IDLE_TYPES = frozenset({"assistant.idle", "session.idle"})
_TURN_SETTLE_TYPES = _TURN_IDLE_TYPES | {_TURN_END_TYPE}


def derive_turn_state(
    raw_events: list[dict[str, Any]], *, prior_state: str | None = None
) -> tuple[str | None, bool]:
    """Fold a batch of raw SDK events into a coarse ``turn_state``.

    Returns ``(turn_state, saw_activity)`` where ``turn_state`` is ``"running"``
    (a turn is in progress), ``"idle"`` (the last turn ended), or ``prior_state``
    if the batch carried no turn signal. ``saw_activity`` is True when any
    activity event was seen (used to refresh ``last_activity_at``). Pure and
    order-sensitive: the *last* turn signal in the batch wins. This is the
    objective, token-free half of progress legibility (Phase 7 Channel A) --
    ``stalled`` is *not* decided here; it is computed on read from
    ``last_activity_at`` vs. a threshold.

    A sub-agent's events (``is_subagent_event``) are skipped: a background
    sub-agent busy in a long wait must neither mark the parent running nor feed
    its stall clock.
    """
    state = prior_state
    saw_activity = False
    for event in raw_events:
        if is_subagent_event(event):
            continue
        etype = event.get("type")
        if etype in _TURN_SETTLE_TYPES:
            state = "idle"
        elif etype in _TURN_ACTIVITY_TYPES:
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
            and log is not None
            and log.active_tool_call(include_nested=False) is not None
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
        and log is not None
        and log.active_tool_call(include_nested=False) is not None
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
