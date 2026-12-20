"""Authenticated local API for narrow remote Bridge carrier operations."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from ssh_manager import (
    CarrierBackpressure,
    CarrierRemoteError,
    CarrierUnavailable,
    Envelope,
    EnvelopeType,
)

from ..remote_errors import RemoteBridgeError
from ..remote_operations import (
    RemoteOperationService,
    validate_caller_id,
)
from .event_pages import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from .remote_acp import router as _remote_acp_router
from ..live_peer_address import (
    bind_local_reply_to,
    peer_operation_timeout,
    settle_reply_to_decision,
)
from ..remote_observation import parse_request
from ..remote_native_prompt import NativePromptBody, parse_request as parse_prompt_request
from ..remote_live_prompt import ExactLivePromptBody, parse_request as parse_live_prompt_request
from ..result_snapshot import (
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_TEXT_CHARS,
    MAX_MAX_ITEMS,
    MAX_MAX_TEXT_CHARS,
)

log = logging.getLogger("agent-bridge")
router = APIRouter(prefix="/api/v1/remote", tags=["remote"])


class RemoteCursorAckRequest(BaseModel):
    caller_id: str = Field(min_length=1, max_length=128)
    last_id: int = Field(ge=0)
    continuity_id: str | None = Field(
        default=None, min_length=1, max_length=128
    )


class RemoteEventMultiplexSubscription(BaseModel):
    host: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=256)
    caller_id: str = Field(min_length=1, max_length=128)
    after: int | None = Field(default=None, ge=0)
    continuity_id: str | None = Field(
        default=None, min_length=1, max_length=128
    )


class RemoteEventMultiplexRequest(BaseModel):
    subscriptions: list[RemoteEventMultiplexSubscription] = Field(
        min_length=1, max_length=256
    )


class RemoteSessionCreateRequest(BaseModel):
    agent: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=1_048_576)
    caller_id: str = Field(min_length=1, max_length=128)
    timeout: float = Field(default=120.0, ge=1.0, le=600.0)
    # Extra copilot CLI args for THIS session (e.g. a --agent <charter> overlay)
    # -- mirrors StartSessionRequest.copilot_args (see there for full semantics).
    copilot_args: list[str] | None = None


class RemoteSessionStopRequest(BaseModel):
    force: bool = False
    reap_host: bool = False
    timeout: float = Field(default=20.0, ge=1.0, le=120.0)


class RemoteSessionEndRequest(BaseModel):
    force: bool = False
    if_idle: bool = False
    timeout: float = Field(default=20.0, ge=1.0, le=120.0)


class RemoteLiveMessageRequest(BaseModel):
    qualified_peer: bool = False
    sender: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=1_048_576)
    kind: str = Field(default="prompt")
    # "steer" (not "queue"): a cross-machine relay send is an agent-to-agent
    # message, where queueing behind the receiver's current turn can stall
    # for a long time. Pass delivery="queue" explicitly to opt back in.
    delivery: str = Field(default="steer")
    expected_session_id: str | None = Field(
        default=None, min_length=1, max_length=256
    )
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)
    timeout: float = Field(default=20.0, ge=1.0, le=615.0)
    reply_to: str | None = Field(default=None, min_length=1, max_length=256)
    reply_to_auto: bool = False
    wait: bool = False
    wait_timeout: float = Field(default=120.0, ge=0.0, le=600.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def cover_reply_wait(self) -> RemoteLiveMessageRequest:
        self.timeout = peer_operation_timeout(
            self.timeout, wait=self.wait, wait_timeout=self.wait_timeout,
        )
        return self


def _service(request: Request) -> RemoteOperationService:
    if not getattr(request.app.state, "ready", True):
        raise HTTPException(
            status_code=503,
            detail="agent-bridge is initializing; retry shortly",
        )
    service = getattr(request.app.state, "remote_operations", None)
    if service is None:
        service = RemoteOperationService(request.app.state.resolver)
    return service


def _raise(error: RemoteBridgeError) -> NoReturn:
    raise HTTPException(status_code=error.status, detail=error.public_detail())


def _control(error: RemoteBridgeError) -> str:
    payload = {
        "action": "full_reconcile",
        **error.public_detail(),
    }
    return (
        "event: bridge_control\n"
        f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
    )


def _multiplex_control(
    error: RemoteBridgeError,
    subscription: RemoteEventMultiplexSubscription | None = None,
) -> str:
    payload = {
        "action": "full_reconcile",
        **error.public_detail(),
    }
    if subscription is not None:
        payload.update(
            {
                "host": subscription.host,
                "session_id": subscription.session_id,
                "caller_id": subscription.caller_id,
            }
        )
    return (
        "event: bridge_control\n"
        f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
    )


def _control_response(error: RemoteBridgeError) -> StreamingResponse:
    async def stream() -> AsyncIterator[str]:
        yield _control(error)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _multiplex_control_response(
    error: RemoteBridgeError,
    subscription: RemoteEventMultiplexSubscription,
) -> StreamingResponse:
    async def stream() -> AsyncIterator[str]:
        yield _multiplex_control(error, subscription)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{host}/sessions/{session_id}/status")
async def remote_session_status(
    host: str,
    session_id: str,
    request: Request,
    caller_id: str | None = Query(default=None, min_length=1, max_length=128),
) -> dict[str, Any]:
    try:
        service = _service(request)
        if caller_id is None:
            return await service.session_status_readonly(host, session_id)
        return await service.session_status(
            host, session_id, validate_caller_id(caller_id)
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.get("/{host}/live-sessions/{session_id:path}")
async def remote_live_session(
    host: str, session_id: str, request: Request, qualified_peer: bool = False,
) -> dict[str, Any]:
    try:
        return await _service(request).resolve_live_session(
            host, session_id, **({"qualified_peer": True} if qualified_peer else {}),
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.get("/{host}/sessions/{session_id}/result")
async def remote_result_snapshot(
    host: str,
    session_id: str,
    request: Request,
    native_session_id: str = Query(min_length=1, max_length=256),
    represented: bool = Query(),
    position: str | None = Query(default=None, max_length=2048),
    max_items: int = Query(default=DEFAULT_MAX_ITEMS, ge=1, le=MAX_MAX_ITEMS),
    max_text_chars: int = Query(
        default=DEFAULT_MAX_TEXT_CHARS, ge=256, le=MAX_MAX_TEXT_CHARS,
    ),
) -> dict[str, Any]:
    try:
        selected = parse_request({
            "session_id": session_id,
            "native_session_id": native_session_id,
            "represented": represented,
            "position": position,
            "max_items": max_items,
            "max_text_chars": max_text_chars,
        })
        return await _service(request).result_snapshot(host, **selected.model_dump())
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/native-prompt")
async def remote_native_prompt(
    host: str, session_id: str, body: NativePromptBody, request: Request,
) -> dict[str, Any]:
    try:
        selected = parse_prompt_request({"session_id": session_id, **body.model_dump()})
        result = await _service(request).submit_native_prompt(host, **selected.model_dump())
        return {**result, "host": host}
    except RemoteBridgeError as exc:
        _raise(RemoteBridgeError(
            exc.status, exc.code, str(exc),
            details={
                **exc.details, "host": host, "session_id": session_id,
                "native_session_id": body.native_session_id,
                "invocation_key": body.invocation_key,
            },
        ))


@router.post("/{host}/live-sessions/{session_id}/exact-prompt")
async def remote_exact_live_prompt(
    host: str, session_id: str, body: ExactLivePromptBody, request: Request,
) -> dict[str, Any]:
    try:
        selected = parse_live_prompt_request({"session_id": session_id, **body.model_dump()})
        result = await _service(request).submit_exact_live_prompt(host, **selected.model_dump())
        return {**result, "host": host}
    except RemoteBridgeError as exc:
        _raise(RemoteBridgeError(
            exc.status, exc.code, str(exc),
            details={
                **exc.details, "host": host, "session_id": session_id,
                "sender": body.sender, "invocation_key": body.invocation_key,
            },
        ))


@router.post("/{host}/sessions")
async def remote_create_session(
    host: str,
    body: RemoteSessionCreateRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await _service(request).create_session(
            host,
            agent=body.agent,
            prompt=body.prompt,
            caller_id=body.caller_id,
            timeout=body.timeout,
            copilot_args=body.copilot_args,
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/stop", status_code=204)
async def remote_stop_session(
    host: str,
    session_id: str,
    body: RemoteSessionStopRequest,
    request: Request,
) -> None:
    try:
        await _service(request).stop_session(
            host,
            session_id,
            force=body.force,
            reap_host=body.reap_host,
            timeout=body.timeout,
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/end", status_code=204)
async def remote_end_session(
    host: str,
    session_id: str,
    body: RemoteSessionEndRequest,
    request: Request,
) -> None:
    try:
        await _service(request).end_session(
            host,
            session_id,
            force=body.force,
            if_idle=body.if_idle,
            timeout=body.timeout,
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/live-sessions/{target:path}/messages")
async def remote_send_live_message(
    host: str,
    target: str,
    body: RemoteLiveMessageRequest,
    request: Request,
) -> dict[str, Any]:
    service = _service(request)
    try:
        verified_reply_to, omitted_reason, reply_to_origin_token = await asyncio.to_thread(
            bind_local_reply_to,
            request.app.state,
            body.reply_to,
            now=time.time(),
            host=host,
            target=target,
            idempotency_key=body.idempotency_key,
            reply_to_auto=body.reply_to_auto,
        )
    except RemoteBridgeError as exc:
        _raise(exc)
    if omitted_reason is not None:
        log.warning(
            "Omitting unverified local reply_to %s on remote send to %s (%s)",
            body.reply_to,
            host,
            omitted_reason,
        )
    try:
        result = await service.send_live_message(
            host,
            target,
            sender=body.sender,
            message=body.message,
            kind=body.kind,
            delivery=body.delivery,
            expected_session_id=body.expected_session_id,
            idempotency_key=body.idempotency_key,
            timeout=body.timeout,
            reply_to=verified_reply_to,
            wait=body.wait,
            wait_timeout=body.wait_timeout,
            **({"qualified_peer": True} if body.qualified_peer else {}),
        )
    except RemoteBridgeError as exc:
        if body.idempotency_key and reply_to_origin_token:
            await asyncio.to_thread(
                settle_reply_to_decision,
                request.app.state,
                host=host,
                target=target,
                idempotency_key=body.idempotency_key,
                origin_token=reply_to_origin_token,
                admitted_or_uncertain=exc.status not in {400, 404, 422},
            )
        _raise(exc)
    if body.idempotency_key and reply_to_origin_token:
        await asyncio.to_thread(
            settle_reply_to_decision,
            request.app.state,
            host=host,
            target=target,
            idempotency_key=body.idempotency_key,
            origin_token=reply_to_origin_token,
            admitted_or_uncertain=True,
        )
    if omitted_reason is not None or verified_reply_to != body.reply_to:
        return {
            **result,
            "reply_to": verified_reply_to,
            **({"reply_to_omitted_reason": omitted_reason} if omitted_reason is not None else {}),
        }
    return result


@router.get("/{host}/sessions/{session_id}/events")
async def remote_session_events(
    host: str,
    session_id: str,
    request: Request,
    caller_id: str | None = Query(default=None, min_length=1, max_length=128),
    after: int | None = Query(default=None, ge=0),
    continuity_id: str | None = Query(
        default=None, min_length=1, max_length=128
    ),
    before: int | None = Query(default=None, ge=1),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> Any:
    if before is not None and after is not None:
        raise HTTPException(status_code=422, detail="before cannot be combined with after")
    if before is not None:
        try:
            return await _service(request).events_before_page(
                host, session_id, before=before, limit=limit, continuity_id=continuity_id
            )
        except RemoteBridgeError as exc:
            _raise(exc)
    try:
        service = _service(request)
        if caller_id is None:
            subscription = await service.subscribe_readonly_events(
                host, session_id, after=after, continuity_id=continuity_id
            )
        else:
            subscription = await service.subscribe_events(
                host,
                session_id,
                caller_id=validate_caller_id(caller_id),
                after=after,
                continuity_id=continuity_id,
            )
    except CarrierBackpressure as exc:
        return _control_response(
            RemoteBridgeError(
                429,
                "consumer_backpressure",
                str(exc),
                details={"reason": "local event queue overflow"},
            )
        )
    except RemoteBridgeError as exc:
        _raise(exc)

    server = getattr(request.app.state, "uvicorn_server", None)

    async def closing() -> bool:
        if server is not None and getattr(server, "should_exit", False):
            return True
        is_disconnected = getattr(request, "is_disconnected", None)
        if is_disconnected is not None:
            try:
                return bool(await is_disconnected())
            except Exception:
                return False
        return False

    async def stream() -> AsyncIterator[str]:
        get_task: asyncio.Task[Envelope] | None = None
        try:
            while True:
                if await closing():
                    return
                get_task = asyncio.create_task(subscription.get())
                while True:
                    done, _pending = await asyncio.wait(
                        {get_task}, timeout=0.5
                    )
                    if done:
                        break
                    if await closing():
                        get_task.cancel()
                        with contextlib.suppress(BaseException):
                            await get_task
                        return
                envelope = get_task.result()
                get_task = None
                if envelope.type is not EnvelopeType.EVENT:
                    continue
                payload = envelope.payload
                kind = payload.get("kind")
                if kind == "heartbeat":
                    yield ": heartbeat\n\n"
                    continue
                if kind == "tool_progress":
                    data = json.dumps(
                        payload.get("data") or {},
                        separators=(",", ":"),
                    )
                    yield f": tool_progress {data}\n\n"
                    continue
                if kind == "session_status":
                    data = json.dumps(
                        {"data": payload.get("data") or {}},
                        separators=(",", ":"),
                    )
                    yield f"event: session_status\ndata: {data}\n\n"
                    return
                if kind != "event":
                    continue
                event_id = int(payload["id"])
                event_name = str(payload["event"])
                event_continuity = payload.get("continuity_id")
                if isinstance(event_continuity, str):
                    subscription.continuity_id = event_continuity
                event_payload = {
                    "event": event_name,
                    "data": payload.get("data") or {},
                    "timestamp": payload.get("timestamp"),
                    "continuity_id": subscription.continuity_id,
                }
                yield (
                    f"id: {event_id}\n"
                    f"event: {event_name}\n"
                    f"data: {json.dumps(event_payload, separators=(',', ':'))}\n\n"
                )
        except CarrierRemoteError as exc:
            yield _control(RemoteBridgeError.from_carrier(exc))
        except CarrierBackpressure as exc:
            yield _control(
                RemoteBridgeError(
                    429,
                    "consumer_backpressure",
                    str(exc),
                    details={"reason": "local event queue overflow"},
                )
            )
        except CarrierUnavailable as exc:
            yield _control(
                RemoteBridgeError(
                    503,
                    "carrier_unavailable",
                    str(exc),
                    reconnectable=exc.reconnectable,
                )
            )
        finally:
            if get_task is not None and not get_task.done():
                get_task.cancel()
                with contextlib.suppress(BaseException):
                    await get_task
            await subscription.close()

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    if caller_id is not None:
        headers["X-Agent-Bridge-Cursor"] = str(subscription.last_acked_id)
    if subscription.continuity_id:
        headers["X-Agent-Bridge-Continuity"] = subscription.continuity_id
    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers=headers,
    )


@router.post("/events")
async def multiplex_remote_session_events(
    body: RemoteEventMultiplexRequest,
    request: Request,
) -> StreamingResponse:
    """Multiplex exact remote session subscriptions over one local SSE stream."""
    service = _service(request)
    requested = body.subscriptions
    identities = {
        (item.host, item.session_id, item.caller_id) for item in requested
    }
    if len(identities) != len(requested):
        raise HTTPException(
            status_code=422,
            detail="remote event subscriptions must be unique",
        )
    subscriptions: list[tuple[RemoteEventMultiplexSubscription, Any]] = []
    try:
        for item in requested:
            subscription = await service.subscribe_events(
                item.host,
                item.session_id,
                caller_id=validate_caller_id(item.caller_id),
                after=item.after,
                continuity_id=item.continuity_id,
            )
            subscriptions.append((item, subscription))
    except CarrierBackpressure as exc:
        for _item, subscription in subscriptions:
            await subscription.close()
        return _multiplex_control_response(
            RemoteBridgeError(
                429,
                "consumer_backpressure",
                str(exc),
                details={"reason": "local event queue overflow"},
            ),
            item,
        )
    except RemoteBridgeError as exc:
        for _item, subscription in subscriptions:
            await subscription.close()
        return _multiplex_control_response(exc, item)

    server = getattr(request.app.state, "uvicorn_server", None)

    async def closing() -> bool:
        if server is not None and getattr(server, "should_exit", False):
            return True
        is_disconnected = getattr(request, "is_disconnected", None)
        if is_disconnected is None:
            return False
        try:
            return bool(await is_disconnected())
        except Exception:
            return False

    async def stream() -> AsyncIterator[str]:
        tasks: dict[asyncio.Task[Any], tuple[RemoteEventMultiplexSubscription, Any]] = {}
        try:
            for item, subscription in subscriptions:
                tasks[asyncio.create_task(subscription.get())] = (
                    item,
                    subscription,
                )
            while tasks:
                if await closing():
                    return
                done, _pending = await asyncio.wait(
                    set(tasks), timeout=0.5, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    item, subscription = tasks.pop(task)
                    try:
                        envelope = task.result()
                    except CarrierRemoteError as exc:
                        yield _multiplex_control(
                            RemoteBridgeError.from_carrier(exc), item
                        )
                        return
                    except CarrierBackpressure as exc:
                        yield _multiplex_control(
                            RemoteBridgeError(
                                429,
                                "consumer_backpressure",
                                str(exc),
                                details={"reason": "local event queue overflow"},
                            ),
                            item,
                        )
                        return
                    except CarrierUnavailable as exc:
                        yield _multiplex_control(
                            RemoteBridgeError(
                                503,
                                "carrier_unavailable",
                                str(exc),
                                reconnectable=exc.reconnectable,
                            ),
                            item,
                        )
                        return
                    if envelope.type is not EnvelopeType.EVENT:
                        tasks[asyncio.create_task(subscription.get())] = (
                            item,
                            subscription,
                        )
                        continue
                    payload = envelope.payload
                    kind = payload.get("kind")
                    if kind == "heartbeat":
                        yield ": heartbeat\n\n"
                    elif kind == "tool_progress":
                        data = json.dumps(
                            payload.get("data") or {},
                            separators=(",", ":"),
                        )
                        yield f": tool_progress {data}\n\n"
                    elif kind == "event":
                        continuity_id = payload.get("continuity_id")
                        if isinstance(continuity_id, str):
                            subscription.continuity_id = continuity_id
                        event_payload = {
                            "host": item.host,
                            "session_id": item.session_id,
                            "caller_id": item.caller_id,
                            "event_id": int(payload["id"]),
                            "event": str(payload["event"]),
                            "data": payload.get("data") or {},
                            "timestamp": payload.get("timestamp"),
                            "continuity_id": subscription.continuity_id,
                        }
                        yield (
                            "event: bridge_event\n"
                            f"data: {json.dumps(event_payload, separators=(',', ':'))}\n\n"
                        )
                    tasks[asyncio.create_task(subscription.get())] = (
                        item,
                        subscription,
                    )
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task
            for _item, subscription in subscriptions:
                await subscription.close()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{host}/sessions/{session_id}/cursor")
async def remote_session_cursor(
    host: str,
    session_id: str,
    body: RemoteCursorAckRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        caller_id = validate_caller_id(body.caller_id)
        effective = await _service(request).acknowledge(
            host,
            session_id,
            caller_id=caller_id,
            last_id=body.last_id,
            continuity_id=body.continuity_id,
        )
        return {
            "session_id": session_id,
            "caller_id": caller_id,
            "last_acked_id": effective,
            "continuity_id": body.continuity_id,
        }
    except RemoteBridgeError as exc:
        _raise(exc)


router.include_router(_remote_acp_router)
