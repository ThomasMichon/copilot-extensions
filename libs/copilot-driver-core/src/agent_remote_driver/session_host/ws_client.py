"""Explicit selection of the packaged Session Host's resumable upgrade."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException
from websockets.typing import Subprotocol

from . import inspection
from . import protocol as proto
from .client import Hello, HostConnection
from .ws_front import CONTROL_PATH, IO_TIMEOUT, WebSocketMessages


async def connect_websocket_host(
    support: Mapping[str, Any], state: Mapping[str, Any],
) -> WebSocketHostClient:
    """Use capability documents from the exact receiving executable and Host.

    No fall back to a legacy socket is made if selection or the upgrade fails.
    Callers that explicitly select compatibility use SessionHostClient instead.
    """
    controls = support.get("websocket_host_control")
    if not isinstance(controls, list) or not any(type(item) is int and item == 1 for item in controls):
        raise ValueError("Receiving Session Host did not declare the resumable WebSocket")
    facts = state.get("websocket")
    if not isinstance(facts, dict) or facts.get("contract") != "acp.v1":
        raise ValueError("Selected Session Host did not publish a WebSocket endpoint")
    url, nonce = facts.get("host_control_url"), facts.get("nonce")
    if (
        not isinstance(url, str) or not isinstance(nonce, str) or not 0 < len(nonce) <= 256
        or nonce != state.get("nonce")
    ):
        raise ValueError("Incomplete Session Host WebSocket publication")
    endpoint = urlsplit(url)
    port = endpoint.port
    if not port or url != f"ws://127.0.0.1:{port}{CONTROL_PATH}":
        raise ValueError("Session Host WebSocket must use its published loopback route")
    return WebSocketHostClient(await _connect(url, nonce), url, nonce)


async def _connect(url: str, nonce: str) -> ClientConnection:
    scheme = "bear" + "er."
    try:
        socket = await connect(
            url, subprotocols=[Subprotocol("acp.v1"), Subprotocol(scheme + nonce)],
            proxy=None, compression=None, open_timeout=IO_TIMEOUT, close_timeout=2,
            max_size=proto.MAX_MESSAGE_BYTES, max_queue=4, write_limit=64 * 1024,
        )
    except (WebSocketException, OSError, TimeoutError, asyncio.TimeoutError, ValueError):
        raise ConnectionError("Session Host WebSocket upgrade refused or unavailable") from None
    if socket.subprotocol != "acp.v1":
        await socket.close(1002, "Missing ACP subprotocol")
        raise ConnectionError("Session Host WebSocket did not negotiate acp.v1")
    return socket


class WebSocketHostClient(HostConnection):
    def __init__(self, socket: ClientConnection, url: str, nonce: str) -> None:
        super().__init__(WebSocketMessages(socket))
        self._socket, self._url, self._nonce = socket, url, nonce

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Hello:
        expected = self._nonce.encode()
        if nonce and not secrets.compare_digest(nonce, expected):
            raise ValueError("Attach nonce does not match the selected WebSocket endpoint")
        return await asyncio.wait_for(super().attach(last_acked, nonce=expected), IO_TIMEOUT)

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        started = time.monotonic()
        nonce = secrets.token_hex(16)
        socket: ClientConnection | None = None

        async def exchange() -> dict[str, Any]:
            nonlocal socket
            socket = await _connect(self._url, self._nonce)
            messages = WebSocketMessages(socket)
            await messages.send(proto.MsgType.PING, inspection.probe_request(nonce, self._nonce))
            return inspection.probe_result(
                await messages.receive(), nonce, self._inspection_child_pid, started,
            )

        try:
            return await asyncio.wait_for(exchange(), timeout)
        except (TimeoutError, asyncio.TimeoutError):
            return {"state": "timed_out", "reason": "inspection-deadline"}
        except (ValueError, UnicodeError, OverflowError, RecursionError):
            return {"state": "invalid", "reason": "malformed-inspection-response"}
        except OSError:
            return {"state": "unavailable", "reason": "inspection-transport-unavailable"}
        finally:
            if socket is not None:
                await socket.close()

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._socket.close()

    async def detach(self, reapable: bool) -> Literal["input-unconfirmed"]:
        if not self._closed:
            try:
                with contextlib.suppress(OSError, TimeoutError, asyncio.TimeoutError):
                    await self._channel.send(proto.MsgType.DETACH, proto.pack_flag(reapable))
                    await asyncio.wait_for(self._socket.wait_closed(), IO_TIMEOUT)
            finally:
                await self.close()
        return "input-unconfirmed"
