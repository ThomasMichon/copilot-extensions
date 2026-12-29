"""Bounded exact-session turn and inbox observations for Bridge inventory."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Literal

import psutil
from pydantic import BaseModel

from .live_turn_state import is_subagent_event

if TYPE_CHECKING:
    from .db import Database
    from .live_representation import LiveEventStore

Turn = Literal["busy", "idle", "input_required", "autopilot_stopped", "error"]
_TURN_MAP: dict[str, Turn] = {
    "running": "busy", "busy": "busy", "idle": "idle", "completed": "idle",
    "input_required": "input_required", "autopilot_stopped": "autopilot_stopped", "error": "error",
}
_ACTIVITY = {
    "user.message", "assistant.turn_start", "assistant.message", "assistant.reasoning",
    "tool.execution_start", "tool.execution_complete",
}
_START = {"session.start", "session.resume", "session.reset"}
_IDLE = {"assistant.idle", "session.idle", "abort"}
_INPUT = {"permission.requested", "elicitation.requested", "user_input.requested"}
_INPUT_DONE = {"permission.completed", "elicitation.completed", "user_input.completed"}
_REPRESENTED = {
    "user_message": "user.message",
    "agent_message": "assistant.message",
    "agent_thought": "assistant.reasoning",
    "turn_complete": "assistant.turn_end",
    "ask_user_request": "elicitation.requested",
    "ask_user_resolved": "elicitation.completed",
    "ask_user_withdrawn": "elicitation.completed",
    "permission_request": "permission.requested",
    "tool_call_start": "tool.execution_start",
    "tool_call_update": "tool.execution_complete",
}
_SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_TAIL_BYTES = 128 * 1024
_MUX_BUDGET_S = 2.0
_MUX_BATCH_SIZE = 16


class BridgeTurnObservation(BaseModel):
    turn_state: Turn | None = None
    turn_state_source: Literal["registration", "managed", "mux"] | None = None
    last_activity_at: str | None = None
    undelivered_inbox_depth: int | None = None


def _timestamp(value: object) -> datetime | None:
    try:
        if type(value) in (float, int) and isinstance(value, (float, int)) and math.isfinite(value):
            return datetime.fromtimestamp(value, timezone.utc)
        if isinstance(value, str):
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def inbox_observations(db: Database, rows: list[dict[str, Any]]) -> dict[str, tuple[int, bool]]:
    ids = [sid for row in rows if row.get("status") == "live"
           and isinstance(sid := row.get("session_id"), str)]
    if not ids:
        return {}
    try:
        counts = db.execute_read(
            "SELECT s.session_id, count(m.id), EXISTS ("
            "SELECT 1 FROM live_messages AS a WHERE a.session_id=s.session_id "
            "AND a.delivered_at=s.last_activity_at AND a.consumed_at IS NULL "
            "AND a.disposition_json IS NULL AND a.kind NOT LIKE 'control:%'"
            ") FROM live_sessions AS s "
            "LEFT JOIN live_messages AS m ON m.session_id=s.session_id "
            "AND m.delivered_at IS NULL AND m.consumed_at IS NULL AND m.disposition_json IS NULL "
            "AND m.kind NOT LIKE 'control:%' "
            "WHERE s.status='live' AND s.session_id IN (SELECT value FROM json_each(?)) "
            "GROUP BY s.session_id", (json.dumps(ids),),
        )
    except sqlite3.Error:
        return {}
    return {str(row[0]): (int(row[1]), bool(row[2])) for row in counts}


def registered_turn(
    row: dict[str, Any], depth: int | None = None, *, store: LiveEventStore | None = None,
    acceptance_only: bool | None = None,
) -> BridgeTurnObservation:
    if row.get("status") not in (None, "live"):
        return BridgeTurnObservation()
    value = row.get("turn_state")
    state = _TURN_MAP.get(value) if isinstance(value, str) else None
    if acceptance_only is not False and state == "busy":
        state = None
    timestamps = [
        _timestamp(row.get(key)) for key in ("last_activity_at", "last_turn_completed_at")
        if key != "last_activity_at" or acceptance_only is False
    ]
    at = max((item for item in timestamps if item is not None), default=None)
    sid = row.get("session_id")
    process_born = _timestamp(row.get("process_started_at"))
    if process_born is not None and at is not None and at < process_born:
        state, at = None, None
    born = process_born or _timestamp(row.get("registered_at"))
    log = store.get(sid) if store is not None and isinstance(sid, str) and born is not None else None
    if log is not None and log._session_id == sid and born is not None:
        _, _, tail = log.snapshot_window(after=None, limit=96, durable=False)
        events = [
            {
                "type": _REPRESENTED.get(event.event) if event.event != "represented_turn_boundary"
                else event.data.get("kind"),
                "timestamp": event.timestamp,
                "data": {
                    "requestId": event.data.get("request_id"),
                    "toolCallId": event.data.get("tool_call_id"),
                },
            }
            for event in tail if isinstance(event.data, dict)
            and not (event.data.get("agent_id") or event.data.get("parent_tool_call_id"))
        ]
        observed = _event_observation(events, born)
        if (observed.turn_state in {"input_required", "autopilot_stopped", "error"}
                or (state is None and observed.turn_state is not None)):
            state = observed.turn_state
        observed_at = _timestamp(observed.last_activity_at)
        if observed_at is not None and (at is None or observed_at > at):
            at = observed_at
    return BridgeTurnObservation(
        turn_state=state, turn_state_source="registration" if state is not None else None,
        last_activity_at=_iso(at), undelivered_inbox_depth=depth,
    )


def managed_turn(row: dict[str, Any]) -> BridgeTurnObservation:
    if (
        row.get("client_running") is not True or row.get("stopping") is True
        or row.get("reattach_pending") is True
    ):
        return BridgeTurnObservation()
    if row.get("status") == "running" and row.get("liveness") in {"active", "stalled"}:
        state: Turn | None = "busy"
    elif row.get("status") == "idle" and row.get("at_rest") is True:
        state = "idle"
    else:
        state = None
    return BridgeTurnObservation(
        turn_state=state, turn_state_source="managed" if state is not None else None,
        last_activity_at=_iso(_timestamp(row.get("last_output_at"))) if state is not None else None,
    )


def _event_observation(events: list[dict[str, Any]], born: datetime) -> BridgeTurnObservation:
    state: Turn | None = None
    at = None
    pending: set[tuple[str, str]] = set()
    uncorrelated: set[str] = set()
    for event in events:
        kind, stamp = event.get("type"), _timestamp(event.get("timestamp"))
        if not isinstance(kind, str) or stamp is None or stamp < born or is_subagent_event(event):
            continue
        data = event.get("data")
        details = data if isinstance(data, dict) else {}
        family = "permission" if kind.startswith("permission.") else "tool" if kind.startswith("tool.") else "input"
        request = details.get("requestId") or details.get("toolCallId")
        if kind in _INPUT and not request:
            request = event.get("id")
        key = request if isinstance(request, str) else ""
        if kind in _START or kind == "session.shutdown":
            pending.clear()
            uncorrelated.clear()
            state = None
        elif kind == "session.autopilot_stopped":
            pending.clear()
            uncorrelated.clear()
            state = "autopilot_stopped"
        elif kind == "session.error":
            pending.clear()
            uncorrelated.clear()
            state = "error"
        elif kind in _INPUT or (kind == "tool.execution_start" and details.get("toolName") == "ask_user"):
            if key:
                pending.add((family, key))
            else:
                uncorrelated.add(family)
            state = "input_required"
        elif kind in _INPUT_DONE or (kind == "tool.execution_complete" and (family, key) in pending):
            if (family, key) not in pending:
                continue
            pending.remove((family, key))
            if state == "input_required" and not pending and not uncorrelated:
                state = "busy"
        elif kind in _IDLE:
            pending.clear()
            uncorrelated.clear()
            if state not in {"error", "autopilot_stopped"}:
                state = "idle"
        elif kind == "assistant.turn_end":
            if state == "busy":
                state = None
            elif state != "input_required":
                continue
        elif kind in _ACTIVITY:
            if kind in {"user.message", "assistant.turn_start"}:
                state = "input_required" if pending or uncorrelated else "busy"
            elif kind == "tool.execution_start" and state in {None, "idle"}:
                state = "busy"
            elif state not in {"busy", "input_required"}:
                continue
        else:
            continue
        at = max(at, stamp) if at is not None else stamp
    return BridgeTurnObservation(
        turn_state=state, turn_state_source="mux" if state is not None else None,
        last_activity_at=_iso(at) if state is not None else None,
    )


def read_mux_turn(root: Path, session_id: str, process_started_at: object) -> BridgeTurnObservation:
    born = _timestamp(process_started_at)
    if _SID.fullmatch(session_id) is None or born is None:
        return BridgeTurnObservation()
    try:
        with (root / session_id / "events.jsonl").open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            offset = max(0, size - _TAIL_BYTES)
            handle.seek(offset)
            data = handle.read(_TAIL_BYTES)
        if offset:
            _, _, data = data.partition(b"\n")
        if not data.endswith(b"\n"):
            return BridgeTurnObservation()
        events = [json.loads(line) for line in data.splitlines() if line.strip()]
        if any(not isinstance(event, dict) for event in events):
            return BridgeTurnObservation()
        return _event_observation(events, born)
    except (ValueError, OSError):
        return BridgeTurnObservation()


async def observe_mux_turns(rows: list[dict[str, Any]], local_machine: str | None) -> None:
    """Use the Worktrees pane binding, not a mux title or mere process liveness."""
    if local_machine is None:
        return
    qualified = [
        row for row in rows if row.get("live") is True and row.get("active") is True
        and row.get("hosting") in {"mux", "cli", "unknown"}
        and row.get("turn_state") is None and row.get("control_reason") != "identity_ambiguous"
        and isinstance(row.get("session_id"), str) and row.get("worktree_id")
        and str(row.get("machine", "")).casefold() == local_machine.casefold()
    ]
    if not qualified:
        return
    own_home = Path(os.environ.get("COPILOT_HOME", ""))
    root = (own_home if own_home.is_absolute() else Path.home() / ".copilot") / "session-state"

    def scan() -> list[tuple[int, BridgeTurnObservation]]:
        from .mux_question_backend import LocalMux
        from .mux_question_forms import MuxQuestionError

        deadline = time.monotonic() + _MUX_BUDGET_S
        mux = LocalMux(deadline=deadline)
        observations = []
        for index, row in enumerate(qualified[:_MUX_BATCH_SIZE]):
            if time.monotonic() >= deadline:
                break
            session_id = row["session_id"]
            try:
                binding = mux.binding(session_id, row)
                pid = binding.get("copilot_pid")
                if type(pid) is not int or pid <= 0:
                    continue
                if row.get("pid") is not None and row["pid"] != pid:
                    continue
                born = psutil.Process(pid).create_time()
                observation = read_mux_turn(root, session_id, born)
                if observation.turn_state is not None and mux.binding(session_id, row) == binding:
                    observations.append((index, observation))
            except (MuxQuestionError, psutil.Error, OSError):
                continue
        return observations

    for index, observation in await asyncio.to_thread(scan):
        row = qualified[index]
        registered_at = _timestamp(row.get("last_activity_at"))
        mux_at = _timestamp(observation.last_activity_at)
        if registered_at is not None and (mux_at is None or mux_at < registered_at):
            continue
        row.update(observation.model_dump(exclude={"undelivered_inbox_depth"}))
