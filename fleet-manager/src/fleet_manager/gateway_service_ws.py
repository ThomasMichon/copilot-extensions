"""Opt-in authenticated bidirectional WebSocket tunneling over the Gateway service channel.

WebSockets require an explicit ``websocket`` route capability in the Gateway
manifest and explicit ``caller-context-ws-v1`` profile negotiation on the
service channel. HTTP admission budgets, non-WebSocket routes, and legacy
connectors remain completely unaffected.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aiohttp import WSMsgType, web

from .gateway_service_channel import (
    CHUNK_BYTES,
    REQUEST_HEADERS,
    SEND_TIMEOUT,
    ServerSocket,
    TransportError,
    binary,
    check,
    close_socket,
    encode_frame,
    headers,
    shape,
    target,
)
from .gateway_service_context import ServicePolicyError
from .gateway_service_handler import CallerContext, RequestLifetime
from .gateway_service_policy import CallerGrant

if TYPE_CHECKING:
    from .gateway_service_channel import Channel
    from .gateway_service_server import ServiceRuntime

LOG = logging.getLogger(__name__)

WS_HANDLER_PROFILE = "caller-context-ws-v1"
CHANNEL_WEBSOCKETS = 48
GLOBAL_WEBSOCKETS = 64
MAX_WS_OPENING = 16
WS_OPEN_TIMEOUT = 15.0
WS_STALL_TIMEOUT = 15.0
WS_CLOSE_DRAIN_TIMEOUT = 5.0
WS_MESSAGE_BYTES = 4 * 1024 * 1024
WS_GLOBAL_REASSEMBLY_BYTES = 16 * 1024 * 1024
WS_WINDOW = 8
WS_REASON_BYTES = 123
WS_REJECTION_CODES = frozenset({
    "websocket-rejected",
    "authorization-denied",
    "route-unavailable",
    "service-unavailable",
    "caller-context-expired",
    "request-disconnected",
    "invalid-request",
})
_RESERVED_CLOSE_CODES = frozenset({1004, 1005, 1006, 1015})
_EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()


def valid_ws_close_code(code: object) -> int:
    if (
        type(code) is int
        and (code == 1000 or (1001 <= code <= 4999 and code not in _RESERVED_CLOSE_CODES))
    ):
        return code
    return 1011


def sanitize_ws_reason(reason: object) -> str:
    if not isinstance(reason, str):
        return ""
    encoded = reason.encode("ascii", errors="ignore")[:WS_REASON_BYTES]
    return encoded.decode("ascii")


def is_ws_upgrade_candidate(request: web.Request) -> bool:
    """True only for GET requests proposing a WebSocket upgrade (never CONNECT/POST)."""
    if request.method != "GET":
        return False
    upgrades = request.headers.getall("Upgrade", [])
    if not upgrades:
        return False
    return any(
        part.strip().lower() == "websocket"
        for value in upgrades
        for part in value.split(",")
    )


class ChannelWriter:
    """Fair priority writer ensuring HTTP and control frames never starve behind ws_data."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._high: deque[tuple[str, asyncio.Future[None]]] = deque()
        self._low: deque[tuple[str, asyncio.Future[None]]] = deque()
        self._wake = asyncio.Event()
        self._closed = False
        self._error: BaseException | None = None
        self._task: asyncio.Task[None] | None = None

    def _ensure_started(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._pump())

    async def send(self, value: dict[str, Any], *, high_priority: bool = True) -> None:
        await self.send_encoded(encode_frame(value), high_priority=high_priority)

    async def send_encoded(self, raw: str, *, high_priority: bool = True) -> None:
        if self._closed:
            raise TransportError("channel-disconnected", 502)
        self._ensure_started()
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if high_priority:
            self._high.append((raw, fut))
        else:
            self._low.append((raw, fut))
        self._wake.set()
        await fut

    def send_nowait(self, value: dict[str, Any], *, high_priority: bool = True) -> None:
        """Schedule a fire-and-forget control frame without awaiting from the receive loop."""
        if self._closed:
            return
        try:
            raw = encode_frame(value)
        except TransportError:
            return
        self._ensure_started()
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        if high_priority:
            self._high.append((raw, fut))
        else:
            self._low.append((raw, fut))
        self._wake.set()

    async def _pump(self) -> None:
        try:
            while not self._closed:
                while self._high or self._low:
                    raw, fut = self._high.popleft() if self._high else self._low.popleft()
                    if fut.cancelled():
                        continue
                    try:
                        await asyncio.wait_for(self._ws.send_str(raw), SEND_TIMEOUT)
                    except BaseException as exc:  # noqa: BLE001
                        if not fut.done():
                            fut.set_exception(exc)
                        self._fail_pending(exc)
                        return
                    if not fut.done():
                        fut.set_result(None)
                self._wake.clear()
                if self._closed:
                    return
                if not self._high and not self._low:
                    await self._wake.wait()
        except asyncio.CancelledError:
            self._fail_pending(TransportError("channel-disconnected", 502))
            raise

    def _fail_pending(self, exc: BaseException) -> None:
        self._closed = True
        self._error = exc
        for queue in (self._high, self._low):
            while queue:
                _, fut = queue.popleft()
                if not fut.done():
                    fut.set_exception(exc)

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        self._fail_pending(TransportError("channel-disconnected", 502))
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class ReassemblyBudget:
    """Shared bounded memory budget for partial multi-chunk WS messages across all tunnels."""

    def __init__(self, limit: int = WS_GLOBAL_REASSEMBLY_BYTES) -> None:
        self.limit = limit
        self.used = 0

    def reserve(self, size: int) -> None:
        if size < 0 or self.used + size > self.limit:
            raise TransportError("ws-reassembly-limit", 502)
        self.used += size

    def release(self, size: int) -> None:
        if size > 0:
            self.used = max(0, self.used - size)


