"""Consume the workspace owner's qualified native-session process observation."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

_REGISTRY_FIELDS = (
    "turn_state", "turn_state_source", "last_activity_at", "liveness",
    "registered_at", "updated_at", "undelivered_inbox_depth",
)


def registry_activity(row: dict[str, Any] | None, *, projected: bool = False) -> dict[str, Any]:
    return (
        {field: row.get(field) for field in _REGISTRY_FIELDS}
        if row is not None and (projected or row.get("turn_state_source") == "registry")
        else dict.fromkeys(_REGISTRY_FIELDS)
    )


_TURN_STATES = {
    "registry": {"running", "idle"},
    "managed": {"busy", "idle"},
    "mux": {"busy", "idle", "input_required", "autopilot_stopped", "error"},
}


def activity_instant(value: object) -> float | None:
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:
            return None
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.utcoffset() is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    return None


def activity_stamp(value: float | None) -> str | None:
    if value is not None:
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError):
            pass
    return None


def turn_activity(*rows: dict[str, Any] | None) -> dict[str, Any]:
    """Combine current observations of one exact conversation, not its routes."""
    turns: list[tuple[float, int, str, str, float | None]] = []
    waiting: bool | None = None
    empty_registry: list[float | None] = []
    for row in rows:
        if row is None:
            continue
        wait = row.get("waiting")
        if type(wait) is bool:
            waiting = wait if waiting is None else waiting or wait
        source, state = row.get("turn_state_source"), row.get("turn_state")
        if source == "registry" and state is None:
            empty_registry.append(activity_instant(row.get("last_activity_at")))
        if not isinstance(source, str) or not isinstance(state, str) or state not in _TURN_STATES.get(source, ()):
            continue
        stamp = activity_instant(row.get("last_activity_at"))
        rank = {"registry": 0, "mux": 1, "managed": 2}[source]
        turns.append((stamp if stamp is not None else float("-inf"), rank, state, source, stamp))
    # Registry idle can be an ingest-time turn-end, not settlement of exact mux input.
    if any(source == "mux" and state == "input_required" and stamp is not None
           for _, _, state, source, stamp in turns):
        turns = [entry for entry in turns if entry[2:4] != ("idle", "registry")]
    best = max(((stamp, rank) for stamp, rank, *_ in turns), default=None)
    if best is None:
        return dict(
            turn_state=None, turn_state_source="registry" if empty_registry else None,
            last_activity_at=max((stamp for stamp in empty_registry if stamp is not None), default=None),
            waiting=waiting,
        )
    winners = {entry for entry in turns if entry[:2] == best}
    if len(winners) != 1:
        return dict(turn_state=None, turn_state_source=None, last_activity_at=None, waiting=waiting)
    _, _, state, source, instant = winners.pop()
    return dict(
        turn_state=state, turn_state_source=source,
        last_activity_at=instant if source == "registry" else activity_stamp(instant), waiting=waiting,
    )


def recorded_native_sessions(metadata: dict[str, Any]) -> set[str]:
    identities = metadata.get("live_session_ids")
    if (
        metadata.get("session_lock_live") is True
        and isinstance(identities, list)
        and identities
        and all(isinstance(value, str) and value for value in identities)
    ):
        return set(identities)
    return set()


def workspace_native_identities(metadata: dict[str, Any]) -> set[str]:
    return recorded_native_sessions(metadata) | {
        value for key in ("acp_session_id", "last_session_id")
        if isinstance(value := metadata.get(key), str) and value
    }


def observed_native_sessions(
    metadata: dict[str, Any], *, owner_current: bool,
) -> set[str] | None:
    if not owner_current:
        return None
    if metadata.get("session_lock_live") is False:
        return set()
    return recorded_native_sessions(metadata) or None


def native_activity(
    native: str | None,
    *,
    owner_natives: set[str] | None,
    managed: list[dict[str, Any]],
    hosts: list[dict[str, Any]],
    ambiguous: bool,
    observed_local_cli: bool = False,
) -> tuple[bool | None, str | None]:
    if ambiguous or native is None:
        return None, "native_identity_unconfirmed"
    running = any(
        row.get("acp_session_id") == native and row.get("session_live") is True
        for row in managed
    ) or any(
        row.get("session_id") == native
        and row.get("liveness") in {"observed", "active", "stalled"}
        for row in hosts
    )
    if owner_natives is not None:
        if native in owner_natives:
            return True, None
        if running or observed_local_cli:
            return None, "native_activity_conflict"
        terminal = next((
            row.get("status") for row in managed
            if row.get("acp_session_id") == native
            and row.get("status") in {"failed", "stopped", "ended"}
        ), None)
        return False, (
            "session-replaced" if owner_natives
            else "failed" if terminal == "failed"
            else "stopped" if terminal in {"stopped", "ended"}
            else "process-exited"
        )
    return (True, None) if running or observed_local_cli else (None, "native_process_unconfirmed")


def unlisted_live_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
    if row.get("active") is not None or (
        row.get("live") is not True and row.get("hosting") != "mux"
    ):
        return None
    return {
        "diagnostic": "unlisted-live",
        "host": (row.get("route") or {}).get("host") or row.get("machine"),
        "project": row.get("project"),
        "handle": row["handle"],
        "worktree_id": row.get("worktree_id"),
        "hosting": row.get("hosting"),
        "activity_reason": row.get("activity_reason") or "native_process_unconfirmed",
    }
