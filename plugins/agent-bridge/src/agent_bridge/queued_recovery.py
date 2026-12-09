"""Automatic recovery owed to a queue whose reattached Host died.

A reattached Host that exits leaves its queued prompts behind a dead client,
and the heartbeat resumes the session to deliver them. That resume can fail
and leave the session STOPPED with no client at all, so the owed recovery is
kept on the session rather than inferred from its client: it is retried under
the background-recovery backoff until a running client confirms recovery, or
an explicit stop (or dormancy) retires it. A restart drops that in-memory
marker, so :func:`restore` rebuilds it from durable state once the startup
reattach pass has run.
"""

from __future__ import annotations

import time
from typing import Any

from .session_recovery_dormancy import _background_recovery_backoff_seconds

_now = time.time


def state(session: Any) -> tuple[int, float] | None:
    """An owed recovery's (consecutive failures, retry-at time), or None."""
    owed_state: tuple[int, float] | None = getattr(session, "_queue_recovery", None)
    return owed_state


def owed(session: Any) -> bool:
    """Whether an automatic queue recovery failed and is still owed."""
    return state(session) is not None


def due(session: Any) -> bool:
    """Whether an owed recovery's backoff has elapsed."""
    owed_state = state(session)
    return owed_state is not None and _now() >= owed_state[1]


def note_failure(session: Any) -> int:
    """Record one failed recovery; returns the consecutive failure count."""
    failures = (state(session) or (0, 0.0))[0] + 1
    session._queue_recovery = (failures, _now() + _background_recovery_backoff_seconds(failures))
    return int(failures)


def settle(session: Any) -> None:
    """Retire the owed recovery: confirmed recovered, or explicitly stopped."""
    session._queue_recovery = None


def restore(manager: Any) -> int:
    """Re-arm, due at once, the recoveries a restart dropped; returns the count.

    Durable state alone identifies them: a session still STOPPED with
    background recovery enabled (an explicit stop, the idle reaper and
    dormancy persist it disabled), a native conversation to resume, queued
    prompts and no Session Host record. A recorded Host belongs to its own
    reattach or pending-stop pass, and a cold-outage session to cold recovery.
    """
    from .cold_outages import latest
    from .managed_stop_state import prompt_fenced
    from .session_status import SessionStatus

    restored = 0
    for session in list(manager._sessions.values()):
        sid = session.session_id
        if (
            owed(session) or session.status != SessionStatus.STOPPED
            or not session.background_recovery_enabled or not session.acp_session_id
            or manager._client_running(session) or session._lifecycle_lock.locked()
            or manager._host_index.get(sid) is not None
            or not manager._db.count_pending_prompts(sid)
            or latest(manager._db, sid) is not None or prompt_fenced(manager, sid)
        ):
            continue
        session._queue_recovery = (0, _now())
        restored += 1
    return restored
