"""Root SDK turn evidence from an exact live producer, not a receipt clock."""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any

from .live_turn_state import derive_turn_state

if TYPE_CHECKING:
    from .db import Database

_PIN_WHERE = (
    "session_id=? AND pid=? AND process_started_at=? AND registered_at=? AND status='live'"
)
_MAX_WATERMARKS = 4096
_MAX_OPEN_TOOLS = 128


@dataclass(frozen=True)
class ProducerPin:
    session_id: str
    pid: int
    process_started_at: float
    registered_at: float

    def matches(self, row: dict[str, Any] | None) -> bool:
        return bool(
            row
            and row["status"] == "live"
            and (row["session_id"], row["pid"], row["process_started_at"], row["registered_at"])
            == self.parameters()
        )

    def parameters(self) -> tuple[str, int, float, float]:
        return self.session_id, self.pid, self.process_started_at, self.registered_at


class ProducerTurnEvidence:
    """An SDK-only watermark per registration, reconstructed from accepted replay."""

    def __init__(self) -> None:
        self._watermarks: OrderedDict[str, tuple[ProducerPin, float | None, dict[str, float]]] = (
            OrderedDict()
        )
        self._lock = Lock()

    def apply(
        self,
        db: Database,
        pin: ProducerPin,
        raw: list[dict[str, Any]],
        *,
        already_seen: frozenset[str],
        replay: bool,
    ) -> None:
        with self._lock:
            previous = self._watermarks.get(pin.session_id)
            if previous is not None and previous[0] == pin:
                watermark, open_tools = previous[1], previous[2].copy()
            else:
                watermark, open_tools = None, {}
            state = None
            activity, completed = None, None
            observed, tools_changed = False, False
            seen = set(already_seen)
            for event in raw:
                eid = event.get("id")
                if eid:
                    if eid in seen:
                        continue
                    seen.add(eid)
                signal, _ = derive_turn_state([event])
                if signal is None:
                    continue
                stamp = event.get("timestamp")
                timed = isinstance(stamp, (int, float)) and math.isfinite(stamp) and stamp > 0
                kind = event["type"]
                tool_id = event["data"].get("toolCallId")
                if kind == "tool.execution_complete" and isinstance(tool_id, str):
                    started = open_tools.get(tool_id)
                    if started is not None and (not timed or stamp >= started):
                        del open_tools[tool_id]
                        tools_changed = True
                if not timed:
                    if not replay:
                        state, observed = None, True
                    continue
                if watermark is not None and stamp < watermark:
                    continue
                state, watermark, activity, observed = signal, stamp, stamp, True
                if kind == "tool.execution_start" and isinstance(tool_id, str) and tool_id:
                    open_tools[tool_id] = stamp
                    if len(open_tools) > _MAX_OPEN_TOOLS:
                        del open_tools[next(iter(open_tools))]
                if kind == "assistant.turn_end":
                    completed = stamp
            if not observed:
                if tools_changed and pin.matches(db.get_live_session_exact(pin.session_id)):
                    self._watermarks[pin.session_id] = (pin, watermark, open_tools)
                return
            if state == "idle" and open_tools:
                state = "running"
            changed = db.execute_write(
                "UPDATE live_sessions SET "
                "turn_state=CASE WHEN ? THEN COALESCE(turn_state, ?) ELSE ? END, "
                "last_activity_at=CASE WHEN ? THEN COALESCE(last_activity_at, ?) "
                "ELSE COALESCE(?, last_activity_at) END, "
                "last_turn_completed_at=CASE WHEN last_turn_completed_at IS NULL "
                "OR last_turn_completed_at < ? THEN ? ELSE last_turn_completed_at END "
                f"WHERE {_PIN_WHERE}",
                (
                    replay,
                    state,
                    state,
                    replay,
                    activity,
                    activity,
                    completed,
                    completed,
                    *pin.parameters(),
                ),
            )
            if changed.rowcount == 1:
                self._watermarks[pin.session_id] = (pin, watermark, open_tools)
                self._watermarks.move_to_end(pin.session_id)
                if len(self._watermarks) > _MAX_WATERMARKS:
                    self._watermarks.popitem(last=False)
