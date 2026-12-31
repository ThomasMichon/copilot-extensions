"""Authenticated local HTTP routes for interactive remote ACP session operations."""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException, Query, Request, Response

from ..remote_acp_interactive import (
    RemoteAskUserBody,
    RemotePermissionBody,
    RemoteTurnBody,
)
from ..remote_errors import RemoteBridgeError
from ..remote_operations import RemoteOperationService, validate_caller_id

router = APIRouter()


def _service(request: Request) -> RemoteOperationService:
    if not getattr(request.app.state, "ready", True):
        raise HTTPException(status_code=503, detail="agent-bridge is initializing; retry shortly")
    service = getattr(request.app.state, "remote_operations", None)
    if service is None:
        service = RemoteOperationService(request.app.state.resolver)
    return service


def _raise(error: RemoteBridgeError) -> NoReturn:
    raise HTTPException(status_code=error.status, detail=error.public_detail())


@router.get("/{host}/sessions/{session_id}/cursor")
async def remote_session_cursor_read(
    host: str,
    session_id: str,
    request: Request,
    caller_id: str | None = Query(default=None, min_length=1, max_length=128),
) -> dict[str, Any]:
    try:
        validated = validate_caller_id(caller_id) if caller_id is not None else None
        return await _service(request).session_cursor(host, session_id, caller_id=validated)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.get("/{host}/sessions/{session_id}/events/range")
async def remote_session_events_range(
    host: str,
    session_id: str,
    request: Request,
    start: int = Query(default=0, ge=0),
    end: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    try:
        return await _service(request).events_range(host, session_id, start=start, end=end)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/turns")
async def remote_submit_turn(
    host: str,
    session_id: str,
    body: RemoteTurnBody,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    try:
        caller = validate_caller_id(body.caller_id) if body.caller_id is not None else None
        result = await _service(request).submit_turn(
            host,
            session_id,
            prompt=body.prompt,
            queue=body.queue,
            caller_id=caller,
            no_resume=body.no_resume,
            expected_native_session_id=body.expected_native_session_id,
        )
        if result.get("queued"):
            response.status_code = 202
        return result
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/interrupt")
async def remote_interrupt_turn(
    host: str, session_id: str, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).interrupt_turn(host, session_id)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.get("/{host}/sessions/{session_id}/queue")
async def remote_list_queue(
    host: str, session_id: str, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).list_pending_queue(host, session_id)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.delete("/{host}/sessions/{session_id}/queue/{queue_id}", status_code=204)
async def remote_remove_queue_item(
    host: str, session_id: str, queue_id: int, request: Request
) -> None:
    try:
        await _service(request).remove_pending_prompt(host, session_id, queue_id)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.delete("/{host}/sessions/{session_id}/queue", status_code=204)
async def remote_clear_queue(
    host: str, session_id: str, request: Request
) -> None:
    try:
        await _service(request).clear_pending_queue(host, session_id)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.get("/{host}/sessions/{session_id}/attention/current")
async def remote_current_attention(
    host: str, session_id: str, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).current_attention(host, session_id)
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/ask-user")
async def remote_answer_ask_user(
    host: str, session_id: str, body: RemoteAskUserBody, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).answer_ask_user(
            host,
            session_id,
            tool_call_id=body.tool_call_id,
            content=body.content,
            action=body.action,
            request_id=body.request_id,
        )
    except RemoteBridgeError as exc:
        _raise(exc)


@router.post("/{host}/sessions/{session_id}/permission")
async def remote_answer_permission(
    host: str, session_id: str, body: RemotePermissionBody, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).answer_permission(
            host, session_id, request_id=body.request_id, option_id=body.option_id
        )
    except RemoteBridgeError as exc:
        _raise(exc)
