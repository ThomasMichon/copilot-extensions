"""Fold a qualified native event suffix without treating model turn-end as idle."""

from __future__ import annotations

from typing import Any

from .bridge_native_activity import activity_instant
from .live_turn_state import is_subagent_event

_BOUNDARIES = {"session.start", "session.resume", "session.reset"}
_IDLE = {"session.idle", "assistant.idle"}
_INPUT_START = {"permission.requested", "elicitation.requested", "user_input.requested"}
_INPUT_END = {"permission.completed", "elicitation.completed", "user_input.completed"}


def fold_mux_turn(events: list[Any], *, started: float) -> tuple[str, float] | None:
    state = None
    latest = None
    input_calls: set[tuple[str, str]] = set()
    tools: set[str] = set()
    for event in events:
        if not isinstance(event, dict) or not isinstance(data := event.get("data"), dict):
            return None
        if is_subagent_event(event):
            continue
        kind = event.get("type")
        timestamp = activity_instant(event.get("timestamp"))
        if not isinstance(kind, str) or timestamp is None:
            return None
        if timestamp < started:
            continue
        call, request = data.get("toolCallId"), data.get("requestId")
        if kind in _BOUNDARIES | _IDLE | {"abort", "session.shutdown", "session.error", "session.autopilot_stopped"}:
            tools.clear()
            input_calls.clear()
            state = (
                "idle" if kind in _IDLE or kind == "abort"
                else "error" if kind == "session.error"
                else "autopilot_stopped" if kind == "session.autopilot_stopped"
                else None
            )
        elif kind in {"user.message", "assistant.turn_start"}:
            state = "busy"
        elif kind == "assistant.turn_end":
            if state == "busy":
                state = None
        elif kind == "tool.execution_start":
            if not isinstance(call, str) or not call:
                return None
            tools.add(call)
            if data.get("toolName") == "ask_user":
                input_calls.add(("tool", call))
            state = "busy"
        elif kind == "tool.execution_complete":
            if not isinstance(call, str) or not call:
                return None
            if call not in tools:
                continue
            tools.remove(call)
            input_calls.discard(("tool", call))
            if state is None:
                state = "busy"
        elif kind in _INPUT_START | _INPUT_END:
            token = request or call
            if not isinstance(token, str) or not token:
                return None
            family = "permission" if kind.startswith("permission.") else "input"
            if kind in _INPUT_START:
                input_calls.add((family, token))
            elif (family, token) in input_calls:
                input_calls.remove((family, token))
                if not input_calls and state is None:
                    state = "busy"
            else:
                continue
        else:
            return None
        latest = timestamp if latest is None else max(latest, timestamp)
    turn = "input_required" if input_calls else "busy" if tools else state
    return (turn, latest) if turn is not None and latest is not None else None
