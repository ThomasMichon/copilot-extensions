"""Consume the workspace owner's qualified native-session process observation."""

from __future__ import annotations

from typing import Any

_REGISTRY_FIELDS = (
    "turn_state", "turn_state_source", "last_activity_at", "liveness",
    "registered_at", "updated_at", "undelivered_inbox_depth",
)


def registry_activity(row: dict[str, Any] | None) -> dict[str, Any]:
    return (
        {field: row.get(field) for field in _REGISTRY_FIELDS}
        if row is not None and row.get("turn_state_source") == "registry"
        else dict.fromkeys(_REGISTRY_FIELDS)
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
