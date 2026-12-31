"""Spoke ingress routes (WebSocket primary + SSE/HTTP fallback) for Hub mode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from .federation_config import FederationHubConfig, extract_federation_token
from .federation_hub_reflection import FederationHubReflectionBroker
from .federation_hub_rpc import FederationRpcRouter
from .federation_store import FederationHubStore
from .federation_wire import (
    FleetReflectionResyncFrame,
    HelloFrame,
    LiveSessionEventFrame,
    PingFrame,
    PongFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
    supports_fleet_bridge_reflection,
)

log = logging.getLogger("agent-bridge.hub")

ingress_router = APIRouter()


def _hub_cfg(app: Any) -> FederationHubConfig:
    return cast(FederationHubConfig, app.state.hub_config)


def _hub_store(app: Any) -> FederationHubStore:
    return cast(FederationHubStore, app.state.hub_store)


def _hub_rpc(app: Any) -> FederationRpcRouter:
    return cast(FederationRpcRouter, app.state.hub_rpc)


def _hub_reflection(app: Any) -> FederationHubReflectionBroker | None:
    broker = getattr(app.state, "hub_reflection", None)
    return broker if isinstance(broker, FederationHubReflectionBroker) else None


def _is_shutting_down(app: Any) -> bool:
    if getattr(app.state, "shutting_down", False):
        return True
    server = getattr(app.state, "uvicorn_server", None)
    return bool(server is not None and getattr(server, "should_exit", False))


def _require_spoke_auth(request: Request, spoke_id: str | None = None) -> None:
    cfg = _hub_cfg(request.app)
    if cfg.gateway_auth_only:
        from .federation_hub_gateway import extract_gateway_auth

        auth = extract_gateway_auth(request.scope)
        if auth is None:
            raise HTTPException(status_code=401, detail="Missing or expired Gateway authentication")
        if not auth.allowed_spoke_id:
            raise HTTPException(status_code=403, detail="Principal not authorized as spoke")
        if spoke_id is not None and auth.allowed_spoke_id != spoke_id:
            raise HTTPException(status_code=403, detail="Principal not authorized for spoke_id")
        return
    if cfg.allow_insecure_no_auth:
        return
    token = extract_federation_token(request.headers.get("Authorization"))
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    if not cfg.authorize_spoke(token, spoke_id=spoke_id):
        raise HTTPException(status_code=403, detail="Invalid spoke token")


async def _json_body_optional(request: Request) -> Any:
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc


@ingress_router.websocket("/api/v1/federation/ws")
async def spoke_ws_ingress(ws: WebSocket) -> None:
    cfg = _hub_cfg(ws.app)
    gateway_allowed_spoke: str | None = None
    token = ""
    if cfg.gateway_auth_only:
        from .federation_hub_gateway import extract_gateway_auth

        auth = extract_gateway_auth(ws.scope)
        if auth is None:
            await ws.close(code=4401, reason="Missing or expired Gateway authentication")
            return
        if not auth.allowed_spoke_id:
            await ws.close(code=4403, reason="Principal not authorized as spoke")
            return
        gateway_allowed_spoke = auth.allowed_spoke_id
    else:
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
    reflection = _hub_reflection(ws.app)
    spoke_id: str | None = None
    epoch: str | None = None
    conn = None
    send_lock = asyncio.Lock()

    async def _send_json(payload: Any) -> None:
        async with send_lock:
            materialized = payload() if callable(payload) else payload
            await ws.send_text(json.dumps(materialized, separators=(",", ":"), default=str))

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
        if cfg.gateway_auth_only:
            if hello_frame.spoke_id != gateway_allowed_spoke:
                await ws.close(code=4403, reason="Principal not authorized for spoke_id")
                return
        elif not cfg.authorize_spoke(token, spoke_id=hello_frame.spoke_id):
            await ws.close(code=4403, reason="Token not authorized for spoke_id")
            return

        spoke_id = hello_frame.spoke_id
        epoch = hello_frame.epoch
        reflection_allowed = (
            reflection is not None
            and cfg.authorize_spoke_reflection(
                spoke_id,
                provided_token=None if cfg.gateway_auth_only else token,
                gateway_authorized=cfg.gateway_auth_only,
            )
        )
        ack = store.register_spoke(hello_frame, allow_reflection=reflection_allowed)
        bound_spoke_id = spoke_id
        bound_epoch = epoch
        ws_exiting = False

        async def _close_ws(code: int, reason: str) -> None:
            with contextlib.suppress(Exception):
                await ws.close(code=code, reason=reason)

        def _on_close() -> None:
            if reflection is not None and conn is not None:
                reflection.unsubscribe(bound_spoke_id, conn=conn)
            if not ws_exiting:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        _close_ws(4409, "Superseded spoke connection"),
                        name=f"close-superseded-spoke-ws-{bound_spoke_id}",
                    )

        def _on_drop() -> None:
            if reflection is not None and conn is not None:
                reflection.unsubscribe(bound_spoke_id, conn=conn)
            store.mark_disconnected(bound_spoke_id, epoch=bound_epoch)
            if not ws_exiting:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        _close_ws(1011, "RPC transport dropped"),
                        name=f"close-dropped-spoke-ws-{bound_spoke_id}",
                    )

        def _on_reflection_stalled() -> None:
            if not ws_exiting:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        _close_ws(1011, "Reflection writer stalled"),
                        name=f"close-stalled-reflection-ws-{bound_spoke_id}",
                    )

        conn = rpc.register_connection(
            spoke_id, epoch, _send_json, on_drop=_on_drop, on_close=_on_close
        )
        await _send_json(ack.model_dump(mode="json", exclude_none=True))
        if not rpc.is_current_connection(spoke_id, conn):
            await ws.close(code=4409, reason="Superseded spoke connection")
            return
        if reflection is not None and supports_fleet_bridge_reflection(ack.capabilities):
            reflection.subscribe(
                spoke_id,
                conn=conn,
                send_json=_send_json,
                on_stalled=_on_reflection_stalled,
                is_current=lambda: rpc.is_current_connection(bound_spoke_id, conn),
                use_deferred_aging=True,
            )

        while True:
            raw = await ws.receive_text()
            if not rpc.is_current_connection(spoke_id, conn):
                await ws.close(code=4409, reason="Superseded spoke connection")
                return
            try:
                frame = parse_wire_frame(json.loads(raw))
            except (ValueError, ValidationError):
                log.warning("Ignoring malformed federation frame from spoke %s", spoke_id)
                continue
            if isinstance(frame, SnapshotFrame):
                if frame.spoke_id == spoke_id:
                    store.apply_snapshot(frame)
            elif isinstance(frame, StateDeltaFrame):
                if frame.spoke_id == spoke_id and frame.epoch == epoch:
                    applied = store.apply_delta(frame)
                    if (
                        not applied
                        and frame.kind == "bridge_inventory"
                        and frame.action == "upsert"
                        and isinstance(frame.item, dict)
                        and frame.item.get("lease_renew") is True
                        and store.needs_bridge_inventory_baseline(spoke_id, epoch=epoch)
                    ):
                        await _send_json(
                            PongFrame(
                                spoke_id=spoke_id, resync_bridge_inventory=True
                            ).model_dump(mode="json")
                        )
            elif isinstance(frame, SessionEventFrame):
                if frame.spoke_id == spoke_id:
                    store.ingest_session_event(frame)
            elif isinstance(frame, LiveSessionEventFrame):
                if frame.spoke_id == spoke_id:
                    store.ingest_live_event(frame)
            elif isinstance(frame, PingFrame):
                if store.record_heartbeat(spoke_id, epoch=epoch):
                    needs_resync = store.needs_bridge_inventory_baseline(spoke_id, epoch=epoch)
                    await _send_json(
                        PongFrame(
                            spoke_id=spoke_id, resync_bridge_inventory=needs_resync
                        ).model_dump(mode="json")
                    )
            elif isinstance(frame, PongFrame):
                if store.record_heartbeat(spoke_id, epoch=epoch):
                    if store.needs_bridge_inventory_baseline(spoke_id, epoch=epoch):
                        await _send_json(
                            PongFrame(
                                spoke_id=spoke_id, resync_bridge_inventory=True
                            ).model_dump(mode="json")
                        )
            elif isinstance(frame, RpcResponseFrame):
                rpc.complete_rpc(spoke_id, frame)
            elif isinstance(frame, FleetReflectionResyncFrame):
                if reflection is not None and frame.spoke_id == spoke_id:
                    reflection.request_resync(spoke_id, conn=conn)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        log.warning("Spoke WS error for %s", spoke_id, exc_info=True)
    finally:
        ws_exiting = True
        if spoke_id is not None and conn is not None:
            if reflection is not None:
                reflection.unsubscribe(spoke_id, conn=conn)
            if rpc.unregister_connection(spoke_id, connection=conn):
                store.mark_disconnected(spoke_id, epoch=epoch)


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/hello")
async def spoke_http_hello(spoke_id: str, frame: HelloFrame, request: Request) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.spoke_id != spoke_id:
        raise HTTPException(status_code=400, detail="spoke_id mismatch")
    _hub_rpc(request.app).invalidate_stale_epoch(spoke_id, frame.epoch)
    ack = _hub_store(request.app).register_spoke(frame)
    return ack.model_dump(mode="json", exclude_none=True)


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/snapshot")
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


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/delta")
async def spoke_http_delta(
    spoke_id: str, frame: StateDeltaFrame, request: Request
) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    if frame.spoke_id != spoke_id:
        raise HTTPException(status_code=400, detail="spoke_id mismatch")
    store = _hub_store(request.app)
    accepted = store.apply_delta(frame)
    if not accepted:
        if (
            frame.kind == "bridge_inventory"
            and frame.action == "upsert"
            and isinstance(frame.item, dict)
            and frame.item.get("lease_renew") is True
            and store.needs_bridge_inventory_baseline(spoke_id, epoch=frame.epoch)
        ):
            return {"ok": False, "resync_bridge_inventory": True}
        raise HTTPException(status_code=409, detail="Stale or unregistered spoke epoch")
    return {"ok": True}


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/events")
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


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/heartbeat")
async def spoke_http_heartbeat(
    spoke_id: str,
    request: Request,
    epoch: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_spoke_auth(request, spoke_id=spoke_id)
    body = await _json_body_optional(request)
    effective_epoch = epoch
    if effective_epoch is None and isinstance(body, dict):
        raw_epoch = body.get("epoch")
        if isinstance(raw_epoch, str) and raw_epoch.strip():
            effective_epoch = raw_epoch.strip()
    if not effective_epoch:
        raise HTTPException(status_code=422, detail="epoch is required")
    store = _hub_store(request.app)
    if not store.record_heartbeat(spoke_id, epoch=effective_epoch):
        raise HTTPException(status_code=409, detail="Stale or unregistered spoke epoch")
    needs_resync = store.needs_bridge_inventory_baseline(spoke_id, epoch=effective_epoch)
    return PongFrame(
        spoke_id=spoke_id, resync_bridge_inventory=needs_resync
    ).model_dump(mode="json")


@ingress_router.get("/api/v1/federation/spokes/{spoke_id}/commands")
async def spoke_http_commands(
    spoke_id: str,
    request: Request,
    epoch: str = Query(..., min_length=1),
    keepalive_s: float = Query(default=15.0, gt=0.0, le=60.0),
) -> StreamingResponse:
    _require_spoke_auth(request, spoke_id=spoke_id)
    rpc = _hub_rpc(request.app)
    store = _hub_store(request.app)
    if not store.has_active_epoch(spoke_id, epoch):
        raise HTTPException(status_code=409, detail="Spoke epoch is not registered")
    conn, queue = rpc.open_sse_command_channel(spoke_id, epoch)

    async def _gen() -> AsyncIterator[str]:
        idle_elapsed = 0.0
        try:
            yield ": connected\n\n"
            while not _is_shutting_down(request.app):
                if await request.is_disconnected():
                    return
                step = min(0.5, keepalive_s)
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=step)
                except asyncio.TimeoutError:
                    idle_elapsed += step
                    if idle_elapsed >= keepalive_s:
                        idle_elapsed = 0.0
                        yield ": keepalive\n\n"
                    continue
                idle_elapsed = 0.0
                if item is None:
                    return
                rpc_id = item.get("rpc_id")
                if isinstance(rpc_id, str) and not rpc.is_pending_rpc(rpc_id):
                    continue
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


@ingress_router.post("/api/v1/federation/spokes/{spoke_id}/rpc/{rpc_id}")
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
