"""The cold-start boundary for a session whose process did not survive a restart."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .session_status import SessionStatus

if TYPE_CHECKING:
    from .db import Database
    from .events import EventLog
    from .session_manager import Session

log = logging.getLogger("agent-bridge")

ACTIVE = frozenset({SessionStatus.RUNNING.value, SessionStatus.IDLE.value, SessionStatus.STARTING.value})


def stop_after_restart(db: Database, session: Session, now: float) -> bool:
    """Persist STOPPED and interrupt open turns. Return whether a turn was interrupted."""
    sid = session.session_id
    session.status = SessionStatus.STOPPED
    db.update_session_status(sid, SessionStatus.STOPPED.value, now)
    log.info("Session %s (%s) marked STOPPED after restart", sid, session.name)
    interrupted = False
    for turn in db.get_turns(sid):
        if turn.get("completed_at") is None:
            db.update_turn(sid, turn["turn_index"], stop_reason="interrupted", completed_at=now)
            interrupted = True
    return interrupted


def publish_restart_stop(event_log: EventLog, interrupted: bool) -> None:
    """Persist the restart boundary the database already records.

    A formerly-running turn cannot remain open in telemetry/SSE after its
    process is gone.
    """
    if interrupted and event_log.telemetry_conversation_state in {None, "sending", "responding"}:
        event_log.append("turn_complete", {"stop_reason": "interrupted"})
    event_log.append("session_state_changed", {"status": SessionStatus.STOPPED.value, "trigger": "daemon_restart"})
