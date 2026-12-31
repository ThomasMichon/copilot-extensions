"""Rebuild a represented session's history after a bridge restart.

A represented session's event log lives in this daemon's memory only
(:class:`~agent_bridge.live_representation.LiveEventStore`), while its
registration is durable: after a restart the registration survives and the log
is gone, so a viewer shows nothing (an idle session has nothing new to send)
and a reader can't tell what it last did. The session's own transcript is the
durable history, and only the session's extension can read it -- it runs where
the CLI runs (on this machine, or in a CodeSpace).

So for a session registered in an earlier daemon generation that has no log in
this one, the bridge asks its extension to replay the transcript's tail (the
``control:replay-history`` session control) and holds the session's incoming
live events meanwhile. The replay lands first, then the held events, so the
rebuilt log stays in order; the store's per-event-id dedup drops the overlap.
An extension that can't replay (it predates the control, or the transcript is
unreadable) rejects or ignores it: after :data:`REPLAY_WAIT_SECONDS` the held
events are released and a late replay is ignored -- it would land out of order.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakValueDictionary

from .live_turn_state import derive_turn_state

if TYPE_CHECKING:
    from .live_event_models import QualifiedLiveSessionRegistration
    from .live_producer_events import ProducerFold, ProducerPin

#: The ``live_messages.kind`` of a history replay request (a session control).
REPLAY_HISTORY_CONTROL = "control:replay-history"
#: How long a session's live events are held for its replay.
REPLAY_WAIT_SECONDS = 60.0
#: This daemon generation's start: a session registered before it lost its log.
GENERATION_STARTED_AT = time.time()

_CurrentBatch = Callable[["ProducerPin", str], bool]
_ObserveBatch = Callable[
    ["ProducerPin", str, list[dict[str, Any]], "dict[str, dict[str, Any]] | None", bool], None
]


@dataclass
class _Batch:
    raw: list[dict[str, Any]]
    pin: ProducerPin | None
    current: _CurrentBatch | None = None
    observed: _ObserveBatch | None = None
    held_order: int = 0
    canonical_live: bool = False

    def land(
        self, store: Any, sid: str, worktree_id: str | None,
        held_live: dict[str, dict[str, Any]] | None = None,
        *, history_missing: bool = False,
    ) -> int | None:
        if self.pin is not None and self.current is not None and not self.current(self.pin, sid):
            return None
        if self.pin is None or self.observed is None:
            return cast(int, store.ingest(sid, self.raw, worktree_id=worktree_id))
        if history_missing:
            self.observed(self.pin, sid, [], None, True)
        accepted: list[dict[str, Any]] = []
        count = cast(int, store.ingest(
            sid, self.raw, worktree_id=worktree_id, accepted_events=accepted,
        ))
        self.observed(self.pin, sid, accepted, held_live, False)
        return count


@dataclass
class IngestAdmission:
    alias_only: bool
    history_gap: bool = False
    accepted: list[dict[str, Any]] | None = None
    held: bool = False
    capturing: bool = True


@dataclass
class _FoldIngress:
    batches: list[tuple[list[dict[str, Any]], bool]] = field(default_factory=list)
    lifecycle: list[dict[str, Any]] = field(default_factory=list)
    lost_activity: bool = False


def _registration_key(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(field) for field in ("pid", "process_started_at", "registered_at"))


class HistoryBackfill:
    """Sessions awaiting their history replay in this daemon generation."""

    def __init__(self, started_at: float = GENERATION_STARTED_AT) -> None:
        self.started_at = started_at
        self._registrations: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._folds: dict[str, set[asyncio.Event]] = {}
        self._fold_events: dict[asyncio.Event, dict[ProducerFold, _FoldIngress]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        # A failed recovery retains its exact registration, not just that replay is over.
        self._done: dict[str, tuple[Any, ...] | None] = {}
        self._gen: dict[str, int] = {}
        self._held_order = 0
        self._lock = Lock()

    def _registration_lock(self, key: str) -> asyncio.Lock:
        lock = self._registrations.get(key)
        if lock is None:
            lock = self._registrations[key] = asyncio.Lock()
        return lock

    @asynccontextmanager
    async def registration(self, sid: str, worktree_id: str | None) -> AsyncIterator[None]:
        async with AsyncExitStack() as guards:
            if worktree_id:
                await guards.enter_async_context(self._registration_lock(f"worktree:{worktree_id}"))
            await guards.enter_async_context(self._registration_lock(f"session:{sid}"))
            yield

    def preparing_fold(self, fold: ProducerFold, ready: asyncio.Event) -> None:
        # The durable fold is still uncommitted. Publish only the affected IDs.
        with self._lock:
            self._fold_events.setdefault(ready, {})[fold] = _FoldIngress()
            for pin in (fold.predecessor, fold.successor):
                self._folds.setdefault(pin.session_id, set()).add(ready)

    def _stage_ingest(
        self, original: ProducerPin, destination: ProducerPin, events: list[dict[str, Any]],
        *, alias_only: bool, lifecycle: list[dict[str, Any]], lost_activity: bool,
    ) -> bool:
        with self._lock:
            for ready in self._folds.get(original.session_id, ()):
                for fold, accumulated in self._fold_events[ready].items():
                    if original in (fold.predecessor, fold.successor) and destination == fold.destination:
                        if derive_turn_state(events)[0] is not None:
                            accumulated.batches.append((events, alias_only))
                        accumulated.lifecycle.extend(lifecycle)
                        accumulated.lost_activity |= lost_activity
                        return True
        return False

    async def finish_ingest(
        self, db: Any, original: ProducerPin, admission: IngestAdmission,
        raw: list[dict[str, Any]], already_seen: frozenset[str],
    ) -> ProducerPin | None:
        from .live_producer_events import ProducerPin

        destination = ProducerPin.from_registration(db.get_live_session(original.session_id) or {})
        admitted = admission.held or admission.accepted is not None
        accepted = admission.accepted or []
        lifecycle = [ev for ev in raw if ev.get("id") not in already_seen] if admission.held else accepted
        if destination is None or not self._stage_ingest(
            original, destination, accepted, lifecycle=lifecycle,
            alias_only=admission.alias_only,
            lost_activity=admission.history_gap or (not admitted and derive_turn_state(
                [event for event in raw if event.get("id") not in already_seen],
            )[1]),
        ):
            return None
        row = await self.registration_row(db, destination.session_id)
        return destination if admitted and destination.matches(row) else None

    def complete_fold(self, db: Any, store: Any, fold: ProducerFold, ready: asyncio.Event) -> None:
        from functools import partial
        from .live_exact_end_state import record_live_subagent_events

        evidence, pin = store.producer_turn_evidence, fold.destination
        with self._lock:
            staged = self._fold_events.get(ready, {}).pop(fold, _FoldIngress())
        held, missing = self.rebind_alias(fold, settled=partial(evidence.settle_held, db, pin))
        if pin.matches(db.get_live_session_exact(pin.session_id)):
            record_live_subagent_events(pin.session_id, staged.lifecycle)
        evidence.rebind_alias(
            db, fold, held_activity=held or bool(staged.batches), history_missing=missing or staged.lost_activity,
            folding=self.folding, staged_activity=bool(staged.batches),
        )
        for batch, alias_only in staged.batches:
            evidence.apply(db, pin, batch, replay=False, folding=self.folding, alias_only=alias_only)
        if staged.batches and not held:
            evidence.settle_held(db, pin)

    def finish_folds(self, ready: asyncio.Event) -> None:
        if ready.is_set():
            return
        with self._lock:
            self._fold_events.pop(ready, None)
            for sid, pending in list(self._folds.items()):
                pending.discard(ready)
                if not pending:
                    del self._folds[sid]
        ready.set()

    def folding(self, sid: str) -> bool:
        with self._lock:
            return sid in self._folds

    async def registration_row(self, db: Any, sid: str) -> dict[str, Any] | None:
        while True:
            row = cast("dict[str, Any] | None", db.get_live_session(sid))
            with self._lock:
                pending = self._folds.get(sid, set()) | self._folds.get(row["session_id"] if row else sid, set())
            if not pending:
                return row
            for ready in pending:
                await ready.wait()

    def _bump(self, sid: str) -> None:
        self._gen[sid] = self._gen.get(sid, 0) + 1

    def discard_replaced(self, row: dict[str, Any]) -> None:
        sid = row["session_id"]
        with self._lock:
            pending = self._pending.get(sid)
            if pending is not None and pending["registration"] != _registration_key(row):
                del self._pending[sid]
                self._bump(sid)
            if (lost := self._done.get(sid)) is not None and lost != _registration_key(row):
                del self._done[sid]
                self._bump(sid)

    def rebind_alias(self, fold: ProducerFold, *, settled: Callable[[], None]) -> tuple[bool, bool]:
        pin = fold.destination
        sid = pin.session_id
        with self._lock:
            carried: list[dict[str, Any]] = []
            history_missing = False
            for prior in (fold.predecessor, fold.successor):
                if self._done.get(prior.session_id) in (prior.parameters()[1:], pin.parameters()[1:]):
                    del self._done[prior.session_id]
                    self._bump(prior.session_id)
                    history_missing = True
                pending = self._pending.get(prior.session_id)
                if pending is None or pending["registration"] not in (
                    prior.parameters()[1:], pin.parameters()[1:],
                ):
                    continue
                del self._pending[prior.session_id]
                self._bump(prior.session_id)
                pending["held"] = [
                    replace(batch, pin=pin) if batch.pin is not None else batch
                    for batch in pending["held"] if batch.pin in (None, prior, pin)
                ]
                carried.append(pending)
                history_missing |= bool(pending.get("interrupted"))
            if not carried:
                if history_missing:
                    self._done[sid] = pin.parameters()[1:]
                    self._bump(sid)
                return False, history_missing
            held = sorted(
                (batch for p in carried for batch in p["held"]),
                key=lambda batch: batch.held_order,
            )
            self._pending[sid] = {
                "deadline": min(p["deadline"] for p in carried),
                "held": held,
                "registration": pin.parameters()[1:],
                "settled": settled,
            }
            for prior_pending in carried:
                if reporter := prior_pending.get("missing_reporter"):
                    self._pending[sid].update(missing_reporter=reporter, producer_pin=pin)
                    break
            self._done.pop(sid, None)
            self._bump(sid)
            return any(derive_turn_state(batch.raw)[1] for batch in held), history_missing

    def maybe_start(self, db: Any, store: Any, row: dict[str, Any], now: float) -> bool:
        """Ask *row*'s extension for its history when it predates this
        generation and has no log in it; once per session per generation."""
        sid = str(row.get("session_id") or "")
        registered = row.get("registered_at")
        if (not sid or not isinstance(registered, (int, float)) or registered >= self.started_at
                or (row.get("status") or "live") != "live" or store.get(sid) is not None):
            return False
        with self._lock:
            if sid in self._done or sid in self._pending:
                return False
            self._pending[sid] = {
                "deadline": now + REPLAY_WAIT_SECONDS, "held": [],
                "registration": _registration_key(row),
            }
            self._bump(sid)
        _control_id, reason = db.enqueue_live_message_if_fresh(
            sid, sender="agent-bridge", body="", now=now, kind=REPLAY_HISTORY_CONTROL, delivery="queue")
        if reason is not None:
            with self._lock:  # nothing to wait for: never hold its events
                self._pending.pop(sid, None)
                # Transient staleness/busy refusal should retry on the next live
                # heartbeat rather than permanently blacklisting backfill.
                if reason not in ("stale", "session_stale", "session_busy"):
                    self._done[sid] = _registration_key(row)
                self._bump(sid)
            return False
        return True

    def qualify(self, pin: ProducerPin, report_missing: Callable[[ProducerPin], None]) -> None:
        sid, key = pin.session_id, pin.parameters()[1:]
        with self._lock:
            pending = self._pending.get(sid)
            if pending is not None and pending["registration"] == key:
                pending.update(missing_reporter=report_missing, producer_pin=pin)
                self._bump(sid)
            history_missing = self._done.get(sid) == key
        if history_missing:
            report_missing(pin)

    def release_expired(self, store: Any, now: float, worktree_of: Any = lambda sid: None) -> None:
        """Release the held events of every replay that didn't arrive in time."""
        with self._lock:
            expired = [
                (sid, p) for sid, p in self._pending.items()
                if now >= p["deadline"] and sid not in self._folds
            ]
            for sid, pending in expired:
                self._pending.pop(sid, None)
                self._done[sid] = pending["registration"]
                self._bump(sid)
        for sid, pending in expired:
            if reporter := pending.get("missing_reporter"):
                reporter(pending["producer_pin"])
            _, remaining = self._drain(store, sid, pending, worktree_of(sid), history_missing=True)
            if remaining:
                self._restore_interrupted(sid, pending, remaining, remaining[0].current)

    def _restore_interrupted(
        self, sid: str, pending: dict[str, Any], remaining: list[_Batch],
        current: _CurrentBatch | None,
    ) -> None:
        if current is None:
            return
        identity = (sid, *pending["registration"])
        with self._lock:
            folds = [
                (ready, fold) for ready in self._folds.get(sid, ())
                for fold in self._fold_events[ready]
                if identity in (fold.predecessor.parameters(), fold.successor.parameters())
            ]
        confirmed = [
            (ready, fold) for ready, fold in folds
            if current(fold.destination, fold.destination.session_id)
        ]
        with self._lock:
            if sid not in self._pending and any(
                fold in self._fold_events.get(ready, ()) for ready, fold in confirmed
            ):
                pending.update(held=remaining, interrupted=True, deadline=time.time())
                self._pending[sid] = pending
                self._done.pop(sid, None)
                self._bump(sid)

    @staticmethod
    def _drain(
        store: Any, sid: str, pending: dict[str, Any], worktree_id: str | None,
        *, history_missing: bool = False,
    ) -> tuple[int, list[_Batch]]:
        held = cast("list[_Batch]", pending["held"])
        count = 0
        for index, batch in enumerate(held):
            landed = batch.land(store, sid, worktree_id, history_missing=history_missing)
            if landed is None:
                return count, held[index:]
            count += landed
        if settled := pending.get("settled"):
            settled()
        return count, []

    def held_event_ids(self, session_id: str) -> frozenset[str]:
        """Return SDK event IDs currently held while *session_id*'s replay is pending."""
        with self._lock:
            pending = self._pending.get(session_id)
            if pending is None:
                return frozenset()
            return frozenset(
                str(ev["id"])
                for batch in pending["held"]
                for ev in batch.raw
                if isinstance(ev, dict) and isinstance(ev.get("id"), str) and ev["id"]
            )

    def ingest(self, store: Any, session_id: str, raw: list[dict[str, Any]], *,
               worktree_id: str | None, pin: ProducerPin | None = None,
               current: _CurrentBatch | None = None,
               observed: _ObserveBatch | None = None, deferred: Callable[[], None] | None = None,
               admission: IngestAdmission | None = None) -> int:
        """Ingest a live batch, or hold it while the session's replay is awaited."""
        batch = _Batch(raw, pin, current, observed, canonical_live=deferred is not None)
        with self._lock:
            pending = self._pending.get(session_id)
            history_missing = pin is not None and self._done.get(session_id) == pin.parameters()[1:]
            if pending is not None:
                self._held_order += 1
                batch.held_order = self._held_order
                pending["held"].append(batch)
                if pin is not None and admission is not None:
                    admission.held = True
                self._bump(session_id)
        if pending is not None:
            if deferred is not None:
                deferred()
            return 0
        return batch.land(store, session_id, worktree_id, history_missing=history_missing) or 0

    def replay(self, store: Any, session_id: str, raw: list[dict[str, Any]], *,
               worktree_id: str | None) -> int:
        """Return the count for the original count-only Python caller."""
        return self.replay_with_acceptance(store, session_id, raw, worktree_id=worktree_id)[0]

    def replay_with_acceptance(self, store: Any, session_id: str, raw: list[dict[str, Any]], *,
                               worktree_id: str | None,
                               pin: ProducerPin | None = None,
                               current: _CurrentBatch | None = None,
                               observed: _ObserveBatch | None = None) -> tuple[int, bool]:
        """Land a replayed history, then the live events held for it. A replay
        nothing awaits (late, or unsolicited) is ignored: it would land out of
        order after newer events. Acceptance is independent of the event count."""
        if pin is not None and current is not None and not current(pin, session_id):
            return 0, False
        with self._lock:
            pending = self._pending.pop(session_id, None)
            if pending is None:
                return 0, False
            self._done[session_id] = pending["registration"]
            self._bump(session_id)
        held_live: dict[str, dict[str, Any]] = {}
        for batch in pending["held"]:
            if batch.canonical_live and batch.pin == pin:
                for event in batch.raw:
                    if isinstance(event_id := event.get("id"), str) and event_id:
                        held_live.setdefault(event_id, event)
        count = _Batch(raw, pin, current, observed).land(store, session_id, worktree_id, held_live)
        if count is None:
            self._restore_interrupted(session_id, pending, pending["held"], current)
            return 0, False
        drained, remaining = self._drain(store, session_id, pending, worktree_id)
        if remaining or (pin is not None and current is not None and not current(pin, session_id)):
            self._restore_interrupted(session_id, pending, remaining, current)
            return count + drained, False
        with self._lock:
            self._done[session_id] = None
        return count + drained, True

    def snapshot_prune_candidates(self) -> dict[str, int]:
        """Capture current backfill keys and their touch generations."""
        with self._lock:
            keys = self._pending.keys() | self._done.keys()
            return {sid: self._gen.get(sid, 0) for sid in keys}

    def prune_orphans(
        self,
        active_session_ids: set[str],
        *,
        candidates: dict[str, int] | None = None,
    ) -> int:
        """Forget backfill bookkeeping for sessions purged from ``live_sessions``."""
        with self._lock:
            removed = 0
            for sid in [k for k in self._pending if k not in active_session_ids]:
                if candidates is not None and candidates.get(sid) != self._gen.get(sid, 0):
                    continue
                self._pending.pop(sid, None)
                removed += 1
            for sid in [k for k in self._done if k not in active_session_ids]:
                if candidates is not None and candidates.get(sid) != self._gen.get(sid, 0):
                    continue
                del self._done[sid]
                removed += 1
            for sid in list(self._gen):
                if sid not in self._pending and sid not in self._done:
                    self._gen.pop(sid, None)
            return removed


