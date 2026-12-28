"""Positive registered-turn evidence, independent of legacy inbox ACK state."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import math
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from .db_core import LIVE_SESSION_STALE_SECONDS, live_session_is_fresh
from .live_turn_state import is_subagent_event

if TYPE_CHECKING:
    from .db import Database

_BUSY = frozenset({"user.message", "assistant.turn_start", "tool.execution_start"})
_IDLE = frozenset({"assistant.turn_end", "assistant.idle", "session.idle"})
_RESET = frozenset({"session.start", "session.resume", "session.shutdown"})
_LIMIT = 4096
_State = Literal["busy", "idle"]
_Identity = tuple[str, int | None, float | None, float]


class RegisteredTurnInfo(BaseModel):
    turn_state: _State | None = None
    turn_state_source: Literal["registration"] | None = None
    last_activity_at: str | None = None
    undelivered_inbox_depth: int | None = None


def _seconds(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            seconds = float(value)
        except OverflowError:
            return None
        if math.isfinite(seconds):
            return seconds
    return None


def _identity(row: dict[str, Any]) -> _Identity | None:
    sid = row.get("session_id")
    registered = _seconds(row.get("registered_at"))
    if not isinstance(sid, str) or not sid or registered is None:
        return None
    pid = row.get("pid")
    return sid, pid if type(pid) is int else None, _seconds(row.get("process_started_at")), registered


class RegisteredTurns:
    """One bounded observation per exact extension registration, never persisted by ACK."""

    def __init__(self) -> None:
        self._rows: OrderedDict[str, tuple[_Identity, float | None, _State | None]] = OrderedDict()
        self._lock = Lock()

    def capture(
        self, row: dict[str, Any], events: list[dict[str, Any]], *, now: float,
        already_seen: frozenset[str], replay: bool = False,
    ) -> None:
        key = _identity(row)
        if key is None or not live_session_is_fresh(row, now):
            return
        floor = key[2] if key[2] is not None else key[3]
        observations: list[tuple[float | None, _State | None]] = []
        for event in events:
            kind, stamp = event.get("type"), _seconds(event.get("timestamp"))
            if (
                not isinstance(kind, str) or is_subagent_event(event) or (
                    isinstance(event_id := event.get("id"), str) and event_id in already_seen
                )
            ):
                continue
            if kind in _BUSY:
                state: _State | None = "busy"
            elif kind in _IDLE:
                state = "idle"
            elif kind in _RESET:
                state = None
            else:
                continue
            if stamp is None:
                if not replay:
                    observations.append((None, None))
            elif floor <= stamp <= now:
                observations.append((stamp, state))
        if not observations:
            return
        with self._lock:
            sid = key[0]
            previous = self._rows.get(sid)
            watermark = None
            observed: _State | None = None
            if previous is not None and previous[0] == key:
                _, watermark, observed = previous
            for stamp, state in observations:
                if stamp is None:
                    observed = None
                elif watermark is None or stamp >= watermark:
                    watermark, observed = stamp, state
            selected = (key, watermark, observed)
            if selected == previous:
                return
            self._rows[sid] = selected
            self._rows.move_to_end(sid)
            if len(self._rows) > _LIMIT:
                self._rows.popitem(last=False)

    def read(self, row: dict[str, Any], *, now: float, depth: int | None) -> RegisteredTurnInfo:
        key = _identity(row)
        if key is None or not live_session_is_fresh(row, now):
            return RegisteredTurnInfo()
        with self._lock:
            current = self._rows.get(key[0])
        if current is None or key != current[0] or current[1] is None or current[2] is None:
            return RegisteredTurnInfo(undelivered_inbox_depth=depth)
        try:
            when = datetime.fromtimestamp(current[1], timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return RegisteredTurnInfo(undelivered_inbox_depth=depth)
        return RegisteredTurnInfo(
            turn_state=current[2], turn_state_source="registration", last_activity_at=when,
            undelivered_inbox_depth=depth,
        )


def inbox_depths(
    db: Database, rows: list[dict[str, Any]], *, now: float,
) -> dict[str, int]:
    keys = {key[0]: key for row in rows
            if live_session_is_fresh(row, now) and (key := _identity(row)) is not None}
    if not keys:
        return {}
    try:
        counts = db.execute_read(
            "SELECT s.session_id,s.pid,s.process_started_at,s.registered_at,count(m.id) "
            "FROM live_sessions AS s LEFT JOIN live_messages AS m ON m.session_id=s.session_id "
            "AND m.delivered_at IS NULL AND m.consumed_at IS NULL AND m.disposition_json IS NULL "
            "AND m.kind NOT LIKE 'control:%' "
            "WHERE s.status='live' AND s.updated_at>=? "
            "AND s.session_id IN (SELECT value FROM json_each(?)) GROUP BY s.session_id",
            (now - LIVE_SESSION_STALE_SECONDS, json.dumps(list(keys))),
        )
    except sqlite3.Error:
        return {}
    return {str(row[0]): int(row[4]) for row in counts if tuple(row)[:4] == keys.get(row[0])}
