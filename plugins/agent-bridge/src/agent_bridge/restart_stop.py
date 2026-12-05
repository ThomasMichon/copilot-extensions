"""The cold-start boundary for a session whose process did not survive a restart."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .session_status import SessionStatus

if TYPE_CHECKING:
    from .db import Database
    from .events import EventLog, SseEvent
    from .session_manager import Session

log = logging.getLogger("agent-bridge")

ACTIVE = frozenset({SessionStatus.RUNNING.value, SessionStatus.IDLE.value, SessionStatus.STARTING.value})


def stop_after_restart(db: Database, session: Session, now: float) -> bool:
    """Persist STOPPED and interrupt open turns in one transaction. Return whether a turn was interrupted."""
    sid = session.session_id
    interrupted = db.stop_after_restart(sid, now)
    session.status = SessionStatus.STOPPED
    log.info("Session %s (%s) marked STOPPED after restart", sid, session.name)
    return interrupted


def _is_restart_stop(event: SseEvent) -> bool:
    return (event.event == "session_state_changed" and event.data.get("status") == SessionStatus.STOPPED.value
            and event.data.get("trigger") == "daemon_restart")


def publish_restart_stop(event_log: EventLog, interrupted: bool) -> None:
    """Persist the restart boundary the database already records.

    A formerly-running turn cannot remain open in telemetry/SSE after its
    process is gone. A retry after a partial publication appends only what is
    still missing.
    """
    tail = event_log.get_events(max(event_log.latest_id - 1, 0))[-1:]
    if tail and _is_restart_stop(tail[0]):
        return
    already_interrupted = bool(tail) and tail[0].event == "turn_complete" \
        and tail[0].data.get("stop_reason") == "interrupted"
    if (interrupted and not already_interrupted
            and event_log.telemetry_conversation_state in {None, "sending", "responding"}):
        event_log.append("turn_complete", {"stop_reason": "interrupted"})
    event_log.append("session_state_changed", {"status": SessionStatus.STOPPED.value, "trigger": "daemon_restart"})
