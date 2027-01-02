"""Passive semantic observations of exact already-admitted Bridge sources."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..compaction_evidence import CompactionEvidenceError
from ..session_observation_contract import (
    HISTORY,
    OBSERVATIONS,
    VERSION,
    ObservationError,
    ReadRequest,
    sse,
)
from ..session_observations import admit, frame
from ..session_current_requests import content_key, current_client

router = APIRouter(prefix="/api/v1", tags=["session-observations"])


def failure(read: ReadRequest, exc: ObservationError) -> dict[str, Any]:
    """Keep failures bounded and distinct from empty/complete history."""
    return {
        "schema": HISTORY if read.history else OBSERVATIONS,
        "version": VERSION,
        "kind": "gap" if exc.code in {"source-changed", "retention-gap"} else "error",
        "selection": read.selection.as_dict(),
        "availability": "unavailable",
        "code": exc.code,
        "message": str(exc),
        "reconcile": "new-snapshot",
        "coverage": "unknown",
    }


def _same_observed_session(a: Any, b: Any) -> bool:
    if a is b:
        return True
    return (
        a is not None
        and b is not None
        and type(a).__name__ == "CoreV2SessionView"
        and type(b).__name__ == "CoreV2SessionView"
        and getattr(a, "session_id", None) == getattr(b, "session_id", None)
        and getattr(a, "event_log", None) is getattr(b, "event_log", None)
    )


async def observations(request: Request, read: ReadRequest) -> AsyncGenerator[bytes, None]:
    """Own only this log waiter and idle-watch registration, not the actor."""
    from ..session_subscribers import begin_watch, end_watch

    state = request.app.state
    known = None
    subscribed = False
    cursor = read.position
    prior_source = None
    prior_requests = None
    prior_statistics = None
    producer = None
    unsubscribe = None
    last_sent = time.monotonic()
    try:
        while True:
            server = getattr(state, "uvicorn_server", None)
            if server is not None and server.should_exit:
                if read.history:
                    yield sse(
                        failure(
                            read,
                            ObservationError(
                                "source-unavailable",
                                "hosting generation is stopping",
                            ),
                        )
                    )
                    return
                yield sse(
                    {
                        "schema": OBSERVATIONS,
                        "version": VERSION,
                        "kind": "going-away",
                        "selection": read.selection.as_dict(),
                        "reason": "hosting-generation-stopping",
                    }
                )
                return
            if await request.is_disconnected():
                return
            try:
                current = admit(state, read)
                if known is not None and (
                    current.log is not known.log or current.source != known.source
                    or not _same_observed_session(current.session, known.session)
                ):
                    raise ObservationError("source-changed", "admitted session source changed")
                known = current
                if read.follow and known.registry == "owned" and not subscribed:
                    if not begin_watch(known.session):
                        raise ObservationError("source-unavailable", "the session is being retired")
                    subscribed = True
                if read.current_requests and read.follow:
                    client = current_client(known)
                    tracker = client.current_requests if client is not None else None
                    if tracker is not producer:
                        if unsubscribe is not None:
                            unsubscribe()
                        producer = tracker
                        unsubscribe = tracker.subscribe(known.log.wake_observers) if tracker else None
                wake_revision = known.log.observation_revision
                body = frame(known, read, after=cursor)
                requests_key = content_key(body.get("current_request_state"))
                statistics_key = body.get("tool_statistics")
                if prior_source is not None and body["source"] != prior_source:
                    if prior_source["journal_incarnation"] is not None:
                        raise ObservationError(
                            "source-changed", "event history incarnation changed"
                        )
                send = (
                    prior_source is None or prior_source != body["source"] or bool(body["entries"])
                    or requests_key != prior_requests
                    or statistics_key != prior_statistics
                )
                if send:
                    yield sse(body)
                    last_sent = time.monotonic()
                elif time.monotonic() - last_sent >= 5:
                    yield sse(
                        {
                            "schema": OBSERVATIONS,
                            "version": VERSION,
                            "kind": "heartbeat",
                            "source": body["source"],
                            "position": cursor,
                        }
                    )
                    last_sent = time.monotonic()
                prior_source = body["source"]
                prior_requests = requests_key
                prior_statistics = statistics_key
                cursor = body["position"]
                if not read.follow:
                    return
                if body["kind"] == "delta" and body["has_more"]:
                    continue
                # The existing EventLog wake mechanism owns the subscription.
                # Short waits bound shutdown/retirement checks; no actor/fleet poll.
                await known.log.wait_for_observation(
                    body["retained"]["head"],
                    timeout=0.5,
                    revision=wake_revision,
                )
            except CompactionEvidenceError:
                yield sse(
                    failure(
                        read,
                        ObservationError(
                            "invalid-source",
                            "compaction evidence exceeds the source contract",
                        ),
                    )
                )
                return
            except ObservationError as exc:
                yield sse(failure(read, exc))
                return
            except (OSError, sqlite3.Error):
                yield sse(
                    failure(
                        read,
                        ObservationError(
                            "source-unavailable",
                            "retained source could not be read",
                        ),
                    )
                )
                return
    finally:
        if unsubscribe is not None:
            unsubscribe()
        if subscribed and known is not None:
            # Retain exact object custody if the registry replaces this handle.
            # Match the existing remove_subscriber idle-clock policy, without
            # decrementing or touching a replacement session.
            end_watch(known.session)


def _read(session_id: str, request: Request, *, history: bool) -> StreamingResponse:
    if len(request.scope.get("query_string", b"")) > 8192:
        raise HTTPException(422, detail={"code": "invalid-request", "message": "query too large"})
    try:
        read = ReadRequest.parse(
            session_id, list(request.query_params.multi_items()), history=history
        )
    except ObservationError as exc:
        raise HTTPException(422, detail={"code": exc.code, "message": str(exc)}) from exc
    return StreamingResponse(
        observations(request, read),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/session-observations/{session_id}")
def observe_session(session_id: str, request: Request) -> StreamingResponse:
    """Snapshot and optional held deltas; no delivery cursor is touched."""
    return _read(session_id, request, history=False)


@router.get("/session-observation-history/{session_id}")
def session_observation_history(session_id: str, request: Request) -> StreamingResponse:
    """Exactly one bounded history-page or typed failure, never raw SSE history."""
    return _read(session_id, request, history=True)
