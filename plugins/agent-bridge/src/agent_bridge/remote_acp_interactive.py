"""Remote ACP interactive session operations over the authenticated SSH carrier."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import re
import time
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field
from ssh_manager import (
    CarrierLease,
    CarrierRemoteError,
    CarrierSubscription,
    CarrierUnavailable,
    Envelope,
    EnvelopeType,
)

from .remote_errors import RemoteBridgeError

if TYPE_CHECKING:
    from .client import BridgeClient, SseStream

HTTP_CAPABILITY = "remote_acp_interactive"
DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 1000
MAX_PROMPT_LENGTH = 1_048_576
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$")
_EOF = object()

READONLY_OPERATIONS = frozenset(
    {
        "session.status.readonly",
        "session.cursor.read",
        "session.events.page",
        "session.events.range",
        "session.events.readonly",
        "session.queue.list",
        "session.attention.current",
    }
)
MUTATING_OPERATIONS = frozenset(
    {
        "session.turns.submit",
        "session.interrupt",
        "session.queue.remove",
        "session.queue.clear",
        "session.ask_user",
        "session.permission",
    }
)
OPERATIONS = READONLY_OPERATIONS | MUTATING_OPERATIONS


class RemoteTurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_LENGTH)
    queue: bool = False
    caller_id: str | None = Field(default=None, min_length=1, max_length=128)


class RemoteAskUserBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1, max_length=256)
    request_id: str | None = Field(default=None, min_length=1, max_length=256)
    content: dict[str, Any] = Field(default_factory=dict)
    action: str = Field(default="accept", pattern=r"^(accept|decline|cancel)$")


class RemotePermissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=256)
    option_id: str = Field(min_length=1, max_length=256)


def _valid_id(value: Any, *, field: str, maximum: int = 256) -> str:
    if not isinstance(value, str):
        raise RemoteBridgeError(400, "invalid_request", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > maximum or _SAFE_ID.fullmatch(cleaned) is None:
        raise RemoteBridgeError(
            400, "invalid_request", f"{field} must be 1-{maximum} safe ASCII characters"
        )
    return cleaned


def _valid_int(
    value: Any, *, field: str, minimum: int = 0, maximum: int = 2**63 - 1, optional: bool = False
) -> int | None:
    if value is None:
        if optional:
            return None
        raise RemoteBridgeError(400, "invalid_request", f"{field} is required")
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value > maximum:
        raise RemoteBridgeError(400, "invalid_request", f"{field} is out of range")
    return int(value)


def _bridge_error(exc: Any) -> RemoteBridgeError:
    detail = getattr(exc, "detail", str(exc))
    status = getattr(exc, "status", 502)
    if isinstance(detail, dict):
        code = str(detail.get("code") or "remote_bridge_error")
        message = str(detail.get("message") or code)
        extra = {k: v for k, v in detail.items() if k not in {"code", "message"}}
        return RemoteBridgeError(status, code, message, details=extra)
    return RemoteBridgeError(status, "remote_bridge_error", str(detail))


def _next_sse(stream: SseStream) -> object:
    try:
        return next(stream)
    except StopIteration:
        return _EOF


async def _readonly_event_stream(
    client: BridgeClient, *, session_id: str, after: int | None
) -> AsyncIterator[Envelope]:
    from .client import BridgeClientError, BridgeConnectionError

    resume_after = after or 0
    yield Envelope(
        EnvelopeType.RESPONSE,
        payload={"accepted": True, "last_acked_id": resume_after, "continuity_id": None},
    )
    backoff = 0.25
    while True:
        stream: SseStream | None = None
        try:
            stream = await asyncio.to_thread(
                client.stream_events, session_id, after=resume_after, controlled=False
            )
            backoff = 0.25
            while True:
                item = await asyncio.to_thread(_next_sse, stream)
                if item is _EOF:
                    client.refresh_endpoint()
                    break
                event = cast(dict[str, Any], item)
                event_name = str(event.get("event") or "")
                if event_name == "bridge_control":
                    raw_control = event.get("data")
                    control: dict[str, Any] = raw_control if isinstance(raw_control, dict) else {}
                    yield Envelope(
                        EnvelopeType.ERROR,
                        payload={
                            "code": str(control.get("code") or "replay_gap"),
                            "message": str(control.get("message") or "remote event continuity was lost"),
                            "status": 409,
                            "details": control,
                        },
                    )
                    return
                if event_name in {"_heartbeat", "tool_progress"}:
                    yield Envelope(
                        EnvelopeType.EVENT,
                        payload={
                            "kind": event_name.removeprefix("_"),
                            "data": event.get("data") or {},
                        },
                    )
                    continue
                if event_name == "session_status" and not event.get("id"):
                    continue
                raw_id = event.get("id")
                if raw_id is None:
                    continue
                try:
                    event_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                yield Envelope(
                    EnvelopeType.EVENT,
                    payload={
                        "kind": "event",
                        "id": event_id,
                        "event": event_name,
                        "data": event.get("data") or {},
                        "timestamp": event.get("timestamp"),
                        "continuity_id": event.get("continuity_id"),
                    },
                )
                resume_after = event_id
        except BridgeClientError as exc:
            err = _bridge_error(exc)
            yield Envelope(
                EnvelopeType.ERROR,
                payload={
                    "code": err.code,
                    "message": str(err),
                    "status": err.status,
                    "details": err.details,
                    "reconnectable": err.reconnectable,
                },
            )
            return
        except (BridgeConnectionError, OSError):
            client.refresh_endpoint()
        finally:
            if stream is not None:
                await asyncio.to_thread(stream.close)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 5.0)


def _execute_remote_op(
    client_factory: Callable[[], BridgeClient], operation: str, payload: dict[str, Any]
) -> dict[str, Any]:
    from .client import BridgeClientError, BridgeConnectionError

    sid = _valid_id(payload.get("session_id"), field="session_id")
    quoted_sid = quote(sid, safe="")
    try:
        client = client_factory()
        if operation == "session.status.readonly":
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/status") or {}
        if operation == "session.cursor.read":
            caller = payload.get("caller_id")
            cursor_params: dict[str, Any] | None = (
                {"caller_id": _valid_id(caller, field="caller_id", maximum=128)} if caller is not None else None
            )
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/cursor", params=cursor_params) or {}
        if operation == "session.events.page":
            before = _valid_int(payload.get("before"), field="before", minimum=1)
            limit = _valid_int(payload.get("limit", DEFAULT_PAGE_LIMIT), field="limit", minimum=1, maximum=MAX_PAGE_LIMIT)
            page_params: dict[str, Any] = {"before": before, "limit": limit}
            cont = payload.get("continuity_id")
            if cont is not None:
                page_params["continuity_id"] = _valid_id(cont, field="continuity_id", maximum=128)
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/events", params=page_params) or {}
        if operation == "session.events.range":
            start = _valid_int(payload.get("start", 0), field="start", minimum=0)
            end = _valid_int(payload.get("end"), field="end", minimum=0, optional=True)
            range_params: dict[str, Any] = {"start": start}
            if end is not None:
                range_params["end"] = end
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/events/range", params=range_params) or {}
        if operation == "session.turns.submit":
            prompt = payload.get("prompt")
            if not isinstance(prompt, str) or not prompt or len(prompt) > MAX_PROMPT_LENGTH:
                raise RemoteBridgeError(400, "invalid_request", "invalid prompt")
            queue_flag = payload.get("queue", False)
            if not isinstance(queue_flag, bool):
                raise RemoteBridgeError(400, "invalid_request", "queue must be a boolean")
            body: dict[str, Any] = {"prompt": prompt, "queue": queue_flag}
            caller = payload.get("caller_id")
            if caller is not None:
                body["caller_id"] = _valid_id(caller, field="caller_id", maximum=128)
            return client._request(
                "POST", f"/api/v1/sessions/{quoted_sid}/turns", body=body, allow_retry=False
            ) or {}
        if operation == "session.interrupt":
            return client._request(
                "POST", f"/api/v1/sessions/{quoted_sid}/interrupt", allow_retry=False
            ) or {}
        if operation == "session.queue.list":
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/queue") or {}
        if operation == "session.queue.remove":
            qid = _valid_int(payload.get("queue_id"), field="queue_id", minimum=1)
            client._request(
                "DELETE", f"/api/v1/sessions/{quoted_sid}/queue/{qid}", allow_retry=False
            )
            return {"removed": True}
        if operation == "session.queue.clear":
            client._request("DELETE", f"/api/v1/sessions/{quoted_sid}/queue", allow_retry=False)
            return {"cleared": True}
        if operation == "session.attention.current":
            return client._request("GET", f"/api/v1/sessions/{quoted_sid}/attention/current") or {}
        if operation == "session.ask_user":
            ask_req = RemoteAskUserBody.model_validate(
                {k: payload[k] for k in ("tool_call_id", "request_id", "content", "action") if k in payload}
            )
            return client._request(
                "POST", f"/api/v1/sessions/{quoted_sid}/ask-user",
                body=ask_req.model_dump(exclude_none=True), allow_retry=False,
            ) or {"status": "answered"}
        if operation == "session.permission":
            perm_req = RemotePermissionBody.model_validate(
                {k: payload[k] for k in ("request_id", "option_id") if k in payload}
            )
            return client._request(
                "POST", f"/api/v1/sessions/{quoted_sid}/permission",
                body=perm_req.model_dump(), allow_retry=False,
            ) or {"status": "answered"}
        raise RemoteBridgeError(501, "unsupported_operation", f"unknown operation {operation}")
    except BridgeClientError as exc:
        raise _bridge_error(exc) from exc
    except BridgeConnectionError as exc:
        raise RemoteBridgeError(503, "remote_bridge_unavailable", str(exc), reconnectable=True) from exc


async def handle_remote_acp_operation(
    envelope: Envelope,
    operation: str,
    payload: dict[str, Any],
    client_factory: Callable[[], BridgeClient],
) -> Envelope | AsyncIterator[Envelope]:
    if operation == "session.events.readonly":
        sid = _valid_id(payload.get("session_id"), field="session_id")
        after = _valid_int(envelope.position, field="after", minimum=0, optional=True)
        return _readonly_event_stream(client_factory(), session_id=sid, after=after)
    result = await asyncio.to_thread(_execute_remote_op, client_factory, operation, payload)
    return Envelope(EnvelopeType.RESPONSE, payload={"result": result})


class _RemoteTransport(Protocol):
    _request_timeout: float
    async def _lease(self, host: str) -> CarrierLease: ...
    async def _request(
        self, host: str, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]: ...


async def _carrier_request_once(
    transport: _RemoteTransport,
    host: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Single non-retried carrier RPC for mutating remote ACP actions."""
    lease = await transport._lease(host)
    effective_timeout = transport._request_timeout if timeout is None else timeout
    deadline = time.monotonic() + effective_timeout
    try:
        response = await lease.carrier.request(
            {"version": 2, **payload}, timeout=max(0.1, deadline - time.monotonic())
        )
        return dict(response.payload)
    except CarrierRemoteError as exc:
        raise RemoteBridgeError.from_carrier(exc) from exc
    except CarrierUnavailable as exc:
        raise RemoteBridgeError(
            503, "carrier_unavailable", str(exc), reconnectable=exc.reconnectable
        ) from exc
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise RemoteBridgeError(
            504, "remote_operation_timeout", "the remote Bridge operation timed out", reconnectable=True
        ) from exc
    finally:
        await lease.release()


