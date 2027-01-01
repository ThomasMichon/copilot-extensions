"""Shared Fleet Gateway client helpers for agent-bridge spokes and callers (machine-key-v1).

Supports both direct verified-TLS connections (e.g. controller Podman internal
network) and host-owned loopback SSH tunnel conduits (``fleet-manager.gateway-conduit``
v2) without weakening Host validation, TLS SNI verification, or signed request
target bindings.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import math
import os
import ssl
import stat
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, Field, field_validator

from .federation_hub_gateway import _canonical_https_origin, _nonempty_token, _read_private_file

CONDUIT_SCHEMA = "fleet-manager.gateway-conduit"
CONDUIT_VERSION = 2
MAX_CONDUIT_WINDOW_S = 10.0
_MAX_CONDUIT_BYTES = 16 * 1024
_MAX_KEY_BYTES = 16 * 1024
_MAX_WS_MESSAGE_BYTES = 4 * 1024 * 1024
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _read_regular_file(path: Path | str, *, limit: int) -> bytes:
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
    with target.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            info.st_dev,
            info.st_ino,
        ):
            raise ValueError("configured file changed during read")
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("configured file size is invalid")
    return raw


def read_conduit_route(
    conduit_file: Path | str,
    expected_origin: str,
    *,
    now: float | None = None,
) -> tuple[str, int]:
    """Read and validate a fresh ``fleet-manager.gateway-conduit`` v2 loopback route."""
    raw = _read_regular_file(conduit_file, limit=_MAX_CONDUIT_BYTES)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("gateway conduit file is invalid JSON") from exc
    if not isinstance(doc, dict):
        raise ValueError("gateway conduit file must be a JSON object")
    if doc.get("schema") != CONDUIT_SCHEMA or doc.get("version") != CONDUIT_VERSION:
        raise ValueError("unsupported gateway conduit schema or version")
    if doc.get("gateway_origin") != expected_origin:
        raise ValueError("gateway conduit origin does not match configured origin")
    if doc.get("state") != "ready":
        raise ValueError("gateway conduit is not ready")
    expires_at = doc.get("expires_at")
    current = time.time() if now is None else now
    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not math.isfinite(expires_at)
        or not (current < expires_at <= current + MAX_CONDUIT_WINDOW_S)
    ):
        raise ValueError("gateway conduit observation is stale or invalid")
    connect_host = doc.get("connect_host")
    connect_port = doc.get("connect_port")
    if (
        connect_host not in ("127.0.0.1", "::1")
        or type(connect_port) is not int
        or not (1 <= connect_port <= 65535)
    ):
        raise ValueError("gateway conduit must specify a valid loopback host and port")
    return connect_host, connect_port


def _verified_tls(ca_file: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=ca_file)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _load_machine_proof_key(proof_key_file: str) -> Any:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        ec_key_cls = importlib.import_module("joserfc.jwk").ECKey
    except ImportError as exc:
        raise RuntimeError(
            "Shared Fleet Gateway client requires the 'agent-bridge[fleet]' extra "
            "(fleet-manager[service-gateway])."
        ) from exc
    pem = _read_private_file(proof_key_file, limit=_MAX_KEY_BYTES)
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("proof_key_file must contain an EC P-256 private key")
    return ec_key_cls.import_key(key)


class FederationGatewayConfig(BaseModel):
    """Shared Fleet Gateway client configuration (machine-key-v1 profile)."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    origin: str = Field(..., description="Canonical https:// Gateway origin.")
    slot: str = Field(default="bridge", description="Target Gateway service slot.")
    path_prefix: str = Field(default="/api/v1/bridge", description="Gateway route prefix.")
    ca_file: str = Field(..., description="Absolute path to pinned Fleet Gateway CA certificate.")
    principal: str = Field(..., description="Enrolled machine-key-v1 principal.")
    proof_key_file: str = Field(..., description="Absolute path to EC P-256 private key PEM.")
    audience: str | None = Field(
        default=None,
        description="Optional JWT audience override (defaults to origin).",
    )
    conduit_file: str | None = Field(
        default=None,
        description="Optional absolute path to fleet-manager.gateway-conduit v2 file.",
    )

    @field_validator("origin")
    @classmethod
    def _check_origin(cls, value: str) -> str:
        return _canonical_https_origin(value)

    @field_validator("slot", "principal")
    @classmethod
    def _check_ident(cls, value: str) -> str:
        return _nonempty_token(value, "gateway identifier", max_len=128)

    @field_validator("path_prefix")
    @classmethod
    def _check_prefix(cls, value: str) -> str:
        cleaned = value.strip()
        if (
            not cleaned.startswith("/")
            or len(cleaned) > 256
            or "//" in cleaned
            or any(part in (".", "..") for part in cleaned.split("/"))
            or any(ch in cleaned for ch in ("?", "#", "\\", " "))
        ):
            raise ValueError("path_prefix must be a canonical root-relative path")
        return cleaned.rstrip("/") or "/"

    @field_validator("ca_file", "proof_key_file")
    @classmethod
    def _check_abs_path(cls, value: str) -> str:
        p = Path(value)
        if not p.is_absolute() or ".." in p.parts:
            raise ValueError("path must be absolute without parent traversal")
        return value

    @field_validator("conduit_file")
    @classmethod
    def _check_optional_abs_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        p = Path(value)
        if not p.is_absolute() or ".." in p.parts:
            raise ValueError("conduit_file must be absolute without parent traversal")
        return value

    @field_validator("audience")
    @classmethod
    def _check_optional_audience(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _canonical_https_origin(value)

    @property
    def effective_audience(self) -> str:
        return self.audience or self.origin

    def ws_url(self, suffix: str = "/api/v1/federation/ws", *, query: str = "") -> str:
        parsed = urlsplit(self.origin)
        norm_suffix = suffix if suffix.startswith("/") else f"/{suffix}"
        prefix = "" if self.path_prefix == "/" else self.path_prefix.rstrip("/")
        path = f"{prefix}{norm_suffix}"
        url = f"wss://{parsed.netloc}{path}"
        return f"{url}?{query}" if query else url

    def https_target_uri(self, suffix: str, *, query: str = "") -> str:
        norm_suffix = suffix if suffix.startswith("/") else f"/{suffix}"
        prefix = "" if self.path_prefix == "/" else self.path_prefix.rstrip("/")
        uri = f"{self.origin}{prefix}{norm_suffix}"
        return f"{uri}?{query}" if query else uri

    @classmethod
    def from_service_federation_file(cls, path: Path | str) -> FederationGatewayConfig:
        """Load from a canonical ``copilot-extensions.service-federation`` v1 file."""
        from configuration_layers.service_federation import (
            read_service_federation,
        )

        env_cfg = read_service_federation(Path(path))
        if env_cfg.domain != "bridge":
            raise ValueError("service-federation envelope domain must be 'bridge'")
        if env_cfg.gateway is None:
            raise ValueError("service-federation envelope must define gateway routing")
        if env_cfg.auth is None or env_cfg.auth.kind != "machine-proof":
            raise ValueError("bridge gateway client requires auth.kind='machine-proof'")
        if not env_cfg.gateway.ca_file:
            raise ValueError("bridge gateway client requires an explicit gateway.ca_file")
        if not env_cfg.auth.principal or not env_cfg.auth.proof_key_file:
            raise ValueError("machine-proof auth requires principal and proof_key_file")
        return cls(
            origin=env_cfg.gateway.origin,
            slot=env_cfg.gateway.slot,
            path_prefix=env_cfg.gateway.path_prefix,
            ca_file=env_cfg.gateway.ca_file,
            conduit_file=env_cfg.gateway.conduit_file,
            principal=env_cfg.auth.principal,
            audience=env_cfg.auth.audience,
            proof_key_file=env_cfg.auth.proof_key_file,
        )


def _aiohttp_connector(cfg: FederationGatewayConfig, tls: ssl.SSLContext) -> Any:
    aiohttp_mod = importlib.import_module("aiohttp")

    if cfg.conduit_file is not None:
        from fleet_manager.gateway_connect_route import (
            GatewayTCPConnector,
            LoopbackRoute,
        )

        host, port = read_conduit_route(cfg.conduit_file, cfg.origin)
        return GatewayTCPConnector(cfg.origin, LoopbackRoute(host, port), ssl=tls)
    return aiohttp_mod.TCPConnector(ssl=tls)


async def fetch_machine_challenge(
    cfg: FederationGatewayConfig,
    *,
    timeout_s: float = 10.0,
) -> str:
    """Fetch a fresh machine-key-v1 nonce from ``/_fleet/machine-challenge``."""
    aiohttp_mod = importlib.import_module("aiohttp")

    tls = _verified_tls(cfg.ca_file)
    connector = _aiohttp_connector(cfg, tls)
    async with aiohttp_mod.ClientSession(
        connector=connector,
        trust_env=False,
        cookie_jar=aiohttp_mod.DummyCookieJar(),
        auto_decompress=False,
        timeout=aiohttp_mod.ClientTimeout(total=timeout_s),
    ) as session:
        session._retry_connection = False
        async with session.get(
            f"{cfg.origin}/_fleet/machine-challenge",
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(
                    f"Gateway machine-challenge refused (HTTP {resp.status})"
                )
            data = await resp.json()
    if not isinstance(data, dict) or data.get("profile") != "machine-key-v1":
        raise RuntimeError("Gateway does not advertise machine-key-v1 profile")
    nonce = data.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        raise RuntimeError("Gateway machine-challenge returned invalid nonce")
    return nonce


def sign_machine_headers(
    cfg: FederationGatewayConfig,
    *,
    method: str,
    target_uri: str,
    nonce: str,
    body: bytes = b"",
) -> dict[str, str]:
    """Construct signed ``Authorization: Fleet-Machine ...`` and ``Fleet-Machine-Proof``."""
    try:
        from fleet_manager.machine_identity import (
            machine_headers,
            make_machine_proof,
        )
    except ImportError as exc:
        raise RuntimeError(
            "Shared Fleet Gateway client requires the 'agent-bridge[fleet]' extra "
            "(fleet-manager[service-gateway])."
        ) from exc
    key = _load_machine_proof_key(cfg.proof_key_file)
    proof = make_machine_proof(
        key,
        principal=cfg.principal,
        audience=cfg.effective_audience,
        kind="caller",
        resource=cfg.slot,
        method=method,
        target_uri=target_uri,
        nonce=nonce,
        body=body,
    )
    signed: dict[str, str] = dict(machine_headers(cfg.principal, proof))
    return signed


@contextlib.asynccontextmanager
async def open_gateway_websocket(
    cfg: FederationGatewayConfig,
    *,
    suffix: str,
    query: str = "",
    open_timeout_s: float = 15.0,
) -> AsyncIterator[Any]:
    """Open an authenticated WebSocket over the shared Fleet Gateway using _NoRedirectConnect."""
    from .remote_acp_ws import _NoRedirectConnect

    route = (
        read_conduit_route(cfg.conduit_file, cfg.origin)
        if cfg.conduit_file is not None
        else None
    )
    nonce = await fetch_machine_challenge(cfg, timeout_s=min(open_timeout_s, 10.0))
    target_uri = cfg.https_target_uri(suffix, query=query)
    auth_headers = sign_machine_headers(
        cfg, method="GET", target_uri=target_uri, nonce=nonce, body=b"",
    )
    ws_url = cfg.ws_url(suffix, query=query)
    tls = _verified_tls(cfg.ca_file)
    parsed = urlsplit(cfg.origin)
    connect_kwargs: dict[str, Any] = {
        "additional_headers": auth_headers,
        "ssl": tls,
        "proxy": None,
        "compression": None,
        "ping_interval": None,
        "open_timeout": open_timeout_s,
        "max_size": _MAX_WS_MESSAGE_BYTES,
    }
    if route is not None:
        connect_kwargs["host"] = route[0]
        connect_kwargs["port"] = route[1]
        connect_kwargs["server_hostname"] = parsed.hostname
    async with _NoRedirectConnect(ws_url, **connect_kwargs) as ws:
        yield ws


def make_gateway_ws_connector(
    cfg: FederationGatewayConfig,
) -> Callable[[str, dict[str, str]], Any]:
    """Return a ``ws_connector`` compatible with ``FederationSpokeClient``."""

    def _connector(ws_url: str, _legacy_headers: dict[str, str]) -> Any:
        del ws_url, _legacy_headers
        return open_gateway_websocket(cfg, suffix="/api/v1/federation/ws")

    return _connector


@dataclass(frozen=True)
class GatewayCallerResponse:
    """Bounded response from one signed machine-key-v1 HTTP call to Bridge Hub."""

    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class GatewayHubCallerClient:
    """Machine-key-v1 caller client for Bridge Hub reads, RPCs, and /stream WebSocket."""

    def __init__(self, config: FederationGatewayConfig) -> None:
        self.config = config

    async def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout_s: float = 30.0,
    ) -> GatewayCallerResponse:
        aiohttp_mod = importlib.import_module("aiohttp")
        url_cls = importlib.import_module("yarl").URL

        upper_method = method.upper()
        encoded_query = urlencode(query, doseq=True) if query else ""
        body_bytes = (
            json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            if json_body is not None
            else b""
        )
        nonce = await fetch_machine_challenge(self.config, timeout_s=min(timeout_s, 10.0))
        target_uri = self.config.https_target_uri(path, query=encoded_query)
        req_headers = sign_machine_headers(
            self.config,
            method=upper_method,
            target_uri=target_uri,
            nonce=nonce,
            body=body_bytes,
        )
        if json_body is not None:
            req_headers["Content-Type"] = "application/json"

        tls = _verified_tls(self.config.ca_file)
        connector = _aiohttp_connector(self.config, tls)
        async with aiohttp_mod.ClientSession(
            connector=connector,
            trust_env=False,
            cookie_jar=aiohttp_mod.DummyCookieJar(),
            auto_decompress=False,
            timeout=aiohttp_mod.ClientTimeout(total=timeout_s),
        ) as session:
            # Never replay single-use signed machine proofs after a dropped response.
            session._retry_connection = False
            async with session.request(
                upper_method,
                url_cls(target_uri, encoded=True),
                headers=req_headers,
                data=body_bytes if body_bytes else None,
                allow_redirects=False,
            ) as resp:
                raw = await resp.read()
                return GatewayCallerResponse(
                    status=resp.status,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                    body=raw,
                )

    async def health(self) -> GatewayCallerResponse:
        return await self.request("GET", "/health")

    async def list_spokes(self) -> GatewayCallerResponse:
        return await self.request("GET", "/api/v1/federation/spokes")

    async def list_bridges(self, **params: Any) -> GatewayCallerResponse:
        filtered = {k: v for k, v in params.items() if v is not None}
        return await self.request("GET", "/api/v1/bridges", query=filtered or None)

    def stream_events(
        self,
        *,
        after: int = 0,
        hub_epoch: str | None = None,
        spoke_id: str | None = None,
        session_id: str | None = None,
        worktree_id: str | None = None,
    ) -> Any:
        params: dict[str, Any] = {"after": after}
        if hub_epoch is not None:
            params["hub_epoch"] = hub_epoch
        if spoke_id is not None:
            params["spoke_id"] = spoke_id
        if session_id is not None:
            params["session_id"] = session_id
        if worktree_id is not None:
            params["worktree_id"] = worktree_id
        return open_gateway_websocket(
            self.config,
            suffix="/api/v1/federation/stream",
            query=urlencode(params),
        )
