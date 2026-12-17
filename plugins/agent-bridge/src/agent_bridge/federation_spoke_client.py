"""Persistent outbound federation client (WebSocket primary + HTTP/SSE fallback) for Spoke mode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import ssl
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import ValidationError

from . import __version__
from .federation_config import FederationSpokeConfig, build_federation_auth_headers
from .federation_wire import (
    FEDERATION_CAPABILITY,
    FEDERATION_CAPABILITY_VERSION,
    HelloAckFrame,
    HelloFrame,
    PingFrame,
    PongFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    parse_wire_frame,
)
from .models import HTTP_PROTOCOL_VERSION

log = logging.getLogger("agent-bridge.federation.spoke")

_WS_FALLBACK_STATUSES = frozenset({400, 404, 405, 426, 501, 502})
_AUTH_FAILURE_STATUSES = frozenset({401, 403})
_MAX_CONCURRENT_RPCS = 32
_OUTBOUND_QUEUE_MAX = 2048


class _WsFallbackNeeded(Exception):
    """Raised when WS upgrade is rejected by a non-WS proxy and HTTP/SSE fallback should run."""


def _make_ssl_context(verify_tls: bool, url: str) -> ssl.SSLContext | None:
    if not url.lower().startswith(("wss://", "https://")):
        return None
    if verify_tls:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class FederationSpokeClient:
    """Maintain one persistent outbound link from a spoke daemon to its configured hub.

    Primary transport is WebSocket (``/api/v1/federation/ws``) with application-level
    ``PingFrame``/``PongFrame`` liveness checks, exponential reconnect backoff with
    jitter, bounded outbound queuing, and concurrent inbound RPC dispatch. When an
    intermediary rejects WebSocket upgrade with a non-auth HTTP status, the client
    falls back to the hub's HTTP + SSE command channel for that cycle.
    """

    def __init__(
        self,
        config: FederationSpokeConfig,
        *,
        spoke_id: str,
        epoch: str,
        rpc_handler: Callable[[RpcRequestFrame], Awaitable[RpcResponseFrame]],
        on_connected: Callable[[HelloAckFrame], Awaitable[None]] | None = None,
        on_disconnected: Callable[[], Awaitable[None]] | None = None,
        ws_connector: Callable[..., Any] | None = None,
        http_client_factory: Callable[[dict[str, str]], httpx.AsyncClient] | None = None,
        max_queue_size: int = _OUTBOUND_QUEUE_MAX,
        max_concurrent_rpcs: int = _MAX_CONCURRENT_RPCS,
    ) -> None:
        self.config = config
        self.spoke_id = spoke_id
        self.epoch = epoch
        self._rpc_handler = rpc_handler
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._ws_connector = ws_connector
        self._http_client_factory = http_client_factory
        self._max_queue_size = max(16, max_queue_size)
        self._rpc_sem = asyncio.Semaphore(max(1, max_concurrent_rpcs))

        self._outbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._inflight_rpcs: set[asyncio.Task[None]] = set()
        self._transport_mode: str = "disconnected"
        self._overflowed: bool = False
        self._last_error: str | None = None
        self._hub_id: str | None = None
        self._hub_epoch: str | None = None

    @property
    def connected(self) -> bool:
        return self._connected_event.is_set()

    @property
    def transport_mode(self) -> str:
        return self._transport_mode

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def hub_id(self) -> str | None:
        return self._hub_id

    @property
    def hub_epoch(self) -> str | None:
        return self._hub_epoch

    def consume_overflow_flag(self) -> bool:
        flag = self._overflowed
        self._overflowed = False
        return flag

    def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(
            self._run_loop(), name=f"federation-spoke-{self.spoke_id}"
        )

    async def stop(self) -> None:
        self._stop_event.set()
        self._connected_event.clear()
        task = self._runner_task
        self._runner_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._cancel_inflight_rpcs()

    async def wait_connected(self, timeout: float = 10.0) -> bool:
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def enqueue_frame(self, frame: Any) -> bool:
        """Enqueue an outbound federation frame without blocking callers.

        RPC responses are prioritized over best-effort state/event frames: when
        the bounded queue is full, the oldest queued frame is evicted and the
        overflow flag is raised so the runtime schedules a reconciling snapshot.
        """
        payload = frame.model_dump(mode="json") if hasattr(frame, "model_dump") else dict(frame)
        if self._outbound.full():
            is_rpc_reply = payload.get("type") == "rpc_response"
            if not is_rpc_reply:
                self._overflowed = True
                return False
            with contextlib.suppress(asyncio.QueueEmpty):
                self._outbound.get_nowait()
                self._overflowed = True
        try:
            self._outbound.put_nowait(payload)
            return True
        except asyncio.QueueFull:
            self._overflowed = True
            return False

    def _clear_outbound_non_rpc(self) -> None:
        while not self._outbound.empty():
            try:
                self._outbound.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _build_hello(self) -> HelloFrame:
        return HelloFrame(
            spoke_id=self.spoke_id,
            machine=self.config.machine,
            environment=self.config.environment,
            bridge_version=__version__,
            http_protocol_version=HTTP_PROTOCOL_VERSION,
            epoch=self.epoch,
            capabilities={FEDERATION_CAPABILITY: FEDERATION_CAPABILITY_VERSION},
        )

    async def _cancel_inflight_rpcs(self) -> None:
        if not self._inflight_rpcs:
            return
        tasks = list(self._inflight_rpcs)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight_rpcs.clear()

    def _spawn_rpc(
        self,
        frame: RpcRequestFrame,
        send_reply: Callable[[RpcResponseFrame], Awaitable[None]],
    ) -> None:
        async def _worker() -> None:
            async with self._rpc_sem:
                try:
                    resp = await self._rpc_handler(frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning(
                        "Inbound RPC %s (%s %s) failed",
                        frame.rpc_id,
                        frame.method,
                        frame.path,
                        exc_info=True,
                    )
                    resp = RpcResponseFrame(
                        rpc_id=frame.rpc_id,
                        status_code=500,
                        error=f"Spoke RPC execution failed: {exc}",
                    )
                with contextlib.suppress(Exception):
                    await send_reply(resp)

        task = asyncio.create_task(_worker(), name=f"federation-rpc-{frame.rpc_id}")
        self._inflight_rpcs.add(task)
        task.add_done_callback(self._inflight_rpcs.discard)

    async def _run_loop(self) -> None:
        backoff = self.config.reconnect_min_s
        while not self._stop_event.is_set():
            cycle_started = time.monotonic()
            try:
                token = await asyncio.to_thread(self.config.resolve_token)
                headers = build_federation_auth_headers(token)
                try:
                    await self._run_ws_cycle(headers)
                except _WsFallbackNeeded as exc:
                    log.info(
                        "Federation WS upgrade unavailable (%s); falling back to HTTP/SSE",
                        exc,
                    )
                    await self._run_http_fallback_cycle(headers)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                log.warning(
                    "Federation spoke %s link disconnected: %s",
                    self.spoke_id,
                    exc,
                )
            finally:
                was_connected = self._connected_event.is_set()
                self._connected_event.clear()
                self._transport_mode = "disconnected"
                await self._cancel_inflight_rpcs()
                if was_connected and self._on_disconnected is not None:
                    with contextlib.suppress(Exception):
                        await self._on_disconnected()

            if self._stop_event.is_set():
                break
            # Reset backoff if the link stayed healthy for at least one heartbeat cycle.
            if time.monotonic() - cycle_started >= max(self.config.heartbeat_interval_s, 5.0):
                backoff = self.config.reconnect_min_s
            jitter = 0.8 + (secrets.randbelow(401) / 1000.0)
            delay = min(self.config.reconnect_max_s, backoff) * jitter
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                pass
            backoff = min(self.config.reconnect_max_s, backoff * 2.0)

    def _open_ws_context(self, ws_url: str, headers: dict[str, str]) -> Any:
        if self._ws_connector is not None:
            return self._ws_connector(ws_url, headers)
        import websockets

        ssl_ctx = _make_ssl_context(self.config.verify_tls, ws_url)
        return websockets.connect(
            ws_url,
            additional_headers=headers,
            ssl=ssl_ctx,
            open_timeout=15.0,
            ping_interval=None,
            max_size=16 * 1024 * 1024,
        )

    def _make_http_client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(headers)
        return httpx.AsyncClient(
            base_url=self.config.http_base_url(),
            headers=headers,
            verify=self.config.verify_tls,
            timeout=httpx.Timeout(30.0, read=None),
        )

    async def _run_ws_cycle(self, headers: dict[str, str]) -> None:
        ws_url = self.config.ws_url()
        try:
            ctx = self._open_ws_context(ws_url, headers)
            ws = await ctx.__aenter__()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is None:
                status = getattr(exc, "status_code", None)
            if status in _WS_FALLBACK_STATUSES:
                raise _WsFallbackNeeded(f"HTTP {status}") from exc
            if status in _AUTH_FAILURE_STATUSES:
                raise PermissionError(
                    f"Federation hub rejected spoke auth (HTTP {status})"
                ) from exc
            raise

        try:
            self._clear_outbound_non_rpc()
            hello = self._build_hello()
            await ws.send(hello.model_dump_json())
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=15.0)
            ack = parse_wire_frame(json.loads(raw_ack))
            if not isinstance(ack, HelloAckFrame):
                raise RuntimeError(f"Expected hello_ack from hub, got {ack.type!r}")
            self._hub_id = ack.hub_id
            self._hub_epoch = ack.hub_epoch
            self._transport_mode = "ws"
            self._last_error = None
            self._connected_event.set()
            if self._on_connected is not None:
                await self._on_connected(ack)

            send_lock = asyncio.Lock()
            last_pong_at = time.monotonic()
            ack_hb = ack.heartbeat_interval_s or self.config.heartbeat_interval_s
            hb_interval = max(1.0, min(self.config.heartbeat_interval_s, ack_hb))
            pong_deadline = max(hb_interval * 3.0, 30.0)

            async def _send_json(payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, separators=(",", ":"), default=str)
                async with send_lock:
                    await ws.send(raw)

            async def _send_rpc_reply(resp: RpcResponseFrame) -> None:
                await _send_json(resp.model_dump(mode="json"))

            async def _rx_loop() -> None:
                nonlocal last_pong_at
                while not self._stop_event.is_set():
                    raw = await ws.recv()
                    if raw is None:
                        return
                    try:
                        frame = parse_wire_frame(json.loads(raw))
                    except (ValueError, ValidationError):
                        log.debug("Ignoring malformed hub frame")
                        continue
                    if isinstance(frame, PongFrame):
                        last_pong_at = time.monotonic()
                    elif isinstance(frame, PingFrame):
                        last_pong_at = time.monotonic()
                        await _send_json(PongFrame(spoke_id=self.spoke_id).model_dump(mode="json"))
                    elif isinstance(frame, RpcRequestFrame):
                        self._spawn_rpc(frame, _send_rpc_reply)

            async def _tx_loop() -> None:
                while not self._stop_event.is_set():
                    try:
                        payload = await asyncio.wait_for(self._outbound.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    await _send_json(payload)

            async def _heartbeat_loop() -> None:
                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=hb_interval)
                        return
                    except asyncio.TimeoutError:
                        pass
                    if time.monotonic() - last_pong_at > pong_deadline:
                        raise TimeoutError(
                            f"Federation hub pong timeout after {pong_deadline:.1f}s"
                        )
                    await _send_json(PingFrame(spoke_id=self.spoke_id).model_dump(mode="json"))

            tasks = [
                asyncio.create_task(_rx_loop(), name=f"fed-ws-rx-{self.spoke_id}"),
                asyncio.create_task(_tx_loop(), name=f"fed-ws-tx-{self.spoke_id}"),
                asyncio.create_task(_heartbeat_loop(), name=f"fed-ws-hb-{self.spoke_id}"),
            ]
            stop_wait = asyncio.create_task(self._stop_event.wait())
            done, pending = await asyncio.wait(
                [*tasks, stop_wait], return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                if t is stop_wait:
                    continue
                exc = t.exception()
                if exc is not None:
                    raise exc
        finally:
            with contextlib.suppress(Exception):
                await ctx.__aexit__(None, None, None)

    async def _run_http_fallback_cycle(self, headers: dict[str, str]) -> None:
        base_prefix = f"/api/v1/federation/spokes/{self.spoke_id}"
        async with self._make_http_client(headers) as client:
            self._clear_outbound_non_rpc()
            hello = self._build_hello()
            r = await client.post(f"{base_prefix}/hello", json=hello.model_dump(mode="json"))
            if r.status_code in _AUTH_FAILURE_STATUSES:
                raise PermissionError(
                    f"Federation hub rejected spoke HTTP hello ({r.status_code})"
                )
            r.raise_for_status()
            ack = HelloAckFrame.model_validate(r.json())
            self._hub_id = ack.hub_id
            self._hub_epoch = ack.hub_epoch
            self._transport_mode = "http_sse"
            self._last_error = None
            self._connected_event.set()
            if self._on_connected is not None:
                await self._on_connected(ack)

            ack_hb = ack.heartbeat_interval_s or self.config.heartbeat_interval_s
            hb_interval = max(1.0, min(self.config.heartbeat_interval_s, ack_hb))

            async def _send_rpc_reply(resp: RpcResponseFrame) -> None:
                reply_resp = await client.post(
                    f"{base_prefix}/rpc/{resp.rpc_id}",
                    json=resp.model_dump(mode="json"),
                )
                reply_resp.raise_for_status()

            async def _tx_loop() -> None:
                while not self._stop_event.is_set():
                    try:
                        payload = await asyncio.wait_for(self._outbound.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    ftype = payload.get("type")
                    if ftype == "snapshot":
                        resp = await client.post(f"{base_prefix}/snapshot", json=payload)
                        resp.raise_for_status()
                    elif ftype == "state_delta":
                        resp = await client.post(f"{base_prefix}/delta", json=payload)
                        resp.raise_for_status()
                    elif ftype in {"session_event", "live_session_event"}:
                        resp = await client.post(f"{base_prefix}/events", json=[payload])
                        resp.raise_for_status()
                    elif ftype == "rpc_response":
                        rpc_id = payload.get("rpc_id", "")
                        if rpc_id:
                            resp = await client.post(f"{base_prefix}/rpc/{rpc_id}", json=payload)
                            resp.raise_for_status()

            async def _heartbeat_loop() -> None:
                while not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=hb_interval)
                        return
                    except asyncio.TimeoutError:
                        pass
                    resp = await client.post(
                        f"{base_prefix}/heartbeat", json={"epoch": self.epoch}
                    )
                    resp.raise_for_status()

            async def _commands_loop() -> None:
                async with client.stream(
                    "GET", f"{base_prefix}/commands", params={"epoch": self.epoch}
                ) as resp:
                    resp.raise_for_status()
                    event_name = ""
                    data_lines: list[str] = []
                    async for line in resp.aiter_lines():
                        if self._stop_event.is_set():
                            return
                        if line.startswith("event:"):
                            event_name = line[6:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].strip())
                        elif line == "":
                            if event_name == "rpc_request" and data_lines:
                                try:
                                    rpc_req = RpcRequestFrame.model_validate_json(
                                        "\n".join(data_lines)
                                    )
                                    self._spawn_rpc(rpc_req, _send_rpc_reply)
                                except ValidationError:
                                    log.debug("Ignoring malformed fallback rpc_request")
                            event_name = ""
                            data_lines = []
                    if self._inflight_rpcs and not self._stop_event.is_set():
                        await asyncio.gather(*list(self._inflight_rpcs), return_exceptions=True)

            tasks = [
                asyncio.create_task(_tx_loop(), name=f"fed-http-tx-{self.spoke_id}"),
                asyncio.create_task(_heartbeat_loop(), name=f"fed-http-hb-{self.spoke_id}"),
                asyncio.create_task(_commands_loop(), name=f"fed-http-cmd-{self.spoke_id}"),
            ]
            stop_wait = asyncio.create_task(self._stop_event.wait())
            done, pending = await asyncio.wait(
                [*tasks, stop_wait], return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                if t is stop_wait:
                    continue
                exc = t.exception()
                if exc is not None:
                    raise exc
