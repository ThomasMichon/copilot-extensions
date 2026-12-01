"""Consume the workspace owner's qualified native-session process observation."""

from __future__ import annotations

from typing import Any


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
        if running:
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
    return (True, None) if running else (None, "native_process_unconfirmed")