def backfill(app_state: Any) -> HistoryBackfill:
    """The app's backfill registry (created on first use)."""
    found = getattr(app_state, "history_backfill", None)
    if found is None:
        found = app_state.history_backfill = HistoryBackfill()
    return found


def on_registration(
    request: Any, row: dict[str, Any] | None, producer: QualifiedLiveSessionRegistration | None = None,
) -> dict[str, Any] | None:
    """From a registration (a heartbeat): release overdue holds, and ask a
    session that lost its log in a restart for its history."""
    store = getattr(request.app.state, "live_event_store", None)
    if store is None or not row:
        return None
    bf, now = backfill(request.app.state), time.time()
    db = request.app.state.db
    bf.discard_replaced(row)
    bf.maybe_start(db, store, row, now)
    reported_missing = False
    if producer is not None and producer.qualified_events:
        from .live_producer_events import ProducerPin

        pin = ProducerPin.from_registration(row)
        if pin is not None and (pin.session_id, pin.pid, pin.process_started_at) == (
            producer.session_id, producer.pid, producer.process_started_at,
        ):
            def report_missing(exact: ProducerPin) -> None:
                nonlocal reported_missing
                reported_missing = True
                store.producer_turn_evidence.apply(
                    db, exact, [], replay=False, lost_history=True, folding=bf.folding,
                )
            bf.qualify(pin, report_missing)
    bf.release_expired(store, now, lambda sid: (db.get_live_session(sid) or {}).get("worktree_id"))
    return db.get_live_session_exact(row["session_id"]) if reported_missing else None


def latest_id(store: Any, session_id: str) -> int:
    log = store.get(session_id)
    return log.latest_id if log is not None else 0


def ingest(request: Any, registration: dict[str, Any], raw: list[dict[str, Any]], *,
           replay: bool, pin: ProducerPin | None = None, current: _CurrentBatch | None = None,
           observed: _ObserveBatch | None = None, deferred: Callable[[], None] | None = None,
           admission: IngestAdmission | None = None,
           ) -> tuple[int, bool | None]:
    """Return the ingest count and, only for replay, explicit owner acceptance."""
    store = request.app.state.live_event_store
    db = request.app.state.db
    bf, now, sid = backfill(request.app.state), time.time(), registration["session_id"]
    wid = registration.get("worktree_id")
    bf.discard_replaced(registration)
    bf.release_expired(store, now, lambda s: (db.get_live_session(s) or {}).get("worktree_id"))
    if replay:
        return bf.replay_with_acceptance(
            store, sid, raw, worktree_id=wid, pin=pin, current=current, observed=observed,
        )
    bf.maybe_start(db, store, registration, now)
    return bf.ingest(store, sid, raw, worktree_id=wid, pin=pin, current=current,
                     observed=observed, deferred=deferred, admission=admission), None
