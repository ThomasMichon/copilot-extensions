"""Watch admission and release against the exact session object held by a stream."""

from __future__ import annotations

from typing import Any


def begin_watch(session: Any) -> bool:
    from .core_v2.session_view import CoreV2SessionView

    if isinstance(session, CoreV2SessionView):
        return session.subscribe()
    session.subscriber_count += 1
    return True


def end_watch(session: Any) -> None:
    from .core_v2.session_view import CoreV2SessionView

    if isinstance(session, CoreV2SessionView):
        session.unsubscribe()
    else:
        session.subscriber_count = max(0, session.subscriber_count - 1)
        if session.subscriber_count == 0:
            session.touch()
