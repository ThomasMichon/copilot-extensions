"""Zero-DB in-memory EventLog registry and retirement helpers for ``CoreV2SessionFacade``."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade


class _FacadeEventLogsMixin:
    """Expose active EventLogs without SQLite queries and notify retirement consumers."""

    def _retire_event_log(self, sid: str) -> None:
        """Pop an ended session's EventLog and hand it to registered retirement consumers only.

        When no consumer is registered (e.g. federation disabled), the EventLog is
        released immediately with zero retention overhead.
        """
        facade = cast("CoreV2SessionFacade", self)
        ev_log = facade._event_logs.pop(sid, None)
        if ev_log is None:
            return
        callbacks = list(getattr(facade, "_event_log_retired_callbacks", ()))
        if not callbacks:
            return
        for cb in callbacks:
            with contextlib.suppress(Exception):
                cb(sid, ev_log)

    def add_event_log_retired_callback(self, callback: Any) -> None:
        """Register a listener invoked when a managed session's EventLog is retired."""
        facade = cast("CoreV2SessionFacade", self)
        callbacks: list[Any] | None = getattr(facade, "_event_log_retired_callbacks", None)
        if callbacks is None:
            callbacks = []
            setattr(facade, "_event_log_retired_callbacks", callbacks)
        if callback not in callbacks:
            callbacks.append(callback)

    def remove_event_log_retired_callback(self, callback: Any) -> None:
        facade = cast("CoreV2SessionFacade", self)
        callbacks: list[Any] | None = getattr(facade, "_event_log_retired_callbacks", None)
        if callbacks is not None:
            with contextlib.suppress(ValueError):
                callbacks.remove(callback)

    def iter_event_logs(self) -> list[tuple[str, Any]]:
        """Return in-memory ``(session_id, EventLog)`` pairs with zero SQLite queries."""
        facade = cast("CoreV2SessionFacade", self)
        pairs: list[tuple[str, Any]] = list(facade._event_logs.items())
        seen = set(facade._event_logs)
        for sess in facade._legacy.list_sessions():
            sid = getattr(sess, "session_id", None)
            ev_log = getattr(sess, "event_log", None)
            if isinstance(sid, str) and sid not in seen and ev_log is not None:
                pairs.append((sid, ev_log))
                seen.add(sid)
        return pairs