class ReassemblyBuffer:
    """Strict one-message-at-a-time chunk reassembler for one WS direction."""

    def __init__(self, budget: ReassemblyBudget) -> None:
        self._budget = budget
        self._opcode: str | None = None
        self._chunks: list[bytes] = []
        self._size = 0
        self.next_seq = 1

    def feed(self, frame: dict[str, Any]) -> tuple[str, bytes] | None:
        shape(frame, {"type", "id", "seq", "opcode", "data", "fin"})
        seq = frame["seq"]
        opcode = frame["opcode"]
        fin = frame["fin"]
        check(type(seq) is int and seq == self.next_seq, "invalid-ws-seq")
        check(opcode in ("text", "binary"), "invalid-ws-opcode")
        check(type(fin) is bool, "invalid-ws-fin")
        data = binary(frame["data"], CHUNK_BYTES)
        if not fin:
            check(bool(data), "empty-ws-continuation")
        if self._opcode is None:
            self._opcode = opcode
        else:
            check(opcode == self._opcode, "mismatched-ws-opcode")
        check(self._size + len(data) <= WS_MESSAGE_BYTES, "ws-message-limit")
        self._budget.reserve(len(data))
        self._chunks.append(data)
        self._size += len(data)
        self.next_seq += 1
        if not fin:
            return None
        payload = b"".join(self._chunks)
        finished_opcode = self._opcode
        self._chunks.clear()
        self._opcode = None
        self._budget.release(self._size)
        self._size = 0
        if finished_opcode == "text":
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                raise TransportError("invalid-ws-utf8", 400) from None
        return finished_opcode, payload

    def clear(self) -> None:
        if self._size:
            self._budget.release(self._size)
            self._size = 0
        self._chunks.clear()
        self._opcode = None


