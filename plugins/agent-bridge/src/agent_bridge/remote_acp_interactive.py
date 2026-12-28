"""Remote ACP interactive session operations over the authenticated SSH carrier.

Read-only operations mirror the local session read routes. Mutating operations
are single, non-retried carrier attempts: a failure after the request was sent
is reported as ``remote_operation_outcome_unknown`` (never retried), because the
far daemon may already have applied it.

``POST /api/v1/remote/{host}/sessions/{id}/turns`` is the direct interactive
turn/queue proxy for ``POST /api/v1/sessions/{id}/turns`` with the same
admission fields (``queue``, ``caller_id``, ``no_resume`` and the
``expected_native_session_id`` identity fence). It is not keyed: callers that
need exactly-once admission use ``POST .../native-prompt`` or
``POST .../live-sessions/{id}/messages`` instead.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import re
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import quote
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ssh_manager import (
    CarrierLease,
    CarrierProtocolError,
    CarrierRemoteError,
    CarrierSubscription,
    CarrierUnavailable,
    Envelope,
    EnvelopeType,
    encode_envelope,
)
from ssh_manager.carrier_protocol import DEFAULT_MAX_FRAME_SIZE

from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining
from .protocol import (
    COOPERATIVE_STOP_PROTOCOL_VERSION,
    CURRENT_ATTENTION_PROTOCOL_VERSION,
    EVENTS_BEFORE_PAGING_PROTOCOL_VERSION,
    NATIVE_BOUND_PROMPT_PROTOCOL_VERSION,
    REMOTE_ACP_PROTOCOL_VERSION,
)
from .remote_errors import RemoteBridgeError
from .remote_operation_versions import request_operation_version
from .routes.event_pages import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT

if TYPE_CHECKING:
    from .client import BridgeClient, SseStream

HTTP_CAPABILITY = "remote_acp_interactive"
MAX_PROMPT_LENGTH = 1_048_576
REMOTE_OP_TIMEOUT = 25.0
MAX_RANGE_CHUNKS = 64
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
    no_resume: bool = False
    expected_native_session_id: str | None = Field(default=None, min_length=1, max_length=256)


class RemoteAskUserBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Request-scoped ACP forms answer with an empty tool_call_id plus request_id.
    tool_call_id: str = Field(default="", max_length=256)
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


def _unknown(operation: str, status: int, message: str) -> RemoteBridgeError:
    return RemoteBridgeError(
        status, "remote_operation_outcome_unknown", message,
        details={"operation": operation, "outcome": "unknown"}, reconnectable=False,
    )


def _frame_limit() -> RemoteBridgeError:
    return RemoteBridgeError(
        413, "carrier_frame_limit_exceeded", "remote response exceeds the carrier frame limit",
        reconnectable=False,
    )


def _error_envelope(err: RemoteBridgeError) -> Envelope:
    return Envelope(
        EnvelopeType.ERROR,
        payload={
            "code": err.code,
            "message": str(err),
            "status": err.status,
            "details": err.details,
            "reconnectable": err.reconnectable,
        },
    )


def _next_sse(stream: SseStream) -> object:
    try:
        return next(stream)
    except StopIteration:
        return _EOF


async def _readonly_event_stream(
    client: BridgeClient, *, session_id: str, after: int | None, continuity_id: str | None
) -> AsyncIterator[Envelope]:
    """Uncontrolled event replay; the open is validated before it is acknowledged."""
    from .client import BridgeClientError, BridgeConnectionError

    cursor_path = f"/api/v1/sessions/{quote(session_id, safe='')}/cursor"
    resume_after = after or 0
    stream: SseStream | None = None
    backoff = 0.25
    # One finally owns the stream, so closing the generator at any yield
    # (including the acknowledgement) releases the far-side subscriber.
    try:
        try:
            open_info: dict[str, Any] | None = await asyncio.to_thread(client._request, "GET", cursor_path)
            expected = (open_info or {}).get("continuity_id")
            if continuity_id is not None and expected != continuity_id:
                yield _error_envelope(
                    RemoteBridgeError(409, "cursor_invalidated", "remote event log continuity changed")
                )
                return
            stream = await asyncio.to_thread(
                client.stream_events, session_id, after=resume_after, controlled=False, continuity_id=expected
            )
        except BridgeClientError as exc:
            yield _error_envelope(_bridge_error(exc))
            return
        except (BridgeConnectionError, OSError) as exc:
            from . import anomaly_telemetry
            anomaly_telemetry.emit("transport", "transport_disconnected", "remote_bridge_unavailable", kind="error", http_status=503, retryable=True)
            yield _error_envelope(
                RemoteBridgeError(503, "remote_bridge_unavailable", str(exc), reconnectable=True)
            )
            return
        yield Envelope(
            EnvelopeType.RESPONSE,
            payload={"accepted": True, "last_acked_id": resume_after, "continuity_id": expected},
        )
        while True:
            try:
                if stream is None:
                    reconnect_info: dict[str, Any] | None = await asyncio.to_thread(
                        client._request, "GET", cursor_path
                    )
                    info = reconnect_info or {}
                    if info.get("continuity_id") != expected:
                        yield _error_envelope(
                            RemoteBridgeError(409, "cursor_invalidated", "remote event log continuity changed")
                        )
                        return
                    head = info.get("head_id")
                    if isinstance(head, int) and resume_after > head:
                        yield _error_envelope(
                            RemoteBridgeError(409, "replay_gap", "remote event log is behind the resume position")
                        )
                        return
                    stream = await asyncio.to_thread(
                        client.stream_events, session_id, after=resume_after, controlled=False,
                        continuity_id=expected,
                    )
                while True:
                    item = await asyncio.to_thread(_next_sse, stream)
                    if item is _EOF:
                        client.refresh_endpoint()
                        break
                    # Only a received frame proves progress; bare reopens keep backing off.
                    backoff = 0.25
                    event = cast(dict[str, Any], item)
                    event_name = str(event.get("event") or "")
                    if event_name == "bridge_control":
                        raw_control = event.get("data")
                        control: dict[str, Any] = raw_control if isinstance(raw_control, dict) else {}
                        yield _error_envelope(RemoteBridgeError(
                            409,
                            str(control.get("code") or "replay_gap"),
                            str(control.get("message") or "remote event continuity was lost"),
                            details=control,
                        ))
                        return
                    if event_name in {"_heartbeat", "tool_progress"}:
                        yield Envelope(
                            EnvelopeType.EVENT,
                            payload={"kind": event_name.removeprefix("_"), "data": event.get("data") or {}},
                        )
                        continue
                    if event_name == "session_status" and not event.get("id"):
                        # The terminal status carries no durable id; forward it and end.
                        yield Envelope(
                            EnvelopeType.EVENT,
                            payload={"kind": "session_status", "data": event.get("data") or {}},
                        )
                        return
                    try:
                        event_id = int(event["id"])
                    except (KeyError, TypeError, ValueError):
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
                        position=event_id,
                    )
                    resume_after = event_id
            except BridgeClientError as exc:
                yield _error_envelope(_bridge_error(exc))
                return
            except (BridgeConnectionError, OSError):
                client.refresh_endpoint()
            if stream is not None:
                await asyncio.to_thread(stream.close)
                stream = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)
    finally:
        if stream is not None:
            await asyncio.to_thread(stream.close)


def _execute_remote_op(
    client_factory: Callable[[], BridgeClient], operation: str, payload: dict[str, Any],
    request_id: str | None = None,
) -> dict[str, Any]:
    """Run one operation; responses are frame-bounded here, off the carrier loop."""
    from .client import BridgeClientError, BridgeConnectionError
    from .client_protocol_floor import protocol_floored_request

    sid = _valid_id(payload.get("session_id"), field="session_id")
    path = f"/api/v1/sessions/{quote(sid, safe='')}"
    attempted = False

    def mark_attempt() -> None:
        nonlocal attempted
        attempted = True

    try:
        with command_deadline(REMOTE_OP_TIMEOUT):
            client = client_factory()
            remaining()

            def send(method: str, suffix: str, floor: int = 1, **kwargs: Any) -> Any:
                """Gate on the far daemon's protocol; mutations are single attempts."""
                if operation in MUTATING_OPERATIONS:
                    kwargs.update(allow_retry=False, _on_request=mark_attempt)
                return protocol_floored_request(client, floor)(method, path + suffix, **kwargs)

            if operation == "session.status.readonly":
                return client._request("GET", f"{path}/status") or {}
            if operation == "session.cursor.read":
                caller = payload.get("caller_id")
                cursor_params: dict[str, Any] | None = (
                    {"caller_id": _valid_id(caller, field="caller_id", maximum=128)}
                    if caller is not None else None
                )
                return client._request("GET", f"{path}/cursor", params=cursor_params) or {}
            if operation == "session.events.page":
                page_params: dict[str, Any] = {
                    "before": _valid_int(payload.get("before"), field="before", minimum=1),
                    "limit": _valid_int(
                        payload.get("limit", DEFAULT_PAGE_LIMIT), field="limit", minimum=1, maximum=MAX_PAGE_LIMIT
                    ),
                }
                cont = payload.get("continuity_id")
                if cont is not None:
                    page_params["continuity_id"] = _valid_id(cont, field="continuity_id", maximum=128)
                return _bound_events(operation, send(
                    "GET", "/events", EVENTS_BEFORE_PAGING_PROTOCOL_VERSION, params=page_params
                ) or {}, request_id)
            if operation == "session.events.range":
                range_params: dict[str, Any] = {
                    "start": _valid_int(payload.get("start", 0), field="start", minimum=0),
                    # The far side stops reading at a page or about one frame of rows.
                    "limit": MAX_PAGE_LIMIT,
                    "max_bytes": DEFAULT_MAX_FRAME_SIZE - 65536,
                }
                end = _valid_int(payload.get("end"), field="end", minimum=0, optional=True)
                if end is not None:
                    range_params["end"] = end
                rng: dict[str, Any] = client._request("GET", f"{path}/events/range", params=range_params) or {}
                if rng.pop("has_more", False) and rng.get("events"):
                    rng.update(truncated=True, next_start=int(rng["events"][-1]["id"]) + 1)
                # Older daemons ignore the bounds; framing still trims their full suffix.
                return _bound_events(operation, rng, request_id)
            if operation == "session.queue.list":
                queue: dict[str, Any] = client._request("GET", f"{path}/queue") or {}
                pending = list(queue.get("pending") or [])
                after_id = _valid_int(payload.get("after_id"), field="after_id", minimum=0, optional=True)
                if after_id is not None:
                    # Continue in the far owner's exact order; ids are unique across queue stores.
                    idx = next((i for i, item in enumerate(pending) if int(item["id"]) == after_id), None)
                    if idx is None:
                        raise RemoteBridgeError(
                            409, "queue_changed", "remote pending queue changed during pagination; retry"
                        )
                    pending = pending[idx + 1:]

                def queue_next(kept: list[Any]) -> dict[str, Any]:
                    return {"truncated": True, "next_after_id": int(kept[-1]["id"])}

                return _bound_prefix({**queue, "pending": pending}, "pending", request_id, queue_next)
            if operation == "session.attention.current":
                return send("GET", "/attention/current", CURRENT_ATTENTION_PROTOCOL_VERSION) or {}
            if operation == "session.turns.submit":
                turn = RemoteTurnBody.model_validate(
                    {k: payload[k] for k in RemoteTurnBody.model_fields if k in payload}
                )
                if turn.caller_id is not None:
                    turn.caller_id = _valid_id(turn.caller_id, field="caller_id", maximum=128)
                floor = 1
                if turn.no_resume:
                    floor = COOPERATIVE_STOP_PROTOCOL_VERSION
                if turn.expected_native_session_id is not None:
                    turn.expected_native_session_id = _valid_id(
                        turn.expected_native_session_id, field="expected_native_session_id"
                    )
                    if turn.queue:
                        raise RemoteBridgeError(409, "invalid_request", "native-bound prompts cannot be queued")
                    floor = NATIVE_BOUND_PROMPT_PROTOCOL_VERSION
                return send("POST", "/turns", floor, body=turn.model_dump(exclude_defaults=True)) or {}
            if operation == "session.interrupt":
                return send("POST", "/interrupt") or {}
            if operation == "session.queue.remove":
                qid = _valid_int(payload.get("queue_id"), field="queue_id", minimum=1)
                send("DELETE", f"/queue/{qid}")
                return {"removed": True}
            if operation == "session.queue.clear":
                send("DELETE", "/queue")
                return {"cleared": True}
            if operation == "session.ask_user":
                ask = RemoteAskUserBody.model_validate(
                    {k: payload[k] for k in RemoteAskUserBody.model_fields if k in payload}
                )
                floor = REMOTE_ACP_PROTOCOL_VERSION if ask.request_id is not None else 1
                return send(
                    "POST", "/ask-user", floor, body=ask.model_dump(exclude_none=True)
                ) or {"status": "answered"}
            if operation == "session.permission":
                perm = RemotePermissionBody.model_validate(
                    {k: payload[k] for k in RemotePermissionBody.model_fields if k in payload}
                )
                return send("POST", "/permission", body=perm.model_dump()) or {"status": "answered"}
            raise RemoteBridgeError(501, "unsupported_operation", f"unknown operation {operation}")
    except ValidationError as exc:
        raise RemoteBridgeError(400, "invalid_request", f"invalid {operation} request") from exc
    except BridgeClientError as exc:
        raise _bridge_error(exc) from exc
    except ReadDeadlineExpired as exc:
        if attempted:
            raise _unknown(operation, 504, "remote operation timed out after send; inspect remote state before retrying") from exc
        raise RemoteBridgeError(
            504, "remote_operation_timeout", "the remote Bridge operation timed out",
            reconnectable=operation in READONLY_OPERATIONS,
        ) from exc
    except (BridgeConnectionError, OSError) as exc:
        if attempted:
            raise _unknown(operation, 503, "remote daemon connection failed after send; inspect remote state before retrying") from exc
        raise RemoteBridgeError(503, "remote_bridge_unavailable", str(exc), reconnectable=True) from exc


