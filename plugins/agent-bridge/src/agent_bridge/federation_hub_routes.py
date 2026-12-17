"""FastAPI routers for zero-agent federation hub ingress, reads, streams, and RPC."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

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
    HelloFrame,
    LiveSessionEventFrame,
    PingFrame,
    PongFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from .protocol import HTTP_PROTOCOL_MIN_SUPPORTED, HTTP_PROTOCOL_VERSION

log = logging.getLogger("agent-bridge.hub")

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


def _require_spoke_auth(request: Request, spoke_id: str | None = None) -> None:
    cfg = _hub_cfg(request.app)
    if cfg.allow_insecure_no_auth:
        return
    token = extract_federation_token(request.headers.get("Authorization"))
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    if not cfg.authorize_spoke(token, spoke_id=spoke_id):
        raise HTTPException(status_code=403, detail="Invalid spoke token")


def _format_sse(evt: SseEvent) -> str:
    payload = json.dumps(evt.data, separators=(",", ":"), default=str)
    return f"id: {evt.id}\nevent: {evt.event}\ndata: {payload}\n\n"


def _parse_after(request: Request, after: int | None) -> int:
    if after is not None and after >= 0:
        return after
    raw = request.headers.get("Last-Event-ID", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


async def _sse_from_log(
    app: Any,
    get_log: Callable[[], EventLog | None],
    start: int,
    *,
    is_disconnected: Callable[[], Any],
    heartbeat_interval: float = 15.0,
    filter_fn: Callable[[SseEvent], bool] | None = None,
    stop_on_event: str | None = None,
) -> AsyncIterator[str]:
    cursor = start
    wait_without_log = 0.0
    while not getattr(app.state, "shutting_down", False):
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
        events = event_log.get_events(after=cursor)
        if events:
            for evt in events:
                cursor = evt.id
                if filter_fn is not None and not filter_fn(evt):
                    continue
                yield _format_sse(evt)
                if stop_on_event is not None and evt.event == stop_on_event:
                    return
            continue
        remaining = heartbeat_interval
        woke = False
        while remaining > 0 and not getattr(app.state, "shutting_down", False):
            if await is_disconnected():
                return
            step = min(remaining, 0.5)
            if await event_log.wait_for_events(after=cursor, timeout=step):
                woke = True
                break
            remaining -= step
        if not woke and not getattr(app.state, "shutting_down", False):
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


# -- Spoke WebSocket ingress (/api/v1/federation/ws) -------------------------


@router.websocket("/api/v1/federation/ws")
async def spoke_ws_ingress(ws: WebSocket) -> None:
    cfg = _hub_cfg(ws.app)
    token = extract_federation_token(ws.headers.get("Authorization"))
    if not cfg.allow_insecure_no_auth:
        if not token:
            await ws.close(code=4401, reason="Missing Authorization header")
            return
        if not cfg.authorize_spoke(token):
            await ws.close(code=4403, reason="Invalid spoke token")
            return

    await ws.accept()
    store = _hub_store(ws.app)
    rpc = _hub_rpc(ws.app)
    spoke_id: str | None = None
    epoch: str | None = None
    conn = None
    send_lock = asyncio.Lock()

    async def _send_json(payload: dict[str, Any]) -> None:
        async with send_lock:
            await ws.send_text(json.dumps(payload, separators=(",", ":"), default=str))

    try:
        raw_hello = await asyncio.wait_for(ws.receive_text(), timeout=30.0)
        try:
            hello_frame = parse_wire_frame(json.loads(raw_hello))
        except (ValueError, ValidationError):
            await ws.close(code=4400, reason="Expected valid hello frame")
            return
        if not isinstance(hello_frame, HelloFrame):
            await ws.close(code=4400, reason="First frame must be hello")
            return
        # Re-verify spoke-specific token binding so spoke A cannot impersonate spoke B.
        if not cfg.authorize_spoke(token, spoke_id=hello_frame.spoke_id):
            await ws.close(code=4403, reason="Token not authorized for spoke_id")
            return

        spoke_id = hello_frame.spoke_id
        epoch = hello_frame.epoch
        ack = store.register_spoke(hello_frame)
        conn = rpc.register_connection(spoke_id, epoch, _send_json)
        await _send_json(ack.model_dump(mode="json"))

        while True:
            raw = await ws.receive_text()
            try:
                frame = parse_wire_frame(json.loads(raw))
            except (ValueError, ValidationError):
                log.warning("Ignoring malformed federation frame from spoke %s", spoke_id)
                continue
            if isinstance(frame, SnapshotFrame):
                if frame.spoke_id == spoke_id:
                    store.apply_snapshot(frame)
            elif isinstance(frame, StateDeltaFrame):
                if frame.spoke_id == spoke_id:
                    store.apply_delta(frame)
            elif isinstance(frame, SessionEventFrame):
                if frame.spoke_id == spoke_id:
                    store.ingest_session_event(frame)
            elif isinstance(frame, LiveSessionEventFrame):
                if frame.spoke_id == spoke_id:
                    store.ingest_live_event(frame)
            elif isinstance(frame, PingFrame):
                store.record_heartbeat(spoke_id)
                await _send_json(PongFrame(spoke_id=spoke_id).model_dump(mode="json"))
            elif isinstance(frame, PongFrame):
                store.record_heartbeat(spoke_id)
            elif isinstance(frame, RpcResponseFrame):
                rpc.complete_rpc(spoke_id, frame)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        log.warning("Spoke WS error for %s", spoke_id, exc_info=True)
    finally:
        if spoke_id is not None and conn is not None:
            if rpc.unregister_connection(spoke_id, connection=conn):
                store.mark_disconnected(spoke_id, epoch=epoch)


# -- Spoke SSE/HTTP fallback ingress -----------------------------------------


@router.post("/api/v1/federation/spokes/{spoke_id}/hello")
async def spoke_http_hello(spoke_id: str, frame: HelloFrame, request: Request) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.spoke_id != spoke_id:
        raise HTTPException(status_code=400, detail="spoke_id mismatch")
    ack = _hub_store(request.app).register_spoke(frame)
    return ack.model_dump(mode="json")


@router.post("/api/v1/federation/spokes/{spoke_id}/snapshot")
async def spoke_http_snapshot(
    spoke_id: str, frame: SnapshotFrame, request: Request
) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.spoke_id != spoke_id:
        raise HTTPException(status_code=400, detail="spoke_id mismatch")
    accepted = _hub_store(request.app).apply_snapshot(frame)
    if not accepted:
        raise HTTPException(status_code=409, detail="Stale or unregistered spoke epoch")
    return {"ok": True}


@router.post("/api/v1/federation/spokes/{spoke_id}/delta")
async def spoke_http_delta(
    spoke_id: str, frame: StateDeltaFrame, request: Request
) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.spoke_id != spoke_id:
        raise HTTPException(status_code=400, detail="spoke_id mismatch")
    accepted = _hub_store(request.app).apply_delta(frame)
    if not accepted:
        raise HTTPException(status_code=409, detail="Stale or unregistered spoke epoch")
    return {"ok": True}


@router.post("/api/v1/federation/spokes/{spoke_id}/events")
async def spoke_http_events(spoke_id: str, request: Request) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    body = await _json_body_optional(request)
    if body is None:
        raise HTTPException(status_code=422, detail="Event payload is required")
    items = body if isinstance(body, list) else [body]
    store = _hub_store(request.app)
    ingested = 0
    for raw in items:
        try:
            frame = parse_wire_frame(raw)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(frame, SessionEventFrame) and frame.spoke_id == spoke_id:
            if store.ingest_session_event(frame) is not None:
                ingested += 1
        elif isinstance(frame, LiveSessionEventFrame) and frame.spoke_id == spoke_id:
            if store.ingest_live_event(frame) is not None:
                ingested += 1
    return {"ok": True, "ingested": ingested}


@router.get("/api/v1/federation/spokes/{spoke_id}/commands")
async def spoke_http_commands(
    spoke_id: str,
    request: Request,
    epoch: str = Query(..., min_length=1),
) -> StreamingResponse:
    _require_spoke_auth(request, spoke_id=spoke_id)
    rpc = _hub_rpc(request.app)
    store = _hub_store(request.app)
    if not store.has_active_epoch(spoke_id, epoch):
        raise HTTPException(status_code=409, detail="Spoke epoch is not registered")
    conn, queue = rpc.open_sse_command_channel(spoke_id, epoch)

    async def _gen() -> AsyncIterator[str]:
        try:
            yield ": connected\n\n"
            while not getattr(request.app.state, "shutting_down", False):
                if await request.is_disconnected():
                    return
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if item is None:
                    return
                yield f"event: rpc_request\ndata: {json.dumps(item, separators=(',', ':'))}\n\n"
        finally:
            rpc.close_sse_command_channel(spoke_id, connection=conn, queue=queue)
            if not rpc.has_active_connection(spoke_id):
                store.mark_disconnected(spoke_id, epoch=epoch)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/v1/federation/spokes/{spoke_id}/rpc/{rpc_id}")
async def spoke_http_rpc_reply(
    spoke_id: str, rpc_id: str, frame: RpcResponseFrame, request: Request
) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.rpc_id != rpc_id:
        raise HTTPException(status_code=400, detail="rpc_id mismatch")
    matched = _hub_rpc(request.app).complete_rpc(spoke_id, frame)
    if not matched:
        raise HTTPException(status_code=404, detail="Unknown or expired rpc_id")
    return {"ok": True}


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
    try:
        while not getattr(ws.app.state, "shutting_down", False):
            events = store.fleet_event_log.get_events(after=cursor)
            if events:
                for evt in events:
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
            await store.fleet_event_log.wait_for_events(after=cursor, timeout=0.5)
    except WebSocketDisconnect:
        pass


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
    return {"worktrees": _hub_store(request.app).list_worktrees(agent=agent)}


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


@router.get("/api/v1/sessions/{session_id}/events")
async def session_events(
    session_id: str,
    request: Request,
    after: int | None = None,
    before: int | None = None,
    limit: int | None = None,
    spoke_id: str | None = None,
) -> Response:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    if before is not None:
        owner = spoke_id or store.resolve_spoke_for_session(session_id)
        if owner is None:
            raise HTTPException(status_code=404, detail="Session not found")
        query: dict[str, Any] = {"before": before}
        if limit is not None:
            query["limit"] = limit
        return await _forward_rpc(
            request, owner, "GET", f"/api/v1/sessions/{session_id}/events", query=query
        )
    if (
        store.get_session(session_id, spoke_id=spoke_id) is None
        and store.get_session_event_log(session_id, spoke_id=spoke_id) is None
    ):
        raise HTTPException(status_code=404, detail="Session not found")
    start = _parse_after(request, after)
    return StreamingResponse(
        _sse_from_log(
            request.app,
            lambda: store.get_session_event_log(session_id, spoke_id=spoke_id),
            start,
            is_disconnected=request.is_disconnected,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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
    spoke_id: str | None = None,
) -> StreamingResponse:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    if (
        store.get_live_session(session_id, spoke_id=spoke_id) is None
        and store.get_live_event_log(session_id, spoke_id=spoke_id) is None
    ):
        raise HTTPException(status_code=404, detail="Live session not found")
    start = _parse_after(request, after)
    return StreamingResponse(
        _sse_from_log(
            request.app,
            lambda: store.get_live_event_log(session_id, spoke_id=spoke_id),
            start,
            is_disconnected=request.is_disconnected,
            stop_on_event="session_ended",
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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


@router.post("/api/v1/sessions/{session_id}/permissions")
@router.post("/api/v1/live-sessions/{session_id}/permissions")
async def answer_permission(session_id: str, request: Request, spoke_id: str | None = None) -> Response:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    # Load-bearing two-writer safety invariant: never forward permission answers
    # for represented interactive sessions.
    if request.url.path.startswith("/api/v1/live-sessions/") or store.is_represented_live_session(
        session_id, spoke_id=spoke_id
    ):
        raise HTTPException(status_code=409, detail=_READONLY_PERMISSION_DETAIL)
    owner = spoke_id or store.resolve_spoke_for_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    body = await _json_body_optional(request)
    return await _forward_rpc(
        request,
        owner,
        "POST",
        f"/api/v1/sessions/{session_id}/permissions",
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
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    body = await _json_body_optional(request) if request.method in {"POST", "PUT", "PATCH"} else None
    return await _forward_rpc(
        request,
        owner,
        request.method,
        f"/api/v1/sessions/{session_id}/{subpath}",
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
    owner = spoke_id or _hub_store(request.app).resolve_spoke_for_live_session(session_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Live session not found")
    body = await _json_body_optional(request) if request.method in {"POST", "PUT", "PATCH"} else None
    return await _forward_rpc(
        request,
        owner,
        request.method,
        f"/api/v1/live-sessions/{session_id}/{subpath}",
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
    # Fan out to connected spokes and return the first 200 match.
    for spoke in store.list_spokes():
        sid = str(spoke["spoke_id"])
        if not rpc.has_active_connection(sid):
            continue
        try:
            resp = await rpc.dispatch_rpc(
                sid,
                "GET",
                f"/api/v1/dispatch-tasks/{task_id}/session",
                query=fwd_query,
                timeout_s=10.0,
            )
        except (SpokeDisconnectedError, FederationRpcTimeoutError):
            continue
        if resp.status_code == 200:
            return _rpc_response_to_http(resp)
    raise HTTPException(status_code=404, detail="No session found for dispatch task")
