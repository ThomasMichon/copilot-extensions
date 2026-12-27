"""The legacy live registration shape and its additive turn observation."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast

from .bridge_turn_observation import BridgeTurnObservation, inbox_observations, observe_mux_turns, registered_turn
from .models import LiveSessionInfo, LiveSessionVenue

if TYPE_CHECKING:
    from .db import Database
    from .live_representation import LiveEventStore

_TURN_STALL_SECONDS = 90.0


def live_liveness(row: dict[str, Any], *, now: float | None = None) -> str | None:
    """Keep the legacy active/stalled/idle classification for existing readers."""
    turn_state = row.get("turn_state")
    if not turn_state:
        return None
    if turn_state == "running":
        last = row.get("last_activity_at")
        ts = time.time() if now is None else now
        if isinstance(last, (int, float)) and ts - last > _TURN_STALL_SECONDS:
            return "stalled"
        return "active"
    return cast(str, turn_state)


def parse_progress(raw: Any) -> dict[str, Any] | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def parse_venue(raw: Any) -> LiveSessionVenue | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
        return LiveSessionVenue(**data) if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def to_info(
    row: dict[str, Any], *, depth: int | None = None, store: LiveEventStore | None = None,
    acceptance_only: bool | None = None,
) -> LiveSessionInfo:
    from .dispatch_cli_origin import inspect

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
        last_activity_at=row.get("last_activity_at"),
        turn_observation=registered_turn(row, depth, store=store, acceptance_only=acceptance_only),
        last_turn_completed_at=row.get("last_turn_completed_at"),
        liveness=live_liveness(row),
        latest_progress=parse_progress(row.get("latest_progress")),
        cli_mode=bool(row.get("cli_mode")),
        venue=parse_venue(row.get("venue")),
        registered_at=row["registered_at"],
        updated_at=row["updated_at"],
    )


def observed_infos(
    db: Database, rows: list[dict[str, Any]], store: LiveEventStore | None,
) -> list[LiveSessionInfo]:
    observations = inbox_observations(db, rows)
    infos = []
    for row in rows:
        depth, acceptance_only = observations.get(row["session_id"], (None, None))
        infos.append(to_info(row, depth=depth, store=store, acceptance_only=acceptance_only))
    return infos


async def with_local_mux(
    infos: list[LiveSessionInfo], host: str | None,
) -> list[LiveSessionInfo]:
    candidates = [
        {
            "session_id": item.session_id, "worktree_id": item.worktree_id, "machine": item.machine,
            "live": item.status == "live", "active": item.pid is not None, "pid": item.pid,
            "hosting": "cli", **item.turn_observation.model_dump(),
        }
        for item in infos if item.turn_observation is not None
        and item.turn_observation.turn_state is None
        and (item.venue is None or item.venue.kind == "local")
    ]
    await observe_mux_turns(candidates, host)
    by_id = {
        row["session_id"]: BridgeTurnObservation.model_validate(row)
        for row in candidates if row.get("turn_state_source") == "mux"
    }
    return [
        item.model_copy(update={"turn_observation": by_id[item.session_id]})
        if item.session_id in by_id else item for item in infos
    ]
