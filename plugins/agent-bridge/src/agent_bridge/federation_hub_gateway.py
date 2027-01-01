"""Shared Fleet Gateway adapter for zero-agent agent-bridge Hub mode.

Attaches a zero-agent ``agent-bridge`` Hub ASGI app outbound to the shared
Fleet Gateway service channel (``caller-context-ws-v1``) with no open TCP
listener. Gateway-verified caller identities enter the in-process ASGI app via
a private non-serializable ``GatewayVerifiedAuth`` state object, never via
spoofable HTTP headers.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import signal
import stat
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast
from urllib.parse import parse_qsl, urlsplit

from agent_procutil.daemon_instances import daemon_entrypoint

_CallableT = TypeVar("_CallableT", bound=Callable[..., Any])


class _DaemonDecorator(Protocol):
    def __call__(self, function: _CallableT, /) -> _CallableT: ...


if TYPE_CHECKING:
    from fastapi import FastAPI
    from fleet_manager.gateway_service_handler import (
        BoundedServiceResponse,
        CallerContext,
        ServiceRequest,
    )
    from fleet_manager.gateway_service_ws import WebSocketSession

    daemon_entrypoint = cast(Callable[..., _DaemonDecorator], daemon_entrypoint)

log = logging.getLogger("agent-bridge.hub.gateway")

GATEWAY_CONFIG_SCHEMA = "agent-bridge.hub-gateway"
GATEWAY_CONFIG_VERSION = 1
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_KEY_BYTES = 16 * 1024
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_ALLOWED_CONFIG_KEYS = frozenset({
    "schema",
    "version",
    "fleet",
    "gateway",
    "slot",
    "gateway_origin",
    "gateway_ca",
    "proof_key_file",
    "service_principal",
    "conduit_file",
    "caller_principals",
    "spoke_principals",
    "reflection_spokes",
    "hub_id",
    "heartbeat_timeout_s",
    "disconnect_evict_s",
    "rpc_timeout_s",
})
_REQUIRED_CONFIG_KEYS = frozenset({
    "schema",
    "version",
    "fleet",
    "gateway",
    "slot",
    "gateway_origin",
    "gateway_ca",
    "proof_key_file",
    "service_principal",
    "caller_principals",
    "spoke_principals",
})


@dataclass(frozen=True)
class GatewayVerifiedAuth:
    """Process-internal verified Gateway identity injected into ASGI scope state."""

    principal: str
    is_caller: bool
    allowed_spoke_id: str | None
    expires_at: int

    def is_valid(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return current < self.expires_at


def extract_gateway_auth(scope: Any) -> GatewayVerifiedAuth | None:
    """Return valid process-internal GatewayVerifiedAuth from ASGI scope, else None."""
    if not isinstance(scope, dict):
        return None
    state = scope.get("state")
    if not isinstance(state, dict):
        return None
    auth = state.get("gateway_auth")
    if isinstance(auth, GatewayVerifiedAuth) and auth.is_valid():
        return auth
    return None


def verify_caller_scope(scope: Any) -> tuple[int, str] | None:
    """Return ``(http_status, detail)`` when Gateway caller auth fails, else None."""
    auth = extract_gateway_auth(scope)
    if auth is None:
        return 401, "Missing or expired Gateway authentication"
    if not auth.is_caller:
        return 403, "Principal not authorized as caller"
    return None


def verify_caller_ws_scope(scope: Any) -> tuple[int, str] | None:
    """Return ``(ws_close_code, reason)`` when Gateway caller WS auth fails, else None."""
    auth = extract_gateway_auth(scope)
    if auth is None:
        return 4401, "Missing or expired Gateway authentication"
    if not auth.is_caller:
        return 4403, "Principal not authorized as caller"
    return None


def authorize_caller_request(
    cfg: Any, scope: Any, auth_header: str | None,
) -> tuple[int, str] | None:
    """Return ``(http_status, detail)`` when caller HTTP auth fails, else None."""
    if cfg.gateway_auth_only:
        return verify_caller_scope(scope)
    if cfg.allow_insecure_no_auth:
        return None
    from .federation_config import extract_federation_token

    token = extract_federation_token(auth_header)
    if not token:
        return 401, "Missing Authorization header"
    if not cfg.authorize_caller(token):
        return 403, "Invalid caller token"
    return None


def authorize_caller_ws(cfg: Any, scope: Any, auth_header: str | None) -> tuple[int, str] | None:
    """Return ``(ws_close_code, reason)`` when caller WS auth fails, else None."""
    if cfg.gateway_auth_only:
        return verify_caller_ws_scope(scope)
    if cfg.allow_insecure_no_auth:
        return None
    from .federation_config import extract_federation_token

    token = extract_federation_token(auth_header)
    if not token:
        return 4401, "Missing Authorization header"
    if not cfg.authorize_caller(token):
        return 4403, "Invalid caller token"
    return None


def _read_private_file(path: Path | str, *, limit: int) -> bytes:
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("path must be an absolute path without parent traversal")
    try:
        info = target.lstat()
    except OSError as exc:
        raise ValueError("configured file is unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
    ):
        raise ValueError("configured file must be an ordinary regular file")
    if hasattr(os, "getuid"):
        if info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("configured file must be owner-private")
    with target.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            info.st_dev,
            info.st_ino,
        ):
            raise ValueError("configured file changed during read")
        if hasattr(os, "getuid"):
            if opened.st_uid != os.getuid() or (stat.S_IMODE(opened.st_mode) & 0o077):
                raise ValueError("configured file must be owner-private")
        elif os.name == "nt":
            try:
                windows_private = importlib.import_module(
                    "fleet_manager.private_state"
                ).windows_private
            except ImportError as exc:
                raise RuntimeError(
                    "Windows private-file ACL verification requires the 'agent-bridge[fleet]' extra"
                ) from exc
            try:
                windows_private(target, descriptor=stream.fileno())
            except Exception as exc:
                raise ValueError("configured file must be owner-private") from exc
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("configured file size is invalid")
    return raw


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate config field: {k!r}")
        out[k] = v
    return out


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _nonempty_token(value: object, label: str, *, max_len: int = 256) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= max_len
        or value != value.strip()
        or value == "*"
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise ValueError(f"invalid {label}")
    return value


def _abs_path(value: object, label: str) -> str:
    if type(value) is not str or not 0 < len(value) <= 4096 or any(ord(ch) < 32 for ch in value):
        raise ValueError(f"invalid {label}")
    p = Path(value)
    if not p.is_absolute() or ".." in p.parts:
        raise ValueError(f"{label} must be an absolute path without traversal")
    return value


def _canonical_https_origin(value: object) -> str:
    text = _nonempty_token(value, "gateway_origin", max_len=512)
    if not text.startswith("https://") or any(ch in text for ch in ("?", "#", "\\", "%")):
        raise ValueError("gateway_origin must be a canonical https:// origin")
    parsed = urlsplit(text)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or parsed.netloc != parsed.netloc.lower()
    ):
        raise ValueError("gateway_origin must be a canonical https:// origin")
    port = parsed.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("gateway_origin port is out of range")
    return text


@dataclass(frozen=True)
class BridgeHubGatewayConfig:
    """Explicit, non-wildcard Shared Fleet Gateway configuration for Bridge Hub."""

    fleet: str
    gateway: str
    slot: str
    gateway_origin: str
    gateway_ca: str
    proof_key_file: str
    service_principal: str
    caller_principals: tuple[str, ...]
    spoke_principals: dict[str, str]
    reflection_spokes: tuple[str, ...] = ()
    conduit_file: str | None = None
    hub_id: str = "hub-gateway"
    heartbeat_timeout_s: float = 45.0
    disconnect_evict_s: float = 300.0
    rpc_timeout_s: float = 60.0

    def __post_init__(self) -> None:
        _nonempty_token(self.fleet, "fleet")
        _nonempty_token(self.gateway, "gateway")
        _nonempty_token(self.slot, "slot", max_len=128)
        _canonical_https_origin(self.gateway_origin)
        _abs_path(self.gateway_ca, "gateway_ca")
        _abs_path(self.proof_key_file, "proof_key_file")
        _nonempty_token(self.service_principal, "service_principal")
        if self.conduit_file is not None:
            _abs_path(self.conduit_file, "conduit_file")
        if not self.caller_principals:
            raise ValueError("caller_principals must be non-empty")
        if not self.spoke_principals:
            raise ValueError("spoke_principals must be non-empty")
        for principal in self.caller_principals:
            _nonempty_token(principal, "caller_principal")
        if len(set(self.caller_principals)) != len(self.caller_principals):
            raise ValueError("caller_principals must not contain duplicates")
        seen_spokes: set[str] = set()
        for principal, spoke_id in self.spoke_principals.items():
            _nonempty_token(principal, "spoke_principal")
            _nonempty_token(spoke_id, "spoke_id")
            if spoke_id in seen_spokes:
                raise ValueError(f"duplicate spoke_id mapping for {spoke_id!r}")
            seen_spokes.add(spoke_id)
        if set(self.caller_principals) & set(self.spoke_principals):
            raise ValueError("caller_principals and spoke_principals must be disjoint")
        if self.service_principal in set(self.caller_principals) | set(self.spoke_principals):
            raise ValueError("service_principal must be distinct from caller and spoke principals")
        for spoke_id in self.reflection_spokes:
            _nonempty_token(spoke_id, "reflection_spoke")
            if spoke_id not in seen_spokes:
                raise ValueError(
                    f"reflection_spoke {spoke_id!r} is not mapped in spoke_principals"
                )
        _nonempty_token(self.hub_id, "hub_id")
        if self.heartbeat_timeout_s <= 0 or self.disconnect_evict_s < 0 or self.rpc_timeout_s <= 0:
            raise ValueError("timeouts must be valid positive bounds")

    @classmethod
    def parse(cls, raw: object) -> BridgeHubGatewayConfig:
        if type(raw) is not dict:
            raise ValueError("hub gateway config must be a JSON object")
        unknown = set(raw) - _ALLOWED_CONFIG_KEYS
        if unknown:
            raise ValueError(f"unknown hub gateway config fields: {sorted(unknown)}")
        missing = _REQUIRED_CONFIG_KEYS - set(raw)
        if missing:
            raise ValueError(f"missing hub gateway config fields: {sorted(missing)}")
        if raw["schema"] != GATEWAY_CONFIG_SCHEMA or raw["version"] != GATEWAY_CONFIG_VERSION:
            raise ValueError("unsupported hub gateway config schema or version")
        raw_callers = raw["caller_principals"]
        raw_spokes = raw["spoke_principals"]
        raw_reflection = raw.get("reflection_spokes", [])
        if not isinstance(raw_callers, list) or not all(isinstance(x, str) for x in raw_callers):
            raise ValueError("caller_principals must be a list of strings")
        if not isinstance(raw_spokes, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_spokes.items()
        ):
            raise ValueError("spoke_principals must be an object mapping principal to spoke_id")
        if not isinstance(raw_reflection, list) or not all(
            isinstance(x, str) for x in raw_reflection
        ):
            raise ValueError("reflection_spokes must be a list of strings")
        return cls(
            fleet=raw["fleet"],
            gateway=raw["gateway"],
            slot=raw["slot"],
            gateway_origin=raw["gateway_origin"],
            gateway_ca=raw["gateway_ca"],
            proof_key_file=raw["proof_key_file"],
            service_principal=raw["service_principal"],
            conduit_file=raw.get("conduit_file"),
            caller_principals=tuple(raw_callers),
            spoke_principals=dict(raw_spokes),
            reflection_spokes=tuple(raw_reflection),
            hub_id=str(raw.get("hub_id", "hub-gateway")),
            heartbeat_timeout_s=float(raw.get("heartbeat_timeout_s", 45.0)),
            disconnect_evict_s=float(raw.get("disconnect_evict_s", 300.0)),
            rpc_timeout_s=float(raw.get("rpc_timeout_s", 60.0)),
        )

    @classmethod
    def load(cls, path: Path | str) -> BridgeHubGatewayConfig:
        raw = _read_private_file(path, limit=_MAX_CONFIG_BYTES)
        try:
            decoded = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_pairs,
                parse_constant=_reject_constant,
            )
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("invalid JSON in hub gateway config") from exc
        return cls.parse(decoded)

    def authorize_context(self, context: CallerContext) -> GatewayVerifiedAuth | None:
        if (
            (context.fleet, context.gateway, context.slot)
            != (self.fleet, self.gateway, self.slot)
            or context.expires_at <= time.time()
        ):
            return None
        if context.principal in self.caller_principals:
            return GatewayVerifiedAuth(
                principal=context.principal,
                is_caller=True,
                allowed_spoke_id=None,
                expires_at=context.expires_at,
            )
        mapped_spoke = self.spoke_principals.get(context.principal)
        if mapped_spoke is not None:
            return GatewayVerifiedAuth(
                principal=context.principal,
                is_caller=False,
                allowed_spoke_id=mapped_spoke,
                expires_at=context.expires_at,
            )
        return None


def _split_target(request_target: str) -> tuple[str, bytes]:
    raw_path, _, raw_query = request_target.partition("?")
    path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
    return path, raw_query.encode("latin-1")


def _origin_server_tuple(gateway_origin: str) -> tuple[str, int]:
    parsed = urlsplit(gateway_origin)
    host = parsed.hostname or "fleet-gateway"
    port = parsed.port if parsed.port is not None else 443
    return host, port


def _load_ec_proof_key(proof_key_file: str) -> Any:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        ec_key_cls = importlib.import_module("joserfc.jwk").ECKey
    except ImportError as exc:
        raise RuntimeError(
            "Shared Fleet Gateway Hub mode requires the 'agent-bridge[fleet]' extra "
            "(fleet-manager[service-gateway])."
        ) from exc
    pem = _read_private_file(proof_key_file, limit=_MAX_KEY_BYTES)
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("proof_key_file must contain an EC P-256 private key")
    return ec_key_cls.import_key(key)


class _AttachHookEvent(asyncio.Event):
    """Event subclass that runs an instance-scoped hook synchronously on set()."""

    def __init__(self, on_set: Callable[[], None]) -> None:
        super().__init__()
        self._on_set = on_set

    def set(self) -> None:
        self._on_set()
        super().set()


def _install_replacement_observer(connector: Any, on_replaced: Callable[[], None]) -> None:
    """Wrap the attached service WebSocket's receive() to detect ``channel-replaced``."""
    writer = getattr(connector, "_channel_writer", None)
    ws = getattr(writer, "_ws", None) if writer is not None else None
    if ws is None or getattr(ws, "_ab_replacement_hooked", False):
        return
    aiohttp_mod = importlib.import_module("aiohttp")
    ws_close_type = aiohttp_mod.WSMsgType.CLOSE
    orig_receive = ws.receive

    async def _observed_receive(*args: Any, **kwargs: Any) -> Any:
        msg = await orig_receive(*args, **kwargs)
        if msg.type == ws_close_type and msg.extra in ("channel-replaced", b"channel-replaced"):
            on_replaced()
        return msg

    ws.receive = _observed_receive
    ws._ab_replacement_hooked = True


