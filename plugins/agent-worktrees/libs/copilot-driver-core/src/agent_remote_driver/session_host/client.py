"""Frontend-side connector for a Session Host.

Dials a host, performs the reattach handshake, and exposes a clean frame-level
API: iterate ACP frames (with their stable ``seq``), ``ack`` them to advance the
durable delivery cursor, ``write`` client->agent ACP bytes, and ``terminate``.

Phase 1 exposes this frame-level surface (fully testable). Phase 2 adapts it
into the ``asyncio.StreamReader``/``StreamWriter`` pair that
``acp_client.AcpClient`` feeds to the ACP ``ClientSideConnection``, so ACP flows
through the host transparently.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ..session_preferences import MAX_RECEIPT_BYTES, validate_receipt

from . import protocol as proto
from .protocol import MessageChannel


@dataclass
class Hello:
    max_seq: int
    child_pid: int
    preference_receipt: dict[str, Any] | None = None


class HostConnection(ABC):
    def __init__(self, channel: MessageChannel) -> None:
        self._channel = channel
        self._child_alive = True
        self._child_exit = 0
        self._closed = False
        self._inspection_credential: str | None = None
        self._inspection_child_pid = 0

    @abstractmethod
    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]: ...

    @abstractmethod
    async def close(self) -> None: ...

    @property
    def child_alive(self) -> bool:
        return self._child_alive

    @property
    def child_exit_code(self) -> int:
        return self._child_exit

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Hello:
        """Send the reattach handshake; return the host's HELLO.

        ``last_acked`` is the last frame ``seq`` this frontend durably recorded.
        The host replays everything after it -- no gap, no re-stream. ``nonce``
        is the optional connect-auth token: a host launched with a nonce closes
        the connection unless it matches (defense-in-depth so a stray same-user
        process cannot drive the child by dialing the port); an unsecured host
        ignores it.
        """
        await self._channel.send(proto.MsgType.ATTACH, proto.pack_attach(last_acked, nonce))
        msg = await self._channel.receive()
        if msg is None or msg[0] != proto.MsgType.HELLO:
            raise ConnectionError("session host did not send HELLO")
        payload = msg[1]
        if len(payload) < 16:
            raise ConnectionError("session host HELLO has a truncated cursor/PID prefix")
        child_pid = proto.unpack_u64(payload[8:16])
        self._inspection_credential = nonce.decode("utf-8", "replace")
        self._inspection_child_pid = child_pid
        receipt = None
        if 16 < len(payload) <= 16 + MAX_RECEIPT_BYTES:
            try:
                receipt = validate_receipt(json.loads(payload[16:]), child_pid)
            except (ValueError, UnicodeError):
                pass
        return Hello(max_seq=proto.unpack_u64(payload[:8]),
                     child_pid=child_pid, preference_receipt=receipt)

    async def frames(self) -> AsyncIterator[tuple[int, bytes]]:
        """Async-iterate ``(seq, frame_bytes)`` until the connection ends.

        A ``LIVENESS(dead)`` control message updates ``child_alive`` and ends
        iteration once the buffered frames are drained.
        """
        while True:
            msg = await self._channel.receive()
            if msg is None:
                return
            mtype, payload = msg
            if mtype == proto.MsgType.FRAME:
                yield proto.unpack_frame(payload)
            elif mtype == proto.MsgType.LIVENESS:
                self._child_alive, self._child_exit = proto.unpack_liveness(payload)
                if not self._child_alive:
                    return
            elif mtype == proto.MsgType.DRAIN_INCOMPLETE:
                if len(payload) == 5 and payload[0] == 0:
                    self._child_alive, self._child_exit = proto.unpack_liveness(payload)
                raise ConnectionError("Session Host output drain incomplete")

    async def ack(self, seq: int) -> None:
        await self._channel.send(proto.MsgType.ACK, proto.pack_u64(seq))

    async def write(self, data: bytes) -> None:
        """Relay client->agent ACP bytes into the child's stdin."""
        await self._channel.send(proto.MsgType.WRITE, data)

    async def send_status(self, reapable: bool) -> None:
        """Tell the host whether the child is REAPABLE (idle, no active
        background tasks). Best-effort: a failed send must never disturb the
        ACP turn flow sharing this socket (#51)."""
        if self._closed:
            return
        try:
            await self._channel.send(proto.MsgType.STATUS, proto.pack_flag(reapable))
        except (OSError, ConnectionError):
            pass

    async def detach(self, reapable: bool) -> Literal["input-unconfirmed"] | None:
        """Signal a GRACEFUL disconnect (vs a hard drop) and the child's current
        reapable state, so the host reaps a reapable child promptly instead of
        after the unexpected-disconnect grace window. Best-effort (#51)."""
        if self._closed:
            return None
        try:
            await self._channel.send(proto.MsgType.DETACH, proto.pack_flag(reapable))
        except (OSError, ConnectionError):
            pass
        return None

    async def terminate(self) -> None:
        """Request the host reap the child (explicit, sanctioned termination)."""
        await self._channel.send(proto.MsgType.TERMINATE)


class SessionHostClient(HostConnection):
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        super().__init__(self)
        self._reader = reader
        self._writer = writer

    async def receive(self) -> proto.Message | None:
        return await proto.read_message(self._reader)

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        await proto.write_message(self._writer, mtype, payload)

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        from .inspection import probe

        if self._inspection_credential is None:
            return {"state": "unsupported", "reason": "provider-has-no-read-only-inspection"}
        peer = self._writer.get_extra_info("peername")
        if not isinstance(peer, tuple) or len(peer) < 2:
            return {"state": "unavailable", "reason": "inspection-route-unavailable"}
        return await probe(
            peer[0], peer[1], self._inspection_credential,
            child_pid=self._inspection_child_pid, timeout=timeout,
        )

    @classmethod
    async def connect(cls, host: str = "127.0.0.1", *, port: int) -> SessionHostClient:
        reader, writer = await asyncio.open_connection(
            host, port, limit=proto.MAX_MESSAGE_BYTES)
        return cls(reader, writer)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.close()
            await asyncio.wait_for(self._writer.wait_closed(), 2)
        except (OSError, ConnectionError, asyncio.TimeoutError):
            self._writer.transport.abort()


async def connect_receiving_host(
    support: Mapping[str, Any], state: Mapping[str, Any], *, transport: str,
) -> HostConnection:
    """Connect with one explicitly selected transport; never try another wire."""
    declared = support.get("transports")
    if (
        support.get("contract") != "agent-remote-driver.session-host"
        or type(support.get("version")) is not int or support["version"] != 1
        or not isinstance(declared, list) or transport not in declared
    ):
        raise ValueError("Receiving Session Host did not declare the selected transport")
    if transport == "acp.v1":
        from .ws_client import connect_websocket_host

        return await connect_websocket_host(support, state)
    port = state.get("port")
    if transport != "tcp-frame" or type(port) is not int or not 0 < port <= 65535:
        raise ValueError("Unsupported Session Host transport or missing compatibility port")
    return await SessionHostClient.connect(port=port)
