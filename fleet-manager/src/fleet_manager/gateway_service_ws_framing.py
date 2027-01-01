"""Bounded WebSocket framing, flow control, shared reassembly budget, and fair channel writer."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from .gateway_service_channel import (
    CHUNK_BYTES,
    SEND_TIMEOUT,
    TransportError,
    binary,
    check,
    close_socket,
    encode_frame,
    shape,
)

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
HIGH_BURST_BEFORE_LOW = 8
WS_REJECTION_CODES = frozenset({
    "websocket-rejected",
    "authorization-denied",
    "route-unavailable",
    "service-unavailable",
    "caller-context-expired",
    "request-disconnected",
    "request-limit",
    "invalid-request",
})
_RESERVED_CLOSE_CODES = frozenset({1004, 1005, 1006, 1015})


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


def is_orderly_ws_close_code(code: int) -> bool:
    return code == 1000 or 4000 <= code <= 4999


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


@dataclass(frozen=True)
class OrderlyClose:
    code: int
    reason: str


class ChannelWriter:
    """Fair priority writer ensuring HTTP/control frames get priority without starving ws_data.

    On write failure, closes the underlying service WebSocket so receive loops
    terminate promptly and reconnect cleanly rather than staying attached while
    discarding subsequent writes.
    """

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._high: deque[tuple[str, asyncio.Future[None], Callable[[], None] | None]] = deque()
        self._low: deque[tuple[str, asyncio.Future[None], Callable[[], None] | None]] = deque()
        self._wake = asyncio.Event()
        self._closed = False
        self._error: BaseException | None = None
        self._task: asyncio.Task[None] | None = None

    def _ensure_started(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._pump())

    async def send(
        self,
        value: dict[str, Any],
        *,
        high_priority: bool = True,
        timeout: float | None = None,
        on_dequeue: Callable[[], None] | None = None,
    ) -> None:
        await self.send_encoded(
            encode_frame(value),
            high_priority=high_priority,
            timeout=timeout,
            on_dequeue=on_dequeue,
        )

    async def send_encoded(
        self,
        raw: str,
        *,
        high_priority: bool = True,
        timeout: float | None = None,
        on_dequeue: Callable[[], None] | None = None,
    ) -> None:
        if self._closed:
            raise TransportError("channel-disconnected", 502)
        self._ensure_started()
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (raw, fut, on_dequeue)
        if high_priority:
            self._high.append(entry)
        else:
            self._low.append(entry)
        self._wake.set()
        if high_priority:
            try:
                await fut
            except asyncio.CancelledError:
                fut.cancel()
                try:
                    self._high.remove(entry)
                except ValueError:
                    pass
                raise
            return
        effective = WS_STALL_TIMEOUT if timeout is None else timeout
        try:
            await asyncio.wait_for(fut, effective)
        except TimeoutError:
            fut.cancel()
            try:
                self._low.remove(entry)
            except ValueError:
                pass
            raise TransportError("ws-stalled", 504) from None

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
        entry = (raw, fut, None)
        if high_priority:
            self._high.append(entry)
        else:
            self._low.append(entry)
        self._wake.set()

    def _pop_next(
        self, high_streak: int,
    ) -> tuple[str, asyncio.Future[None], Callable[[], None] | None, bool] | None:
        while self._high or self._low:
            take_low = bool(self._low) and (
                not self._high or high_streak >= HIGH_BURST_BEFORE_LOW
            )
            queue = self._low if take_low else self._high
            raw, fut, on_dequeue = queue.popleft()
            if fut.cancelled() or fut.done():
                continue
            return raw, fut, on_dequeue, not take_low
        return None

    async def _pump(self) -> None:
        high_streak = 0
        try:
            while not self._closed:
                while True:
                    selected = self._pop_next(high_streak)
                    if selected is None:
                        break
                    raw, fut, on_dequeue, was_high = selected
                    high_streak = high_streak + 1 if was_high else 0
                    if on_dequeue is not None:
                        on_dequeue()
                    try:
                        await asyncio.wait_for(self._ws.send_str(raw), SEND_TIMEOUT)
                    except BaseException as exc:  # noqa: BLE001
                        if not fut.done():
                            fut.set_exception(exc)
                        self._fail_pending(exc)
                        await close_socket(
                            self._ws,
                            code=1011,
                            message=b"channel-write-failed",
                        )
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
                _, fut, _ = queue.popleft()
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
    """Shared bounded memory budget for partial multi-chunk WS messages across all slots."""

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

    @property
    def in_progress(self) -> bool:
        return self._opcode is not None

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
    on_partial_abort: Callable[[], None] | None = None,
    stall_timeout: float | None = None,
) -> None:
    """Split a text/binary payload into <=16 KiB decoded chunks respecting window credit.

    If an exception or cancellation interrupts after emitting a non-final chunk,
    invokes ``on_partial_abort`` so the tunnel closes rather than allowing a
    later send to concatenate onto the unfinished prefix at the receiver.
    """
    check(opcode in ("text", "binary"), "invalid-ws-opcode")
    check(len(payload) <= WS_MESSAGE_BYTES, "ws-message-limit")
    if not payload:
        seq_allocated = False
        completed = False
        try:
            if before_chunk is not None:
                before_chunk()
            await flow.wait_credit(timeout=stall_timeout)
            seq = flow.next_seq()
            seq_allocated = True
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
                timeout=stall_timeout,
            )
            completed = True
        except BaseException:
            if seq_allocated and not completed and on_partial_abort is not None:
                on_partial_abort()
            raise
        return
    total = len(payload)
    seq_allocated = False
    completed = False
    try:
        for offset in range(0, total, CHUNK_BYTES):
            if before_chunk is not None:
                before_chunk()
            await flow.wait_credit(timeout=stall_timeout)
            chunk = payload[offset : offset + CHUNK_BYTES]
            seq = flow.next_seq()
            seq_allocated = True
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
                timeout=stall_timeout,
            )
            if fin:
                completed = True
    except BaseException:
        if seq_allocated and not completed and on_partial_abort is not None:
            on_partial_abort()
        raise
