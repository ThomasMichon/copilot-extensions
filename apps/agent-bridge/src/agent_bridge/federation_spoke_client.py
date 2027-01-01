"""Persistent outbound federation client (WebSocket primary + HTTP/SSE fallback) for Spoke mode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import ssl
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import ValidationError

from . import __version__
from .federation_bridge_projection import BridgeInventoryPublication
from .federation_config import FederationSpokeConfig, build_federation_auth_headers
from .federation_freshness import CAPABILITY, VERSION, CoveragePublication
from .federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS,
    BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
    COLLECTION_SNAPSHOTS,
    COLLECTION_SNAPSHOTS_VERSION,
    FEDERATION_CAPABILITY,
    FEDERATION_CAPABILITY_VERSION,
    FEDERATION_PROTOCOL_VERSION,
    FLEET_BRIDGE_REFLECTION,
    FLEET_BRIDGE_REFLECTION_VERSION,
    FleetReflectionDeltaFrame,
    FleetReflectionResyncFrame,
    FleetReflectionSnapshotFrame,
    HelloAckFrame,
    HelloFrame,
    PingFrame,
    PongFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from .protocol import HTTP_PROTOCOL_VERSION

log = logging.getLogger("agent-bridge.federation.spoke")

_WS_FALLBACK_STATUSES = frozenset({400, 404, 405, 426, 501, 502})
_AUTH_FAILURE_STATUSES = frozenset({401, 403})
_MAX_CONCURRENT_RPCS = 32
_RPC_ADMISSION_CAP = 64
_RPC_RESULT_CACHE_CAP = 256
_OUTBOUND_QUEUE_MAX = 2048


class _WsFallbackNeeded(Exception):
    """Raised when WS upgrade is rejected by a non-WS proxy and HTTP/SSE fallback should run."""


class _EpochResetRequested(Exception):
    """Raised internally to tear down the current link and reconnect under a new spoke epoch."""


def _make_unverified_ssl_context(url: str) -> ssl.SSLContext | None:
    if not url.lower().startswith(("wss://", "https://")):
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _rpc_fingerprint(frame: RpcRequestFrame) -> str:
    return json.dumps(
        {
            "method": frame.method,
            "path": frame.path,
            "query": frame.query,
            "body": frame.body,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


class FederationSpokeClient:
    """Maintain one persistent outbound link from a spoke daemon to its configured hub.

    Primary transport is WebSocket (``/api/v1/federation/ws``) with application-level
    ``PingFrame``/``PongFrame`` liveness checks, exponential reconnect backoff with
    jitter, bounded outbound queuing, bounded fixed-worker RPC admission, and
    idempotent ``rpc_id`` coalescing/replay. When an intermediary rejects WebSocket
    upgrade with a non-auth HTTP status, the client falls back to the hub's HTTP +
    SSE command channel for that cycle.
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
        should_reconnect: Callable[[], Awaitable[bool]] | None = None,
        ws_connector: Callable[..., Any] | None = None,
        http_client_factory: Callable[[dict[str, str]], httpx.AsyncClient] | None = None,
        max_queue_size: int = _OUTBOUND_QUEUE_MAX,
        max_concurrent_rpcs: int = _MAX_CONCURRENT_RPCS,
        rpc_admission_cap: int = _RPC_ADMISSION_CAP,
        reply_queue_cap: int | None = None,
        ws_send_timeout_s: float | None = None,
        command_read_timeout_s: float | None = None,
        publish_freshness: bool = False,
        publish_bridge_inventory: bool = False,
        on_bridge_inventory_resync: Callable[[], None] | None = None,
        reflect_fleet_bridges: bool = False,
        on_reflection_frame: Callable[[Any], Any] | None = None,
    ) -> None:
        self.config = config
        self.spoke_id = spoke_id
        self.epoch = epoch
        self._rpc_handler = rpc_handler
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._should_reconnect = should_reconnect
        self._ws_connector = ws_connector
        self._http_client_factory = http_client_factory
        self._max_queue_size = max(16, max_queue_size)
        self._max_rpc_workers = max(1, max_concurrent_rpcs)
        self._rpc_admission_cap = max(1, rpc_admission_cap)
        self._reply_queue_cap = max(
            1,
            reply_queue_cap if reply_queue_cap is not None else max(self._rpc_admission_cap * 2, 16),
        )
        self._ws_send_timeout_s = ws_send_timeout_s
        self._command_read_timeout_s = command_read_timeout_s
        self._publish_freshness = publish_freshness
        self._publish_bridge_inventory = publish_bridge_inventory
        self._on_bridge_inventory_resync = on_bridge_inventory_resync
        self._reflect_fleet_bridges = reflect_fleet_bridges
        self._on_reflection_frame = on_reflection_frame

        self._outbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        self._rpc_queue: asyncio.Queue[tuple[RpcRequestFrame, str, float]] = asyncio.Queue(
            maxsize=self._rpc_admission_cap
        )
        self._rpc_inflight: dict[str, str] = {}
        self._rpc_results: OrderedDict[str, tuple[str, RpcResponseFrame]] = OrderedDict()
        self._rpc_workers: list[asyncio.Task[None]] = []
        self._active_reply_queue: asyncio.Queue[RpcResponseFrame] | None = None
        self._active_reply_ids: set[tuple[str, int]] | None = None
        self._reply_dropped_count: int = 0

        self._stop_event = asyncio.Event()
        self._reconnect_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._reflection_resync_pending: tuple[str | None, int] | None = None
        self._tx_wake = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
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

    @property
    def reply_dropped_count(self) -> int:
        return self._reply_dropped_count

    def consume_overflow_flag(self) -> bool:
        flag = self._overflowed
        self._overflowed = False
        return flag

    def request_epoch_rotation(self, new_epoch: str) -> None:
        """Rotate to *new_epoch* and reconnect so the hub resets per-epoch watermarks."""
        self.epoch = new_epoch
        self._reconnect_event.set()

    def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._reconnect_event.clear()
        self._start_rpc_workers()
        self._runner_task = asyncio.create_task(
            self._run_loop(), name=f"federation-spoke-{self.spoke_id}"
        )

    async def stop(self) -> None:
        self._stop_event.set()
        self._reconnect_event.set()
        await self._notify_disconnected()
        task = self._runner_task
        self._runner_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._clear_active_replies()
        await self._stop_rpc_workers()

    async def wait_connected(self, timeout: float = 10.0) -> bool:
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def outbound_room(self) -> int:
        return self._outbound.maxsize - self._outbound.qsize()

    def enqueue_frame(self, frame: Any) -> bool:
        """Enqueue an outbound federation frame without blocking callers."""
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
            self._tx_wake.set()
            return True
        except asyncio.QueueFull:
            self._overflowed = True
            return False

    def _clear_outbound(self) -> None:
        self._reflection_resync_pending = None
        self._tx_wake.clear()
        while not self._outbound.empty():
            try:
                self._outbound.get_nowait()
            except asyncio.QueueEmpty:
                break

    def enqueue_freshness(self, publication: CoveragePublication, *, sampled_at: float) -> bool:
        if self._reconnect_event.is_set():
            return False
        frame = StateDeltaFrame(
            spoke_id=self.spoke_id, epoch=self.epoch, kind=CAPABILITY,
            action="upsert", key=self.spoke_id, item=publication.model_dump(mode="json"),
        ).model_dump(mode="json")
        return self.enqueue_frame({**frame, "_coverage_sampled_at": sampled_at})

    def enqueue_bridge_inventory(
        self,
        publication: BridgeInventoryPublication,
        *,
        action: str = "upsert",
        sampled_at: float | None = None,
    ) -> bool:
        if self._reconnect_event.is_set():
            return False
        frame = StateDeltaFrame(
            spoke_id=self.spoke_id,
            epoch=self.epoch,
            kind="bridge_inventory",
            action="remove" if action == "remove" else "upsert",
            key=self.spoke_id,
            item=publication.model_dump(mode="json", exclude_none=True),
        ).model_dump(mode="json")
        if sampled_at is not None and action != "remove":
            frame["_bridge_inventory_sampled_at"] = sampled_at
        return self.enqueue_frame(frame)

    def request_reflection_resync(self, hub_epoch: str | None, last_seq: int) -> bool:
        if self._reconnect_event.is_set() or not self.connected:
            return False
        self._reflection_resync_pending = (hub_epoch, last_seq)
        self._tx_wake.set()
        return True

    @staticmethod
    def _prepare_outbound(payload: dict[str, Any]) -> dict[str, Any]:
        sampled_at = payload.pop("_coverage_sampled_at", None)
        if sampled_at is not None:
            elapsed = max(0.0, time.monotonic() - sampled_at)
            publication = CoveragePublication.model_validate(payload["item"])
            payload["item"]["sources"] = [
                source.aged(elapsed).model_dump(mode="json") for source in publication.sources
            ]
        bi_sampled_at = payload.pop("_bridge_inventory_sampled_at", None)
        if bi_sampled_at is not None and isinstance(payload.get("item"), dict):
            queue_wait = max(0.0, time.monotonic() - bi_sampled_at)
            base_elapsed = float(payload["item"].get("sample_elapsed_s") or 0.0)
            payload["item"]["sample_elapsed_s"] = base_elapsed + queue_wait
        return payload

    def _build_hello(self) -> HelloFrame:
        return HelloFrame(
            spoke_id=self.spoke_id,
            machine=self.config.machine,
            environment=self.config.environment,
            route_host=self.config.route_host,
            bridge_version=__version__,
            http_protocol_version=HTTP_PROTOCOL_VERSION,
            epoch=self.epoch,
            capabilities={
                FEDERATION_CAPABILITY: FEDERATION_CAPABILITY_VERSION,
                COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION,
                **(
                    {BRIDGE_INVENTORY_SNAPSHOTS: BRIDGE_INVENTORY_SNAPSHOTS_VERSION}
                    if self._publish_bridge_inventory
                    else {}
                ),
                **(
                    {FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION}
                    if self._reflect_fleet_bridges
                    else {}
                ),
                **({CAPABILITY: VERSION} if self._publish_freshness else {}),
            },
        )

    def _start_rpc_workers(self) -> None:
        if self._rpc_workers:
            return
        worker_count = min(self._max_rpc_workers, 8)
        for idx in range(worker_count):
            worker = asyncio.create_task(
                self._rpc_worker_loop(),
                name=f"federation-rpc-worker-{self.spoke_id}-{idx}",
            )
            self._rpc_workers.append(worker)

    async def _stop_rpc_workers(self) -> None:
        workers = list(self._rpc_workers)
        self._rpc_workers.clear()
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        while not self._rpc_queue.empty():
            try:
                self._rpc_queue.get_nowait()
                self._rpc_queue.task_done()
            except asyncio.QueueEmpty:
                break
        self._rpc_inflight.clear()

    def _clear_active_replies(self) -> None:
        reply_q = self._active_reply_queue
        if reply_q is not None:
            while not reply_q.empty():
                try:
                    reply_q.get_nowait()
                    reply_q.task_done()
                except asyncio.QueueEmpty:
                    break
        if self._active_reply_ids is not None:
            self._active_reply_ids.clear()
        self._active_reply_queue = None
        self._active_reply_ids = None

    def _enqueue_reply(self, resp: RpcResponseFrame) -> bool:
        """Enqueue one RPC reply into the active bounded reply queue, coalescing duplicates."""
        reply_q = self._active_reply_queue
        reply_ids = self._active_reply_ids
        if reply_q is None or reply_ids is None:
            return False
        key = (resp.rpc_id, resp.status_code)
        if key in reply_ids:
            return True
        try:
            reply_q.put_nowait(resp)
        except asyncio.QueueFull:
            self._reply_dropped_count += 1
            log.warning(
                "Federation RPC reply queue saturated (cap=%d); dropping reply for %s",
                self._reply_queue_cap,
                resp.rpc_id,
            )
            return False
        reply_ids.add(key)
        return True

    def _cache_rpc_result(self, rpc_id: str, fingerprint: str, response: RpcResponseFrame) -> None:
        self._rpc_results[rpc_id] = (fingerprint, response)
        self._rpc_results.move_to_end(rpc_id)
        while len(self._rpc_results) > _RPC_RESULT_CACHE_CAP:
            self._rpc_results.popitem(last=False)

    async def _rpc_worker_loop(self) -> None:
        while not self._stop_event.is_set():
            frame, fingerprint, deadline = await self._rpc_queue.get()
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    resp = RpcResponseFrame(
                        rpc_id=frame.rpc_id,
                        status_code=504,
                        error="Spoke RPC expired in admission queue before execution",
                    )
                else:
                    budgeted_frame = frame.model_copy(update={"timeout_s": remaining})
                    try:
                        resp = await self._rpc_handler(budgeted_frame)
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
                self._cache_rpc_result(frame.rpc_id, fingerprint, resp)
                self._enqueue_reply(resp)
            finally:
                self._rpc_inflight.pop(frame.rpc_id, None)
                self._rpc_queue.task_done()

    def _admit_rpc(self, frame: RpcRequestFrame) -> None:
        """Admit an inbound RPC with idempotency, coalescing, and bounded reply delivery."""
        fingerprint = _rpc_fingerprint(frame)

        cached = self._rpc_results.get(frame.rpc_id)
        if cached is not None:
            cached_fp, cached_resp = cached
            if cached_fp != fingerprint:
                self._enqueue_reply(
                    RpcResponseFrame(
                        rpc_id=frame.rpc_id,
                        status_code=409,
                        error="Conflicting reuse of rpc_id with different request payload",
                    )
                )
                return
            self._rpc_results.move_to_end(frame.rpc_id)
            self._enqueue_reply(cached_resp)
            return

        inflight_fp = self._rpc_inflight.get(frame.rpc_id)
        if inflight_fp is not None:
            if inflight_fp != fingerprint:
                self._enqueue_reply(
                    RpcResponseFrame(
                        rpc_id=frame.rpc_id,
                        status_code=409,
                        error="Conflicting reuse of in-flight rpc_id with different request payload",
                    )
                )
            # Identical duplicate of an in-flight RPC coalesces onto the single worker reply.
            return

        deadline = time.monotonic() + min(frame.timeout_s, self.config.rpc_timeout_s)
        try:
            self._rpc_queue.put_nowait((frame, fingerprint, deadline))
        except asyncio.QueueFull:
            self._enqueue_reply(
                RpcResponseFrame(
                    rpc_id=frame.rpc_id,
                    status_code=503,
                    error="Spoke RPC admission queue saturated; retry shortly",
                )
            )
            return
        self._rpc_inflight[frame.rpc_id] = fingerprint

    async def _drain_http_replies(
        self, reply_queue: asyncio.Queue[RpcResponseFrame], *, timeout: float = 5.0
    ) -> None:
        deadline = time.monotonic() + timeout
        while (
            self._rpc_inflight
            and not self._stop_event.is_set()
            and not self._reconnect_event.is_set()
        ):
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(0.01)
        if self._stop_event.is_set() or self._reconnect_event.is_set():
            return
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            return
        join_task = asyncio.create_task(reply_queue.join())
        stop_wait = asyncio.create_task(self._stop_event.wait())
        reconnect_wait = asyncio.create_task(self._reconnect_event.wait())
        wait_tasks = [join_task, stop_wait, reconnect_wait]
        try:
            await asyncio.wait(
                wait_tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for t in wait_tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*wait_tasks, return_exceptions=True)

    async def _notify_disconnected(self) -> None:
        was_active = self._connected_event.is_set() or self._transport_mode != "disconnected"
        self._connected_event.clear()
        self._transport_mode = "disconnected"
        self._clear_active_replies()
        if was_active and self._on_disconnected is not None:
            with contextlib.suppress(Exception):
                await self._on_disconnected()

    async def _run_loop(self) -> None:
        backoff = self.config.reconnect_min_s
        while not self._stop_event.is_set():
            if self._should_reconnect is not None:
                try:
                    allowed = await self._should_reconnect()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    allowed = True
                if not allowed:
                    log.info(
                        "Federation spoke %s yielded active ownership; stopping reconnect loop",
                        self.spoke_id,
                    )
                    return
            self._reconnect_event.clear()
            cycle_started = time.monotonic()
            immediate_reconnect = False
            try:
                if self.config.uses_gateway:
                    headers: dict[str, str] = {}
                    await self._run_ws_cycle(headers)
                else:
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
            except _EpochResetRequested:
                immediate_reconnect = True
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
                await self._notify_disconnected()

            if self._stop_event.is_set():
                break
            if immediate_reconnect:
                backoff = self.config.reconnect_min_s
                continue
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
        if self.config.uses_gateway:
            from .federation_gateway_client import make_gateway_ws_connector

            gw_cfg = self.config.resolve_gateway_config()
            return make_gateway_ws_connector(gw_cfg)(ws_url, headers)
        from .remote_acp_ws import _NoRedirectConnect

        connect_kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "open_timeout": 15.0,
            "ping_interval": None,
            "max_size": 16 * 1024 * 1024,
        }
        # Only pass an explicit SSLContext when verify_tls is disabled; omitting
        # ssl lets websockets apply verified default TLS for wss:// endpoints.
        if not self.config.verify_tls:
            ssl_ctx = _make_unverified_ssl_context(ws_url)
            if ssl_ctx is not None:
                connect_kwargs["ssl"] = ssl_ctx
        return _NoRedirectConnect(ws_url, **connect_kwargs)

    def _make_http_client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(headers)
        return httpx.AsyncClient(
            base_url=self.config.http_base_url(),
            headers=headers,
            verify=self.config.verify_tls,
            follow_redirects=False,
            timeout=httpx.Timeout(30.0, connect=10.0, read=30.0, write=15.0),
        )

    async def _run_ws_cycle(self, headers: dict[str, str]) -> None:
        ws_url = (
            self.config.resolve_gateway_config().ws_url()
            if self.config.uses_gateway
            else self.config.ws_url()
        )
        try:
            ctx = self._open_ws_context(ws_url, headers)
            ws = await ctx.__aenter__()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is None:
                status = getattr(exc, "status_code", None)
            if status in _WS_FALLBACK_STATUSES and not self.config.uses_gateway:
                raise _WsFallbackNeeded(f"HTTP {status}") from exc
            if status in _AUTH_FAILURE_STATUSES:
                raise PermissionError(
                    f"Federation hub rejected spoke auth (HTTP {status})"
                ) from exc
            raise

        try:
            self._clear_outbound()
            hello = self._build_hello()
            await asyncio.wait_for(ws.send(hello.model_dump_json()), timeout=15.0)
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=15.0)
            ack = parse_wire_frame(json.loads(raw_ack))
            if not isinstance(ack, HelloAckFrame):
                raise RuntimeError(f"Expected hello_ack from hub, got {ack.type!r}")
            if ack.protocol_version != FEDERATION_PROTOCOL_VERSION:
                raise RuntimeError(
                    f"Unsupported federation hub protocol_version={ack.protocol_version!r} "
                    f"(expected {FEDERATION_PROTOCOL_VERSION})"
                )
            self._hub_id = ack.hub_id
            self._hub_epoch = ack.hub_epoch
            self._transport_mode = "ws"
            self._last_error = None
            if self._on_connected is not None:
                await self._on_connected(ack)
            self._connected_event.set()

            send_lock = asyncio.Lock()
            last_pong_at = time.monotonic()
            ack_hb = ack.heartbeat_interval_s or self.config.heartbeat_interval_s
            hb_interval = max(1.0, min(self.config.heartbeat_interval_s, ack_hb))
            pong_deadline = max(hb_interval * 3.0, 30.0)
            send_timeout = (
                self._ws_send_timeout_s
                if self._ws_send_timeout_s is not None
                else max(5.0, min(hb_interval, 15.0))
            )

            reply_queue: asyncio.Queue[RpcResponseFrame] = asyncio.Queue(
                maxsize=self._reply_queue_cap
            )
            reply_ids: set[tuple[str, int]] = set()
            self._active_reply_queue = reply_queue
            self._active_reply_ids = reply_ids

            async def _send_json(payload: dict[str, Any]) -> None:
                await asyncio.wait_for(send_lock.acquire(), timeout=send_timeout)
                try:
                    raw = json.dumps(
                        self._prepare_outbound(payload), separators=(",", ":"), default=str,
                    )
                    await asyncio.wait_for(ws.send(raw), timeout=send_timeout)
                finally:
                    send_lock.release()

            async def _send_rpc_reply(resp: RpcResponseFrame) -> None:
                await _send_json(resp.model_dump(mode="json"))

            async def _reply_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    try:
                        resp = await asyncio.wait_for(reply_queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    reply_ids.discard((resp.rpc_id, resp.status_code))
                    try:
                        await _send_rpc_reply(resp)
                    finally:
                        reply_queue.task_done()

            async def _rx_loop() -> None:
                nonlocal last_pong_at
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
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
                        if (
                            frame.resync_bridge_inventory
                            and self._on_bridge_inventory_resync is not None
                        ):
                            self._on_bridge_inventory_resync()
                    elif isinstance(frame, PingFrame):
                        last_pong_at = time.monotonic()
                        await _send_json(PongFrame(spoke_id=self.spoke_id).model_dump(mode="json"))
                    elif isinstance(frame, RpcRequestFrame):
                        self._admit_rpc(frame)
                    elif isinstance(
                        frame, (FleetReflectionSnapshotFrame, FleetReflectionDeltaFrame)
                    ):
                        if self._on_reflection_frame is not None:
                            self._on_reflection_frame(frame)

            async def _tx_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    self._tx_wake.clear()
                    if self._reflection_resync_pending is not None:
                        resync_epoch, resync_seq = self._reflection_resync_pending
                        self._reflection_resync_pending = None
                        await _send_json(
                            FleetReflectionResyncFrame(
                                spoke_id=self.spoke_id,
                                hub_epoch=resync_epoch,
                                last_seq=resync_seq,
                            ).model_dump(mode="json")
                        )
                        continue
                    try:
                        payload = self._outbound.get_nowait()
                    except asyncio.QueueEmpty:
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self._tx_wake.wait(), timeout=0.5)
                        continue
                    await _send_json(payload)

            async def _heartbeat_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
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
                asyncio.create_task(_reply_loop(), name=f"fed-ws-reply-{self.spoke_id}"),
                asyncio.create_task(_heartbeat_loop(), name=f"fed-ws-hb-{self.spoke_id}"),
            ]
            stop_wait = asyncio.create_task(self._stop_event.wait())
            reconnect_wait = asyncio.create_task(self._reconnect_event.wait())
            all_tasks = [*tasks, stop_wait, reconnect_wait]
            done: set[asyncio.Task[Any]] = set()
            try:
                done, _pending = await asyncio.wait(
                    all_tasks, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                await self._notify_disconnected()
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
            if reconnect_wait in done and not self._stop_event.is_set():
                raise _EpochResetRequested()
            for t in done:
                if t in (stop_wait, reconnect_wait) or t.cancelled():
                    continue
                task_exc = t.exception()
                if task_exc is not None:
                    raise task_exc
        finally:
            await self._notify_disconnected()
            with contextlib.suppress(Exception):
                await ctx.__aexit__(None, None, None)

    async def _run_http_fallback_cycle(self, headers: dict[str, str]) -> None:
        base_prefix = f"/api/v1/federation/spokes/{self.spoke_id}"
        async with self._make_http_client(headers) as client:
            self._clear_outbound()
            hello = self._build_hello()
            r = await client.post(f"{base_prefix}/hello", json=hello.model_dump(mode="json"))
            if r.status_code in _AUTH_FAILURE_STATUSES:
                raise PermissionError(
                    f"Federation hub rejected spoke HTTP hello ({r.status_code})"
                )
            r.raise_for_status()
            ack = HelloAckFrame.model_validate(r.json())
            if ack.protocol_version != FEDERATION_PROTOCOL_VERSION:
                raise RuntimeError(
                    f"Unsupported federation hub protocol_version={ack.protocol_version!r} "
                    f"(expected {FEDERATION_PROTOCOL_VERSION})"
                )
            self._hub_id = ack.hub_id
            self._hub_epoch = ack.hub_epoch
            self._transport_mode = "http_sse"
            self._last_error = None
            if self._on_connected is not None:
                await self._on_connected(ack)
            self._connected_event.set()

            ack_hb = ack.heartbeat_interval_s or self.config.heartbeat_interval_s
            hb_interval = max(1.0, min(self.config.heartbeat_interval_s, ack_hb))
            cmd_read_timeout = (
                self._command_read_timeout_s
                if self._command_read_timeout_s is not None
                else max(hb_interval * 3.0, 45.0)
            )

            reply_queue: asyncio.Queue[RpcResponseFrame] = asyncio.Queue(
                maxsize=self._reply_queue_cap
            )
            reply_ids: set[tuple[str, int]] = set()
            self._active_reply_queue = reply_queue
            self._active_reply_ids = reply_ids

            async def _send_rpc_reply(resp: RpcResponseFrame) -> None:
                reply_resp = await client.post(
                    f"{base_prefix}/rpc/{resp.rpc_id}",
                    json=resp.model_dump(mode="json"),
                )
                reply_resp.raise_for_status()

            async def _reply_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    try:
                        resp = await asyncio.wait_for(reply_queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    reply_ids.discard((resp.rpc_id, resp.status_code))
                    try:
                        await _send_rpc_reply(resp)
                    finally:
                        reply_queue.task_done()

            async def _tx_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    try:
                        payload = await asyncio.wait_for(self._outbound.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    payload = self._prepare_outbound(payload)
                    ftype = payload.get("type")
                    if ftype == "snapshot":
                        resp = await client.post(f"{base_prefix}/snapshot", json=payload)
                        resp.raise_for_status()
                    elif ftype == "state_delta":
                        resp = await client.post(f"{base_prefix}/delta", json=payload)
                        resp.raise_for_status()
                        if self._on_bridge_inventory_resync is not None:
                            with contextlib.suppress(ValueError):
                                body = resp.json()
                                if (
                                    isinstance(body, dict)
                                    and body.get("resync_bridge_inventory") is True
                                ):
                                    self._on_bridge_inventory_resync()
                    elif ftype in {"session_event", "live_session_event"}:
                        resp = await client.post(f"{base_prefix}/events", json=[payload])
                        resp.raise_for_status()
                    elif ftype == "rpc_response":
                        rpc_id = payload.get("rpc_id", "")
                        if rpc_id:
                            resp = await client.post(f"{base_prefix}/rpc/{rpc_id}", json=payload)
                            resp.raise_for_status()

            async def _heartbeat_loop() -> None:
                while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=hb_interval)
                        return
                    except asyncio.TimeoutError:
                        pass
                    resp = await client.post(
                        f"{base_prefix}/heartbeat", json={"epoch": self.epoch}
                    )
                    resp.raise_for_status()
                    if self._on_bridge_inventory_resync is not None:
                        with contextlib.suppress(ValueError):
                            body = resp.json()
                            if (
                                isinstance(body, dict)
                                and body.get("resync_bridge_inventory") is True
                            ):
                                self._on_bridge_inventory_resync()

            async def _commands_loop() -> None:
                sse_timeout = httpx.Timeout(
                    30.0, connect=10.0, read=cmd_read_timeout, write=15.0
                )
                async with client.stream(
                    "GET",
                    f"{base_prefix}/commands",
                    params={"epoch": self.epoch},
                    timeout=sse_timeout,
                ) as resp:
                    resp.raise_for_status()
                    event_name = ""
                    data_lines: list[str] = []
                    line_iter = resp.aiter_lines().__aiter__()
                    while not self._stop_event.is_set() and not self._reconnect_event.is_set():
                        try:
                            line = await asyncio.wait_for(
                                line_iter.__anext__(), timeout=cmd_read_timeout
                            )
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError as exc:
                            raise TimeoutError(
                                f"Federation HTTP/SSE command stream timed out after {cmd_read_timeout:.1f}s"
                            ) from exc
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
                                    self._admit_rpc(rpc_req)
                                except ValidationError:
                                    log.debug("Ignoring malformed fallback rpc_request")
                            event_name = ""
                            data_lines = []
                    if not self._stop_event.is_set():
                        await self._drain_http_replies(reply_queue)

            tasks = [
                asyncio.create_task(_tx_loop(), name=f"fed-http-tx-{self.spoke_id}"),
                asyncio.create_task(_reply_loop(), name=f"fed-http-reply-{self.spoke_id}"),
                asyncio.create_task(_heartbeat_loop(), name=f"fed-http-hb-{self.spoke_id}"),
                asyncio.create_task(_commands_loop(), name=f"fed-http-cmd-{self.spoke_id}"),
            ]
            stop_wait = asyncio.create_task(self._stop_event.wait())
            reconnect_wait = asyncio.create_task(self._reconnect_event.wait())
            all_tasks = [*tasks, stop_wait, reconnect_wait]
            done: set[asyncio.Task[Any]] = set()
            try:
                done, _pending = await asyncio.wait(
                    all_tasks, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
                self._clear_active_replies()
            if reconnect_wait in done and not self._stop_event.is_set():
                raise _EpochResetRequested()
            for t in done:
                if t in (stop_wait, reconnect_wait) or t.cancelled():
                    continue
                task_exc = t.exception()
                if task_exc is not None:
                    raise task_exc
