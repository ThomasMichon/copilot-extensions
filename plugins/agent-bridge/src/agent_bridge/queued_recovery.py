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


def _startup_eligible(
    manager: Any, session: Any, *, account_for_resume: bool = False,
    allow_disconnected_idle: bool = False,
) -> bool:
    from .cold_outages import latest
    from .managed_stop_state import prompt_fenced
    from .session_status import SessionStatus

    sid = session.session_id
    resuming = (
        account_for_resume
        and session.status in (SessionStatus.STOPPED, SessionStatus.STARTING)
        and session._lifecycle_lock.locked()
    )
    recoverable = (
        session.status == SessionStatus.STOPPED
        or allow_disconnected_idle and session.status == SessionStatus.IDLE
    )
    return bool(
        (resuming or recoverable and not manager._client_running(session))
        and session.background_recovery_enabled
        and session.acp_session_id
        and manager._db.count_pending_prompts(sid)
        and latest(manager._db, sid) is None
        and not prompt_fenced(manager, sid)
    )


def waiting_for_startup_owner(manager: Any, session: Any) -> bool:
    """Check zero-attempt startup work before a heartbeat can resume it."""
    recovery = state(session)
    if recovery is None or recovery[0] != 0:
        return False
    if not _startup_eligible(manager, session, allow_disconnected_idle=True):
        settle(session)
        return False
    index = manager._host_index
    return index is None or index.get(session.session_id) is not None


def restore(manager: Any) -> int:
    """Re-arm durable eligible queues, including ones with a temporary owner.

    The heartbeat waits for the lifecycle lock and any indexed Host before
    spending an attempt. Cold outages and fenced or explicitly stopped
    sessions remain under their existing owners.
    """
    restored = 0
    for session in list(manager._sessions.values()):
        if owed(session) or not _startup_eligible(manager, session, account_for_resume=True):
            continue
        session._queue_recovery = (0, _now())
        restored += 1
    return restored
