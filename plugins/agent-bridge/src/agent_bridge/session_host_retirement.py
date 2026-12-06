"""Retry outstanding far-side Session Host retirements.

A far-side record is retired only once its Host-owned stop confirms the exact
launch gone (see ``session_host.remote_stop``). A pending, failed or
unschedulable stop keeps the durable record; this mixin also remembers that
exact record as an outstanding retirement, so the heartbeat retries its stop
with bounded backoff -- including an orphan record with no session, which no
other pass revisits during the daemon's lifetime. An entry is dropped once the
record is retired or no longer names that launch, or after the attempt cap:
each attempt can wake a stopped CodeSpace, and the durable record still waits
for the next startup reap.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .session_manager import log

if TYPE_CHECKING:
    from .session_manager import SessionManager

# Six attempts, 30 s apart at first and doubling: about 15 minutes in all.
_RETRY_BASE_S = 30.0
_RETRY_ATTEMPTS = 6


@dataclass
class _Retirement:
    rec: Any
    attempts: int = 0
    due: float = 0.0  # monotonic; ``math.inf`` while a stop is in flight


class _RetirementBook:
    """Outstanding retirements by session; safe to note from a worker thread."""

    def __init__(self) -> None:
        self._entries: dict[str, _Retirement] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def note(self, rec: Any) -> None:
        with self._lock:
            entry = self._entries.get(rec.session_id)
            if entry is None or entry.rec != rec:
                self._entries[rec.session_id] = _Retirement(rec)

    def started(self, rec: Any) -> None:
        with self._lock:
            entry = self._entries.get(rec.session_id)
            if entry is not None and entry.rec == rec:
                entry.due = math.inf

    def settle(self, rec: Any, *, done: bool, now: float) -> int | None:
        """Drop a done entry or back it off; the attempt count when abandoned."""
        with self._lock:
            entry = self._entries.get(rec.session_id)
            if entry is None or entry.rec != rec:
                return None
            if done:
                del self._entries[rec.session_id]
                return None
            entry.attempts += 1
            if entry.attempts >= _RETRY_ATTEMPTS:
                del self._entries[rec.session_id]
                return entry.attempts
            entry.due = now + _RETRY_BASE_S * 2 ** (entry.attempts - 1)
            return None

    def forget(self, rec: Any) -> None:
        with self._lock:
            entry = self._entries.get(rec.session_id)
            if entry is not None and entry.rec == rec:
                del self._entries[rec.session_id]

    def due(self, now: float) -> list[Any]:
        with self._lock:
            return [entry.rec for entry in self._entries.values() if entry.due <= now]


class _RemoteRetirementMixin:
    """Outstanding far-side retirement intent and its heartbeat retry."""

    _remote_retirements: _RetirementBook | None = None

    def _retirement_book(self) -> _RetirementBook:
        book = self._remote_retirements
        if book is None:
            # ``dict.setdefault`` is atomic: concurrent first callers share one book.
            book = cast("_RetirementBook", vars(self).setdefault(
                "_remote_retirements", _RetirementBook(),
            ))
        return book

    def _remote_retirement_due(self, now: float | None = None) -> bool:
        book = self._remote_retirements
        return book is not None and bool(book.due(time.monotonic() if now is None else now))

    def _retire_remote_record(self, rec: Any) -> bool:
        """Retire ``rec`` only while it still names this exact launch (off-loop)."""
        self = cast("SessionManager", self)
        with self._host_index.retiring_current(rec) as admitted:
            return bool(admitted)

    def _settle_remote_retirement(self, rec: Any, retired: bool) -> None:
        self = cast("SessionManager", self)
        current = self._host_index.get(rec.session_id) if self._host_index is not None else None
        abandoned = self._retirement_book().settle(
            rec, done=retired or current != rec, now=time.monotonic(),
        )
        if abandoned is not None:
            log.warning(
                "Remote Session Host stop for session %s is still unconfirmed after %d "
                "attempts; keeping the record for the next startup reap",
                rec.session_id, abandoned,
            )

    async def retry_remote_retirements(self) -> int:
        """Restart each due Host-owned stop whose record still names its launch."""
        self = cast("SessionManager", self)
        book = self._remote_retirements
        if book is None:
            return 0
        started = 0
        for rec in book.due(time.monotonic()):
            if self._host_index is None or self._host_index.get(rec.session_id) != rec:
                book.forget(rec)
                continue
            if self._start_remote_reap(rec, getattr(rec, "endpoint", None) or {}, retire=True):
                started += 1
        return started
