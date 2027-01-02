"""EventLog registry, legacy history parents, and retirement for ``CoreV2SessionFacade``."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import sqlite3

    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord


class _FacadeEventLogsMixin:
    """Own history-parent admission and expose the in-memory EventLog registry."""

    def _ensure_db_session_row(self, db: Any, record: CoreV2SessionRecord | None, session_id: str) -> None:
        from .end_retirement import registry_nowait
        from .session_view import STATE_TO_STATUS, deserialize_spawn_target
        from .transports import TransportUnavailableError

        facade = cast("CoreV2SessionFacade", self)
        get_sess = getattr(db, "get_session", None)
        create_sess = getattr(db, "create_session", None)
        if not (callable(get_sess) and callable(create_sess)) or record is None or record.exact_end_phase is not None:
            return
        if get_sess(session_id) is not None:
            return

        def verify_before_commit(_conn: sqlite3.Connection) -> None:
            # The legacy writer slot also serializes exact-end deletion.
            with registry_nowait(facade._registry):
                current = facade._registry.get(session_id)
                if current is None or current.exact_end_phase is not None or current != record:
                    raise TransportUnavailableError("core-history-parent-changed")

        meta = record.metadata
        target = deserialize_spawn_target(meta.get("target"), record.cwd)
        # Legacy rehydration and GC must not mutate Core-owned history.
        venue = dict(target.venue) if isinstance(target.venue, dict) else {}
        venue["_core_v2_owned"] = True
        target.venue = venue
        raw_name = meta.get("name")
        name = str(raw_name) if isinstance(raw_name, str) and raw_name else session_id
        raw_agent = meta.get("agent_name")
        agent_name = str(raw_agent) if isinstance(raw_agent, str) and raw_agent else None
        raw_caller = meta.get("caller_id")
        caller_id = str(raw_caller) if isinstance(raw_caller, str) and raw_caller else None
        raw_csid = meta.get("caller_session_id")
        caller_session_id = str(raw_csid) if isinstance(raw_csid, str) and raw_csid else None
        with contextlib.suppress(Exception):
            create_sess(
                session_id, name, agent_name, record.cwd, target.type, STATE_TO_STATUS[record.state].value,
                record.created_at, target_json=target.to_json(), caller_id=caller_id,
                caller_session_id=caller_session_id, acp_session_id=record.acp_session_id,
                background_recovery_enabled=record.background_recovery_enabled,
                _on_create=verify_before_commit,
            )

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
