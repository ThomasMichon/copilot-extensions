"""Outbound SDK with one deployment-selected HTTP backend or bounded handler.

Credentials come from an embedding callback, never argv/environment/config data.
Reconnect creates a new admission; requests from a lost channel are never retried.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import ssl
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

import aiohttp
from yarl import URL

from .gateway_auth import make_proof
from .gateway_connect_route import GatewayTCPConnector, LoopbackRoute
from .gateway_legacy_interop import CanonicalJSON
from .gateway_service_channel import (
    BODY_BYTES, CHANNEL_REQUESTS, CHUNK_BYTES, ClientSocket, DEADLINE, FRAME_BYTES,
    REQUEST_HEADERS, RESPONSE_BYTES, RESPONSE_HEADERS, TransportError,
    binary, check, close_socket, headers, origin, response_status, send, shape, target,
    unpack, wire_headers,
)
from .gateway_service_context import METHODS, ServicePolicyError, identifier
from .machine_identity import PROFILE as MACHINE_PROFILE, machine_headers, make_machine_proof
from .planning import canonical as legacy_canonical
from .gateway_service_handler import (
    PROFILE, HandlerBinding, RelayOrigin, RequestLifetime, ServiceRequest, respond,
)
from .gateway_controller_services import (
    PROFILE as CONTROLLER_PROFILE, ControllerService, service_values, services as parse_services,
)
from .gateway_service_ws import (
    WS_HANDLER_PROFILE, ChannelWriter, ReassemblyBudget,
    WebSocketSession, is_orderly_ws_close_code, run_ws_handler,
    sanitize_ws_reason, valid_ws_close_code,
)

LOG = logging.getLogger(__name__)
canonical: CanonicalJSON = legacy_canonical
RequestSpec = tuple[str, str, dict[str, str], bytes, float, ServiceRequest | None]

def verified_tls(ca: str | None) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


@asynccontextmanager
async def channel_socket(
    session: aiohttp.ClientSession, uri: str, tls: ssl.SSLContext,
) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
    async with session.ws_connect(
        uri, ssl=tls, heartbeat=10, max_msg_size=FRAME_BYTES, compress=0,
        autoclose=False, timeout=aiohttp.ClientWSTimeout(ws_close=2),
    ) as ws:
        # aiohttp's decode_text=True overload is only published for Python 3.11+.
        text_socket = cast("aiohttp.ClientWebSocketResponse", ws)
        try:
            yield text_socket
        finally:
            await close_socket(text_socket)


@dataclass(eq=False)
class Exchange:
    id: str
    task: asyncio.Task[None] | None = None
    ack: asyncio.Future[None] | None = None
    sequence: int = 0
    request: ServiceRequest | None = None
    lifetime: RequestLifetime = field(default_factory=RequestLifetime, repr=False)

    def disconnect(self) -> None:
        self.lifetime.close()
        if self.request is not None:
            self.request.lifetime.close()


class ServiceConnector:
    """One explicit service assignment and backend; no issuer or provider login.

    ``access_token_callback`` is async and returns a current token. ``proof_key``
    is an externally provisioned P-256 private key accepted by make_proof.
    ``gateway_ca``/``backend_ca`` are optional explicit CA file references;
    omission uses platform trust, never disabled verification.
    Select exactly one of ``backend_origin`` and ``handler``. Only a handler
    negotiates channel-derived caller context; no identity headers are added
    to the HTTP backend path.
    """

    def __init__(self, *, slot: str, gateway_origin: str, backend_origin: str | None = None,
                 access_token_callback: Callable[[], Awaitable[str]] | None = None, proof_key: Any,
                 gateway_ca: str | None = None, backend_ca: str | None = None,
                 methods: frozenset[str] = METHODS,
                 handler: HandlerBinding | None = None,
                 machine_principal: str | None = None, machine_audience: str | None = None,
                 services: tuple[ControllerService, ...] | None = None,
                 gateway_route: LoopbackRoute | None = None) -> None:
        check(isinstance(slot, str) and 0 < len(slot) <= 128, "invalid-slot")
        check(bool(methods) and methods <= METHODS, "invalid-methods")
        self._machine = isinstance(machine_principal, str) and bool(machine_principal) \
            and isinstance(machine_audience, str) and bool(machine_audience)
        check((self._machine and access_token_callback is None)
              or (machine_principal is None and machine_audience is None
                  and callable(access_token_callback)), "invalid-token-source")
        self._principal, self._audience = machine_principal, machine_audience
        check((backend_origin is None) != (handler is None), "select-one-backend")
        check(handler is None or type(handler) is HandlerBinding, "invalid-handler")
        check(gateway_route is None or (
            type(gateway_route) is LoopbackRoute and handler is not None),
            "invalid-gateway-connect-route")
        self._gateway_route = gateway_route
        check(services is None or handler is not None, "controller-handler-required")
        self._websocket = handler is not None and handler.websocket_handle is not None
        check(not (self._websocket and services is not None), "unsupported-profile")
        self.services = (parse_services(service_values(services))
                         if services is not None else None)
        self._service_socket: aiohttp.ClientWebSocketResponse | None = None
        self._channel_writer: ChannelWriter | None = None
        self._ws_budget: ReassemblyBudget | None = None
        self._services_revision = 0
        self._services_ack: asyncio.Future[bool] | None = None
        self._services_lock = asyncio.Lock()
        self.slot = slot
        self.gateway = origin(gateway_origin)
        self.backend = origin(backend_origin, tls=False) if backend_origin is not None else None
        self.handler = handler
        self.methods = frozenset(methods)
        self._access, self._key = access_token_callback, proof_key
        self._gateway_tls, self._backend_tls = verified_tls(gateway_ca), verified_tls(backend_ca)
        self.connected = asyncio.Event()
        self.active: dict[str, Exchange] = {}
        self.retired: deque[str] = deque(maxlen=64)
        self.active_ws: dict[str, tuple[WebSocketSession, asyncio.Task[None]]] = {}
        self.retired_ws: deque[str] = deque(maxlen=128)
        self._connecting = False
        self._attached_lifetime = 0.0

    async def _json(self, response: aiohttp.ClientResponse) -> dict[str, Any]:
        check(response.status == 200, "gateway-admission-refused", 401)
        raw = bytearray()
        async for chunk in response.content.iter_chunked(4096):
            check(len(raw) + len(chunk) <= 16384, "gateway-response-limit")
            raw.extend(chunk)
        try:
            return unpack(raw.decode("utf-8"))
        except UnicodeError:
            raise TransportError("invalid-frame") from None

    async def _admit(self, session: aiohttp.ClientSession) -> str:
        controller = self.services is not None
        endpoint = "/_fleet/controller-challenge" if controller else (
            "/_fleet/machine-challenge" if self._machine else "/_fleet/challenge")
        async with session.get(self.gateway + endpoint,
                               ssl=self._gateway_tls, allow_redirects=False) as response:
            if controller:
                check(response.status == 200, "unsupported-controller-profile", 409)
            challenge = await self._json(response)
        if controller:
            check(set(challenge) == {"nonce", "profile"}
                  and challenge["profile"] == CONTROLLER_PROFILE
                  and type(challenge["nonce"]) is str
                  and re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge["nonce"]) is not None,
                  "unsupported-controller-profile", 409)
        else:
            shape(challenge, {"nonce", "profile"} if self._machine else {"nonce"})
            check(not self._machine or challenge["profile"] == MACHINE_PROFILE,
                  "unsupported-profile")
        uri = self.gateway + "/_fleet/service-admit"
        selected_profile = (
            WS_HANDLER_PROFILE if self._websocket else (PROFILE if self.handler else None)
        )
        payload: dict[str, object] = {"slot": self.slot, **(
            {"profile": CONTROLLER_PROFILE, "services": service_values(self.services)}
            if self.services is not None else (
                {"profile": selected_profile} if selected_profile is not None else {}
            ))}
        authenticated = {}
        if self._machine:
            assert self._principal is not None and self._audience is not None
            body = canonical(payload)
            proof = make_machine_proof(
                self._key, principal=self._principal, audience=self._audience,
                kind="service", resource=self.slot, method="POST", target_uri=uri,
                nonce=challenge["nonce"], body=body)
            authenticated = machine_headers(self._principal, proof)
        else:
            assert self._access is not None
            access = await asyncio.wait_for(self._access(), 5)
            check(isinstance(access, str) and 0 < len(access) <= 8192, "invalid-token-source")
            proof = make_proof(self._key, access, nonce=challenge["nonce"], target_uri=uri)
            body = canonical(payload | {"access": access, "proof": proof})
        async with session.post(uri, data=body, headers=authenticated,
                                ssl=self._gateway_tls, allow_redirects=False) as response:
            ticket = await self._json(response)
        shape(ticket, {"ticket"})
        token = ticket["ticket"]
        check(isinstance(token, str) and len(token) == 64)
        assert isinstance(token, str)
        return token

    def _request(self, value: dict[str, Any]) -> RequestSpec:
        names = {"type", "id", "method", "target", "headers", "body", "timeout"}
        if self.services is not None:
            names.update({"service", "origin"})
        shape(value, names | {"context"} if self.handler else names)
        check(value["type"] == "request"
              and isinstance(value["id"], str) and len(value["id"]) == 48)
        check(isinstance(value["method"], str) and value["method"] in self.methods,
              "method-denied")
        path, query = target(value["target"])
        selected = wire_headers(value["headers"], REQUEST_HEADERS)
        body = binary(value["body"], BODY_BYTES)
        timeout = value["timeout"]
        check(type(timeout) in (int, float) and 0 < timeout <= DEADLINE)
        request = None
        if self.handler:
            context = self.handler.context(value["context"], self.slot)
            if self.services is not None:
                try:
                    identifier(value["service"])
                except ServicePolicyError:
                    raise TransportError("invalid-controller-service") from None
            request = ServiceRequest(
                context, value["method"], path + query, tuple(selected.items()), body,
                response_limit=self.handler.response_limit,
                service=value["service"] if self.services is not None else None,
                origin=RelayOrigin.parse(value["origin"]) if self.services is not None else None)
        return value["method"], path + query, selected, body, timeout, request

    async def advertise(self, services: tuple[ControllerService, ...]) -> None:
        """Replace current observations on this channel; never admit a service."""
        selected = parse_services(service_values(services))
        async with self._services_lock:
            ws = self._service_socket
            check(self.services is not None and ws is not None and self.connected.is_set(),
                  "controller-channel-unavailable", 503)
            self.services = selected
            self._services_revision += 1
            ack: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._services_ack = ack
            assert ws is not None
            try:
                await send(ws, {"type": "services", "revision": self._services_revision,
                                "services": service_values(selected)})
                accepted = await asyncio.wait_for(asyncio.shield(ack), 5)
                check(accepted, "controller-channel-unavailable", 503)
            except BaseException:
                await close_socket(ws)
                raise
            finally:
                if self._services_ack is ack:
                    self._services_ack = None
                ack.cancel()

    async def _proxy(self, ws: aiohttp.ClientWebSocketResponse,
                     session: aiohttp.ClientSession,
                     exchange: Exchange, request: RequestSpec) -> None:
        try:
            await self._exchange(ws, session, exchange, request)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            exchange.disconnect()
            LOG.warning("service-connector-closed code=response-writer-failed")
            await close_socket(ws, code=1011, message=b"response-writer-failed")
        finally:
            self._retire(exchange)

    def _retire(self, exchange: Exchange) -> None:
        exchange.disconnect()
        if self.active.get(exchange.id) is exchange:
            del self.active[exchange.id]
            self.retired.append(exchange.id)

    async def _send_ctrl(
        self, ws: aiohttp.ClientWebSocketResponse, frame: dict[str, Any],
    ) -> None:
        if self._channel_writer is not None:
            await self._channel_writer.send(frame, high_priority=True)
        else:
            await send(ws, frame)

    async def _exchange(self, ws: aiohttp.ClientWebSocketResponse,
                        session: aiohttp.ClientSession,
                        exchange: Exchange, request: RequestSpec) -> None:
        method, path, selected, body, timeout, admitted = request
        try:
            if admitted is not None:
                assert self.handler is not None
                check(self.services is None or any(
                    item.service == admitted.service for item in self.services),
                    "request-disconnected", 503)
                response = respond(
                    ws, exchange, self.handler, admitted, writer=self._channel_writer,
                )
            else:
                response = self._response(ws, session, exchange, method, path, selected, body)
            response_task = asyncio.create_task(response)
            try:
                done, _ = await asyncio.wait({response_task}, timeout=timeout)
                if not done:
                    raise asyncio.TimeoutError
                await response_task
            finally:
                exchange.disconnect()
                if not response_task.done():
                    response_task.cancel()
                await asyncio.gather(response_task, return_exceptions=True)
        except asyncio.TimeoutError:
            exchange.disconnect()
            await self._send_ctrl(ws, {"type": "error", "id": exchange.id, "code": "backend-timeout"})
        except (aiohttp.ClientError, OSError):
            exchange.disconnect()
            await self._send_ctrl(ws, {"type": "error", "id": exchange.id, "code": "backend-unavailable"})
        except TransportError as exc:
            exchange.disconnect()
            code = (exc.code if exc.code in {
                "response-limit", "caller-context-expired", "request-disconnected"}
                    else "invalid-backend-response")
            await self._send_ctrl(ws, {"type": "error", "id": exchange.id, "code": code})
    async def _response(
        self, ws: aiohttp.ClientWebSocketResponse, session: aiohttp.ClientSession,
        exchange: Exchange, method: str, path: str, selected: dict[str, str], body: bytes,
    ) -> None:
        # encoded=True preserves the checked path/query instead of URL normalization.
        assert self.backend is not None
        async with session.request(
            method, URL(self.backend + path, encoded=True), headers=selected, data=body,
            ssl=self._backend_tls, allow_redirects=False, skip_auto_headers={
                "User-Agent", "Accept", "Accept-Encoding", "Content-Type",
            },
        ) as response:
            exchange.lifetime.check()
            response_status(response.status)
            check(response.headers.getall("Content-Encoding", ["identity"]) == ["identity"],
                  "invalid-backend-response")
            selected = headers(response.headers.items(), RESPONSE_HEADERS)
            await send(ws, {"type": "headers", "id": exchange.id,
                            "status": response.status, "headers": selected})
            exchange.lifetime.check()
            total = 0
            async for data in response.content.iter_chunked(CHUNK_BYTES):
                exchange.lifetime.check()
                total += len(data)
                check(total <= RESPONSE_BYTES, "response-limit")
                exchange.sequence += 1
                exchange.ack = asyncio.get_running_loop().create_future()
                await send(ws, {"type": "chunk", "id": exchange.id, "seq": exchange.sequence,
                                "data": base64.b64encode(data).decode("ascii")})
                exchange.lifetime.check()
                await exchange.ack
            exchange.lifetime.check()
            await send(ws, {"type": "end", "id": exchange.id})

    def _retire_ws(self, tunnel_id: str, session: WebSocketSession) -> None:
        current = self.active_ws.get(tunnel_id)
        if current is not None and current[0] is session:
            del self.active_ws[tunnel_id]
            self.retired_ws.append(tunnel_id)

    def _schedule_ws_drain_cancel(
        self, ws_session: WebSocketSession, task: asyncio.Task[None], code: int, reason: str,
    ) -> None:
        from . import gateway_service_ws as _ws_mod

        async def _watchdog() -> None:
            try:
                await asyncio.wait_for(asyncio.shield(task), _ws_mod.WS_CLOSE_DRAIN_TIMEOUT)
            except (asyncio.TimeoutError, TimeoutError):
                ws_session.disconnect(code, reason)
                if not task.done():
                    task.cancel()
            except BaseException:
                return

        watchdog = asyncio.create_task(_watchdog())
        watchdog.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    def _dispatch_ws_frame(self, kind: str, correlation: str, value: dict[str, Any]) -> None:
        check(self._websocket and self._channel_writer is not None
              and self._ws_budget is not None and self.handler is not None
              and self.handler.websocket_handle is not None, "unsupported-ws-frame")
        assert self._channel_writer is not None and self._ws_budget is not None
        assert self.handler is not None and self.handler.websocket_handle is not None
        if kind == "ws_open":
            shape(value, {"type", "id", "target", "headers", "context"})
            check(correlation not in self.active_ws and correlation not in self.retired_ws,
                  "ws-limit")
            from . import gateway_service_ws as _ws_mod
            if len(self.active_ws) >= _ws_mod.CHANNEL_WEBSOCKETS:
                self.retired_ws.append(correlation)
                self._channel_writer.send_nowait(
                    {
                        "type": "ws_reject",
                        "id": correlation,
                        "status": 429,
                        "code": "request-limit",
                    },
                    high_priority=True,
                )
                return
            path, query = target(value["target"])
            selected = wire_headers(value["headers"], REQUEST_HEADERS)
            context = self.handler.context(value["context"], self.slot)
            ws_session = WebSocketSession(
                tunnel_id=correlation,
                context=context,
                target_path=path + query,
                request_headers=tuple(selected.items()),
                writer=self._channel_writer,
                budget=self._ws_budget,
            )
            ws_handler = self.handler.websocket_handle

            async def _runner() -> None:
                try:
                    await run_ws_handler(ws_session, ws_handler)
                finally:
                    self._retire_ws(correlation, ws_session)

            task = asyncio.create_task(_runner())
            self.active_ws[correlation] = (ws_session, task)

            def _retire_on_done(_task: asyncio.Task[None]) -> None:
                self._retire_ws(correlation, ws_session)

            task.add_done_callback(_retire_on_done)
            return
        entry = self.active_ws.get(correlation)
        if entry is None:
            check(correlation in self.retired_ws, "unknown-ws-correlation")
            return
        ws_session, task = entry
        if kind == "ws_data":
            if not ws_session.enqueue_frame(value) and not task.done():
                task.cancel()
        elif kind == "ws_ack":
            shape(value, {"type", "id", "seq"})
            if not ws_session.on_ack(value["seq"]) and not task.done():
                task.cancel()
        elif kind == "ws_close":
            shape(value, {"type", "id", "code", "reason"})
            code = valid_ws_close_code(value["code"])
            reason = sanitize_ws_reason(value["reason"])
            if is_orderly_ws_close_code(code):
                ws_session.enqueue_orderly_close(code, reason)
                if not task.done():
                    self._schedule_ws_drain_cancel(ws_session, task, code, reason)
            else:
                ws_session.disconnect(code, reason)
                if not task.done():
                    task.cancel()

    async def connect_once(self) -> None:
        """Serve one actual authenticated channel; close every owned request on exit."""
        check(not self._connecting, "connector-already-running")
        self._connecting = True
        self._attached_lifetime = 0.0
        try:
            await self._connect()
        finally:
            self._connecting = False

    async def _connect(self) -> None:
        check(not self.active and not self.connected.is_set(), "connector-already-running")
        timeout = aiohttp.ClientTimeout(total=DEADLINE, connect=5, sock_read=15)
        connector = (
            aiohttp.TCPConnector(limit=CHANNEL_REQUESTS + 2)
            if self._gateway_route is None else GatewayTCPConnector(
                self.gateway, self._gateway_route, limit=CHANNEL_REQUESTS + 2)
        )
        trace = aiohttp.TraceConfig()

        async def refuse_redirect(*args: object) -> None:
            raise TransportError("redirect-refused")

        trace.on_request_redirect.append(refuse_redirect)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector, trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
            trace_configs=[trace],
            ws_response_class=ClientSocket,
        ) as session:
            # aiohttp 3 has no public toggle for replaying PUT/DELETE on disconnect.
            session._retry_connection = False
            ticket = await self._admit(session)
            async with channel_socket(
                session, self.gateway + "/_fleet/service-channel", self._gateway_tls,
            ) as ws:
                await send(ws, {"ticket": ticket})
                attached = await asyncio.wait_for(ws.receive(), 5)
                check(attached.type == aiohttp.WSMsgType.TEXT, "channel-refused")
                confirmation = unpack(attached.data)
                expected_profile = (
                    CONTROLLER_PROFILE if self.services is not None else (
                        WS_HANDLER_PROFILE if self._websocket else (PROFILE if self.handler else None)
                    )
                )
                check(confirmation == {"type": "attached", **(
                    {"profile": expected_profile} if expected_profile is not None else {}
                )}, "channel-refused")
                attached_at = asyncio.get_running_loop().time()
                self._service_socket = ws if self.services is not None else None
                self._channel_writer = ChannelWriter(ws) if self._websocket else None
                self._ws_budget = ReassemblyBudget() if self._websocket else None
                self._services_revision = 0
                self.connected.set()
                try:
                    async for message in ws:
                        check(message.type == aiohttp.WSMsgType.TEXT)
                        value = unpack(message.data)
                        kind, correlation = value.get("type"), value.get("id")
                        if kind == "services-accepted" and self.services is not None:
                            shape(value, {"type", "revision"})
                            check(type(value["revision"]) is int
                                  and value["revision"] == self._services_revision
                                  and self._services_ack is not None
                                  and not self._services_ack.done())
                            assert self._services_ack is not None
                            self._services_ack.set_result(True)
                            continue
                        check(isinstance(correlation, str) and len(correlation) == 48)
                        assert isinstance(correlation, str)
                        if kind in ("ws_open", "ws_data", "ws_ack", "ws_close"):
                            self._dispatch_ws_frame(kind, correlation, value)
                            continue
                        exchange: Exchange | None
                        if kind == "request":
                            request = self._request(value)
                            check(correlation not in self.active and correlation not in self.retired
                                  and len(self.active) < CHANNEL_REQUESTS)
                            exchange = Exchange(correlation, request=request[-1])
                            self.active[correlation] = exchange
                            exchange.task = asyncio.create_task(
                                self._proxy(ws, session, exchange, request))
                        elif kind == "ack":
                            shape(value, {"type", "id", "seq"})
                            exchange = self.active.get(correlation)
                            if exchange is None and correlation in self.retired:
                                continue
                            check(exchange is not None)
                            assert exchange is not None
                            check(type(value["seq"]) is int
                                  and value["seq"] == exchange.sequence
                                  and exchange.ack is not None and not exchange.ack.done())
                            assert exchange.ack is not None
                            exchange.ack.set_result(None)
                        elif kind == "cancel":
                            shape(value, {"type", "id"})
                            exchange = self.active.get(correlation)
                            if exchange and exchange.task:
                                exchange.disconnect()
                                exchange.task.cancel()
                                await asyncio.gather(exchange.task, return_exceptions=True)
                                self._retire(exchange)
                        else:
                            raise TransportError("invalid-frame")
                finally:
                    self._attached_lifetime = asyncio.get_running_loop().time() - attached_at
                    self.connected.clear()
                    self._service_socket = None
                    if self._services_ack is not None and not self._services_ack.done():
                        self._services_ack.set_result(False)
                    for exchange in self.active.values():
                        exchange.disconnect()
                    ws_entries = list(self.active_ws.values())
                    for ws_session, _ in ws_entries:
                        ws_session.disconnect(1001, "channel-disconnected")
                    tasks = [e.task for e in self.active.values() if e.task is not None]
                    ws_tasks = [t for _, t in ws_entries]
                    for task in (*tasks, *ws_tasks):
                        task.cancel()
                    await asyncio.gather(*tasks, *ws_tasks, return_exceptions=True)
                    self.active.clear()
                    self.active_ws.clear()
                    if self._channel_writer is not None:
                        await self._channel_writer.close()
                        self._channel_writer = None
                    self._ws_budget = None

    async def run(self, stop: asyncio.Event) -> None:
        """Reconnect at most five consecutive failures, with 0.5..4 second backoff.

        Successful attachment resets the failure budget only after 60 seconds;
        flapping channels cannot create a tight infinite admission loop.
        """
        failures = 0
        while not stop.is_set():
            task, stopped = asyncio.create_task(self.connect_once()), asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
                if stopped in done:
                    return
                try:
                    await task
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError, TransportError):
                    LOG.warning("service-connector-retry code=channel-unavailable")
                if self._attached_lifetime >= DEADLINE:
                    failures = 0
                failures += 1
                if failures >= 5:
                    raise TransportError("reconnect-exhausted", 503)
                try:
                    await asyncio.wait_for(stop.wait(), min(4, 0.5 * 2 ** (failures - 1)))
                except asyncio.TimeoutError:
                    continue
            finally:
                task.cancel()
                stopped.cancel()
                await asyncio.gather(task, stopped, return_exceptions=True)
