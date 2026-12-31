"""Root SDK turn evidence from an exact live producer, not a receipt clock."""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING, Any

from .live_turn_state import (
    _TURN_IDLE_TYPES,
    _TURN_TERMINAL_SETTLE_TYPES,
    _permission_key,
    derive_turn_state,
)
from .producer_tool_evidence import ProducerTools

if TYPE_CHECKING:
    from .db import Database

_PIN_IDENTITY = "session_id=? AND pid=? AND process_started_at=? AND registered_at=?"
_PIN_WHERE = f"{_PIN_IDENTITY} AND status='live'"
_MERGE_COMPLETED = (
    "last_turn_completed_at=CASE WHEN last_turn_completed_at IS NULL "
    "OR last_turn_completed_at < ? THEN ? ELSE last_turn_completed_at END"
)
_MAX_WATERMARKS = 4096
_MAX_OPEN_TOOLS = 128
_RECLAIM_CHECKS = 8


@dataclass(frozen=True)
class ProducerPin:
    session_id: str
    pid: int
    process_started_at: float
    registered_at: float

    @classmethod
    def from_registration(
        cls, row: dict[str, Any], *, require_live: bool = True,
    ) -> ProducerPin | None:
        sid, pid = row.get("session_id"), row.get("pid")
        start, registered = row.get("process_started_at"), row.get("registered_at")
        if (
            (not require_live or row.get("status") == "live")
            and isinstance(sid, str)
            and isinstance(pid, int)
            and isinstance(start, (int, float))
            and isinstance(registered, (int, float))
        ):
            return cls(sid, pid, start, registered)
        return None

    def matches(self, row: dict[str, Any] | None) -> bool:
        return bool(
            row
            and row["status"] == "live"
            and (row["session_id"], row["pid"], row["process_started_at"], row["registered_at"])
            == self.parameters()
        )

    def parameters(self) -> tuple[str, int, float, float]:
        return self.session_id, self.pid, self.process_started_at, self.registered_at

    def renew_lease(self, db: Database, now: float) -> None:
        db.execute_write(
            f"UPDATE live_sessions SET updated_at=MAX(updated_at, ?) WHERE {_PIN_WHERE}",
            (now, *self.parameters()),
        )

    def defer_activity(
        self, db: Database, raw: list[dict[str, Any]], seen: frozenset[str],
    ) -> None:
        if derive_turn_state([ev for ev in raw if ev.get("id") not in seen])[1]:
            db.execute_write(
                f"UPDATE live_sessions SET turn_state=NULL WHERE {_PIN_WHERE} AND turn_state='idle'",
                self.parameters(),
            )

    def renamed(self, db: Database, session_id: str) -> ProducerPin | None:
        if session_id == self.session_id:
            return self
        if db.resolve_live_session_id(self.session_id) != session_id:
            return None
        new = replace(self, session_id=session_id)
        return new if new.matches(db.get_live_session_exact(session_id)) else None


@dataclass(frozen=True)
class ProducerFold:
    """Exact pre-fold registrations from the transaction that joined them."""

    predecessor: ProducerPin
    successor: ProducerPin
    withheld_idle: bool

    @property
    def destination(self) -> ProducerPin:
        return replace(self.successor, registered_at=self.predecessor.registered_at)


@dataclass(frozen=True)
class _Projection:
    signal: str | None
    activity: float | None
    state: str | None


@dataclass
class _TurnEvidence:
    watermark: float | None = None
    tools: ProducerTools = field(default_factory=ProducerTools)
    projection: _Projection | None = None
    awaiting_drain: bool = False

    def project(self, state: str | None) -> str | None:
        if state != "idle":
            return state
        if self.tools.incomplete:
            return None
        return "running" if (self.tools.open or self.tools.open_permissions) else "idle"


def _sdk_stamp(event: dict[str, Any]) -> float | None:
    stamp = event.get("timestamp")
    return float(stamp) if isinstance(stamp, (int, float)) and math.isfinite(stamp) and stamp > 0 else None


