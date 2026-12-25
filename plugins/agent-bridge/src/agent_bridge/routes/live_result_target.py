"""Resolve the represented session that serves one result request."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ..models import LiveSessionInfo

if TYPE_CHECKING:
    from ..db import Database


class LiveResultTarget(LiveSessionInfo):
    message_inspection_session_id: str


def resolve_registration_target(db: Database, ref: str) -> tuple[dict[str, Any] | None, str]:
    """Return the selected registration and the session id that owns ``ref``'s messages.

    An exact session keeps its own id, including a retired alias. A worktree
    reference selects its current represented session.
    """
    exact = db.get_live_session(ref)
    if exact is not None:
        return exact, ref
    ownership = db.get_worktree_ownership(ref)
    if ownership:
        owned = db.get_session(ownership.get("session_id") or "")
        if owned is not None and owned.get("status") in {"running", "idle"}:
            return None, ref
    session_id = db.current_represented_session_for_worktree(ref, now=time.time())
    return (db.get_live_session(session_id), session_id) if session_id else (None, ref)
