"""SSE formatting and continuity/gap-aware log streaming helpers for Hub mode."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import Request

from .events import EventLog, SseEvent


def format_sse(
    evt: SseEvent,
    *,
    use_spoke_seq: bool = False,
    continuity_id: str | None = None,
) -> str:
    envelope: dict[str, Any] = {
        "event": evt.event,
        "data": evt.data,
        "timestamp": evt.timestamp,
    }
    if continuity_id:
        envelope["continuity_id"] = continuity_id
    payload = json.dumps(envelope, separators=(",", ":"), default=str)
    wire_id = evt.data.get("spoke_seq") if use_spoke_seq else None
    event_id = wire_id if isinstance(wire_id, int) and wire_id > 0 else evt.id
    return f"id: {event_id}\nevent: {evt.event}\ndata: {payload}\n\n"


def parse_after(request: Request, after: int | None) -> int:
    if after is not None and after >= 0:
        return after
    raw = request.headers.get("Last-Event-ID", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def is_shutting_down(app: Any) -> bool:
    if getattr(app.state, "shutting_down", False):
        return True
    server = getattr(app.state, "uvicorn_server", None)
    return bool(server is not None and getattr(server, "should_exit", False))


def control_sse(code: str, message: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"code": code, "message": message, "action": "full_reconcile"}
    payload.update(extra)
    return f"event: bridge_control\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def sse_from_log(
    app: Any,
    get_log: Callable[[], EventLog | None],
    start: int,
    *,
    is_disconnected: Callable[[], Any],
    heartbeat_interval: float = 15.0,
    filter_fn: Callable[[SseEvent], bool] | None = None,
    stop_on_event: str | None = None,
    use_spoke_seq: bool = False,
    signal_gaps: bool = False,
    expected_continuity_id: str | None = None,
    get_continuity_id: Callable[[], str | None] | None = None,
    get_spoke_epoch: Callable[[], str | None] | None = None,
) -> AsyncIterator[str]:
    if expected_continuity_id is not None and get_continuity_id is not None:
        live_continuity = get_continuity_id()
        if live_continuity is not None and live_continuity != expected_continuity_id:
            yield control_sse(
                "cursor_invalidated",
                "federated spoke epoch changed before stream attachment",
                prior_continuity_id=expected_continuity_id,
                continuity_id=live_continuity,
            )
            return

    # Track internal EventLog ID separately from wire cursor (spoke_seq) when
    # streaming spoke-authored session/live logs so reconnects use authoritative
    # spoke sequence numbers while wait_for_events wakes on hub-local IDs.
    internal_cursor = 0 if use_spoke_seq else start
    wire_cursor = start
    current_log: EventLog | None = None
    attached_epoch = get_spoke_epoch() if get_spoke_epoch is not None else None
    wait_without_log = 0.0
    gap_checked = False
    while not is_shutting_down(app):
        if await is_disconnected():
            return
        event_log = get_log()
        if event_log is None:
            step = min(0.1, heartbeat_interval)
            await asyncio.sleep(step)
            wait_without_log += step
            if wait_without_log >= heartbeat_interval:
                wait_without_log = 0.0
                yield ": heartbeat\n\n"
            continue
        wait_without_log = 0.0
        if current_log is None:
            if expected_continuity_id is not None and get_continuity_id is not None:
                live_continuity = get_continuity_id()
                if live_continuity is not None and live_continuity != expected_continuity_id:
                    yield control_sse(
                        "cursor_invalidated",
                        "federated event log continuity changed before first event",
                        prior_continuity_id=expected_continuity_id,
                        continuity_id=live_continuity,
                    )
                    return
            if get_spoke_epoch is not None:
                now_epoch = get_spoke_epoch()
                if attached_epoch is not None and now_epoch is not None and now_epoch != attached_epoch:
                    yield control_sse(
                        "cursor_invalidated",
                        "federated spoke restarted before first event",
                        continuity_id=get_continuity_id() if get_continuity_id is not None else None,
                    )
                    attached_epoch = now_epoch
                    internal_cursor = 0
                    wire_cursor = 0
                    gap_checked = False
        elif event_log is not current_log:
            # Spoke restarted under a new epoch and replaced the EventLog;
            # notify viewers and reset cursor so replacement events are not skipped.
            yield control_sse(
                "cursor_invalidated",
                "federated event log replaced after spoke epoch change",
                continuity_id=get_continuity_id() if get_continuity_id is not None else None,
            )
            if get_spoke_epoch is not None:
                attached_epoch = get_spoke_epoch()
            internal_cursor = 0
            wire_cursor = 0
            gap_checked = False
        current_log = event_log
        if not use_spoke_seq and internal_cursor > event_log.latest_id:
            yield control_sse(
                "cursor_invalidated",
                "requested cursor is ahead of current log generation",
                after=internal_cursor,
                head_id=event_log.latest_id,
                continuity_id=get_continuity_id() if get_continuity_id is not None else None,
            )
            return
        events = event_log.get_events(after=internal_cursor)
        if events:
            live_cid = get_continuity_id() if get_continuity_id is not None else None
            if use_spoke_seq and not gap_checked and (wire_cursor > 0 or signal_gaps):
                first_seq = events[0].data.get("spoke_seq")
                if isinstance(first_seq, int) and first_seq > wire_cursor + 1:
                    yield control_sse(
                        "replay_gap",
                        "requested cursor predates bounded hub event cache",
                        after=wire_cursor,
                        next_event_id=first_seq,
                        continuity_id=live_cid,
                    )
                    return
                gap_checked = True
            elif not use_spoke_seq and (internal_cursor > 0 or signal_gaps):
                if events[0].id > internal_cursor + 1:
                    yield control_sse(
                        "replay_gap",
                        "requested cursor predates bounded hub event cache",
                        after=internal_cursor,
                        next_event_id=events[0].id,
                        continuity_id=live_cid,
                    )
                    return
            for evt in events:
                if not use_spoke_seq and (internal_cursor > 0 or signal_gaps) and evt.id > internal_cursor + 1:
                    yield control_sse(
                        "replay_gap",
                        "hub event sequence gap detected",
                        after=internal_cursor,
                        next_event_id=evt.id,
                        continuity_id=live_cid,
                    )
                    return
                internal_cursor = evt.id
                if use_spoke_seq:
                    seq = evt.data.get("spoke_seq")
                    if isinstance(seq, int):
                        if seq <= wire_cursor:
                            continue
                        if (wire_cursor > 0 or signal_gaps) and seq > wire_cursor + 1:
                            yield control_sse(
                                "replay_gap",
                                "federated event sequence gap detected",
                                after=wire_cursor,
                                next_event_id=seq,
                                continuity_id=live_cid,
                            )
                            return
                        wire_cursor = seq
                if filter_fn is not None and not filter_fn(evt):
                    continue
                yield format_sse(evt, use_spoke_seq=use_spoke_seq, continuity_id=live_cid)
                if stop_on_event is not None and evt.event == stop_on_event:
                    return
            continue
        remaining = heartbeat_interval
        woke = False
        while remaining > 0 and not is_shutting_down(app):
            if await is_disconnected():
                return
            if get_log() is not current_log:
                woke = True
                break
            step = min(remaining, 0.5)
            if await event_log.wait_for_events(after=internal_cursor, timeout=step):
                woke = True
                break
            remaining -= step
        if not woke and not is_shutting_down(app):
            yield ": heartbeat\n\n"