class BridgeGatewayAdapter:
    """In-process ASGI bridge connecting a zero-agent Bridge Hub to ServiceConnector."""

    def __init__(
        self,
        config: BridgeHubGatewayConfig,
        *,
        app: FastAPI | None = None,
    ) -> None:
        from .federation_config import FederationHubConfig
        from .federation_hub_app import create_hub_app

        self.config = config
        self._server = _origin_server_tuple(config.gateway_origin)
        if app is not None:
            hub_cfg = getattr(app.state, "hub_config", None)
            if hub_cfg is None or not getattr(hub_cfg, "gateway_auth_only", False):
                raise ValueError(
                    "Gateway adapter requires an app built with gateway_auth_only=True"
                )
            self.app = app
        else:
            hub_cfg = FederationHubConfig(
                hub_id=config.hub_id,
                heartbeat_timeout_s=config.heartbeat_timeout_s,
                disconnect_evict_s=config.disconnect_evict_s,
                rpc_timeout_s=config.rpc_timeout_s,
                reflection_spokes=list(config.reflection_spokes),
                gateway_auth_only=True,
            )
            self.app = create_hub_app(hub_cfg)
        self._connector: Any = None
        self.superseded: bool = False

    @property
    def connected(self) -> asyncio.Event | None:
        return self._connector.connected if self._connector is not None else None

    async def handle_http(self, request: ServiceRequest) -> BoundedServiceResponse:
        from fleet_manager.gateway_service_channel import (
            RESPONSE_BYTES,
            RESPONSE_HEADERS,
        )
        from fleet_manager.gateway_service_handler import BoundedServiceResponse

        path, query_string = _split_target(request.target)
        query_pairs = parse_qsl(query_string.decode("latin-1"), keep_blank_values=True)
        has_before_cursor = any(k == "before" and v != "" for k, v in query_pairs)
        # Reject SSE streams explicitly on the buffered HTTP handler path; callers
        # use /api/v1/federation/stream WebSocket over the shared Gateway.
        # Only managed-session events with an explicit `before` pagination cursor
        # return bounded JSON; live-session events are always SSE.
        if (
            path == "/api/v1/federation/events"
            or (path.startswith("/api/v1/federation/spokes/") and path.endswith("/commands"))
            or (path.startswith("/api/v1/live-sessions/") and path.endswith("/events"))
            or (
                path.startswith("/api/v1/sessions/")
                and path.endswith("/events")
                and not has_before_cursor
            )
        ):
            payload = json.dumps({
                "detail": "SSE streaming is unsupported in Gateway handler mode; use WebSocket.",
            }).encode("utf-8")
            return BoundedServiceResponse(
                status=501,
                headers=(("content-type", "application/json"),),
                body=payload,
            )

        auth = self.config.authorize_context(request.context)
        scope_state: dict[str, Any] = {}
        if auth is not None:
            scope_state["gateway_auth"] = auth

        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in request.headers
        ]
        host_header = f"{self._server[0]}:{self._server[1]}".encode("latin-1")
        raw_headers.append((b"host", host_header))

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode("latin-1"),
            "query_string": query_string,
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 0),
            "server": self._server,
            "state": scope_state,
        }

        body_sent = False

        async def receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": request.body, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []
        total_bytes = 0
        sse_detected = False

        async def send(message: MutableMapping[str, Any]) -> None:
            nonlocal status_code, total_bytes, sse_detected
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status_code = int(message["status"])
                for raw_k, raw_v in message.get("headers", ()):
                    name = raw_k.decode("latin-1").lower()
                    val = raw_v.decode("latin-1")
                    if name == "content-type" and "text/event-stream" in val.lower():
                        sse_detected = True
                    if name in RESPONSE_HEADERS and name not in resp_headers:
                        resp_headers[name] = val
            elif msg_type == "http.response.body":
                if sse_detected:
                    raise RuntimeError("sse-not-supported")
                part = bytes(message.get("body", b""))
                if part:
                    total_bytes += len(part)
                    if total_bytes > RESPONSE_BYTES:
                        raise ValueError("response-limit")
                    chunks.append(part)

        try:
            await self.app(scope, receive, send)
        except RuntimeError as exc:
            if str(exc) == "sse-not-supported":
                return BoundedServiceResponse(
                    status=501,
                    headers=(("content-type", "application/json"),),
                    body=b'{"detail":"SSE streaming is unsupported in Gateway handler mode"}',
                )
            raise

        return BoundedServiceResponse(
            status=status_code,
            headers=tuple(resp_headers.items()),
            body=b"".join(chunks),
        )

    async def handle_websocket(self, session: WebSocketSession) -> None:
        auth = self.config.authorize_context(session.context)
        if auth is None:
            await session.reject(403, "authorization-denied")
            return

        path, query_string = _split_target(session.target)
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in session.headers
        ]
        host_header = f"{self._server[0]}:{self._server[1]}".encode("latin-1")
        raw_headers.append((b"host", host_header))

        scope: dict[str, Any] = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "wss",
            "path": path,
            "raw_path": path.encode("latin-1"),
            "query_string": query_string,
            "root_path": "",
            "headers": raw_headers,
            "subprotocols": [],
            "client": ("127.0.0.1", 0),
            "server": self._server,
            "state": {"gateway_auth": auth},
        }

        connect_delivered = False
        accepted_event = asyncio.Event()
        asgi_closed = False

        async def receive() -> dict[str, Any]:
            nonlocal connect_delivered
            if not connect_delivered:
                connect_delivered = True
                return {"type": "websocket.connect"}
            if not accepted_event.is_set():
                await accepted_event.wait()
            if asgi_closed or session.closed:
                return {"type": "websocket.disconnect", "code": session.close_code}
            msg = await session.receive()
            if msg is None:
                return {"type": "websocket.disconnect", "code": session.close_code}
            opcode, data = msg
            if opcode == "text":
                return {"type": "websocket.receive", "text": data.decode("utf-8")}
            return {"type": "websocket.receive", "bytes": data}

        async def send(message: MutableMapping[str, Any]) -> None:
            nonlocal asgi_closed
            msg_type = message.get("type")
            if msg_type == "websocket.accept":
                await session.accept()
                accepted_event.set()
            elif msg_type == "websocket.send":
                if not accepted_event.is_set():
                    raise RuntimeError("ASGI sent websocket data before accept")
                if message.get("text") is not None:
                    await session.send_text(str(message["text"]))
                elif message.get("bytes") is not None:
                    await session.send_bytes(bytes(message["bytes"]))
            elif msg_type == "websocket.close":
                asgi_closed = True
                code = int(message.get("code", 1000))
                reason = str(message.get("reason") or "")
                if not session.accepted:
                    status = 403 if code in (4403, 1008) else (401 if code == 4401 else 400)
                    err_code = (
                        "authorization-denied" if status in (401, 403) else "websocket-rejected"
                    )
                    await session.reject(status, err_code)
                    accepted_event.set()
                else:
                    await session.close(code, reason)

        try:
            await self.app(scope, receive, send)
        finally:
            accepted_event.set()

    def _validate_runtime_ready(self) -> Any:
        """Fail fast on permanent dependency, key, or CA configuration errors."""
        try:
            from fleet_manager.gateway_service_connector import verified_tls
        except ImportError as exc:
            raise RuntimeError(
                "Shared Fleet Gateway Hub mode requires the 'agent-bridge[fleet]' extra "
                "(fleet-manager[service-gateway])."
            ) from exc
        proof_key = _load_ec_proof_key(self.config.proof_key_file)
        verified_tls(self.config.gateway_ca)
        return proof_key

    def build_connector(self, *, proof_key: Any = None) -> Any:
        try:
            from fleet_manager.gateway_connect_route import LoopbackRoute
            from fleet_manager.gateway_service_channel import RESPONSE_BYTES
            from fleet_manager.gateway_service_connector import ServiceConnector
            from fleet_manager.gateway_service_handler import HandlerBinding
        except ImportError as exc:
            raise RuntimeError(
                "Shared Fleet Gateway Hub mode requires the 'agent-bridge[fleet]' extra "
                "(fleet-manager[service-gateway])."
            ) from exc

        key = proof_key if proof_key is not None else _load_ec_proof_key(self.config.proof_key_file)
        route = None
        if self.config.conduit_file is not None:
            from .federation_gateway_client import read_conduit_route

            host, port = read_conduit_route(self.config.conduit_file, self.config.gateway_origin)
            route = LoopbackRoute(host, port)
        binding = HandlerBinding(
            self.config.fleet,
            self.config.gateway,
            self.handle_http,
            response_limit=RESPONSE_BYTES,
            websocket_handle=self.handle_websocket,
        )
        return ServiceConnector(
            slot=self.config.slot,
            gateway_origin=self.config.gateway_origin,
            proof_key=key,
            gateway_ca=self.config.gateway_ca,
            handler=binding,
            machine_principal=self.config.service_principal,
            machine_audience=self.config.gateway_origin,
            gateway_route=route,
        )

    async def run(self, stop: asyncio.Event, *, retry_delay_s: float = 0.5) -> None:
        """Run Hub lifespan and outbound ServiceConnector until *stop* is set.

        Permanent dependency, key, and CA errors fail fast before startup. Each
        connection attempt resolves any configured conduit file fresh so tunnel
        rollovers switch to the replacement port on the very next attempt.
        """
        proof_key = self._validate_runtime_ready()
        base_delay = max(0.01, retry_delay_s)
        max_delay = max(base_delay, 4.0)
        failures = 0
        self.superseded = False
        async with self.app.router.lifespan_context(self.app):
            try:
                while not stop.is_set() and not self.superseded:
                    attempt_started = time.monotonic()
                    replaced = False
                    try:
                        connector = self.build_connector(proof_key=proof_key)

                        def _mark_replaced() -> None:
                            nonlocal replaced
                            replaced = True

                        def _on_attached() -> None:
                            _install_replacement_observer(connector, _mark_replaced)

                        connector.connected = _AttachHookEvent(_on_attached)
                        self._connector = connector
                        connect_task = asyncio.create_task(connector.connect_once())
                        stop_task = asyncio.create_task(stop.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {connect_task, stop_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if stop_task in done:
                                break
                            await connect_task
                        finally:
                            for t in (connect_task, stop_task):
                                if not t.done():
                                    t.cancel()
                            await asyncio.gather(
                                connect_task, stop_task, return_exceptions=True,
                            )
                    except Exception:
                        if stop.is_set():
                            break
                        if replaced:
                            self.superseded = True
                            log.info(
                                "Hub Gateway channel superseded by replacement Hub; yielding",
                            )
                            break
                        log.warning(
                            "Hub Gateway connector attempt ended; retrying after backoff",
                            exc_info=True,
                        )
                    finally:
                        self._connector = None
                    if replaced:
                        self.superseded = True
                        log.info("Hub Gateway channel superseded by replacement Hub; yielding")
                        break
                    if stop.is_set():
                        break
                    if time.monotonic() - attempt_started >= 60.0:
                        failures = 0
                    failures += 1
                    delay = min(max_delay, base_delay * (2 ** min(failures - 1, 4)))
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=delay)
            finally:
                self.app.state.shutting_down = True


@daemon_entrypoint("agent-bridge-hub", source=__file__, purpose="production")
def run_hub_gateway_server(config: BridgeHubGatewayConfig) -> None:
    """Foreground runner for Shared Fleet Gateway Hub mode."""

    async def _main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, stop.set)
        adapter = BridgeGatewayAdapter(config)
        await adapter.run(stop)

    asyncio.run(_main())
