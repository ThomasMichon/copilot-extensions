"""Automatic recovery owed to a queue whose reattached Host died.

A reattached Host that exits leaves its queued prompts behind a dead client,
and the heartbeat resumes the session to deliver them. That resume can fail
and leave the session STOPPED with no client at all, so the owed recovery is
kept on the session rather than inferred from its client: it is retried under
the background-recovery backoff until a running client confirms recovery, or
an explicit stop (or dormancy) retires it.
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
