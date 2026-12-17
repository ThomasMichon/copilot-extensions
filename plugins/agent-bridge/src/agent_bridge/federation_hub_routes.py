"""FastAPI routers for zero-agent federation hub caller reads, streams, and RPC."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import __version__
from .events import EventLog, SseEvent
from .federation_config import FederationHubConfig, extract_federation_token
from .federation_hub_rpc import (
    FederationRpcRouter,
    FederationRpcTimeoutError,
    SpokeDisconnectedError,
)
from .federation_store import AmbiguousTargetError, FederationHubStore
from .federation_wire import (
    FEDERATION_CAPABILITY,
    FEDERATION_CAPABILITY_VERSION,
    RpcResponseFrame,
)
from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

router = APIRouter()

_READONLY_PERMISSION_DETAIL = {
    "reason": "represented_permission_readonly",
    "message": (
        "Represented live-session permissions are read-only and must be answered "
        "at the owning terminal."
    ),
}


def _hub_cfg(app: Any) -> FederationHubConfig:
    return cast(FederationHubConfig, app.state.hub_config)


def _hub_store(app: Any) -> FederationHubStore:
    return cast(FederationHubStore, app.state.hub_store)


def _hub_rpc(app: Any) -> FederationRpcRouter:
    return cast(FederationRpcRouter, app.state.hub_rpc)


def _require_caller_auth(request: Request) -> None:
    cfg = _hub_cfg(request.app)
    if cfg.allow_insecure_no_auth:
        return
    token = extract_federation_token(request.headers.get("Authorization"))
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    if not cfg.authorize_caller(token):
        raise HTTPException(status_code=403, detail="Invalid caller token")


def _format_sse(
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


def _parse_after(request: Request, after: int | None) -> int:
    if after is not None and after >= 0:
        return after
    raw = request.headers.get("Last-Event-ID", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _is_shutting_down(app: Any) -> bool:
    if getattr(app.state, "shutting_down", False):
        return True
    server = getattr(app.state, "uvicorn_server", None)
    return bool(server is not None and getattr(server, "should_exit", False))


def _control_sse(code: str, message: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"code": code, "message": message, "action": "full_reconcile"}
    payload.update(extra)
    return f"event: bridge_control\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def _sse_from_log(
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
) -> AsyncIterator[str]:
    if expected_continuity_id is not None and get_continuity_id is not None:
        live_continuity = get_continuity_id()
        if live_continuity is not None and live_continuity != expected_continuity_id:
            yield _control_sse(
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
    wait_without_log = 0.0
    gap_checked = False
    while not _is_shutting_down(app):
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
        if current_log is not None and event_log is not current_log:
            # Spoke restarted under a new epoch and replaced the EventLog;
            # notify viewers and reset cursor so replacement events are not skipped.
            yield _control_sse(
                "cursor_invalidated",
                "federated event log replaced after spoke epoch change",
                continuity_id=get_continuity_id() if get_continuity_id is not None else None,
            )
            internal_cursor = 0
            wire_cursor = 0
            gap_checked = False
        current_log = event_log
        events = event_log.get_events(after=internal_cursor)
        if events:
            live_cid = get_continuity_id() if get_continuity_id is not None else None
            if use_spoke_seq and not gap_checked and (wire_cursor > 0 or signal_gaps):
                first_seq = events[0].data.get("spoke_seq")
                if isinstance(first_seq, int) and first_seq > wire_cursor + 1:
                    yield _control_sse(
                        "replay_gap",
                        "requested cursor predates bounded hub event cache",
                        after=wire_cursor,
                        next_event_id=first_seq,
                        continuity_id=live_cid,
                    )
                    return
                gap_checked = True
            for evt in events:
                internal_cursor = evt.id
                if use_spoke_seq:
                    seq = evt.data.get("spoke_seq")
                    if isinstance(seq, int):
                        if seq <= wire_cursor:
                            continue
                        if (wire_cursor > 0 or signal_gaps) and seq > wire_cursor + 1:
                            yield _control_sse(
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
                yield _format_sse(evt, use_spoke_seq=use_spoke_seq, continuity_id=live_cid)
                if stop_on_event is not None and evt.event == stop_on_event:
                    return
            continue
        remaining = heartbeat_interval
        woke = False
        while remaining > 0 and not _is_shutting_down(app):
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
        if not woke and not _is_shutting_down(app):
            yield ": heartbeat\n\n"


async def _json_body_optional(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc


def _rpc_response_to_http(rpc_resp: RpcResponseFrame) -> Response:
    if isinstance(rpc_resp.body, (dict, list)):
        return JSONResponse(status_code=rpc_resp.status_code, content=rpc_resp.body)
    if rpc_resp.body is None:
        if rpc_resp.error:
            return JSONResponse(
                status_code=rpc_resp.status_code, content={"detail": rpc_resp.error}
            )
        return Response(status_code=rpc_resp.status_code)
    return Response(
        status_code=rpc_resp.status_code,
        content=str(rpc_resp.body),
        media_type=rpc_resp.headers.get("content-type", "text/plain"),
    )


def _forward_query(request: Request) -> dict[str, Any]:
    return {k: v for k, v in request.query_params.items() if k != "spoke_id"}


async def _forward_rpc(
    request: Request,
    spoke_id: str,
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> Response:
    rpc = _hub_rpc(request.app)
    try:
        resp = await rpc.dispatch_rpc(
            spoke_id, method, path, query=query, body=body
        )
    except SpokeDisconnectedError as exc:
        raise HTTPException(
            status_code=503,
            detail={"reason": "spoke_disconnected", "spoke_id": exc.spoke_id, "message": str(exc)},
        ) from exc
    except FederationRpcTimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail={"reason": "spoke_rpc_timeout", "spoke_id": exc.spoke_id, "message": str(exc)},
        ) from exc
    return _rpc_response_to_http(resp)


# -- Unauthenticated health probe --------------------------------------------


@router.get("/health")
async def hub_health(request: Request, probe: str | None = None) -> dict[str, Any]:
    if probe == "liveness":
        return {
            "status": "ok",
            "service": "agent-bridge",
            "mode": "hub",
            "version": __version__,
            "probe": "liveness",
        }
    store = _hub_store(request.app)
    return {
        "status": "ok",
        "service": "agent-bridge",
        "mode": "hub",
        "hub_id": store.hub_id,
        "hub_epoch": store.hub_epoch,
        "version": __version__,
        "ready": not getattr(request.app.state, "shutting_down", False),
        "topology_ready": True,
        "draining": bool(getattr(request.app.state, "shutting_down", False)),
        "protocol_version": HTTP_PROTOCOL_VERSION,
        "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED,
        "capabilities": {
            FEDERATION_CAPABILITY: FEDERATION_CAPABILITY_VERSION,
        },
        "federation": store.summary_counts(),
    }


# -- Caller federation observability & multiplexed streams -------------------


@router.get("/api/v1/federation/spokes")
async def list_spokes(request: Request) -> dict[str, Any]:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    return {
        "hub_id": store.hub_id,
        "hub_epoch": store.hub_epoch,
        "spokes": store.list_spokes(),
        "summary": store.summary_counts(),
    }


@router.get("/api/v1/federation/events")
async def stream_fleet_events(
    request: Request,
    after: int | None = None,
    spoke_id: str | None = None,
    session_id: str | None = None,
    worktree_id: str | None = None,
) -> StreamingResponse:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    start = _parse_after(request, after)

    def _matches(evt: SseEvent) -> bool:
        data = evt.data
        if spoke_id is not None:
            ev_spoke = data.get("spoke_id") or (
                data.get("spoke", {}).get("spoke_id") if isinstance(data.get("spoke"), dict) else None
            )
            if ev_spoke != spoke_id:
                return False
        if session_id is not None and data.get("session_id") != session_id:
            return False
        if worktree_id is not None and data.get("worktree_id") != worktree_id:
            return False
        return True

    return StreamingResponse(
        _sse_from_log(
            request.app,
            lambda: store.fleet_event_log,
            start,
            is_disconnected=request.is_disconnected,
            filter_fn=_matches,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.websocket("/api/v1/federation/stream")
async def stream_fleet_ws(
    ws: WebSocket,
    after: int = 0,
    spoke_id: str | None = None,
    session_id: str | None = None,
    worktree_id: str | None = None,
) -> None:
    cfg = _hub_cfg(ws.app)
    if not cfg.allow_insecure_no_auth:
        token = extract_federation_token(ws.headers.get("Authorization"))
        if not token:
            await ws.close(code=4401, reason="Missing Authorization header")
            return
        if not cfg.authorize_caller(token):
            await ws.close(code=4403, reason="Invalid caller token")
            return
    await ws.accept()
    store = _hub_store(ws.app)
    cursor = max(0, after)

    async def _watch_disconnect() -> None:
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    return
        except WebSocketDisconnect:
            return

    disconnect_task = asyncio.create_task(_watch_disconnect())
    try:
        while not _is_shutting_down(ws.app) and not disconnect_task.done():
            events = store.fleet_event_log.get_events(after=cursor)
            if events:
                for evt in events:
                    if disconnect_task.done():
                        return
                    cursor = evt.id
                    data = evt.data
                    if spoke_id is not None:
                        ev_spoke = data.get("spoke_id") or (
                            data.get("spoke", {}).get("spoke_id")
                            if isinstance(data.get("spoke"), dict)
                            else None
                        )
                        if ev_spoke != spoke_id:
                            continue
                    if session_id is not None and data.get("session_id") != session_id:
                        continue
                    if worktree_id is not None and data.get("worktree_id") != worktree_id:
                        continue
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": evt.id,
                                "event": evt.event,
                                "data": evt.data,
                                "timestamp": evt.timestamp,
                            },
                            separators=(",", ":"),
                            default=str,
                        )
                    )
                continue
            wait_task = asyncio.create_task(
                store.fleet_event_log.wait_for_events(after=cursor, timeout=0.5)
            )
            done, _ = await asyncio.wait(
                {wait_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await wait_task
            if disconnect_task in done:
                return
    except WebSocketDisconnect:
        pass
    finally:
        if not disconnect_task.done():
            disconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await disconnect_task


# -- Standard /api/v1/* caller reads & streams -------------------------------


@router.get("/api/v1/agents")
async def list_agents(request: Request, project: str | None = None) -> dict[str, Any]:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    return {
        "agents": store.list_agents(project=project),
        "topology_errors": [],
        "topology_warnings": [],
        "incomplete_namespaces": [],
    }


@router.get("/api/v1/agents/{agent_name}")
async def get_agent(
    agent_name: str, request: Request, spoke_id: str | None = None
) -> dict[str, Any]:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    try:
        agent = store.get_agent(agent_name, spoke_id=spoke_id)
    except AmbiguousTargetError as exc:
        raise HTTPException(
            status_code=409,
            detail={"reason": "ambiguous_agent", "spokes": exc.spokes, "message": str(exc)},
        ) from exc
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


@router.get("/api/v1/worktrees")
async def list_worktrees(request: Request, agent: str | None = None) -> dict[str, Any]:
    _require_caller_auth(request)
    rows = _hub_store(request.app).list_worktrees(agent=agent)
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        group_key = str(
            row.get("agent_name") or row.get("agent") or row.get("spoke_id") or "unknown"
        )
        groups.setdefault(group_key, []).append(row)
    return {"groups": groups, "worktrees": rows}


@router.get("/api/v1/sessions")
async def list_sessions(
    request: Request, status: str | None = None, worktree_id: str | None = None
) -> dict[str, Any]:
    _require_caller_auth(request)
    return {
        "sessions": _hub_store(request.app).list_sessions(
            status=status, worktree_id=worktree_id
        )
    }


@router.get("/api/v1/sessions/{session_id}")
async def get_session(
    session_id: str, request: Request, spoke_id: str | None = None
) -> dict[str, Any]:
    _require_caller_auth(request)
    row = _hub_store(request.app).get_session(session_id, spoke_id=spoke_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return row


def _spoke_epoch(store: FederationHubStore, spoke_id: str | None) -> str | None:
    if not spoke_id:
        return None
    for spoke in store.list_spokes():
        if spoke.get("spoke_id") == spoke_id:
            epoch = spoke.get("epoch")
            return epoch if isinstance(epoch, str) else None
    return None


def _session_continuity_id(
    store: FederationHubStore,
    session_id: str,
    owner: str | None,
    *,
    live: bool = False,
) -> str | None:
    row = (
        store.get_live_session(session_id, spoke_id=owner)
        if live
        else store.get_session(session_id, spoke_id=owner)
    )
    if isinstance(row, dict):
        cid = row.get("continuity_id")
        if isinstance(cid, str) and cid:
            return cid
    return _spoke_epoch(store, owner)


@router.get("/api/v1/sessions/{session_id}/events")
async def session_events(
    session_id: str,
    request: Request,
    after: int | None = None,
    before: int | None = None,
    limit: int | None = None,
    continuity_id: str | None = None,
    caller_id: str | None = None,
    controlled: bool = False,
    transient: bool = False,
    spoke_id: str | None = None,
) -> Response:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    owner = spoke_id or store.resolve_spoke_for_session(session_id)
    if before is not None:
        if owner is None:
            raise HTTPException(status_code=404, detail="Session not found")
        # Hub SSE event IDs use the spoke's authoritative spoke_seq, so backward
        # pagination cursors pass directly without mixed-space translation.
        query: dict[str, Any] = {"before": before}
        if limit is not None:
            query["limit"] = limit
        if continuity_id is not None:
            query["continuity_id"] = continuity_id
        return await _forward_rpc(
            request, owner, "GET", f"/api/v1/sessions/{session_id}/events", query=query
        )
    if controlled and not caller_id:
        raise HTTPException(status_code=400, detail="controlled stream requires caller_id")
    if (
        owner is None
        or (
            store.get_session(session_id, spoke_id=owner) is None
            and store.get_session_event_log(session_id, spoke_id=owner) is None
        )
    ):
        raise HTTPException(status_code=404, detail="Session not found")
    explicit_last_event_id = request.headers.get("Last-Event-ID", "").strip()
    effective_continuity = continuity_id
    if caller_id and not transient and after is None and not explicit_last_event_id:
        rpc = _hub_rpc(request.app)
        try:
            cursor_resp = await rpc.dispatch_rpc(
                owner,
                "GET",
                f"/api/v1/sessions/{session_id}/cursor",
                query={"caller_id": caller_id},
            )
        except SpokeDisconnectedError as exc:
            raise HTTPException(
                status_code=503,
                detail={"reason": "spoke_disconnected", "spoke_id": owner, "detail": str(exc)},
            ) from exc
        except FederationRpcTimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail={"reason": "spoke_rpc_timeout", "spoke_id": owner, "detail": str(exc)},
            ) from exc
        if cursor_resp.status_code == 200 and isinstance(cursor_resp.body, dict):
            acked = cursor_resp.body.get("last_acked_id")
            if isinstance(acked, int) and acked >= 0:
                start = acked
            else:
                start = 0
            if effective_continuity is None:
                c_cid = cursor_resp.body.get("continuity_id")
                if isinstance(c_cid, str) and c_cid:
                    effective_continuity = c_cid
        elif cursor_resp.status_code == 404:
            start = 0
        else:
            return JSONResponse(status_code=cursor_resp.status_code, content=cursor_resp.body)
    else:
        start = _parse_after(request, after)
    live_continuity = _session_continuity_id(store, session_id, owner, live=False)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if live_continuity:
        headers["X-Agent-Bridge-Continuity"] = live_continuity
    return StreamingResponse(
        _sse_from_log(
            request.app,
            lambda: store.get_session_event_log(session_id, spoke_id=owner),
            start,
            is_disconnected=request.is_disconnected,
            use_spoke_seq=True,
            signal_gaps=controlled,
            expected_continuity_id=effective_continuity,
            get_continuity_id=lambda: _session_continuity_id(
                store, session_id, owner, live=False
            ),
        ),
        media_type="text/event-stream",
        headers=headers,
    )


@router.get("/api/v1/live-sessions")
async def list_live_sessions(
    request: Request, worktree_id: str | None = None, include_dead: bool = False
) -> dict[str, Any]:
    _require_caller_auth(request)
    return {
        "live_sessions": _hub_store(request.app).list_live_sessions(
            worktree_id=worktree_id, include_dead=include_dead
        )
    }


@router.get("/api/v1/live-sessions/resolve")
async def resolve_live_session(handle: str, request: Request) -> dict[str, Any]:
    _require_caller_auth(request)
    row = _hub_store(request.app).resolve_live_session(handle)
    if row is None:
        raise HTTPException(status_code=404, detail="No live session for handle")
    return row


@router.get("/api/v1/live-sessions/{session_id}")
async def get_live_session(
    session_id: str, request: Request, spoke_id: str | None = None
) -> dict[str, Any]:
    _require_caller_auth(request)
    row = _hub_store(request.app).get_live_session(session_id, spoke_id=spoke_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Live session not found")
    return row


@router.get("/api/v1/live-sessions/{session_id}/events")
async def live_session_events(
    session_id: str,
    request: Request,
    after: int | None = None,
    continuity_id: str | None = None,
    spoke_id: str | None = None,
) -> StreamingResponse:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    owner = spoke_id or store.resolve_spoke_for_live_session(session_id)
    if (
        owner is None
        or (
            store.get_live_session(session_id, spoke_id=owner) is None
            and store.get_live_event_log(session_id, spoke_id=owner) is None
        )
    ):
        raise HTTPException(status_code=404, detail="Live session not found")
    start = _parse_after(request, after)
    live_continuity = _session_continuity_id(store, session_id, owner, live=True)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if live_continuity:
        headers["X-Agent-Bridge-Continuity"] = live_continuity
    return StreamingResponse(
        _sse_from_log(
            request.app,
            lambda: store.get_live_event_log(session_id, spoke_id=owner),
            start,
            is_disconnected=request.is_disconnected,
            stop_on_event="session_ended",
            use_spoke_seq=True,
            expected_continuity_id=continuity_id,
            get_continuity_id=lambda: _session_continuity_id(
                store, session_id, owner, live=True
            ),
        ),
        media_type="text/event-stream",
        headers=headers,
    )


# -- Interactive RPC-routed caller operations --------------------------------


@router.post("/api/v1/sessions")
async def create_session(request: Request, spoke_id: str | None = None) -> Response:
    _require_caller_auth(request)
    body = await _json_body_optional(request)
    store = _hub_store(request.app)
    target_spoke = spoke_id
    forward_body = dict(body) if isinstance(body, dict) else body
    if isinstance(forward_body, dict):
        if target_spoke is None and isinstance(forward_body.get("spoke_id"), str):
            target_spoke = forward_body.pop("spoke_id")
        else:
            forward_body.pop("spoke_id", None)
        agent_name = forward_body.get("agent")
        if isinstance(agent_name, str) and agent_name:
            if target_spoke is None:
                try:
                    target_spoke = store.resolve_spoke_for_agent(agent_name)
                except AmbiguousTargetError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "reason": "ambiguous_agent",
                            "spokes": exc.spokes,
                            "message": str(exc),
                        },
                    ) from exc
            if target_spoke and agent_name.startswith(f"{target_spoke}:"):
                resolved = store.get_agent(agent_name, spoke_id=target_spoke)
                if resolved is None:
                    forward_body["agent"] = agent_name[len(target_spoke) + 1 :]
    if not target_spoke:
        raise HTTPException(status_code=404, detail="No owning spoke found for target agent")
    return await _forward_rpc(
        request,
        target_spoke,
        "POST",
        "/api/v1/sessions",
        query=_forward_query(request),
        body=forward_body,
    )


@router.post("/api/v1/sessions/{session_id}/permission")
@router.post("/api/v1/sessions/{session_id}/permissions")
@router.post("/api/v1/live-sessions/{session_id}/permission")
@router.post("/api/v1/live-sessions/{session_id}/permissions")
async def answer_permission(session_id: str, request: Request, spoke_id: str | None = None) -> Response:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    # Load-bearing two-writer safety invariant: never forward permission answers
    # for represented interactive sessions (on either singular or plural paths).
    if request.url.path.startswith("/api/v1/live-sessions/") or store.is_represented_live_session(
        session_id, spoke_id=spoke_id
    ):
        raise HTTPException(status_code=409, detail=_READONLY_PERMISSION_DETAIL)
    owner = spoke_id or store.resolve_spoke_for_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    body = await _json_body_optional(request)
    # Forward managed permission answers to the canonical singular spoke route.
    return await _forward_rpc(
        request,
        owner,
        "POST",
        f"/api/v1/sessions/{session_id}/permission",
        query=_forward_query(request),
        body=body,
    )


@router.api_route(
    "/api/v1/sessions/{session_id}/{subpath:path}",
    methods=["GET", "POST", "DELETE"],
)
async def proxy_session_subroute(
    session_id: str, subpath: str, request: Request, spoke_id: str | None = None
) -> Response:
    _require_caller_auth(request)
    normalized = subpath.strip("/")
    if normalized in {"permission", "permissions"}:
        if request.method != "POST":
            raise HTTPException(status_code=405, detail="Permission answers require POST")
        return await answer_permission(session_id, request, spoke_id=spoke_id)
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    body = await _json_body_optional(request) if request.method in {"POST", "PUT", "PATCH"} else None
    return await _forward_rpc(
        request,
        owner,
        request.method,
        f"/api/v1/sessions/{session_id}/{normalized}",
        query=_forward_query(request),
        body=body,
    )


@router.delete("/api/v1/sessions/{session_id}")
async def delete_session(
    session_id: str, request: Request, spoke_id: str | None = None
) -> Response:
    _require_caller_auth(request)
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return await _forward_rpc(
        request,
        owner,
        "DELETE",
        f"/api/v1/sessions/{session_id}",
        query=_forward_query(request),
    )


@router.api_route(
    "/api/v1/live-sessions/{session_id}/{subpath:path}",
    methods=["GET", "POST", "DELETE"],
)
async def proxy_live_session_subroute(
    session_id: str, subpath: str, request: Request, spoke_id: str | None = None
) -> Response:
    _require_caller_auth(request)
    normalized = subpath.strip("/")
    if normalized in {"permission", "permissions"}:
        if request.method != "POST":
            raise HTTPException(status_code=405, detail="Permission answers require POST")
        raise HTTPException(status_code=409, detail=_READONLY_PERMISSION_DETAIL)
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_live_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Live session not found")
    body = await _json_body_optional(request) if request.method in {"POST", "PUT", "PATCH"} else None
    return await _forward_rpc(
        request,
        owner,
        request.method,
        f"/api/v1/live-sessions/{session_id}/{normalized}",
        query=_forward_query(request),
        body=body,
    )


@router.api_route(
    "/api/v1/worktrees/{worktree_id}/{subpath:path}",
    methods=["GET", "POST"],
)
async def proxy_worktree_subroute(
    worktree_id: str, subpath: str, request: Request, spoke_id: str | None = None
) -> Response:
    _require_caller_auth(request)
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_worktree(worktree_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Worktree not found")
    body = await _json_body_optional(request) if request.method == "POST" else None
    return await _forward_rpc(
        request,
        owner,
        request.method,
        f"/api/v1/worktrees/{worktree_id}/{subpath}",
        query=_forward_query(request),
        body=body,
    )


@router.get("/api/v1/dispatch-tasks/{task_id}/session")
async def lookup_dispatch_task_session(
    task_id: str, request: Request, spoke_id: str | None = None
) -> Response:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    rpc = _hub_rpc(request.app)
    fwd_query = _forward_query(request)
    if spoke_id is not None:
        return await _forward_rpc(
            request,
            spoke_id,
            "GET",
            f"/api/v1/dispatch-tasks/{task_id}/session",
            query=fwd_query,
        )
    # Fan out concurrently to all connected spokes under one shared 10s deadline.
    active_spokes = [
        str(spoke["spoke_id"])
        for spoke in store.list_spokes()
        if rpc.has_active_connection(str(spoke["spoke_id"]))
    ]
    if not active_spokes:
        raise HTTPException(status_code=404, detail="No session found for dispatch task")

    async def _probe(sid: str) -> RpcResponseFrame | None:
        try:
            return await rpc.dispatch_rpc(
                sid,
                "GET",
                f"/api/v1/dispatch-tasks/{task_id}/session",
                query=fwd_query,
                timeout_s=10.0,
            )
        except (SpokeDisconnectedError, FederationRpcTimeoutError):
            return None

    pending = {asyncio.create_task(_probe(sid)) for sid in active_spokes}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10.0
    try:
        while pending:
            remaining = max(0.0, deadline - loop.time())
            if remaining <= 0.0:
                break
            done, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                break
            for finished in done:
                resp = finished.result()
                if resp is not None and resp.status_code == 200:
                    return _rpc_response_to_http(resp)
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    raise HTTPException(status_code=404, detail="No session found for dispatch task")