class WindowFlow:
    """Sliding-window credit tracker for one outbound WS direction."""

    def __init__(self, window: int = WS_WINDOW) -> None:
        self._window = window
        self.sent_seq = 0
        self.acked_seq = 0
        self._credit = asyncio.Event()
        self._credit.set()
        self._closed = False

    def next_seq(self) -> int:
        self.sent_seq += 1
        if self.sent_seq - self.acked_seq >= self._window:
            self._credit.clear()
        return self.sent_seq

    def on_ack(self, seq: object) -> None:
        check(
            type(seq) is int and self.acked_seq < seq <= self.sent_seq,
            "invalid-ws-ack",
        )
        assert isinstance(seq, int)
        self.acked_seq = seq
        if self.sent_seq - self.acked_seq < self._window:
            self._credit.set()

    async def wait_credit(self, timeout: float | None = None) -> None:
        if self._closed:
            raise TransportError("ws-closed", 503)
        if self.sent_seq - self.acked_seq < self._window:
            return
        effective = WS_STALL_TIMEOUT if timeout is None else timeout
        try:
            await asyncio.wait_for(self._credit.wait(), effective)
        except TimeoutError:
            raise TransportError("ws-stalled", 504) from None
        if self._closed:
            raise TransportError("ws-closed", 503)

    def close(self) -> None:
        self._closed = True
        self._credit.set()


async def send_chunked_ws_message(
    writer: ChannelWriter,
    tunnel_id: str,
    flow: WindowFlow,
    opcode: str,
    payload: bytes,
    *,
    before_chunk: Callable[[], None] | None = None,
) -> None:
    """Split a text/binary payload into <=16 KiB decoded chunks respecting window credit."""
    check(opcode in ("text", "binary"), "invalid-ws-opcode")
    check(len(payload) <= WS_MESSAGE_BYTES, "ws-message-limit")
    if not payload:
        if before_chunk is not None:
            before_chunk()
        await flow.wait_credit()
        seq = flow.next_seq()
        await writer.send(
            {
                "type": "ws_data",
                "id": tunnel_id,
                "seq": seq,
                "opcode": opcode,
                "data": "",
                "fin": True,
            },
            high_priority=False,
        )
        return
    total = len(payload)
    for offset in range(0, total, CHUNK_BYTES):
        if before_chunk is not None:
            before_chunk()
        await flow.wait_credit()
        chunk = payload[offset : offset + CHUNK_BYTES]
        seq = flow.next_seq()
        fin = offset + CHUNK_BYTES >= total
        await writer.send(
            {
                "type": "ws_data",
                "id": tunnel_id,
                "seq": seq,
                "opcode": opcode,
                "data": base64.b64encode(chunk).decode("ascii"),
                "fin": fin,
            },
            high_priority=False,
        )


@dataclass(frozen=True)
class OrderlyClose:
    code: int
    reason: str


