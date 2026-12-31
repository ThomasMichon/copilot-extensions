"""Append-only event log with monotonic IDs and SQLite persistence.

Each session has its own EventLog. Events are appended with
auto-incrementing integer IDs. The SSE endpoint uses ``get_events(after=N)``
to enable reconnect-safe streaming -- the client sends the last seen ID
and gets only newer events.

SSE event log for agent-bridge sessions.
"""

from __future__ import annotations

import asyncio
import math
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING, Any

from . import telemetry
from .event_tool_statistics import ToolStartCounter, ToolStartStatistics

if TYPE_CHECKING:
    from .db import Database


# Tool-call statuses (carried on tool_call_update events) that mean the call
# has finished, one way or another. Mirrors render._TERMINAL_TOOL_STATUS but
# kept local so the event log has no dependency on the display layer.
_TERMINAL_TOOL_STATUSES = frozenset(
    {
        "completed", "complete", "success", "succeeded",
        "failed", "error", "cancelled", "canceled",
    }
)


def is_nested_event_data(data: dict[str, Any]) -> bool:
    """Whether an event's data belongs to a sub-agent rather than the parent.

    A sub-agent's events carry ``agent_id`` and/or ``parent_tool_call_id`` (a
    represented CLI event may carry only the latter).
    """
    return bool(data.get("agent_id") or data.get("parent_tool_call_id"))


@dataclass
class SseEvent:
    """A single SSE-ready event with a monotonic ID."""

    id: int
    event: str
    data: dict[str, Any]
    timestamp: float = field(default_factory=time.time)


_MAX_OPEN_TOOL_CALLS = 1024