def _track_tool(tools: ProducerTools, event: dict[str, Any], stamp: float | None) -> bool | None:
    """False means a start was already settled; None means no tool/permission-census update."""
    kind = event["type"]
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    tool_id = data.get("toolCallId")
    if kind == "tool.execution_start":
        if not isinstance(tool_id, str) or not tool_id or stamp is None:
            tools.incomplete = True
            return True
        return tools.start(tool_id, stamp, cap=_MAX_OPEN_TOOLS)
    if kind == "tool.execution_complete" and isinstance(tool_id, str) and stamp is not None:
        tools.settle(tool_id, stamp, cap=_MAX_OPEN_TOOLS)
        return True
    if kind == "permission.requested" and stamp is not None:
        pkey = _permission_key(event) or f"ts:{stamp}"
        return tools.start_permission(pkey, stamp, cap=_MAX_OPEN_TOOLS)
    if kind == "permission.completed" and stamp is not None:
        completed_key = _permission_key(event)
        if completed_key is not None and tools.settle_permission(completed_key, stamp, cap=_MAX_OPEN_TOOLS):
            return True
        return None
    if kind in _TURN_IDLE_TYPES and stamp is not None:
        return True if tools.settle_permissions_through(stamp, cap=_MAX_OPEN_TOOLS) else None
    if kind in _TURN_TERMINAL_SETTLE_TYPES and stamp is not None:
        settled = tools.record_terminal_settlement(stamp, cap=_MAX_OPEN_TOOLS)
        return True if settled else None
    return None


