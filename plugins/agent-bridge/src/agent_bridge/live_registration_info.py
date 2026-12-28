"""Read-side presentation of stored live session registrations."""

from __future__ import annotations

import json
import time
from typing import Any, cast

from .models import LiveSessionInfo, LiveSessionVenue

#: A running turn with no activity for longer than this reads as "stalled".
_TURN_STALL_SECONDS = 90.0


def live_liveness(row: dict[str, Any], *, now: float | None = None) -> str | None:
    """Compute a friendly liveness label from turn-state + activity recency.

    ``active`` (running, recent), ``stalled`` (running but silent past the
    threshold -- the mid-turn-stall signal), ``idle`` (last turn ended), or None
    when the session has pushed no turn signal yet.
    """
    turn_state = row.get("turn_state")
    if not turn_state:
        return None
    if turn_state == "idle":
        return "idle"
    if turn_state == "running":
        last = row.get("last_activity_at")
        ts = time.time() if now is None else now
        if isinstance(last, (int, float)) and ts - last > _TURN_STALL_SECONDS:
            return "stalled"
        return "active"
    return cast(str, turn_state)


def parse_progress(raw: Any) -> dict[str, Any] | None:
    """Parse the stored ``latest_progress`` JSON string into an object, or None."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def parse_venue(raw: Any) -> LiveSessionVenue | None:
    """Parse the stored ``venue`` JSON string into a model, or None.

    Malformed/legacy-shaped stored JSON reads back as "no venue" rather than
    raising -- this is read-side reattach guidance, not an admission gate.
    """
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return LiveSessionVenue(**data)
    except (TypeError, ValueError):
        return None


def to_info(row: dict[str, Any], depth: int | None = None) -> LiveSessionInfo:
    from .dispatch_cli_origin import inspect

    live = row.get("status") == "live"
    return LiveSessionInfo(
        session_id=row["session_id"],
        machine=row.get("machine"),
        cwd=row.get("cwd"),
        worktree_id=row.get("worktree_id"),
        repo=row.get("repo"),
        branch=row.get("branch"),
        pid=row.get("pid"),
        role=row.get("role"),
        driven_by=row.get("driven_by"),
        dispatch_origin=inspect(row),
        status=row.get("status") or "live",
        turn_state=row.get("turn_state"),
        turn_state_source="registry" if live else None,
        undelivered_inbox_depth=depth if live else None,
        last_activity_at=row.get("last_activity_at"),
        last_turn_completed_at=row.get("last_turn_completed_at"),
        liveness=live_liveness(row),
        latest_progress=parse_progress(row.get("latest_progress")),
        cli_mode=bool(row.get("cli_mode")),
        venue=parse_venue(row.get("venue")),
        registered_at=row["registered_at"],
        updated_at=row["updated_at"],
    )
