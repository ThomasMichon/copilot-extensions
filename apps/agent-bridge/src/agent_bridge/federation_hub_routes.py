"""FastAPI routers for zero-agent federation hub caller reads, streams, and RPC."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import __version__
from .events import SseEvent
from .federation_config import FederationHubConfig, extract_federation_token
from .federation_freshness import CAPABILITY, EVENT, VERSION
from .federation_hub_rpc import (
    FederationRpcRouter,
    FederationRpcTimeoutError,
    SpokeDisconnectedError,
)
from .federation_hub_sse import (
    is_shutting_down as _is_shutting_down,
)
from .federation_hub_sse import (
    parse_after as _parse_after,
)
from .federation_hub_sse import (
    sse_from_log as _sse_from_log,
)
from .federation_store import AmbiguousTargetError, FederationHubStore
from .federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS, BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
    FEDERATION_CAPABILITY, FEDERATION_CAPABILITY_VERSION,
    FLEET_BRIDGE_REFLECTION, FLEET_BRIDGE_REFLECTION_VERSION, RpcResponseFrame,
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
    out: dict[str, Any] = {}
    for k, v in request.query_params.multi_items():
        if k == "spoke_id":
            continue
        if k in out:
            existing = out[k]
            if isinstance(existing, list):
                existing.append(v)
            else:
                out[k] = [existing, v]
        else:
            out[k] = v
    return out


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
            CAPABILITY: VERSION,
            BRIDGE_INVENTORY_SNAPSHOTS: BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
            FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION,
            "bridge_inventory": 2, "bridge_activity": 1, "bridge_fleet": 1,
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
    hub_epoch: str | None = None,
    continuity_id: str | None = None,
    spoke_id: str | None = None,
    session_id: str | None = None,
    worktree_id: str | None = None,
    inventory_freshness: int = 0,
) -> StreamingResponse:
    _require_caller_auth(request)
    store = _hub_store(request.app)
    start = _parse_after(request, after)
    expected_epoch = hub_epoch or continuity_id
    with_coverage = inventory_freshness == VERSION
    if with_coverage and (
        not expected_epoch or (
            (after is None or after < 0)
            and not request.headers.get("Last-Event-ID", "").strip().isdigit()
        )
    ):
        raise HTTPException(
            status_code=428, detail="Inventory freshness requires a hub epoch and fleet cursor",
        )

    def _matches(evt: SseEvent) -> bool:
        if evt.event == EVENT and not with_coverage:
            return False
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
            signal_gaps=start > 0 or with_coverage or expected_epoch is not None,
            expected_continuity_id=expected_epoch,
            get_continuity_id=lambda: store.hub_epoch,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Agent-Bridge-Hub-Epoch": store.hub_epoch,
            "X-Agent-Bridge-Continuity": store.hub_epoch,
        },
    )


@router.websocket("/api/v1/federation/stream")
async def stream_fleet_ws(
    ws: WebSocket,
    after: int = 0,
    hub_epoch: str | None = None,
    continuity_id: str | None = None,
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
    expected_epoch = hub_epoch or continuity_id

    async def _send_ws_control(code: str, message: str, **extra: Any) -> None:
        payload: dict[str, Any] = {
            "event": "bridge_control",
            "data": {
                "code": code,
                "message": message,
                "action": "full_reconcile",
                "hub_epoch": store.hub_epoch,
                **extra,
            },
        }
        await ws.send_text(json.dumps(payload, separators=(",", ":"), default=str))
        await ws.close(code=1000)

    if expected_epoch is not None and expected_epoch != store.hub_epoch:
        await _send_ws_control(
            "cursor_invalidated",
            "federation hub generation changed before stream attachment",
            prior_hub_epoch=expected_epoch,
        )
        return
    if cursor > store.fleet_event_log.latest_id:
        await _send_ws_control(
            "cursor_invalidated",
            "requested cursor is ahead of current fleet log generation",
            after=cursor,
            head_id=store.fleet_event_log.latest_id,
        )
        return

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
                if cursor > 0 and events[0].id > cursor + 1:
                    await _send_ws_control(
                        "replay_gap",
                        "requested cursor predates bounded hub fleet cache",
                        after=cursor,
                        next_event_id=events[0].id,
                    )
                    return
                for evt in events:
                    if disconnect_task.done():
                        return
                    if cursor > 0 and evt.id > cursor + 1:
                        await _send_ws_control(
                            "replay_gap",
                            "hub fleet event sequence gap detected",
                            after=cursor,
                            next_event_id=evt.id,
                        )
                        return
                    cursor = evt.id
                    if evt.event == EVENT:
                        continue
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
                                "hub_epoch": store.hub_epoch,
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
    """Return authoritative per-log continuity_id if present (never spoke epoch)."""
    row = (
        store.get_live_session(session_id, spoke_id=owner)
        if live
        else store.get_session(session_id, spoke_id=owner)
    )
    if isinstance(row, dict):
        cid = row.get("continuity_id")
        if isinstance(cid, str) and cid:
            return cid
    return None


async def _dispatch_cursor_rpc(
    request: Request,
    owner: str,
    method: str,
    session_id: str,
    *,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> Any:
    try:
        return await _hub_rpc(request.app).dispatch_rpc(
            owner,
            method,
            f"/api/v1/sessions/{session_id}/cursor",
            query=query,
            body=body,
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
    if controlled:
        if not caller_id:
            raise HTTPException(status_code=400, detail="controlled stream requires caller_id")
        if transient and (after is None or continuity_id is None):
            raise HTTPException(
                status_code=422,
                detail="transient controlled resume requires after and continuity_id",
            )
    if (
        owner is None
        or (
            store.get_session(session_id, spoke_id=owner) is None
            and store.get_session_event_log(session_id, spoke_id=owner) is None
        )
    ):
        raise HTTPException(status_code=404, detail="Session not found")
    raw_last_id = request.headers.get("Last-Event-ID", "").strip()
    requested_after = after if after is not None else (int(raw_last_id) if raw_last_id.isdigit() else None)
    effective_continuity = continuity_id
    spoke_cursor_continuity: str | None = None
    if controlled:
        cursor_resp = await _dispatch_cursor_rpc(
            request, owner, "GET", session_id, query={"caller_id": caller_id}
        )
        if cursor_resp.status_code != 200 or not isinstance(cursor_resp.body, dict):
            return JSONResponse(status_code=cursor_resp.status_code, content=cursor_resp.body)
        cstate = cursor_resp.body
        invalidation = cstate.get("invalidation")
        if invalidation:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_invalidated",
                    "message": "the caller cursor was invalidated by an event-log rebuild",
                    "action": "full_reconcile",
                    **(invalidation if isinstance(invalidation, dict) else {}),
                },
            )
        current_cid = cstate.get("continuity_id")
        if isinstance(current_cid, str) and current_cid:
            spoke_cursor_continuity = current_cid
        if continuity_id is not None and continuity_id != current_cid:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_invalidated",
                    "message": "the authoritative event log continuity changed",
                    "action": "full_reconcile",
                    "prior_continuity_id": continuity_id,
                    "continuity_id": current_cid,
                },
            )
        durable_cursor = int(cstate.get("last_acked_id") or 0)
        start = durable_cursor if requested_after is None else requested_after
        transient_resume = (
            transient
            and requested_after is not None
            and requested_after >= durable_cursor
            and continuity_id == current_cid
        )
        if requested_after is not None and requested_after != durable_cursor and not transient_resume:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cursor_mismatch",
                    "message": "the requested start does not match the durable caller cursor",
                    "action": "full_reconcile",
                    "requested_after": requested_after,
                    "last_acked_id": durable_cursor,
                },
            )
        head_id = cstate.get("head_id")
        if isinstance(head_id, int) and start > head_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "replay_gap",
                    "message": "the durable caller cursor is beyond the authoritative event head",
                    "action": "full_reconcile",
                    "last_acked_id": start,
                    "head_id": head_id,
                },
            )
        if not cstate.get("cursor_registered"):
            reg_body: dict[str, Any] = {"caller_id": caller_id, "last_id": durable_cursor}
            if isinstance(current_cid, str) and current_cid:
                reg_body["continuity_id"] = current_cid
            reg_resp = await _dispatch_cursor_rpc(request, owner, "POST", session_id, body=reg_body)
            if reg_resp.status_code >= 400:
                return JSONResponse(status_code=reg_resp.status_code, content=reg_resp.body)
        if effective_continuity is None and spoke_cursor_continuity:
            effective_continuity = spoke_cursor_continuity
    elif caller_id and not transient and requested_after is None:
        cursor_resp = await _dispatch_cursor_rpc(
            request, owner, "GET", session_id, query={"caller_id": caller_id}
        )
        if cursor_resp.status_code == 200 and isinstance(cursor_resp.body, dict):
            acked = cursor_resp.body.get("last_acked_id")
            start = acked if isinstance(acked, int) and acked >= 0 else 0
            c_cid = cursor_resp.body.get("continuity_id")
            if isinstance(c_cid, str) and c_cid:
                spoke_cursor_continuity = c_cid
                if effective_continuity is None:
                    effective_continuity = c_cid
        elif cursor_resp.status_code == 404:
            start = 0
        else:
            return JSONResponse(status_code=cursor_resp.status_code, content=cursor_resp.body)
    else:
        start = _parse_after(request, after)
    live_continuity = _session_continuity_id(store, session_id, owner, live=False) or spoke_cursor_continuity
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
            get_continuity_id=lambda: (
                _session_continuity_id(store, session_id, owner, live=False)
                or spoke_cursor_continuity
            ),
            get_spoke_epoch=lambda: _spoke_epoch(store, owner),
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
            get_spoke_epoch=lambda: _spoke_epoch(store, owner),
        ),
        media_type="text/event-stream",
        headers=headers,
    )


# -- Interactive RPC-routed caller operations --------------------------------


_REF_TAKING_SESSION_SUBPATHS = frozenset(
    {"result", "result/detail", "attention", "attention/current"}
)


@router.post("/api/v1/sessions")
@router.post("/api/v1/sessions/workspace-creations")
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
    forward_path = (
        "/api/v1/sessions/workspace-creations"
        if request.url.path.rstrip("/").endswith("/workspace-creations")
        else "/api/v1/sessions"
    )
    return await _forward_rpc(
        request,
        target_spoke,
        "POST",
        forward_path,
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
    store = _hub_store(request.app)
    owner = spoke_id or store.resolve_spoke_for_session(session_id)
    if owner is None and normalized in _REF_TAKING_SESSION_SUBPATHS:
        owner = store.resolve_spoke_for_worktree(session_id)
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