def is_orderly_ws_close_code(code: int) -> bool:
    return code == 1000 or 4000 <= code <= 4999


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
        default_factory=lambda: asyncio.Queue(WS_WINDOW + 8),
    )
    outbound: WindowFlow = field(default_factory=WindowFlow)
    reassembly: ReassemblyBuffer = field(init=False)
    prepared: bool = False
    closed: bool = False
    close_sent: bool = False
    close_code: int = 1000
    close_reason: str = ""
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
        if self.closed:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        if not self.open_result.done():
            self.fail(safe_code, safe_reason)
            return
        try:
            self.inbox.put_nowait(OrderlyClose(safe_code, safe_reason))
        except asyncio.QueueFull:
            self.fail(safe_code, safe_reason)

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
    check(
        not content_lengths or content_lengths == ["0"],
        "unsupported-upgrade",
        400,
    )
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
        open_dispatched = True
        await asyncio.wait_for(
            channel.writer.send(open_frame, high_priority=True),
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
        channel.retire_ws(tunnel, send_close=True, code=close_code, reason=close_reason)
        if not ws.closed:
            await close_socket(ws, code=close_code, message=close_reason.encode("ascii"))
        state.authority.release_caller(grant)
        state.active_ws -= 1
    return ws


async def _pump_server_ws(
    state: ServiceRuntime,
    channel: Channel,
    tunnel: PendingWebSocket,
    ws: ServerSocket,
) -> None:
    async def _c2s() -> None:
        try:
            async for msg in ws:
                if tunnel.closed:
                    return
                checkpoint_ws(state, channel, tunnel)
                if msg.type == WSMsgType.TEXT:
                    payload = msg.data.encode("utf-8")
                    await send_chunked_ws_message(
                        channel.writer,
                        tunnel.id,
                        tunnel.outbound,
                        "text",
                        payload,
                        before_chunk=lambda: checkpoint_ws(state, channel, tunnel),
                    )
                elif msg.type == WSMsgType.BINARY:
                    await send_chunked_ws_message(
                        channel.writer,
                        tunnel.id,
                        tunnel.outbound,
                        "binary",
                        bytes(msg.data),
                        before_chunk=lambda: checkpoint_ws(state, channel, tunnel),
                    )
                elif msg.type == WSMsgType.CLOSE:
                    code = valid_ws_close_code(msg.data)
                    reason = sanitize_ws_reason(msg.extra)
                    tunnel.close_code = code
                    tunnel.close_reason = reason
                    channel.close_ws_nowait(tunnel, code, reason)
                    return
                elif msg.type == WSMsgType.ERROR:
                    tunnel.fail(1011, "client-ws-error")
                    return
            tunnel.close_code = 1000
            tunnel.close_reason = ""
            channel.close_ws_nowait(tunnel, 1000, "")
        except ServicePolicyError:
            tunnel.fail(1008, "authorization-withdrawn")
        except TransportError as exc:
            code = 1009 if exc.code in ("ws-message-limit", "ws-reassembly-limit") else (
                1008 if exc.code == "authorization-withdrawn" else 1011
            )
            tunnel.fail(code, exc.code)
        except (TimeoutError, OSError):
            tunnel.fail(1011, "channel-disconnected")

    async def _s2c() -> None:
        try:
            while not tunnel.closed:
                item = await tunnel.inbox.get()
                if item is None:
                    return
                if isinstance(item, OrderlyClose):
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

    tasks = [
        asyncio.create_task(_c2s()),
        asyncio.create_task(_s2c()),
        asyncio.create_task(_expiry_watch()),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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
            WS_WINDOW + 8,
        )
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

    def enqueue_frame(self, frame: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._inbox.put_nowait(frame)
        except asyncio.QueueFull:
            self.disconnect(1008, "ws-window-overflow")

    def on_ack(self, seq: object) -> None:
        try:
            self._outbound.on_ack(seq)
        except TransportError:
            self.disconnect(1002, "invalid-ws-ack")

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
        if self._closed or self._peer_closed:
            return
        safe_code = valid_ws_close_code(code)
        safe_reason = sanitize_ws_reason(reason)
        try:
            self._inbox.put_nowait(OrderlyClose(safe_code, safe_reason))
        except asyncio.QueueFull:
            self.disconnect(safe_code, safe_reason)

    async def receive(self) -> tuple[str, bytes] | None:
        check(self._accepted, "ws-not-accepted")
        while not self._closed and not self._peer_closed:
            self._check_standing()
            item = await self._inbox.get()
            if item is None:
                return None
            if isinstance(item, OrderlyClose):
                self._peer_closed = True
                self.close_code = item.code
                self.close_reason = item.reason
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
        await handler(session)
    except TransportError as exc:
        if not session.accepted and not session.closed:
            code = "caller-context-expired" if exc.code == "caller-context-expired" else "websocket-rejected"
            await session.reject(exc.status if 400 <= exc.status <= 599 else 503, code)
        elif not session.closed:
            await session.close(1011, exc.code)
    except asyncio.CancelledError:
        if not session.closed:
            session.disconnect(1001, "channel-disconnected")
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
                session.disconnect(1011, "websocket-rejected")
        elif not session.closed:
            await session.close(1000, "")
