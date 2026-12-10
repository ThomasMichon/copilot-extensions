"""ACP ``SessionDriver`` adapter over a ``core_v2`` ``ConnectedHost``.

Bridges a reconciled Copilot Driver SessionHost attachment
(``far_side_client.Attachment``) into ``AcpClient`` through
``session_host.acp_adapter.open_acp_streams`` while tracking the monotonically
increasing ``last_acked`` cursor and routing transport loss / child exit
callbacks cleanly to ``SessionActor``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agent_bridge.session_host.acp_adapter import AcpStreams, open_acp_streams

from .reconciler import ConnectedHost

log = logging.getLogger("agent-bridge.core-v2.acp-driver")

AcpClientFactory = Callable[..., Any]
StreamsOpener = Callable[..., Awaitable[AcpStreams]]


@dataclass(frozen=True)
class AcpDriverConfig:
    """Configuration for driving one ACP conversation over a ``ConnectedHost``."""

    cwd: str
    acp_session_id: str | None = None
    mcp_servers: tuple[dict[str, Any], ...] | None = None
    on_acp_event: Callable[[str, dict[str, Any]], None] | None = None
    permission_callback: Any | None = None
    suppress_replay: bool = True
    initial_last_acked: int = 0


class _TrackingHostClient:
    """Proxy over ``SessionHostClient`` that tracks the highest ACKed frame seq."""

    def __init__(self, inner: Any, *, initial_acked: int = 0) -> None:
        self._inner = inner
        self.last_acked = max(0, int(initial_acked))

    @property
    def child_alive(self) -> bool:
        return bool(getattr(self._inner, "child_alive", True))

    @property
    def child_exit_code(self) -> int:
        return int(getattr(self._inner, "child_exit_code", 0))

    async def frames(self) -> AsyncIterator[tuple[int, bytes]]:
        async for seq, data in self._inner.frames():
            yield int(seq), data

    async def ack(self, seq: int) -> None:
        await self._inner.ack(seq)
        if seq > self.last_acked:
            self.last_acked = int(seq)

    async def write(self, data: bytes) -> None:
        await self._inner.write(data)


def _default_acp_client_factory(
    *,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    permission_callback: Any | None = None,
) -> Any:
    from agent_bridge.acp_client import AcpClient

    return AcpClient(on_event=on_event, on_permission=permission_callback)


class AcpSessionDriver:
    """``SessionDriver`` implementation over a ``ConnectedHost`` and ``AcpClient``."""

    def __init__(
        self,
        connected: ConnectedHost,
        config: AcpDriverConfig,
        *,
        acp_client_factory: AcpClientFactory | None = None,
        streams_opener: StreamsOpener = open_acp_streams,
        on_transport_lost: Callable[[], None] | None = None,
        on_child_exit: Callable[[int], None] | None = None,
    ) -> None:
        self._connected = connected
        self._config = config
        self._acp_client_factory = acp_client_factory or _default_acp_client_factory
        self._streams_opener = streams_opener
        self._on_transport_lost = on_transport_lost
        self._on_child_exit = on_child_exit

        raw_client = getattr(connected.attachment, "client", connected.attachment)
        self._tracking = _TrackingHostClient(
            raw_client,
            initial_acked=config.initial_last_acked,
        )
        self._acp_session_id: str | None = config.acp_session_id
        self._child_exit_code: int | None = None
        self._streams: AcpStreams | None = None
        self._acp_client: Any = None
        self._connect_lock = asyncio.Lock()
        self._closed = False
        self._client_closed = False
        self._streams_closed = False
        self._host_closed = False

    @property
    def last_acked(self) -> int:
        return self._tracking.last_acked

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session_id

    @property
    def child_exit_code(self) -> int | None:
        return self._child_exit_code

    def _handle_transport_lost(self) -> None:
        client = self._acp_client
        mark_lost = getattr(client, "mark_transport_lost", None) if client is not None else None
        if callable(mark_lost):
            try:
                mark_lost("session-host transport dropped")
            except Exception:
                log.debug("acp client mark_transport_lost raised", exc_info=True)
        if self._on_transport_lost is not None:
            try:
                self._on_transport_lost()
            except Exception:
                log.debug("on_transport_lost callback raised", exc_info=True)

    def _handle_child_exit(self, exit_code: int) -> None:
        self._child_exit_code = int(exit_code)
        if self._on_child_exit is not None:
            try:
                self._on_child_exit(int(exit_code))
            except Exception:
                log.debug("on_child_exit callback raised", exc_info=True)

    async def connect(self) -> str:
        """Initialize ACP streams and create/load the ACP conversation idempotently."""
        async with self._connect_lock:
            if self._closed:
                raise RuntimeError("AcpSessionDriver is closed")
            if self._acp_client is not None and self._acp_session_id is not None:
                return self._acp_session_id

            streams: AcpStreams | None = None
            client: Any = None
            try:
                streams = await self._streams_opener(
                    self._tracking,
                    start_from=self._tracking.last_acked,
                    auto_ack=True,
                )
                streams.on_transport_lost = self._handle_transport_lost
                streams.on_child_exit = self._handle_child_exit

                client = self._acp_client_factory(
                    on_event=self._config.on_acp_event,
                    permission_callback=self._config.permission_callback,
                )
                hello = getattr(self._connected.attachment, "hello", None)
                child_pid = getattr(hello, "child_pid", None)
                await client.start_streams(
                    streams.reader,
                    streams.writer,
                    child_pid=child_pid if isinstance(child_pid, int) and child_pid > 0 else None,
                )

                mcp_list = (
                    list(self._config.mcp_servers)
                    if self._config.mcp_servers is not None
                    else None
                )
                if self._acp_session_id is not None:
                    await client.load_session(
                        cwd=self._config.cwd,
                        session_id=self._acp_session_id,
                        suppress_replay=self._config.suppress_replay,
                        mcp_servers=mcp_list,
                    )
                else:
                    created_id = await client.new_session(
                        cwd=self._config.cwd,
                        mcp_servers=mcp_list,
                    )
                    if not isinstance(created_id, str) or not created_id.strip():
                        raise RuntimeError("ACP new_session returned an empty session ID")
                    self._acp_session_id = created_id

                if self._closed:
                    raise RuntimeError("AcpSessionDriver closed during connect")
                self._streams = streams
                self._acp_client = client
                self._client_closed = False
                self._streams_closed = False
                return self._acp_session_id
            except BaseException:
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.shutdown()
                if streams is not None:
                    with contextlib.suppress(Exception):
                        await streams.aclose()
                raise

    async def run_turn(
        self,
        prompt: str,
        *,
        dedup_key: str | None = None,
    ) -> dict[str, Any]:
        """Connect (if needed) and execute one ACP prompt turn."""
        acp_sid = await self.connect()
        client = self._acp_client
        if client is None:
            raise RuntimeError("AcpSessionDriver is not connected")
        raw = await client.send_prompt(prompt)
        result: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {"result": raw}
        result.setdefault("acp_session_id", acp_sid)
        result["last_acked"] = self.last_acked
        if dedup_key is not None:
            result.setdefault("dedup_key", dedup_key)
        return result

    async def interrupt(self) -> None:
        """Cancel an in-flight ACP prompt turn without killing the SessionHost."""
        client = self._acp_client
        if client is None:
            return
        cancel = getattr(client, "cancel_prompt", None)
        if callable(cancel):
            await cancel()

    async def close(self) -> None:
        """Detach ACP client, close stream relays, and close the ``ConnectedHost`` idempotently.

        Host-mode ``AcpClient.shutdown()`` detaches only; the detached SessionHost
        and its child keep running across bridge restarts.
        """
        self._closed = True
        try:
            if self._acp_client is not None and not self._client_closed:
                await self._acp_client.shutdown()
                self._client_closed = True
        finally:
            try:
                if self._streams is not None and not self._streams_closed:
                    await self._streams.aclose()
                    self._streams_closed = True
            finally:
                if not self._host_closed:
                    await self._connected.close()
                    self._host_closed = True