class RemoteAcpInteractiveMixin:
    async def session_status_readonly(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        res = await self._request(host, {"operation": "session.status.readonly", "session_id": _valid_id(session_id, field="session_id")})
        return dict(res.get("result") or {})

    async def session_cursor(
        self: _RemoteTransport, host: str, session_id: str, *, caller_id: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"operation": "session.cursor.read", "session_id": _valid_id(session_id, field="session_id")}
        if caller_id is not None:
            payload["caller_id"] = _valid_id(caller_id, field="caller_id", maximum=128)
        res = await self._request(host, payload)
        return dict(res.get("result") or {})

    async def events_before_page(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        before: int,
        limit: int = DEFAULT_PAGE_LIMIT,
        continuity_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.events.page",
            "session_id": _valid_id(session_id, field="session_id"),
            "before": _valid_int(before, field="before", minimum=1),
            "limit": _valid_int(limit, field="limit", minimum=1, maximum=MAX_PAGE_LIMIT),
        }
        if continuity_id is not None:
            payload["continuity_id"] = _valid_id(continuity_id, field="continuity_id", maximum=128)
        res = await self._request(host, payload)
        return dict(res.get("result") or {})

    async def events_range(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        start: int = 0,
        end: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.events.range",
            "session_id": _valid_id(session_id, field="session_id"),
            "start": _valid_int(start, field="start", minimum=0),
        }
        if end is not None:
            payload["end"] = _valid_int(end, field="end", minimum=0)
        res = await self._request(host, payload)
        return dict(res.get("result") or {})

    async def subscribe_readonly_events(
        self: _RemoteTransport, host: str, session_id: str, *, after: int | None = None
    ) -> Any:
        from .remote_operations import RemoteEventSubscription

        lease = await self._lease(host)
        subscription: CarrierSubscription | None = None
        ownership_transferred = False
        try:
            subscription = await lease.carrier.subscribe(
                {
                    "version": 2,
                    "operation": "session.events.readonly",
                    "session_id": _valid_id(session_id, field="session_id"),
                },
                replayable=True,
                progress_timeout=45.0,
                position=_valid_int(after, field="after", minimum=0, optional=True),
                retain_buffered_on_reconnect=False,
            )
            accepted = await asyncio.wait_for(subscription.get(), timeout=self._request_timeout)
            if accepted.type is not EnvelopeType.RESPONSE:
                raise RemoteBridgeError(502, "invalid_remote_response", "remote event subscription was not acknowledged")
            subscription.position = None
            result = RemoteEventSubscription(
                lease=lease,
                subscription=subscription,
                last_acked_id=int(accepted.payload.get("last_acked_id") or 0),
                continuity_id=accepted.payload.get("continuity_id"),
            )
            ownership_transferred = True
            return result
        except CarrierRemoteError as exc:
            raise RemoteBridgeError.from_carrier(exc) from exc
        except CarrierUnavailable as exc:
            raise RemoteBridgeError(503, "carrier_unavailable", str(exc), reconnectable=exc.reconnectable) from exc
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise RemoteBridgeError(504, "remote_operation_timeout", "the remote event subscription timed out", reconnectable=True) from exc
        finally:
            if not ownership_transferred:
                try:
                    if subscription is not None:
                        await subscription.close()
                finally:
                    await lease.release()

    async def submit_turn(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        prompt: str,
        queue: bool = False,
        caller_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.turns.submit",
            "session_id": _valid_id(session_id, field="session_id"),
            "prompt": prompt,
            "queue": queue,
        }
        if caller_id is not None:
            payload["caller_id"] = _valid_id(caller_id, field="caller_id", maximum=128)
        res = await _carrier_request_once(self, host, payload)
        return dict(res.get("result") or {})

    async def interrupt_turn(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        res = await _carrier_request_once(
            self, host, {"operation": "session.interrupt", "session_id": _valid_id(session_id, field="session_id")}
        )
        return dict(res.get("result") or {})

    async def list_pending_queue(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        res = await self._request(
            host, {"operation": "session.queue.list", "session_id": _valid_id(session_id, field="session_id")}
        )
        return dict(res.get("result") or {})

    async def remove_pending_prompt(self: _RemoteTransport, host: str, session_id: str, queue_id: int) -> None:
        await _carrier_request_once(
            self,
            host,
            {
                "operation": "session.queue.remove",
                "session_id": _valid_id(session_id, field="session_id"),
                "queue_id": _valid_int(queue_id, field="queue_id", minimum=1),
            },
        )

    async def clear_pending_queue(self: _RemoteTransport, host: str, session_id: str) -> None:
        await _carrier_request_once(
            self, host, {"operation": "session.queue.clear", "session_id": _valid_id(session_id, field="session_id")}
        )

    async def current_attention(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        res = await self._request(
            host, {"operation": "session.attention.current", "session_id": _valid_id(session_id, field="session_id")}
        )
        return dict(res.get("result") or {})

    async def answer_ask_user(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        tool_call_id: str,
        content: dict[str, Any],
        action: str = "accept",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.ask_user",
            "session_id": _valid_id(session_id, field="session_id"),
            "tool_call_id": tool_call_id,
            "content": content,
            "action": action,
        }
        if request_id is not None:
            payload["request_id"] = request_id
        res = await _carrier_request_once(self, host, payload)
        return dict(res.get("result") or {})

    async def answer_permission(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        request_id: str,
        option_id: str,
    ) -> dict[str, Any]:
        res = await _carrier_request_once(
            self,
            host,
            {
                "operation": "session.permission",
                "session_id": _valid_id(session_id, field="session_id"),
                "request_id": request_id,
                "option_id": option_id,
            },
        )
        return dict(res.get("result") or {})
