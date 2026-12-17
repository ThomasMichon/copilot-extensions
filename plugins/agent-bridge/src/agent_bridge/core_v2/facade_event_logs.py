"""Zero-DB in-memory EventLog registry and retirement helpers for ``CoreV2SessionFacade``."""

from __future__ import annotations

import contextlib
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade

_MAX_RETIRED_EVENT_LOGS = 256


class _FacadeEventLogsMixin:
    """Expose active and recently retired EventLogs without SQLite queries."""

    def _retire_event_log(self, sid: str) -> None:
        """Retire an ended session's EventLog while keeping it boundedly available for federation drain."""
        facade = cast("CoreV2SessionFacade", self)
        ev_log = facade._event_logs.pop(sid, None)
        if ev_log is None:
            return
        retired: OrderedDict[str, Any] | None = getattr(facade, "_retired_event_logs", None)
        if retired is None:
            retired = OrderedDict()
            setattr(facade, "_retired_event_logs", retired)
        retired[sid] = ev_log
        retired.move_to_end(sid)
        while len(retired) > _MAX_RETIRED_EVENT_LOGS:
            retired.popitem(last=False)
        for cb in list(getattr(facade, "_event_log_retired_callbacks", ())):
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
        retired = getattr(facade, "_retired_event_logs", None)
        if isinstance(retired, dict):
            for sid, ev_log in retired.items():
                if sid not in seen and ev_log is not None:
                    pairs.append((sid, ev_log))
                    seen.add(sid)
        for sess in facade._legacy.list_sessions():
            sid = getattr(sess, "session_id", None)
            ev_log = getattr(sess, "event_log", None)
            if isinstance(sid, str) and sid not in seen and ev_log is not None:
                pairs.append((sid, ev_log))
                seen.add(sid)
        return pairs
