"""Live-session registrations this daemon process served (#15233).

The live-session table is shared by every daemon generation. A superseded
daemon must not count registrations that now heartbeat through its successor,
or it never drains while any interactive CLI is live. Each process's database
handle records the ids whose registration or heartbeat it wrote, and the
self-retire gate counts only fresh registrations served by this process within
the freshness window.
"""

from __future__ import annotations

from typing import Any, Protocol

from .db_core import LIVE_SESSION_STALE_SECONDS

_SERVED_ATTR = "_served_live_sessions"


class LiveSessionSource(Protocol):
    def list_fresh_live_sessions(self, *, now: float) -> list[dict[str, Any]]: ...


def _prune(served: dict[str, float], now: float) -> None:
    # Snapshot items so a concurrent writer cannot invalidate the iteration.
    for sid, seen in list(served.items()):
        if now - seen > LIVE_SESSION_STALE_SECONDS:
            served.pop(sid, None)


def note_served(owner: object, now: float, *session_ids: str) -> None:
    """Record on ``owner`` that this process served ``session_ids`` at ``now``."""
    served = getattr(owner, _SERVED_ATTR, None)
    if not isinstance(served, dict):
        served = {}
        setattr(owner, _SERVED_ATTR, served)
    for sid in session_ids:
        if sid:
            served[str(sid)] = now
    _prune(served, now)


class _ServedLiveSessions:
    def __init__(self, db: LiveSessionSource) -> None:
        self._db = db

    def list_fresh_live_sessions(self, *, now: float) -> list[dict[str, Any]]:
        rows = self._db.list_fresh_live_sessions(now=now)
        raw = getattr(self._db, _SERVED_ATTR, None)
        served: dict[str, float] = raw if isinstance(raw, dict) else {}
        _prune(served, now)
        return [
            row for row in rows
            if now - served.get(str(row.get("session_id")), float("-inf"))
            <= LIVE_SESSION_STALE_SECONDS
        ]


def served_view(db: LiveSessionSource | None) -> LiveSessionSource | None:
    """Limit ``db``'s fresh live registrations to those served by this process."""
    return None if db is None else _ServedLiveSessions(db)