def _fits(result: dict[str, Any], request_id: str | None) -> bool:
    try:
        encode_envelope(
            Envelope(EnvelopeType.RESPONSE, payload={"result": result}, request_id=request_id),
            max_frame_size=DEFAULT_MAX_FRAME_SIZE,
        )
    except CarrierProtocolError:
        return False
    return True


def _bound_prefix(
    result: dict[str, Any],
    key: str,
    request_id: str | None,
    marker: Callable[[list[Any]], dict[str, Any]],
    *,
    tail: bool = False,
) -> dict[str, Any]:
    """Keep the longest ``result[key]`` prefix (or tail) that fits one frame, marked by ``marker``."""
    if _fits(result, request_id):
        return result
    items = result.get(key)
    if not isinstance(items, list) or len(items) < 2:
        raise _frame_limit()

    def window(count: int) -> dict[str, Any]:
        kept = items[-count:] if tail else items[:count]
        return {**result, key: kept, **marker(kept)}

    best: dict[str, Any] | None = None
    low, high = 1, len(items) - 1
    while low <= high:
        middle = (low + high) // 2
        candidate = window(middle)
        if _fits(candidate, request_id):
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    if best is None:
        raise _frame_limit()
    return best


def _bound_events(operation: str, result: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    """Keep the newest page tail or the oldest range prefix that fits one frame."""
    if operation == "session.events.page":
        return _bound_prefix(result, "events", request_id, lambda _kept: {"has_more": True}, tail=True)
    return _bound_prefix(result, "events", request_id, lambda kept: {
        "truncated": True, "next_start": int(kept[-1]["id"]) + 1,
    })


async def handle_remote_acp_operation(
    envelope: Envelope,
    operation: str,
    payload: dict[str, Any],
    client_factory: Callable[[], BridgeClient],
) -> Envelope | AsyncIterator[Envelope]:
    if operation == "session.events.readonly":
        sid = _valid_id(payload.get("session_id"), field="session_id")
        after = _valid_int(envelope.position, field="after", minimum=0, optional=True)
        cont = payload.get("continuity_id")
        return _readonly_event_stream(
            client_factory(), session_id=sid, after=after,
            continuity_id=_valid_id(cont, field="continuity_id", maximum=128) if cont is not None else None,
        )
    result = await asyncio.to_thread(
        _execute_remote_op, client_factory, operation, payload, envelope.request_id
    )
    return Envelope(EnvelopeType.RESPONSE, payload={"result": result})


class _RemoteTransport(Protocol):
    _request_timeout: float
    async def _lease(self, host: str) -> CarrierLease: ...
    async def _request(
        self, host: str, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]: ...


async def _reassemble(
    transport: _RemoteTransport, host: str, payload: dict[str, Any], key: str, cursors: dict[str, str]
) -> dict[str, Any]:
    """Follow frame-bounded chunks into the local ``{session_id, key}`` response shape.

    ``cursors`` maps each truncated result's next-position field to its request field.
    """
    items: list[Any] = []
    canonical_session_id = str(payload["session_id"])
    for _ in range(MAX_RANGE_CHUNKS):
        result = dict((await transport._request(host, payload)).get("result") or {})
        canonical_session_id = str(result.get("session_id") or canonical_session_id)
        items.extend(result.get(key) or [])
        nexts = {field: result.get(next_key) for next_key, field in cursors.items()}
        if not result.get("truncated") or any(value is None for value in nexts.values()):
            return {"session_id": canonical_session_id, key: items}
        payload.update(nexts)
    raise RemoteBridgeError(
        413, "carrier_frame_limit_exceeded", "remote response exceeds the reassembly limit",
        reconnectable=False,
    )


async def _carrier_request_once(
    transport: _RemoteTransport,
    host: str,
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Single framed, non-retried carrier RPC for mutating remote ACP actions."""
    operation = str(payload["operation"])
    request_payload = {"version": request_operation_version(payload), **payload}
    request_id = uuid.uuid4().hex
    lease: CarrierLease | None = None
    attempted = False
    try:
        lease = await transport._lease(host)
        encoder = getattr(lease.carrier, "encode_request", None)
        if not callable(encoder):
            raise RemoteBridgeError(
                426, "unsupported_version", "carrier request framing preflight is unavailable",
                reconnectable=False,
            )
        try:
            encoder(request_payload, request_id=request_id)
        except CarrierProtocolError as exc:
            raise RemoteBridgeError(
                413, "carrier_frame_limit_exceeded", "remote request exceeds the carrier frame limit",
                reconnectable=False,
            ) from exc
        attempted = True
        response = await lease.carrier.request(
            request_payload,
            timeout=transport._request_timeout if timeout is None else timeout,
            request_id=request_id,
        )
        return dict(response.payload)
    except CarrierRemoteError as exc:
        raise RemoteBridgeError.from_carrier(exc) from exc
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise _unknown(
            operation, 504, "remote mutating operation timed out after send; inspect remote state before retrying"
        ) from exc
    except (CarrierUnavailable, OSError) as exc:
        if attempted:
            raise _unknown(
                operation, 503, "carrier failed after mutating request was sent; inspect remote state before retrying"
            ) from exc
        raise RemoteBridgeError(
            503, "carrier_unavailable", str(exc), reconnectable=getattr(exc, "reconnectable", False)
        ) from exc
    finally:
        if lease is not None:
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
        """Reassemble frame-bounded chunks into the local range response shape."""
        payload: dict[str, Any] = {
            "operation": "session.events.range",
            "session_id": _valid_id(session_id, field="session_id"),
            "start": _valid_int(start, field="start", minimum=0),
        }
        if end is not None:
            payload["end"] = _valid_int(end, field="end", minimum=0)
        return await _reassemble(self, host, payload, "events", {"next_start": "start"})

    async def subscribe_readonly_events(
        self: _RemoteTransport,
        host: str,
        session_id: str,
        *,
        after: int | None = None,
        continuity_id: str | None = None,
    ) -> Any:
        from .remote_operations import RemoteEventSubscription

        payload: dict[str, Any] = {
            "operation": "session.events.readonly",
            "session_id": _valid_id(session_id, field="session_id"),
        }
        if continuity_id is None:
            # Resolve the fence up front: carrier resubscribes replay this exact payload.
            cursor = await self._request(
                host, {"operation": "session.cursor.read", "session_id": payload["session_id"]}
            )
            resolved = (cursor.get("result") or {}).get("continuity_id")
            continuity_id = resolved if isinstance(resolved, str) and resolved else None
        if continuity_id is not None:
            payload["continuity_id"] = _valid_id(continuity_id, field="continuity_id", maximum=128)
        lease = await self._lease(host)
        subscription: CarrierSubscription | None = None
        ownership_transferred = False
        try:
            # The position advances with each delivered event, so a carrier
            # reconnect resumes after the last event instead of replaying.
            subscription = await lease.carrier.subscribe(
                {"version": request_operation_version(payload), **payload},
                replayable=True,
                progress_timeout=65.0,
                position=_valid_int(after, field="after", minimum=0, optional=True) or 0,
                retain_buffered_on_reconnect=False,
            )
            accepted = await asyncio.wait_for(subscription.get(), timeout=self._request_timeout)
            if accepted.type is not EnvelopeType.RESPONSE:
                raise RemoteBridgeError(502, "invalid_remote_response", "remote event subscription was not acknowledged")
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
            from . import anomaly_telemetry
            anomaly_telemetry.emit("transport", "transport_disconnected", "carrier_unavailable", kind="error", http_status=503, retryable=exc.reconnectable)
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
        no_resume: bool = False,
        expected_native_session_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.turns.submit",
            "session_id": _valid_id(session_id, field="session_id"),
            "prompt": prompt,
            "queue": queue,
            "no_resume": no_resume,
        }
        if caller_id is not None:
            payload["caller_id"] = _valid_id(caller_id, field="caller_id", maximum=128)
        if expected_native_session_id is not None:
            payload["expected_native_session_id"] = _valid_id(
                expected_native_session_id, field="expected_native_session_id"
            )
        res = await _carrier_request_once(self, host, payload)
        return dict(res.get("result") or {})

    async def interrupt_turn(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        res = await _carrier_request_once(
            self, host, {"operation": "session.interrupt", "session_id": _valid_id(session_id, field="session_id")}
        )
        return dict(res.get("result") or {})

    async def list_pending_queue(self: _RemoteTransport, host: str, session_id: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "session.queue.list", "session_id": _valid_id(session_id, field="session_id"),
        }
        return await _reassemble(self, host, payload, "pending", {"next_after_id": "after_id"})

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