class EventLog:
    """Thread-safe append-only event log for a single session.

    When a ``Database`` and ``session_id`` are provided, events are
    persisted to SQLite on every append. The in-memory list is kept for
    live SSE consumers.
    """

    def __init__(
        self,
        *,
        db: Database | None = None,
        session_id: str | None = None,
        acp_session_id: str | None = None,
        worktree_id: str | None = None,
        telemetry_source: str = "owned",
        max_events: int | None = None,
    ) -> None:
        if max_events is not None and max_events <= 0:
            raise ValueError("max_events must be positive")
        self._max_events = max_events
        self._events: list[SseEvent] = []
        self._open_tool_calls: dict[str, SseEvent] = {}
        self._root_terminal_cutoff: float | None = None
        self._lock = Lock()
        self._next_id = 1
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._observation_revision = 0
        self.source_unavailable = False
        self._tool_statistics: ToolStartCounter | None
        self._reset_tool_statistics()
        #: Set when this log was merged into another: (target log, old id -> new id).
        self.merged_into: tuple[EventLog, dict[int, int]] | None = None
        self._db = db
        self._session_id = session_id
        self._telemetry = telemetry.SessionTraceReducer(
            session_id,
            acp_session_id=acp_session_id,
            worktree_id=worktree_id,
            source=telemetry_source,
        )

    @classmethod
    def from_captured_events(
        cls, events: list[SseEvent], next_id: int | None, *,
        db: Database, session_id: str, acp_session_id: str | None,
        worktree_id: str | None,
    ) -> EventLog:
        """Hydrate a validated private tail without DB flush/read or emitted events."""
        ids = [event.id for event in events]
        if (
            type(next_id) is not int or next_id <= max(ids, default=0)
            or ids != sorted(set(ids)) or any(index <= 0 for index in ids)
        ):
            raise ValueError("Invalid captured event cursor")
        log = cls(
            db=db, session_id=session_id, acp_session_id=acp_session_id,
            worktree_id=worktree_id,
        )
        for evt in events:
            log._events.append(evt)
            log._observe_tool_start(evt)
            log._track_tool_event(evt)
            if evt.id == 1:
                log._telemetry.set_log_origin(evt.timestamp)
            log._telemetry.observe(evt.event, evt.data, event_id=evt.id)
        log._next_id = next_id
        return log

    @classmethod
    def from_db(
        cls,
        db: Database,
        session_id: str,
        *,
        acp_session_id: str | None = None,
        worktree_id: str | None = None,
        telemetry_source: str = "owned",
    ) -> EventLog:
        """Create an EventLog pre-populated with persisted events."""
        db.flush()
        log = cls(
            db=db,
            session_id=session_id,
            acp_session_id=acp_session_id,
            worktree_id=worktree_id,
            telemetry_source=telemetry_source,
        )
        rows = db.get_events(session_id, after=0)
        with log._lock:
            for row in rows:
                evt = SseEvent(
                    id=row["event_id"],
                    event=row["event_type"],
                    data=row["data"],
                    timestamp=row["timestamp"],
                )
                log._events.append(evt)
                log._observe_tool_start(evt)
                log._track_tool_event(evt)
                if evt.id == 1:
                    log._telemetry.set_log_origin(evt.timestamp)
                log._telemetry.observe(
                    evt.event, evt.data, event_id=evt.id
                )

            max_id = db.get_max_event_id(session_id)
            log._next_id = max_id + 1
        return log

    def _refresh_position(self) -> tuple[str | None, int, int]:
        return self._telemetry.log_epoch, self._next_id, self._observation_revision

    def refresh_position(self) -> tuple[str | None, int, int]:
        with self._lock:
            return self._refresh_position()

    def continues(self, hydrated: EventLog | None) -> bool:
        """Whether `hydrated` keeps every consumed event ID of this history.

        A rebuilt journal renumbers from ID 1 under a new continuity ID, so an
        attached reader's cursor would skip replacement records. The caller's
        position check rejects a concurrent change to this log.
        """
        events = self._events
        if not events:
            return True
        return (
            hydrated is not None and bool(hydrated._events)
            and hydrated._telemetry.log_epoch == self._telemetry.log_epoch
            and hydrated._events[-1].id >= events[-1].id
        )

    def retire_missing_source(self, expected: tuple[str | None, int, int]) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if expected != self._refresh_position():
                return False
            self.source_unavailable = True
            self._observation_revision += 1
            waiters = list(self._waiters)
        finally:
            self._lock.release()
        for loop, waiter in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(waiter.set)
        return True

    def refresh_subscribed_history(
        self, hydrated: EventLog, *, expected: tuple[str | None, int, int] | None = None,
    ) -> bool:
        """Consume a private hydrated log; keep this reader's waiters and lock.

        The caller excludes writers and discards the temporary log after transfer.
        """
        if self._db is None or self._db is not hydrated._db or not self._session_id or self._session_id != hydrated._session_id:
            raise ValueError("Cannot refresh a different session's event history")
        # A local rebuild can already hold the log lock while waiting for SQLite.
        # Do not wait for it inside a publication transaction.
        if not self._lock.acquire(blocking=expected is None):
            return False
        try:
            if expected is not None and expected != self._refresh_position():
                return False
            self._events, hydrated._events = hydrated._events, self._events
            self._next_id, hydrated._next_id = hydrated._next_id, self._next_id
            self._open_tool_calls, hydrated._open_tool_calls = hydrated._open_tool_calls, self._open_tool_calls
            self._root_terminal_cutoff, hydrated._root_terminal_cutoff = (
                hydrated._root_terminal_cutoff, self._root_terminal_cutoff
            )
            self._tool_statistics, hydrated._tool_statistics = hydrated._tool_statistics, self._tool_statistics
            self._telemetry, hydrated._telemetry = hydrated._telemetry, self._telemetry
            self._observation_revision += 1
            waiters = list(self._waiters)
        finally:
            self._lock.release()
        for loop, waiter in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(waiter.set)
        return True

    def append(
        self, event_type: str, data: dict[str, Any], *, timestamp: float | None = None,
    ) -> SseEvent:
        """Append an event and return it with its assigned ID. `timestamp`
        keeps a replayed event's original occurrence time (default: now).

        Adds the event to the in-memory list and wakes SSE consumers before
        queueing the durable write, so live delivery is not blocked by SQLite.
        """
        ts = time.time() if timestamp is None else timestamp

        with self._lock:
            event_id = self._next_id
            self._next_id += 1
            evt = SseEvent(id=event_id, event=event_type, data=data, timestamp=ts)
            self._events.append(evt)
            self._observe_tool_start(evt)
            if self._max_events is not None and len(self._events) > self._max_events:
                overflow = len(self._events) - self._max_events
                evicted = self._events[:overflow]
                del self._events[:overflow]
                self._evict_tool_starts(evicted)
            self._track_tool_event(evt)
            waiters = list(self._waiters)
            if event_id == 1:
                self._telemetry.set_log_origin(ts)
            telemetry_records = self._telemetry.observe(
                event_type, data, event_id=event_id
            )

        for loop, waiter in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(waiter.set)
        if self._db is not None and self._session_id is not None:
            self._db.append_event(
                self._session_id, event_id, event_type, data, ts,
            )
            if event_id == 1 and self._telemetry.log_epoch:
                self._db.flush()
                self._db.update_delivery_cursor_invalidation_continuity(
                    self._session_id,
                    self._telemetry.log_epoch,
                    timestamp=ts,
                )
            from .status_producers import normalized, owned_event_identity
            normalized(
                self._db, self._session_id, event_type, data,
                owned_event_identity(self._session_id, self._telemetry.log_epoch, event_id),
                timestamp=ts,
            )
        # Generic telemetry seam: emit only the reducer's content-free
        # structural transitions (no-op unless a consumer registered a sink).
        for record in telemetry_records:
            self._emit_telemetry(record)
        return evt

    def bind_consumer_telemetry(self, binding: Any) -> None:
        """Retain owner admission independently of replaceable reducer/history state."""
        self._consumer_telemetry_binding = binding

    def _emit_telemetry(self, record: dict[str, Any]) -> None:
        from process_telemetry.emission import LEGACY

        if not hasattr(self, "_consumer_telemetry_binding"):
            owner = getattr(self._db, "_consumer_telemetry_owner", None)
            binding = LEGACY if owner is None else owner.binding_for_log(self._session_id)
            if owner is None or binding is not owner.unavailable:
                self._consumer_telemetry_binding = binding
        else:
            binding = self._consumer_telemetry_binding
        if binding is LEGACY:
            telemetry.emit(record)
        else:
            telemetry.emit(record, binding=binding)

    def set_telemetry_identity(
        self,
        *,
        acp_session_id: str | None = None,
        worktree_id: str | None = None,
    ) -> None:
        """Fill stable identities learned after session startup."""
        with self._lock:
            self._telemetry.update_identity(
                acp_session_id=acp_session_id,
                worktree_id=worktree_id,
            )

    @property
    def telemetry_conversation_state(self) -> str | None:
        """Conversation state derived from the durable event sequence."""
        with self._lock:
            return self._telemetry.conversation_state

    def get_events(self, after: int = 0) -> list[SseEvent]:
        """Return events with ID > ``after``."""
        with self._lock:
            if after == 0:
                return list(self._events)
            return [e for e in self._events if e.id > after]

    def snapshot_history(
        self, *, durable: bool = False
    ) -> tuple[str | None, list[SseEvent]]:
        """Atomically snapshot one event-log history and its continuity."""
        with self._lock:
            visible_count = len(self._events)
            if durable and self._db is not None and self._session_id is not None:
                durable_head = self._db.get_max_event_id(self._session_id)
                visible_count = min(visible_count, max(0, durable_head))
            continuity = (
                (self._telemetry.log_epoch or None)
                if visible_count > 0
                else None
            )
            return (continuity, list(self._events[:visible_count]))

    def rebuild(self, events: list[tuple[str, dict[str, Any]]]) -> int:
        """Replace the entire log with ``events`` (event_type, data) pairs.

        Clears both the persisted and in-memory events for this session and
        re-appends the supplied sequence from ID 1. Used by the resync flow,
        which treats the agent's load-time replay as the authoritative
        conversation history -- healing logs truncated by a mid-session
        disconnect. Returns the number of events written.
        """
        with self._lock:
            prior_head_id = self._events[-1].id if self._events else 0
            prior_origin_timestamp = (
                self._events[0].timestamp if self._events else None
            )
            prior_epoch = self._telemetry.log_epoch
            ts = time.time()
            if prior_origin_timestamp is not None:
                ts = max(
                    ts,
                    math.nextafter(prior_origin_timestamp, math.inf),
                )
            if self._db is not None and self._session_id is not None:
                self._db.begin_event_rebuild(
                    self._session_id,
                    prior_head_id=prior_head_id,
                    prior_continuity_id=prior_epoch or None,
                    timestamp=ts,
                )
            self._telemetry.begin_rebuild()
            self._events = []
            self._open_tool_calls = {}
            self._root_terminal_cutoff = None
            self._next_id = 1
            self._reset_tool_statistics()
            for event_type, data in events:
                event_id = self._next_id
                self._next_id += 1
                if self._db is not None and self._session_id is not None:
                    self._db.append_event(
                        self._session_id, event_id, event_type, data, ts,
                    )
                evt = SseEvent(
                    id=event_id, event=event_type, data=data, timestamp=ts
                )
                self._events.append(evt)
                self._observe_tool_start(evt)
                self._track_tool_event(evt)
                if event_id == 1:
                    self._telemetry.set_log_origin(ts)
                # Rebuild reducer state from authoritative history, but do not
                # emit historical telemetry again.
                self._telemetry.observe(event_type, data, event_id=event_id)
            count = len(self._events)
            rebuild_marker = self._telemetry.complete_rebuild(
                prior_epoch, count
            )
            if self._db is not None and self._session_id is not None:
                self._db.flush()
                if self._telemetry.log_epoch:
                    self._db.update_delivery_cursor_invalidation_continuity(
                        self._session_id,
                        self._telemetry.log_epoch,
                        timestamp=ts,
                    )
        self.wake_waiters()
        self._emit_telemetry(rebuild_marker)
        return count

    def wake_waiters(self) -> None:
        """Wake every pending reader so it re-reads (e.g. after a rebuild, or
        after this log was merged into another one)."""
        for loop, waiter in list(self._waiters):
            if not loop.is_closed():
                loop.call_soon_threadsafe(waiter.set)

    @property
    def latest_id(self) -> int:
        """The ID of the most recent event, or 0 if empty."""
        with self._lock:
            return self._events[-1].id if self._events else 0

    @property
    def continuity_id(self) -> str | None:
        """Private event-log continuity identity for opaque read positions.

        The telemetry reducer derives this value from the first event's durable
        timestamp, so an owned log reproduces it across restart and rotates it
        when resync rebuilds history. Empty logs have no usable position.
        Callers must never expose or parse this value directly.
        """
        with self._lock:
            if not self._events:
                return None
            return self._telemetry.log_epoch or None

    def snapshot_window_with_floor(
        self, *, after: int | None, limit: int, durable: bool = False
    ) -> tuple[str | None, int, int, list[SseEvent]]:
        """Atomically snapshot continuity, retained floor, head, and a bounded window."""
        durable_head: int | None = None
        if durable and self._db is not None and self._session_id is not None:
            durable_head = self._db.get_max_event_id(self._session_id)
        with self._lock:
            if not self._events:
                return (None, 0, 0, [])
            head_limit = (
                durable_head if durable_head is not None else self._events[-1].id
            )
            visible_count = bisect_right(
                self._events, head_limit, key=lambda event: event.id
            )
            if visible_count <= 0:
                return (None, 0, 0, [])
            continuity = self._telemetry.log_epoch or None
            floor = self._events[0].id
            head = self._events[visible_count - 1].id
            if limit <= 0:
                return (continuity, floor, head, [])
            if after is None:
                start = max(0, visible_count - limit)
                rows = list(self._events[start:visible_count])
            else:
                start = bisect_right(
                    self._events, after, 0, visible_count, key=lambda event: event.id
                )
                end = min(visible_count, start + limit)
                rows = list(self._events[start:end])
            return (continuity, floor, head, rows)

    def snapshot_window(
        self, *, after: int | None, limit: int, durable: bool = False
    ) -> tuple[str | None, int, list[SseEvent]]:
        """Atomically snapshot continuity, head, and a bounded event window.

        ``after=None`` selects the latest tail. An integer selects the ascending
        prefix after that event. Keeping all three reads under one lock prevents
        an append or rebuild from mixing a position from one history with events
        from another.
        """
        continuity, _floor, head, rows = self.snapshot_window_with_floor(
            after=after, limit=limit, durable=durable
        )
        return (continuity, head, rows)

    def snapshot_before(
        self, before: int, limit: int
    ) -> tuple[str | None, list[SseEvent], bool]:
        """Atomically snapshot the newest ``limit`` events with ``id < before``.

        Returns ``(continuity, events, has_more)`` from one history: the read
        holds the same lock as :meth:`rebuild`, so a page never mixes a
        replaced generation with its replacement, and ``continuity`` names the
        generation the ids belong to.
        """
        with self._lock:
            continuity = (
                (self._telemetry.log_epoch or None) if self._events else None
            )
            end = bisect_left(self._events, before, key=lambda event: event.id)
            start = max(0, end - max(0, limit))
            return (continuity, list(self._events[start:end]), start > 0)

    def snapshot_observation(
        self, *, after: int | None = None, before: int | None = None, limit: int = 64,
    ) -> tuple[str | None, int, int, list[SseEvent]]:
        """Read a bounded retained window and its exact range under one lock.

        Visibility is not a SQLite durability barrier. Captured private tails may
        start above one; source readers must preserve that retained floor.
        """
        with self._lock:
            return self._snapshot_observation_locked(after=after, before=before, limit=limit)

    def snapshot_observation_with_statistics(
        self, *, after: int | None = None, before: int | None = None, limit: int = 64,
    ) -> tuple[str | None, int, int, list[SseEvent], ToolStartStatistics]:
        """Read a page and range statistics at the same atomic native head.

        Statistics cover admitted retained records, independently of this page.
        They do not establish SQLite durability or complete session coverage.
        """
        with self._lock:
            continuity, floor, head, rows = self._snapshot_observation_locked(
                after=after, before=before, limit=limit,
            )
            try:
                statistics = (
                    self._tool_statistics.snapshot(
                        continuity=continuity, floor=floor, head=head,
                        records=len(self._events),
                    )
                    if self._tool_statistics is not None else
                    ToolStartStatistics(unavailable_reason="counter-unavailable")
                )
            except Exception:
                self._tool_statistics = None
                statistics = ToolStartStatistics(unavailable_reason="counter-unavailable")
            return continuity, floor, head, rows, statistics

    def _snapshot_observation_locked(
        self, *, after: int | None, before: int | None, limit: int,
    ) -> tuple[str | None, int, int, list[SseEvent]]:
        if not self._events:
            return None, 0, 0, []
        floor, head = self._events[0].id, self._events[-1].id
        if after is not None:
            start = bisect_right(self._events, after, key=lambda event: event.id)
            end = min(len(self._events), start + limit)
        else:
            end = (
                bisect_left(self._events, before, key=lambda event: event.id)
                if before is not None else len(self._events)
            )
            start = max(0, end - limit)
        return self._telemetry.log_epoch or None, floor, head, list(self._events[start:end])

    def _reset_tool_statistics(self) -> None:
        self._tool_statistics = None
        try:
            self._tool_statistics = ToolStartCounter()
        except Exception:
            self._tool_statistics = None

    def _observe_tool_start(self, event: SseEvent) -> None:
        # Ancillary projection failure must never reject a canonical record.
        try:
            if self._tool_statistics is not None:
                self._tool_statistics.observe(event.id, event.event)
        except Exception:
            self._tool_statistics = None

    def _evict_tool_starts(self, evicted: list[SseEvent]) -> None:
        try:
            if self._tool_statistics is None:
                return
            remaining_floor = self._events[0].id if self._events else 0
            for idx, ev in enumerate(evicted):
                next_floor = (
                    evicted[idx + 1].id if idx + 1 < len(evicted) else remaining_floor
                )
                self._tool_statistics.evict(ev.id, ev.event, next_floor=next_floor)
        except Exception:
            self._tool_statistics = None

    def snapshot_event(
        self, event_id: int, *, durable: bool = False
    ) -> tuple[str | None, SseEvent | None]:
        """Atomically read one event with the continuity that identifies it."""
        durable_head: int | None = None
        if durable and self._db is not None and self._session_id is not None:
            durable_head = self._db.get_max_event_id(self._session_id)
        with self._lock:
            head_limit = (
                durable_head
                if durable_head is not None
                else (self._events[-1].id if self._events else 0)
            )
            visible_count = bisect_right(
                self._events, head_limit, key=lambda event: event.id
            )
            continuity = (
                (self._telemetry.log_epoch or None)
                if visible_count > 0
                else None
            )
            event = None
            if event_id >= 1 and visible_count > 0:
                idx = bisect_left(
                    self._events, event_id, 0, visible_count, key=lambda ev: ev.id
                )
                if idx < visible_count and self._events[idx].id == event_id:
                    event = self._events[idx]
            return (continuity, event)

    def active_tool_call(
        self, *, include_nested: bool = True
    ) -> dict[str, Any] | None:
        """Return the most recent in-flight tool call, or ``None`` if idle.

        A tool call is *in-flight* once a ``tool_call_start`` is seen and until
        a later ``tool_call_update`` for the same ``tool_call_id`` carries a
        terminal status. This is what lets a live feed say *"still running:
        Build webapp — rush build … (17m)"* during a long, output-buffered
        tool call instead of a contentless heartbeat -- so a watcher can tell a
        busy agent from a hung one, and knows the last thing it was doing.

        Derived incrementally from the in-memory log; never persisted separately
        and never assigned an event id (so it cannot move a delivery cursor).
        """
        with self._lock:
            open_calls = list(self._open_tool_calls.values())
            if not include_nested:
                open_calls = [
                    event for event in open_calls
                    if not is_nested_event_data(event.data)
                ]
            if not open_calls:
                return None
            start = max(open_calls, key=lambda ev: ev.id)
        raw = start.data.get("raw_input") or {}
        command = None
        if isinstance(raw, dict):
            command = raw.get("command") or raw.get("description")
        return {
            "tool_call_id": start.data.get("tool_call_id"),
            "title": start.data.get("title")
            or start.data.get("kind")
            or "tool",
            "kind": start.data.get("kind"),
            "command": command,
            "started_at": start.timestamp,
            "started_id": start.id,
        }

    def _track_tool_event(self, event: SseEvent) -> None:
        """Update in-flight tool state while the event-log lock is held."""
        if event.data.get("history_replay") is True:
            return
        tool_call_id = event.data.get("tool_call_id") or ""
        if event.event == "tool_call_start":
            if (
                not is_nested_event_data(event.data)
                and self._root_terminal_cutoff is not None
                and event.timestamp <= self._root_terminal_cutoff
            ):
                return
            self._open_tool_calls.pop(tool_call_id, None)
            self._open_tool_calls[tool_call_id] = event
            while len(self._open_tool_calls) > _MAX_OPEN_TOOL_CALLS:
                self._open_tool_calls.pop(next(iter(self._open_tool_calls)))
        elif event.event == "tool_call_update":
            status = event.data.get("status")
            if status and str(status).lower() in _TERMINAL_TOOL_STATUSES:
                self._open_tool_calls.pop(tool_call_id, None)
        elif not is_nested_event_data(event.data) and (
            event.event in {"error", "autopilot_stopped"}
            or (
                event.event == "turn_complete"
                and str(event.data.get("stop_reason") or "").lower()
                in {"cancelled", "canceled", "interrupted", "autopilot_stopped"}
            )
        ):
            cutoff = event.timestamp
            if self._root_terminal_cutoff is None or cutoff > self._root_terminal_cutoff:
                self._root_terminal_cutoff = cutoff
            for key, open_evt in list(self._open_tool_calls.items()):
                if not is_nested_event_data(open_evt.data) and open_evt.timestamp <= self._root_terminal_cutoff:
                    self._open_tool_calls.pop(key, None)

    async def wait_for_events(
        self, after: int, timeout: float = 30.0
    ) -> list[SseEvent]:
        """Wait until events with ID > ``after`` are available, or timeout."""
        loop = asyncio.get_running_loop()
        waiter = asyncio.Event()
        registration = (loop, waiter)
        with self._lock:
            if self.source_unavailable:
                return []
            events = [event for event in self._events if event.id > after]
            if events:
                return events
            self._waiters.append(registration)
        # A merge sets ``merged_into`` before waking this log's waiters: one that
        # completed after the reader chose this log, but before it registered,
        # woke nobody. Seen here, the reader returns now and follows the merge
        # (a later merge wakes the registration above).
        if self.merged_into is not None:
            with self._lock:
                if registration in self._waiters:
                    self._waiters.remove(registration)
            return self.get_events(after)
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout)
            return self.get_events(after)
        except (TimeoutError, asyncio.TimeoutError):
            return []
        finally:
            with self._lock:
                if registration in self._waiters:
                    self._waiters.remove(registration)

    @property
    def observation_revision(self) -> int:
        with self._lock:
            return self._observation_revision

    def wake_observers(self) -> None:
        """Invalidate held semantic reads without fabricating a journal event."""
        with self._lock:
            self._observation_revision += 1
        self.wake_waiters()

    async def wait_for_observation(
        self, after: int, timeout: float = 0.5, *, revision: int | None = None,
    ) -> None:
        """Wait for a source change without allocating an unbounded event list."""
        loop = asyncio.get_running_loop()
        waiter = asyncio.Event()
        registration = (loop, waiter)
        with self._lock:
            if (
                (self._events and self._events[-1].id > after)
                or (revision is not None and revision != self._observation_revision)
            ):
                return
            self._waiters.append(registration)
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout)
        except (TimeoutError, asyncio.TimeoutError):
            return
        finally:
            with self._lock:
                if registration in self._waiters:
                    self._waiters.remove(registration)

    async def wait_for_events_snapshot(
        self, after: int, timeout: float = 30.0
    ) -> tuple[str | None, list[SseEvent]]:
        """Wait, then snapshot one internally consistent event generation."""
        await self.wait_for_events(after, timeout=timeout)
        continuity, _head, events = self.snapshot_window(
            after=after,
            limit=2**31 - 1,
        )
        return continuity, events