class ProducerTurnEvidence:
    """An SDK-only watermark per registration, reconstructed from accepted replay."""

    def __init__(self) -> None:
        self._watermarks: OrderedDict[str, tuple[ProducerPin, _TurnEvidence]] = OrderedDict()
        self._skipped_through: float | None = None
        self._lock = Lock()

    def _remember(self, pin: ProducerPin, evidence: _TurnEvidence) -> None:
        self._watermarks[pin.session_id] = (pin, evidence)
        self._watermarks.move_to_end(pin.session_id)

    def _reserve_room(self, db: Database, folding: Callable[[str], bool]) -> bool:
        if len(self._watermarks) < _MAX_WATERMARKS:
            return True
        for _ in range(min(_RECLAIM_CHECKS, len(self._watermarks))):
            sid = next(iter(self._watermarks))
            previous = self._watermarks[sid][0]
            row = db.get_live_session(sid)
            matching = row is not None and (
                row["pid"], row["process_started_at"], row["registered_at"]
            ) == previous.parameters()[1:]
            if folding(sid) or (matching and row is not None and row["status"] in {"live", "wedged"}):
                self._watermarks.move_to_end(sid)
                continue
            if matching and row is not None and row["status"] == "expired":
                revived = db.execute_write(
                    f"UPDATE live_sessions SET turn_state=NULL WHERE {_PIN_IDENTITY} AND status='expired'",
                    (row["session_id"], *previous.parameters()[1:]),
                ).rowcount != 1
                if revived:
                    self._watermarks.move_to_end(sid)
                    continue
                self._record_skip(previous)
            del self._watermarks[sid]
            return True
        return False

    def rebind_alias(
        self, db: Database, fold: ProducerFold, *, held_activity: bool, history_missing: bool,
        folding: Callable[[str], bool], staged_activity: bool,
    ) -> None:
        pin = fold.destination
        with self._lock:
            row = db.get_live_session_exact(pin.session_id)
            if row is None or not pin.matches(row):
                return
            histories = []
            incomplete = history_missing
            for prior in (fold.successor, fold.predecessor):
                entry = self._watermarks.get(prior.session_id)
                if entry is not None and (entry[0] == prior or entry[0] == pin):
                    histories.append(entry[1])
                    del self._watermarks[prior.session_id]
                elif self._might_have_skipped(prior):
                    incomplete = True
            if not histories and staged_activity:
                if not self._reserve_room(db, folding):
                    self._record_skip(pin)
                    self._clear_idle(db, pin, row)
                    return
                histories.append(_TurnEvidence())
            if not histories:
                if incomplete:
                    if self._reserve_room(db, folding):
                        self._remember(pin, _TurnEvidence(tools=ProducerTools(incomplete=True)))
                    else:
                        self._record_skip(pin)
                    self._clear_idle(db, pin, row)
                elif fold.withheld_idle and not held_activity and row["turn_state"] is None:
                    # Preserve the durable idle selected by the fold without adding SDK evidence.
                    self._reproject(db, pin, _TurnEvidence(
                        projection=_Projection("idle", row["last_activity_at"], None),
                    ))
                return
            evidence = replace(histories[0], tools=histories[0].tools.copy())
            if len(histories) == 2:
                other = histories[1]
                stamps = (evidence.watermark, other.watermark)
                evidence.watermark = max((stamp for stamp in stamps if stamp is not None), default=None)
                evidence.tools = evidence.tools.merge(other.tools, cap=_MAX_OPEN_TOOLS)
            evidence.tools.incomplete |= incomplete
            persisted = row["turn_state"]
            withheld = fold.withheld_idle and persisted is None
            selected = next(
                (p for history in histories if (p := history.projection) is not None
                 and (p.state, p.activity) == ("idle" if withheld else persisted, row["last_activity_at"])),
                None,
            )
            if selected is not None and selected.signal == "idle" and (
                any(history.projection is not None and history.projection.signal is None for history in histories)
            ):
                selected = None
            evidence.projection = (
                replace(selected, state=None) if withheld and selected is not None else selected
            )
            evidence.awaiting_drain = held_activity
            if evidence.projection is None and (
                evidence.tools.incomplete or evidence.tools.open or evidence.tools.open_permissions
            ):
                self._clear_idle(db, pin, row)
            elif not held_activity:
                self._reproject(db, pin, evidence)
            self._remember(pin, evidence)

    def settle_held(self, db: Database, pin: ProducerPin) -> None:
        with self._lock:
            entry = self._watermarks.get(pin.session_id)
            if entry is None or entry[0] != pin or not entry[1].awaiting_drain:
                return
            evidence = entry[1]
            self._reproject(db, pin, evidence)
            evidence.awaiting_drain = False

    @staticmethod
    def _clear_idle(db: Database, pin: ProducerPin, row: dict[str, Any]) -> bool:
        return row["turn_state"] == "idle" and db.execute_write(
            f"UPDATE live_sessions SET turn_state=NULL WHERE {_PIN_WHERE} "
            "AND turn_state='idle' AND last_activity_at IS ?",
            (*pin.parameters(), row["last_activity_at"]),
        ).rowcount == 1

    def _invalidate_idle(self, db: Database, pin: ProducerPin, evidence: _TurnEvidence) -> None:
        if not (evidence.tools.open or evidence.tools.open_permissions or evidence.tools.incomplete):
            return
        row = db.get_live_session_exact(pin.session_id)
        anchor = evidence.projection
        if row is not None and (
            anchor is None or (anchor.state, anchor.activity) == ("idle", row["last_activity_at"])
        ) and self._clear_idle(db, pin, row) and anchor is not None:
            evidence.projection = replace(anchor, state=None)

    @staticmethod
    def _reproject(db: Database, pin: ProducerPin, evidence: _TurnEvidence) -> None:
        projection = evidence.projection
        if projection is None:
            return
        new = evidence.project(projection.signal)
        if new != projection.state and db.execute_write(
            f"UPDATE live_sessions SET turn_state=? WHERE {_PIN_WHERE} "
            "AND last_activity_at IS ? AND turn_state IS ?",
            (new, *pin.parameters(), projection.activity, projection.state),
        ).rowcount == 1:
            evidence.projection = replace(projection, state=new)

    def note_legacy_open_tool(
        self, db: Database, pin: ProducerPin, *, folding: Callable[[str], bool],
    ) -> None:
        with self._lock:
            if not pin.matches(db.get_live_session_exact(pin.session_id)):
                return
            previous = self._watermarks.get(pin.session_id)
            if previous is None and not self._reserve_room(db, folding):
                self._record_skip(pin)
                return
            evidence = (
                previous[1] if previous is not None and previous[0] == pin else _TurnEvidence()
            )
            evidence.tools.incomplete = True
            self._remember(pin, evidence)

    def _record_skip(self, pin: ProducerPin) -> None:
        if self._skipped_through is None or pin.registered_at > self._skipped_through:
            self._skipped_through = pin.registered_at

    def _might_have_skipped(self, pin: ProducerPin) -> bool:
        return self._skipped_through is not None and pin.registered_at <= self._skipped_through

    def apply(
        self,
        db: Database,
        pin: ProducerPin,
        accepted_events: list[dict[str, Any]],
        *,
        replay: bool,
        folding: Callable[[str], bool],
        alias_only: bool = False,
        held_live: dict[str, dict[str, Any]] | None = None,
        lost_history: bool = False,
    ) -> None:
        lost_history = lost_history and not alias_only
        if not accepted_events and not lost_history:
            return
        with self._lock:
            previous = self._watermarks.get(pin.session_id)
            if alias_only and (previous is None or previous[0] != pin) and not any(
                event["type"] in {
                    "tool.execution_start",
                    "tool.execution_complete",
                    "permission.requested",
                    "permission.completed",
                    *_TURN_TERMINAL_SETTLE_TYPES,
                }
                and derive_turn_state([event])[0] is not None
                for event in accepted_events
            ):
                return
            if lost_history:
                row = db.get_live_session_exact(pin.session_id)
                if row is None or not pin.matches(row):
                    return
                self._clear_idle(db, pin, row)
            if previous is not None:
                evidence = (
                    replace(previous[1], tools=previous[1].tools.copy())
                    if previous[0] == pin
                    else _TurnEvidence()
                )
            elif not self._reserve_room(db, folding):
                self._record_skip(pin)
                if not replay and derive_turn_state(accepted_events)[0] is not None:
                    db.execute_write(
                        f"UPDATE live_sessions SET turn_state=NULL WHERE {_PIN_WHERE} "
                        "AND turn_state IS NOT NULL",
                        pin.parameters(),
                    )
                return
            else:
                # An older registration may have lost part of its tool history
                # while the census was full. Its SDK clock has not advanced here.
                evidence = _TurnEvidence(
                    tools=ProducerTools(incomplete=self._might_have_skipped(pin))
                )
            if lost_history:
                evidence.tools.incomplete = True
                if evidence.projection is not None and evidence.projection.state == "idle":
                    evidence.projection = replace(evidence.projection, state=None)
            state = None
            activity, completed = None, None
            observed, tools_changed = False, False
            live_confirmed = False
            for event in accepted_events:
                signal, _ = derive_turn_state([event])
                if signal is None:
                    continue
                stamp = _sdk_stamp(event)
                kind = event["type"]
                tracked = _track_tool(evidence.tools, event, stamp)
                if tracked is False:
                    continue
                tools_changed |= tracked is True
                if alias_only:
                    continue
                event_id = event.get("id")
                matched = held_live is not None and isinstance(event_id, str) and held_live.get(event_id) == event
                if stamp is None:
                    state, observed = None, True
                    live_confirmed = matched
                    continue
                if evidence.watermark is not None and stamp < evidence.watermark:
                    continue
                state, evidence.watermark, activity, observed = signal, stamp, stamp, True
                live_confirmed = matched
                if kind == "assistant.turn_end":
                    completed = stamp
            if not observed:
                if not (tools_changed or lost_history):
                    return
                row = db.get_live_session_exact(pin.session_id)
                if row is not None and pin.matches(row):
                    if alias_only or replay or evidence.projection is None:
                        self._invalidate_idle(db, pin, evidence)
                    elif not alias_only and not replay and not evidence.awaiting_drain:
                        self._reproject(db, pin, evidence)
                    self._remember(pin, evidence)
                return
            projection = _Projection(state, activity, evidence.project(state))
            anchor = evidence.projection
            if (
                replay and not live_confirmed and evidence.awaiting_drain
                and anchor is not None and anchor.signal == "idle"
                and (state != "idle" or activity != anchor.activity)
            ):
                evidence.projection = None
            if evidence.awaiting_drain and projection.state == "idle":
                projection = replace(projection, state=None)
            # Only the winning replay signal can borrow authority from an exact held live copy.
            if self._persist(db, pin, evidence, projection, completed, replay=replay and not live_confirmed):
                if replay and not live_confirmed:
                    self._invalidate_idle(db, pin, evidence)
                self._remember(pin, evidence)

    @staticmethod
    def _persist(
        db: Database,
        pin: ProducerPin,
        evidence: _TurnEvidence,
        projection: _Projection,
        completed: float | None,
        *,
        replay: bool,
    ) -> bool:
        if not replay or evidence.projection is None:
            # A retained activity timestamp can qualify a live unknown, not just a known state.
            unset = " AND turn_state IS NULL AND last_activity_at IS NULL" if replay else ""
            if db.execute_write(
                "UPDATE live_sessions SET turn_state=?, last_activity_at=COALESCE(?, last_activity_at), "
                f"{_MERGE_COMPLETED} WHERE {_PIN_WHERE}{unset}",
                (projection.state, projection.activity, completed, completed, *pin.parameters()),
            ).rowcount == 1:
                evidence.projection = projection
                return True
        if not replay:
            return False
        if completed is None:
            return pin.matches(db.get_live_session_exact(pin.session_id))
        return db.execute_write(
            f"UPDATE live_sessions SET {_MERGE_COMPLETED} WHERE {_PIN_WHERE}",
            (completed, completed, *pin.parameters()),
        ).rowcount == 1
