"""Opt-in authenticated bidirectional WebSocket tunneling over the Gateway service channel.

WebSockets require an explicit ``websocket`` route capability in the Gateway
manifest and explicit ``caller-context-ws-v1`` profile negotiation on the
service channel. HTTP admission budgets, non-WebSocket routes, and legacy
connectors remain completely unaffected.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aiohttp import WSMsgType, web

from .gateway_service_channel import (
    REQUEST_HEADERS,
    ServerSocket,
    TransportError,
    check,
    close_socket,
    headers,
    shape,
    target,
)
from .gateway_service_context import ServicePolicyError
from .gateway_service_handler import CallerContext, RequestLifetime
from .gateway_service_policy import CallerGrant
from .gateway_service_ws_framing import (
    CHANNEL_WEBSOCKETS,
    GLOBAL_WEBSOCKETS,
    MAX_WS_OPENING,
    WS_CLOSE_DRAIN_TIMEOUT,
    WS_GLOBAL_REASSEMBLY_BYTES,
    WS_HANDLER_PROFILE,
    WS_MESSAGE_BYTES,
    WS_OPEN_TIMEOUT,
    WS_REASON_BYTES,
    WS_REJECTION_CODES,
    WS_STALL_TIMEOUT,
    WS_WINDOW,
    ChannelWriter,
    OrderlyClose,
    ReassemblyBudget,
    ReassemblyBuffer,
    WindowFlow,
    is_orderly_ws_close_code,
    is_ws_upgrade_candidate,
    sanitize_ws_reason,
    send_chunked_ws_message,
    valid_ws_close_code,
)

__all__ = [
    "CHANNEL_WEBSOCKETS",
    "GLOBAL_WEBSOCKETS",
    "MAX_WS_OPENING",
    "WS_CLOSE_DRAIN_TIMEOUT",
    "WS_GLOBAL_REASSEMBLY_BYTES",
    "WS_HANDLER_PROFILE",
    "WS_MESSAGE_BYTES",
    "WS_OPEN_TIMEOUT",
    "WS_REASON_BYTES",
    "WS_REJECTION_CODES",
    "WS_STALL_TIMEOUT",
    "WS_WINDOW",
    "ChannelWriter",
    "OrderlyClose",
    "PendingWebSocket",
    "ReassemblyBudget",
    "ReassemblyBuffer",
    "WebSocketSession",
    "WindowFlow",
    "checkpoint_ws",
    "handle_server_ws_frame",
    "is_orderly_ws_close_code",
    "is_ws_upgrade_candidate",
    "public_websocket",
    "run_ws_handler",
    "sanitize_ws_reason",
    "send_chunked_ws_message",
    "valid_ws_close_code",
]

if TYPE_CHECKING:
    from .gateway_service_channel import Channel
    from .gateway_service_server import ServiceRuntime

LOG = logging.getLogger(__name__)
_EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()


# -- Server-side WebSocket tunnel state & handler -----------------------------


@dataclass(eq=False)
class PendingWebSocket:
    caller: CallerGrant
    path: str
    target_uri: str
    budget: ReassemblyBudget
    id: str = field(default_factory=lambda: secrets.token_hex(24))
    open_result: asyncio.Future[dict[str, Any] | TransportError] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future(),
    )
    inbox: asyncio.Queue[dict[str, Any] | TransportError | OrderlyClose | None] = field(
        default_factory=lambda: asyncio.Queue(WS_WINDOW + 16),
    )
    outbound: WindowFlow = field(default_factory=WindowFlow)
    reassembly: ReassemblyBuffer = field(init=False)
    prepared: bool = False
    closed: bool = False
    close_sent: bool = False
    close_code: int = 1000
    close_reason: str = ""
    pending_orderly_close: OrderlyClose | None = None
    client_ws: ServerSocket | None = None

    def __post_init__(self) -> None:
        self.reassembly = ReassemblyBuffer(self.budget)

    def deliver_open(self, result: dict[str, Any] | TransportError) -> None:
        if not self.open_result.done():
            self.open_result.set_result(result)

    def enqueue_frame(self, item: dict[str, Any] | TransportError | OrderlyClose | None) -> None:
        if self.closed and item is not None:
            return
        try:
            self.inbox.put_nowait(item)
        except asyncio.QueueFull:
            self.fail(1008, "ws-window-overflow")

    def enqueue_orderly_close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed or self.pending_orderly_close is not None:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        if not self.open_result.done():
            self.fail(safe_code, safe_reason)
            return
        orderly = OrderlyClose(safe_code, safe_reason)
        self.pending_orderly_close = orderly
        try:
            self.inbox.put_nowait(orderly)
        except asyncio.QueueFull:
            # Never drop preceding queued data; _s2c checks pending_orderly_close when inbox empties.
            return

    def fail(self, code: int = 1011, reason: str = "channel-disconnected") -> None:
        if self.closed:
            return
        self.closed = True
        self.close_code = valid_ws_close_code(code)
        self.close_reason = sanitize_ws_reason(reason)
        self.outbound.close()
        self.reassembly.clear()
        self.deliver_open(TransportError(reason or "channel-disconnected", 503))
        while not self.inbox.empty():
            try:
                self.inbox.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.inbox.put_nowait(None)


def handle_server_ws_frame(channel: Channel, value: dict[str, Any]) -> bool:
    """Nonblocking dispatch for connector -> Gateway WS frames. Returns True if handled."""
    kind = value.get("type")
    if kind not in ("ws_opened", "ws_reject", "ws_data", "ws_ack", "ws_close"):
        return False
    check(channel.websocket, "unsupported-ws-frame")
    correlation = value.get("id")
    check(isinstance(correlation, str) and len(correlation) == 48, "invalid-ws-id")
    assert isinstance(correlation, str)
    tunnel = channel.websockets.get(correlation)
    if tunnel is None:
        check(correlation in channel.retired_ws, "unknown-ws-correlation")
        return True
    if kind == "ws_opened":
        shape(value, {"type", "id"})
        tunnel.deliver_open(value)
    elif kind == "ws_reject":
        shape(value, {"type", "id", "status", "code"})
        status = value["status"]
        code = value["code"]
        check(type(status) is int and 400 <= status <= 599, "invalid-ws-reject")
        check(isinstance(code, str) and code in WS_REJECTION_CODES, "invalid-ws-reject")
        tunnel.deliver_open(TransportError(code, status))
    elif kind == "ws_data":
        tunnel.enqueue_frame(value)
    elif kind == "ws_ack":
        shape(value, {"type", "id", "seq"})
        try:
            tunnel.outbound.on_ack(value["seq"])
        except TransportError:
            tunnel.fail(1002, "invalid-ws-ack")
            channel.close_ws_nowait(tunnel, 1002, "invalid-ws-ack")
    elif kind == "ws_close":
        shape(value, {"type", "id", "code", "reason"})
        code = valid_ws_close_code(value["code"])
        reason = sanitize_ws_reason(value["reason"])
        if is_orderly_ws_close_code(code):
            tunnel.enqueue_orderly_close(code, reason)
        else:
            tunnel.fail(code, reason)
    return True


def checkpoint_ws(state: ServiceRuntime, channel: Channel, tunnel: PendingWebSocket) -> None:
    check(not state.stopping, "gateway-unavailable", 503)
    check(not tunnel.closed and not channel.closed, "request-disconnected", 503)
    state.authority.revalidate_service(channel.grant)
    scope = state.authority.revalidate_caller(tunnel.caller)
    slot, route = state.route(tunnel.path, "GET")
    check(
        state.channels.get(slot.name) is channel
        and channel.websocket
        and "websocket" in route.capabilities
        and scope.slot == slot
        and scope.method == "GET"
        and scope.target_uri == tunnel.target_uri,
        "authorization-withdrawn",
        403,
    )


async def public_websocket(state: ServiceRuntime, request: web.Request) -> web.StreamResponse:
    """Authenticate, open, and pump one public WebSocket tunnel on an opted-in route."""
    from .gateway_service_server import AUTH_URI, credentials, user_credentials

    path, query = target(request.raw_path)
    check(request.method == "GET", "unsupported-upgrade", 400)
    check(
        request.headers.getall("Content-Encoding", ["identity"]) == ["identity"],
        "unsupported-content-encoding",
        400,
    )
    content_lengths = request.headers.getall("Content-Length", [])
    check(not content_lengths or content_lengths == ["0"], "unsupported-upgrade", 400)
    check(not request.headers.getall("Transfer-Encoding", []), "unsupported-upgrade", 400)

    ws = ServerSocket(
        max_msg_size=WS_MESSAGE_BYTES + 1,
        heartbeat=20,
        compress=False,
        timeout=5,
        autoclose=False,
    )
    check(ws.can_prepare(request).ok, "unsupported-upgrade", 400)

    slot, route = state.route(path, "GET")
    check("websocket" in route.capabilities, "unsupported-upgrade", 400)
    check(slot.name not in state.local_handlers, "unsupported-upgrade", 400)

    check(state.opening_ws < MAX_WS_OPENING, "request-limit", 429)
    check(state.active_ws < GLOBAL_WEBSOCKETS, "request-limit", 429)

    opening_reserved = True
    active_reserved = False
    open_dispatched = False
    state.opening_ws += 1
    grant: CallerGrant | None = None
    channel: Channel | None = None
    tunnel: PendingWebSocket | None = None
    try:
        authorization = request.headers.getall("Authorization", [])
        scheme = "Bear" + "er "
        user = (
            len(authorization) == 1
            and authorization[0][: len(scheme)].lower() == scheme.lower()
        )
        machine = False if user else state.authority.machine_profile()
        if user:
            check(state.authority.user_profile(), "authentication-required", 401)
            access = user_credentials(request, state.origin)
        else:
            access, proof = credentials(request, machine=machine)
        uri = state.origin + path + (query if machine else "")
        request[AUTH_URI] = uri
        if user:
            grant = state.authority.authenticate_user_caller(
                access,
                method="GET",
                request_method="GET",
                target_uri=uri,
                slot=slot.name,
            )
        else:
            grant = state.authority.authenticate_caller(
                access,
                proof,
                method="GET",
                request_method="GET",
                target_uri=uri,
                slot=slot.name,
                content_digest=_EMPTY_BODY_SHA256 if machine else None,
            )

        channel = state.channels.get(slot.name)
        check(
            channel is not None and not channel.closed and channel.websocket,
            "service-unavailable",
            503,
        )
        assert channel is not None
        tunnel = PendingWebSocket(grant, path, uri, channel.ws_budget)
        tunnel.client_ws = ws
        checkpoint_ws(state, channel, tunnel)
        channel.admit_ws(tunnel)

        selected = headers(request.headers.items(), REQUEST_HEADERS)
        stripped = path[len(route.prefix) :] or "/"
        caller = state.authority.revalidate_caller(grant)
        open_frame: dict[str, Any] = {
            "type": "ws_open",
            "id": tunnel.id,
            "target": stripped + query,
            "headers": selected,
            "context": {
                "fleet": state.listener.fleet,
                "gateway": state.listener.gateway,
                "slot": slot.name,
                "principal": caller.principal,
                "expires_at": caller.expires_at,
            },
        }
        def _mark_open_dispatched() -> None:
            nonlocal open_dispatched
            open_dispatched = True

        await asyncio.wait_for(
            channel.writer.send(
                open_frame,
                high_priority=True,
                on_dequeue=_mark_open_dispatched,
            ),
            WS_OPEN_TIMEOUT,
        )
        try:
            opened = await asyncio.wait_for(tunnel.open_result, WS_OPEN_TIMEOUT)
        except TimeoutError:
            raise TransportError("ws-open-timeout", 504) from None
        if isinstance(opened, TransportError):
            raise opened

        # Final recheck immediately before committing HTTP 101 Switching Protocols.
        check(state.active_ws < GLOBAL_WEBSOCKETS, "request-limit", 429)
        checkpoint_ws(state, channel, tunnel)

        state.opening_ws -= 1
        opening_reserved = False
        state.active_ws += 1
        active_reserved = True

        await ws.prepare(request)
        tunnel.prepared = True
    except BaseException:
        if tunnel is not None and channel is not None:
            channel.retire_ws(
                tunnel,
                send_close=open_dispatched,
                code=1001,
                reason="ws-open-failed",
            )
        if grant is not None:
            state.authority.release_caller(grant)
        if active_reserved:
            state.active_ws -= 1
        if opening_reserved:
            state.opening_ws -= 1
        raise

    assert channel is not None and tunnel is not None and grant is not None
    try:
        await _pump_server_ws(state, channel, tunnel, ws)
    finally:
        close_code = valid_ws_close_code(tunnel.close_code)
        close_reason = sanitize_ws_reason(tunnel.close_reason)
        try:
            channel.retire_ws(tunnel, send_close=True, code=close_code, reason=close_reason)
            if not ws.closed:
                await close_socket(ws, code=close_code, message=close_reason.encode("ascii"))
        finally:
            state.authority.release_caller(grant)
            state.active_ws -= 1
    return ws


async def _pump_server_ws(
    state: ServiceRuntime,
    channel: Channel,
    tunnel: PendingWebSocket,
    ws: ServerSocket,
) -> None:
    def _abort_partial_c2s() -> None:
        tunnel.fail(1011, "ws-send-aborted")
        channel.close_ws_nowait(tunnel, 1011, "ws-send-aborted")

    async def _c2s() -> bool:
        """Return True on orderly client close so _s2c can finish draining final frames."""
        try:
            while not tunnel.closed:
                msg = await ws.receive()
                if tunnel.closed:
                    return False
                if msg.type == WSMsgType.TEXT:
                    checkpoint_ws(state, channel, tunnel)
                    payload = msg.data.encode("utf-8")
                    await send_chunked_ws_message(
                        channel.writer,
                        tunnel.id,
                        tunnel.outbound,
                        "text",
                        payload,
                        before_chunk=lambda: checkpoint_ws(state, channel, tunnel),
                        on_partial_abort=_abort_partial_c2s,
                        stall_timeout=WS_STALL_TIMEOUT,
                    )
                elif msg.type == WSMsgType.BINARY:
                    checkpoint_ws(state, channel, tunnel)
                    await send_chunked_ws_message(
                        channel.writer,
                        tunnel.id,
                        tunnel.outbound,
                        "binary",
                        bytes(msg.data),
                        before_chunk=lambda: checkpoint_ws(state, channel, tunnel),
                        on_partial_abort=_abort_partial_c2s,
                        stall_timeout=WS_STALL_TIMEOUT,
                    )
                elif msg.type == WSMsgType.CLOSE:
                    code = valid_ws_close_code(msg.data)
                    reason = sanitize_ws_reason(msg.extra)
                    tunnel.close_code = code
                    tunnel.close_reason = reason
                    channel.close_ws_nowait(tunnel, code, reason)
                    return is_orderly_ws_close_code(code)
                elif msg.type in (WSMsgType.CLOSED, WSMsgType.CLOSING):
                    code = valid_ws_close_code(ws.close_code) if ws.close_code is not None else 1000
                    tunnel.close_code = code
                    tunnel.close_reason = ""
                    channel.close_ws_nowait(tunnel, code, "")
                    return is_orderly_ws_close_code(code)
                elif msg.type == WSMsgType.ERROR:
                    tunnel.fail(1011, "client-ws-error")
                    return False
            return False
        except ServicePolicyError:
            tunnel.fail(1008, "authorization-withdrawn")
            return False
        except TransportError as exc:
            code = 1009 if exc.code in ("ws-message-limit", "ws-reassembly-limit") else (
                1008 if exc.code == "authorization-withdrawn" else 1011
            )
            tunnel.fail(code, exc.code)
            return False
        except (TimeoutError, OSError):
            tunnel.fail(1011, "channel-disconnected")
            return False

    async def _s2c() -> None:
        try:
            while not tunnel.closed:
                if tunnel.inbox.empty() and tunnel.pending_orderly_close is not None:
                    orderly = tunnel.pending_orderly_close
                    tunnel.close_code = orderly.code
                    tunnel.close_reason = orderly.reason
                    tunnel.closed = True
                    return
                if tunnel.reassembly.in_progress:
                    try:
                        item = await asyncio.wait_for(tunnel.inbox.get(), WS_STALL_TIMEOUT)
                    except TimeoutError:
                        tunnel.fail(1011, "ws-partial-timeout")
                        return
                else:
                    item = await tunnel.inbox.get()
                if item is None:
                    return
                if isinstance(item, OrderlyClose):
                    if tunnel.reassembly.in_progress:
                        tunnel.fail(1002, "ws-incomplete-message")
                        return
                    tunnel.close_code = item.code
                    tunnel.close_reason = item.reason
                    tunnel.closed = True
                    return
                if isinstance(item, TransportError):
                    tunnel.fail(1011, item.code)
                    return
                checkpoint_ws(state, channel, tunnel)
                seq = item.get("seq")
                finished = tunnel.reassembly.feed(item)
                if finished is not None:
                    opcode, payload = finished
                    checkpoint_ws(state, channel, tunnel)
                    if opcode == "text":
                        await asyncio.wait_for(
                            ws.send_str(payload.decode("utf-8")),
                            WS_STALL_TIMEOUT,
                        )
                    else:
                        await asyncio.wait_for(ws.send_bytes(payload), WS_STALL_TIMEOUT)
                channel.writer.send_nowait(
                    {"type": "ws_ack", "id": tunnel.id, "seq": seq},
                    high_priority=True,
                )
        except ServicePolicyError:
            tunnel.fail(1008, "authorization-withdrawn")
        except TransportError as exc:
            code = 1009 if exc.code in ("ws-message-limit", "ws-reassembly-limit") else (
                1008 if exc.code == "authorization-withdrawn" else 1011
            )
            tunnel.fail(code, exc.code)
        except (TimeoutError, OSError):
            tunnel.fail(1011, "client-ws-stalled")

    async def _expiry_watch() -> None:
        remaining = tunnel.caller.expires_at - time.time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        tunnel.fail(1008, "authorization-withdrawn")

    c2s_task = asyncio.create_task(_c2s())
    s2c_task = asyncio.create_task(_s2c())
    exp_task = asyncio.create_task(_expiry_watch())
    all_tasks: list[asyncio.Task[Any]] = [c2s_task, s2c_task, exp_task]
    try:
        done, _ = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)
        if c2s_task in done and not c2s_task.cancelled() and c2s_task.result() and not s2c_task.done():
            # Allow bounded drain for any final server frames queued ahead of peer close.
            try:
                await asyncio.wait_for(asyncio.shield(s2c_task), WS_CLOSE_DRAIN_TIMEOUT)
            except (TimeoutError, asyncio.CancelledError):
                pass
    finally:
        for task in all_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)


# -- Connector-side WebSocket session -----------------------------------------


class WebSocketSession:
    """In-process WebSocket session delivered to an opted-in HandlerBinding.

    The handler receives a Gateway-verified ``CallerContext`` and must call
    either ``accept()`` or ``reject()`` before exchanging messages.
    """

    def __init__(
        self,
        *,
        tunnel_id: str,
        context: CallerContext,
        target_path: str,
        request_headers: tuple[tuple[str, str], ...],
        writer: ChannelWriter,
        budget: ReassemblyBudget,
    ) -> None:
        self.id = tunnel_id
        self.context = context
        self.target = target_path
        self.headers = request_headers
        self.lifetime = RequestLifetime()
        self._writer = writer
        self._outbound = WindowFlow()
        self._reassembly = ReassemblyBuffer(budget)
        self._send_lock = asyncio.Lock()
        self._inbox: asyncio.Queue[dict[str, Any] | OrderlyClose | None] = asyncio.Queue(
            WS_WINDOW + 16,
        )
        self._pending_orderly_close: OrderlyClose | None = None
        self._accepted = False
        self._rejected = False
        self._closed = False
        self._peer_closed = False
        self.close_code = 1000
        self.close_reason = ""

    @property
    def accepted(self) -> bool:
        return self._accepted

    @property
    def closed(self) -> bool:
        return self._closed

    def _check_standing(self) -> None:
        self.lifetime.check()
        check(not self._closed, "request-disconnected", 503)
        check(self.context.expires_at > time.time(), "caller-context-expired", 401)

    def _abort_partial_send(self) -> None:
        self.disconnect(1011, "ws-send-aborted")
        self._writer.send_nowait(
            {"type": "ws_close", "id": self.id, "code": 1011, "reason": "ws-send-aborted"},
            high_priority=True,
        )

    def enqueue_frame(self, frame: dict[str, Any]) -> bool:
        if self._closed:
            return False
        try:
            self._inbox.put_nowait(frame)
            return True
        except asyncio.QueueFull:
            self.notify_closed_nowait(1008, "ws-window-overflow")
            return False

    def on_ack(self, seq: object) -> bool:
        try:
            self._outbound.on_ack(seq)
            return True
        except TransportError:
            self.notify_closed_nowait(1002, "invalid-ws-ack")
            return False

    def disconnect(self, code: int = 1001, reason: str = "channel-disconnected") -> None:
        if self._closed:
            return
        self._closed = True
        self.close_code = valid_ws_close_code(code)
        self.close_reason = sanitize_ws_reason(reason)
        self.lifetime.close()
        self._outbound.close()
        self._reassembly.clear()
        while not self._inbox.empty():
            try:
                self._inbox.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._inbox.put_nowait(None)

    def notify_closed_nowait(self, code: int = 1001, reason: str = "request-disconnected") -> None:
        """Non-cancellable notification used when a handler task is cancelled mid-flight."""
        if self._closed:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        if not self._accepted and not self._rejected:
            self._rejected = True
            self._closed = True
            self.lifetime.close()
            self._outbound.close()
            self._reassembly.clear()
            self._writer.send_nowait(
                {"type": "ws_reject", "id": self.id, "status": 503, "code": "request-disconnected"},
                high_priority=True,
            )
            return
        self.disconnect(safe_code, safe_reason)
        self._writer.send_nowait(
            {"type": "ws_close", "id": self.id, "code": safe_code, "reason": safe_reason},
            high_priority=True,
        )

    async def accept(self) -> None:
        self._check_standing()
        check(not self._accepted and not self._rejected, "ws-already-settled")
        self._accepted = True
        await self._writer.send({"type": "ws_opened", "id": self.id}, high_priority=True)

    async def reject(self, status: int = 403, code: str = "websocket-rejected") -> None:
        check(not self._accepted and not self._rejected, "ws-already-settled")
        safe_status = status if type(status) is int and 400 <= status <= 599 else 403
        safe_code = code if code in WS_REJECTION_CODES else "websocket-rejected"
        self._rejected = True
        self._closed = True
        self.lifetime.close()
        self._outbound.close()
        self._reassembly.clear()
        await self._writer.send(
            {"type": "ws_reject", "id": self.id, "status": safe_status, "code": safe_code},
            high_priority=True,
        )

    def enqueue_orderly_close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed or self._peer_closed or self._pending_orderly_close is not None:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        orderly = OrderlyClose(safe_code, safe_reason)
        self._pending_orderly_close = orderly
        try:
            self._inbox.put_nowait(orderly)
        except asyncio.QueueFull:
            return

    async def receive(self) -> tuple[str, bytes] | None:
        check(self._accepted, "ws-not-accepted")
        while not self._closed and not self._peer_closed:
            self._check_standing()
            if self._inbox.empty() and self._pending_orderly_close is not None:
                orderly = self._pending_orderly_close
                self._peer_closed = True
                self.close_code = orderly.code
                self.close_reason = orderly.reason
                if self._reassembly.in_progress:
                    self._reassembly.clear()
                    self.notify_closed_nowait(1002, "ws-incomplete-message")
                    raise TransportError("ws-incomplete-message", 400)
                return None
            if self._reassembly.in_progress:
                try:
                    item = await asyncio.wait_for(self._inbox.get(), WS_STALL_TIMEOUT)
                except TimeoutError:
                    self._reassembly.clear()
                    self.notify_closed_nowait(1011, "ws-partial-timeout")
                    raise TransportError("ws-partial-timeout", 504) from None
            else:
                item = await self._inbox.get()
            if item is None:
                return None
            if isinstance(item, OrderlyClose):
                self._peer_closed = True
                self.close_code = item.code
                self.close_reason = item.reason
                if self._reassembly.in_progress:
                    self._reassembly.clear()
                    self.notify_closed_nowait(1002, "ws-incomplete-message")
                    raise TransportError("ws-incomplete-message", 400)
                return None
            self._check_standing()
            seq = item.get("seq")
            finished = self._reassembly.feed(item)
            self._writer.send_nowait(
                {"type": "ws_ack", "id": self.id, "seq": seq},
                high_priority=True,
            )
            if finished is not None:
                return finished
        return None

    async def send_text(self, text: str) -> None:
        check(self._accepted, "ws-not-accepted")
        check(isinstance(text, str), "invalid-ws-text")
        async with self._send_lock:
            await send_chunked_ws_message(
                self._writer,
                self.id,
                self._outbound,
                "text",
                text.encode("utf-8"),
                before_chunk=self._check_standing,
                on_partial_abort=self._abort_partial_send,
                stall_timeout=WS_STALL_TIMEOUT,
            )

    async def send_bytes(self, data: bytes) -> None:
        check(self._accepted, "ws-not-accepted")
        check(type(data) is bytes, "invalid-ws-bytes")
        async with self._send_lock:
            await send_chunked_ws_message(
                self._writer,
                self.id,
                self._outbound,
                "binary",
                data,
                before_chunk=self._check_standing,
                on_partial_abort=self._abort_partial_send,
                stall_timeout=WS_STALL_TIMEOUT,
            )

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        if not self._accepted and not self._rejected:
            status = 403 if safe_code in (4403, 1008) else (401 if safe_code == 4401 else 400)
            await self.reject(status, "websocket-rejected")
            return
        self.disconnect(safe_code, safe_reason)
        self._writer.send_nowait(
            {"type": "ws_close", "id": self.id, "code": safe_code, "reason": safe_reason},
            high_priority=True,
        )


async def run_ws_handler(
    session: WebSocketSession,
    handler: Callable[[WebSocketSession], Awaitable[None]],
) -> None:
    """Execute a connector WS handler with idempotent rejection/close guarantees."""
    try:
        session._check_standing()
        await handler(session)
    except TransportError as exc:
        if not session.accepted and not session.closed:
            code = (
                "caller-context-expired"
                if exc.code == "caller-context-expired"
                else "websocket-rejected"
            )
            await session.reject(exc.status if 400 <= exc.status <= 599 else 503, code)
        elif not session.closed:
            await session.close(1011, exc.code)
    except asyncio.CancelledError:
        if not session.closed:
            session.notify_closed_nowait(1001, "request-disconnected")
        raise
    except Exception:  # noqa: BLE001
        LOG.error("service-ws-handler-refused code=handler-failed")
        if not session.accepted and not session.closed:
            await session.reject(503, "websocket-rejected")
        elif not session.closed:
            await session.close(1011, "handler-failed")
    finally:
        if not session.accepted and not session.closed:
            try:
                await session.reject(503, "websocket-rejected")
            except (TransportError, OSError, TimeoutError):
                session.notify_closed_nowait(1011, "websocket-rejected")
        elif not session.closed:
            await session.close(1000, "")
