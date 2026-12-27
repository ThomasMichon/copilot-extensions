"""The packaged Host's direct HTTP upgrade, with an opt-in replay channel."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from websockets.asyncio.connection import Connection
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from . import protocol as proto
from .protocol import Front, MessageChannel
from .inspection import MAX_BYTES
from .ws_transport import LoopbackWebSocket, WebSocketMessageError, acp_line

if TYPE_CHECKING:
    from .host import SessionHost

CONTROL_PATH = "/acp/host"
DETACHED_CLOSE_CODE = 4000
IO_TIMEOUT = 10
_FIXED_PAYLOADS = {
    proto.MsgType.ACK: 8, proto.MsgType.TERMINATE: 0,
    proto.MsgType.STATUS: 1, proto.MsgType.DETACH: 1,
}


class WebSocketMessages:
    """One typed message per WS binary frame, without the TCP length prefix."""

    def __init__(self, socket: Connection) -> None:
        self.socket = socket

    async def receive(self) -> proto.Message | None:
        try:
            message = await self.socket.recv()
        except ConnectionClosedOK:
            return None
        except ConnectionClosed as error:
            if error.rcvd is not None and error.rcvd.code == DETACHED_CLOSE_CODE:
                return None
            raise ConnectionError("Host WebSocket closed") from error
        if not isinstance(message, bytes) or not message:
            raise WebSocketMessageError(1003, "Expected a binary Host message")
        try:
            mtype = proto.MsgType(message[:1])
        except ValueError as error:
            raise WebSocketMessageError(1002, "Unsupported Host message type") from error
        size = len(message) - 1
        if (
            size >= proto.MAX_MESSAGE_BYTES
            or mtype in _FIXED_PAYLOADS and size != _FIXED_PAYLOADS[mtype]
            or mtype in (proto.MsgType.PING, proto.MsgType.PONG) and size > MAX_BYTES
            or mtype == proto.MsgType.ATTACH and not 8 <= size <= MAX_BYTES
        ):
            raise WebSocketMessageError(1002, "Invalid Host message length")
        return mtype, message[1:]

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        if len(payload) >= proto.MAX_MESSAGE_BYTES:
            raise ConnectionError("Host message exceeds its bound")
        try:
            await asyncio.wait_for(self.socket.send(mtype.value + payload), IO_TIMEOUT)
        except (ConnectionClosed, TimeoutError, asyncio.TimeoutError) as error:
            raise ConnectionError("Host WebSocket send failed") from error


class _PlainMessages:
    """The existing ACP text interface has delivery ACKs, not client cursors."""

    def __init__(self, socket: ServerConnection, host: SessionHost, nonce: str) -> None:
        self.socket, self.host, self.nonce = socket, host, nonce
        self.attaching = True

    async def receive(self) -> proto.Message | None:
        if self.attaching:
            self.attaching = False
            return proto.MsgType.ATTACH, proto.pack_attach(0, self.nonce.encode())
        try:
            return proto.MsgType.WRITE, acp_line(await self.socket.recv())
        except ConnectionClosedOK:
            return None

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        if mtype == proto.MsgType.FRAME:
            seq, frame = proto.unpack_frame(payload)
            try:
                await asyncio.wait_for(self.socket.send(frame.decode().rstrip("\n")), IO_TIMEOUT)
            except (ConnectionClosed, TimeoutError, asyncio.TimeoutError, UnicodeError) as error:
                raise ConnectionError("ACP WebSocket send failed") from error
            self.host._on_ack(seq)


class _WebSocketFront(Front):
    def __init__(self, channel: MessageChannel) -> None:
        super().__init__(self)
        self._messages = channel
        self.done = asyncio.Event()
        self.replied = False
        self.incomplete = False
        self.detached = False
        self._terminal_started = False

    async def receive(self) -> proto.Message | None:
        return await self._messages.receive()

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        terminal = mtype in (proto.MsgType.LIVENESS, proto.MsgType.DRAIN_INCOMPLETE)
        if terminal:
            if self.detached or self._terminal_started:
                return
            self._terminal_started = True
            self.incomplete = mtype == proto.MsgType.DRAIN_INCOMPLETE
        try:
            await self._messages.send(mtype, payload)
        except ConnectionError:
            self.close()
            raise
        self.replied = True
        if terminal:
            self.close()

    def close(self) -> None:
        self.done.set()

    def confirm_detach(self) -> None:
        if not self.done.is_set() and not self._terminal_started:
            self.detached = True


class DirectWebSocket(LoopbackWebSocket):
    paths = ("/acp", CONTROL_PATH)

    def __init__(self, host: SessionHost, nonce: str) -> None:
        super().__init__(nonce)
        self._host = host

    def publication(self) -> dict[str, str]:
        base = f"ws://127.0.0.1:{self.port}"
        return {
            "contract": "acp.v1", "url": base + "/acp",
            "host_control_url": base + CONTROL_PATH, "nonce": self.nonce,
        }

    async def _handle(self, websocket: ServerConnection) -> None:
        assert websocket.request is not None
        channel: MessageChannel
        if websocket.request.path == CONTROL_PATH:
            channel = WebSocketMessages(websocket)
            try:
                first = await asyncio.wait_for(channel.receive(), IO_TIMEOUT)
                if first is None:
                    return
                if first[0] not in (proto.MsgType.ATTACH, proto.MsgType.PING):
                    await websocket.close(1002, "Expected Host attach or inspection")
                    return
            except WebSocketMessageError as error:
                await websocket.close(error.code, str(error))
                return
            except (ConnectionError, TimeoutError, asyncio.TimeoutError):
                await websocket.close(1002, "Incomplete Host handshake")
                return
            channel = _Prefetched(channel, first)
        else:
            channel = _PlainMessages(websocket, self._host, self.nonce)
        front = _WebSocketFront(channel)
        tasks = [
            asyncio.create_task(self._host.serve_upgraded_front(front)),
            asyncio.create_task(front.done.wait()),
            asyncio.create_task(websocket.wait_closed()),
        ]
        code, reason = 1000, ""
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if front.incomplete:
                code, reason = 1011, "Host output drain incomplete"
            elif front.detached:
                code, reason = DETACHED_CLOSE_CODE, "Host input drained; detached"
            elif not front.replied:
                code, reason = 1013, "Host controller unavailable"
        except WebSocketMessageError as error:
            code, reason = error.code, str(error)
        except proto.WriteDrainIncomplete:
            code, reason = 1011, "Host input drain incomplete"
        except (ConnectionClosed, ConnectionError):
            code, reason = 1011, "ACP connection ended"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await websocket.close(code, reason)


class _Prefetched:
    def __init__(self, channel: MessageChannel, first: proto.Message) -> None:
        self.channel, self.first = channel, first
        self._pending = True

    async def receive(self) -> proto.Message | None:
        if self._pending:
            self._pending = False
            return self.first
        return await self.channel.receive()

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        await self.channel.send(mtype, payload)
