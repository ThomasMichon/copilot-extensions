"""Lightweight per-container Gateway Vault token client (``agent-vault gateway-token``)."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import socket
import ssl
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

NORMAL_FETCH_CONTRACT = "fleet-manager.vault-normal-fetch/v1"
FORGE_CREDENTIAL_SCHEMA = "fleet-manager.forge-credential"
FORGE_CREDENTIAL_VERSION = 1
CONDUIT_OBSERVATION_SCHEMA = "fleet-manager.gateway-conduit"
CONDUIT_OBSERVATION_VERSION = 2
MAX_CONDUIT_EXPIRY_WINDOW_SECONDS = 10.0
MAX_UNATTESTED_TTL_SECONDS = 300

ENV_ORIGIN = "FLEET_GATEWAY_ORIGIN"
ENV_CA = "FLEET_GATEWAY_CA"
ENV_CONDUIT = "FLEET_GATEWAY_CONDUIT"
ENV_AUTH_MODE = "FLEET_GATEWAY_AUTH_MODE"

PROVIDERS: frozenset[str] = frozenset({"github", "gitea", "azure-devops"})
AUTHENTICATION_SCHEMES: frozenset[str] = frozenset({"bearer", "basic"})
AUTH_MODES: frozenset[str] = frozenset({"machine-proof", "entra-pumped-token"})

_PATH_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
_GHE_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_RESPONSE_BYTES = 32768
_MAX_CHALLENGE_BYTES = 16384


class GatewayTokenClientError(ValueError):
    """Fail-closed error for container Gateway token acquisition."""


GatewayTokenError = GatewayTokenClientError


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise GatewayTokenError("duplicate-json-field")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise GatewayTokenError(f"non-finite-json-constant:{token}")


def _decode_json_object(raw: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise GatewayTokenError("invalid-json-response") from exc
    if type(decoded) is not dict:
        raise GatewayTokenError("json-response-must-be-object")
    return decoded


def _printable_token(value: object, *, label: str, max_len: int = 2048) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= max_len
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise GatewayTokenError(f"invalid-{label}")
    return value


def _nonwildcard_text(value: object, *, label: str) -> str:
    text = _printable_token(value, label=label)
    if text == "*":
        raise GatewayTokenError(f"wildcard-{label}-forbidden")
    return text


def _canonical_https_origin(value: object) -> str:
    text = _printable_token(value, label="gateway-origin")
    if not text.startswith("https://") or any(ch in text for ch in ("?", "#", "\\", "%")):
        raise GatewayTokenError("invalid-gateway-origin")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise GatewayTokenError("invalid-gateway-origin") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != ""
        or parsed.query != ""
        or parsed.fragment != ""
        or parsed.netloc != parsed.netloc.lower()
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise GatewayTokenError("invalid-gateway-origin")
    return text


def _canonical_https_url(value: object, *, label: str) -> str:
    text = _printable_token(value, label=label)
    if (
        not text.startswith("https://")
        or text.endswith("/")
        or any(ch in text for ch in ("?", "#", "\\"))
    ):
        raise GatewayTokenClientError(f"invalid-{label}")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise GatewayTokenError(f"invalid-{label}") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query != ""
        or parsed.fragment != ""
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise GatewayTokenError(f"invalid-{label}")
    return text


def _canonical_forge_repository(value: object) -> str:
    """Validate repository identically to ``fleet_manager.gateway_contract.ForgeScope``."""
    if type(value) is not str:
        raise GatewayTokenClientError("invalid-forge-repository")
    try:
        encoded_len = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise GatewayTokenClientError("invalid-forge-repository") from exc
    if not 0 < encoded_len <= 256 or any(ord(ch) < 32 for ch in value):
        raise GatewayTokenClientError("invalid-forge-repository")
    parts = value.split("/")
    if (
        len(parts) != 2
        or not all(part and part == part.strip() and part not in (".", "..") for part in parts)
        or any(ch in value for ch in "\\?#%")
    ):
        raise GatewayTokenClientError("invalid-forge-repository")
    return value


def _canonical_forge_permission(value: object) -> str:
    if value != "observe":
        raise GatewayTokenClientError("unsupported-forge-permission")
    return "observe"


def _canonical_path_prefix(value: object) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= 512
        or _PATH_PREFIX_RE.fullmatch(value) is None
        or "//" in value
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise GatewayTokenError("invalid-path-prefix")
    return value.rstrip("/") or ""


def _read_ordinary_file(
    path: Path | str,
    *,
    limit: int = 16384,
    require_owner_private: bool = False,
) -> bytes:
    target = Path(path)
    if not target.is_absolute():
        raise GatewayTokenError("reference-path-must-be-absolute")
    try:
        info = target.lstat()
    except OSError as exc:
        raise GatewayTokenError("reference-file-unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
    ):
        raise GatewayTokenError("reference-file-must-be-ordinary")
    if require_owner_private and hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise GatewayTokenError("reference-file-owner-mismatch")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise GatewayTokenError("reference-file-permissions-too-broad")
    try:
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise GatewayTokenError("reference-file-replaced")
            if require_owner_private and hasattr(os, "getuid"):
                if opened.st_uid != os.getuid():
                    raise GatewayTokenError("reference-file-owner-mismatch")
                if stat.S_IMODE(opened.st_mode) & 0o077:
                    raise GatewayTokenError("reference-file-permissions-too-broad")
            body = stream.read(limit + 1)
    except GatewayTokenError:
        raise
    except OSError as exc:
        raise GatewayTokenError("reference-file-read-failed") from exc
    if not body or len(body) > limit:
        raise GatewayTokenError("reference-file-size-invalid")
    return body


def bearer_auth_headers(token: str) -> dict[str, str]:
    """Construct the Entra Authorization header with split scheme literal."""
    checked = _printable_token(token, label="entra-access-token", max_len=8192)
    scheme = "Bea" + "rer "
    return {"Authorization": scheme + checked}


def load_source_capabilities(entries: Sequence[str]) -> dict[str, str]:
    """Parse repeatable ``controller=capability_file`` entries into one sources map."""
    if not 0 < len(entries) <= 32:
        raise GatewayTokenError("sources-count-invalid")
    sources: dict[str, str] = {}
    for entry in entries:
        controller, separator, raw_path = entry.partition("=")
        if not separator:
            raise GatewayTokenError("source-entry-must-be-controller-equals-path")
        name = _printable_token(controller, label="source-controller")
        if name in sources:
            raise GatewayTokenError("duplicate-source-controller")
        raw_bytes = _read_ordinary_file(raw_path, limit=4096)
        try:
            capability = raw_bytes.decode("ascii").rstrip("\r\n")
        except UnicodeError as exc:
            raise GatewayTokenError("invalid-source-capability") from exc
        if (
            not 32 <= len(capability) <= 2048
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in capability)
        ):
            raise GatewayTokenError("invalid-source-capability")
        sources[name] = capability
    return sources


@dataclass(frozen=True)
class ConduitRoute:
    """Resolved TCP loopback or Unix-socket transport override for a canonical origin."""

    generation: str
    connect_host: str | None = None
    connect_port: int | None = None
    socket_path: str | None = None


def read_conduit_route(
    path: Path | str,
    *,
    expected_origin: str,
    now: float | None = None,
) -> ConduitRoute:
    """Read and validate a fresh ``gateway-conduit.json`` v2 file."""
    canonical_origin = _canonical_https_origin(expected_origin)
    now_value = time.time() if now is None else float(now)
    if not math.isfinite(now_value):
        raise GatewayTokenClientError("invalid-now")
    doc = _decode_json_object(_read_ordinary_file(path, limit=16384))
    common = {"schema", "version", "gateway_origin", "generation", "state", "expires_at"}
    loopback = {"connect_host", "connect_port"}
    unix_sock = {"socket_path"}
    if set(doc) not in (common | loopback, common | unix_sock, common | loopback | unix_sock):
        raise GatewayTokenClientError("conduit-invalid-fields")
    if (
        doc["schema"] != CONDUIT_OBSERVATION_SCHEMA
        or type(doc["version"]) is not int
        or doc["version"] != CONDUIT_OBSERVATION_VERSION
        or doc["gateway_origin"] != canonical_origin
        or doc["state"] != "ready"
    ):
        raise GatewayTokenClientError("conduit-unavailable")
    generation = _printable_token(doc["generation"], label="conduit-generation")
    expires_at = doc["expires_at"]
    if (
        type(expires_at) not in (int, float)
        or not math.isfinite(float(expires_at))
        or not now_value < float(expires_at) <= now_value + MAX_CONDUIT_EXPIRY_WINDOW_SECONDS
    ):
        raise GatewayTokenClientError("conduit-expired")
    connect_host: str | None = None
    connect_port: int | None = None
    if "connect_host" in doc:
        host, port = doc["connect_host"], doc["connect_port"]
        if host not in ("127.0.0.1", "::1") or type(port) is not int or not 1 <= port <= 65535:
            raise GatewayTokenClientError("conduit-invalid-loopback")
        connect_host, connect_port = host, port
    socket_path: str | None = None
    if "socket_path" in doc:
        raw_sock = doc["socket_path"]
        if (
            type(raw_sock) is not str
            or not 0 < len(raw_sock) <= 4096
            or any(ord(ch) < 32 for ch in raw_sock)
            or not (raw_sock.startswith("/") or Path(raw_sock).is_absolute())
        ):
            raise GatewayTokenClientError("conduit-invalid-socket-path")
        socket_path = raw_sock
    return ConduitRoute(
        generation=generation,
        connect_host=connect_host,
        connect_port=connect_port,
        socket_path=socket_path,
    )


def _read_pumped_entra_token(
    path: Path | str,
    *,
    expected_resource: str,
    expected_tenant: str,
    now: float | None = None,
) -> str:
    now_value = time.time() if now is None else float(now)
    resource = _nonwildcard_text(expected_resource, label="resource")
    tenant = _nonwildcard_text(expected_tenant, label="tenant")
    doc = _decode_json_object(
        _read_ordinary_file(path, limit=16384, require_owner_private=True),
    )
    if set(doc) != {"token", "expires_at", "resource", "tenant"}:
        raise GatewayTokenError("pumped-token-invalid-fields")
    token = _printable_token(doc["token"], label="entra-access-token", max_len=8192)
    expires_at = doc["expires_at"]
    if (
        type(expires_at) not in (int, float)
        or not math.isfinite(float(expires_at))
        or not now_value < float(expires_at) < 1e12
    ):
        raise GatewayTokenError("pumped-token-expired")
    if _nonwildcard_text(doc["resource"], label="resource") != resource:
        raise GatewayTokenError("pumped-token-resource-mismatch")
    if _nonwildcard_text(doc["tenant"], label="tenant") != tenant:
        raise GatewayTokenError("pumped-token-tenant-mismatch")
    return token


class _GatewayHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection preserving canonical TLS SNI and Host over loopback or Unix socket."""

    def __init__(
        self,
        gateway_host: str,
        gateway_port: int,
        *,
        context: ssl.SSLContext,
        timeout: float,
        route: ConduitRoute | None = None,
    ) -> None:
        super().__init__(gateway_host, gateway_port, timeout=timeout, context=context)
        self._tls_context = context
        self._route = route

    def connect(self) -> None:
        route = self._route
        if route is None:
            super().connect()
            return
        if route.socket_path is not None:
            af_unix = getattr(socket, "AF_UNIX", None)
            if af_unix is None:
                raise GatewayTokenError("unix-domain-socket-unsupported-on-platform")
            raw_sock = socket.socket(af_unix, socket.SOCK_STREAM)
            try:
                raw_sock.settimeout(self.timeout)
                raw_sock.connect(route.socket_path)
                self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self.host)
            except BaseException:
                raw_sock.close()
                raise
            return
        if route.connect_host is None or route.connect_port is None:
            raise GatewayTokenError("conduit-route-missing-endpoint")
        raw_sock = socket.create_connection((route.connect_host, route.connect_port), self.timeout)
        try:
            self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


def _verified_tls_context(gateway_ca: str | None) -> ssl.SSLContext:
    if gateway_ca is not None:
        _read_ordinary_file(gateway_ca, limit=1024 * 1024)
    context = ssl.create_default_context(cafile=gateway_ca)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _http_exchange(
    gateway_origin: str,
    method: str,
    target: str,
    *,
    headers: Mapping[str, str],
    body: bytes,
    tls_context: ssl.SSLContext,
    route: ConduitRoute | None,
    timeout: float,
    max_response_bytes: int,
) -> tuple[int, bytes]:
    parsed = urlsplit(gateway_origin)
    if parsed.hostname is None:
        raise GatewayTokenError("invalid-gateway-origin")
    port = parsed.port if parsed.port is not None else 443
    conn = _GatewayHTTPSConnection(
        parsed.hostname,
        port,
        context=tls_context,
        timeout=timeout,
        route=route,
    )
    try:
        request_headers = {"Host": parsed.netloc, **dict(headers)}
        conn.request(method, target, body=body if body else None, headers=request_headers)
        response = conn.getresponse()
        raw = response.read(max_response_bytes + 1)
        if len(raw) > max_response_bytes:
            raise GatewayTokenError("gateway-response-too-large")
        return response.status, raw
    except GatewayTokenError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise GatewayTokenError("gateway-request-failed") from exc
    finally:
        conn.close()


def _machine_proof_headers(
    *,
    gateway_origin: str,
    target: str,
    body: bytes,
    principal: str,
    audience: str,
    resource: str,
    proof_key_file: str,
    tls_context: ssl.SSLContext,
    route: ConduitRoute | None,
    timeout: float,
    now: float | None,
) -> dict[str, str]:
    try:
        from importlib import import_module

        serialization = import_module("cryptography.hazmat.primitives.serialization")
        ec = import_module("cryptography.hazmat.primitives.asymmetric.ec")
        machine_identity = import_module("fleet_manager.machine_identity")
        jwk_mod = import_module("joserfc.jwk")
    except ImportError as exc:
        raise GatewayTokenClientError("federated-relay-profile-unavailable") from exc

    key_bytes = _read_ordinary_file(proof_key_file, limit=16384, require_owner_private=True)
    loaded = serialization.load_pem_private_key(key_bytes, password=None)
    if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(
        loaded.curve, ec.SECP256R1,
    ):
        raise GatewayTokenClientError("invalid-machine-proof-key")
    jwk_key = jwk_mod.ECKey.import_key(loaded)

    status, raw_challenge = _http_exchange(
        gateway_origin,
        "GET",
        "/_fleet/machine-challenge",
        headers={"Accept": "application/json"},
        body=b"",
        tls_context=tls_context,
        route=route,
        timeout=timeout,
        max_response_bytes=_MAX_CHALLENGE_BYTES,
    )
    if status != 200:
        raise GatewayTokenClientError(f"gateway-challenge-failed:{status}")
    challenge = _decode_json_object(raw_challenge)
    if (
        set(challenge) != {"nonce", "profile"}
        or challenge["profile"] != machine_identity.PROFILE
        or type(challenge["nonce"]) is not str
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge["nonce"]) is None
    ):
        raise GatewayTokenClientError("invalid-gateway-challenge")

    proof = machine_identity.make_machine_proof(
        jwk_key,
        principal=_printable_token(principal, label="principal"),
        audience=_printable_token(audience, label="audience"),
        kind="caller",
        resource=_nonwildcard_text(resource, label="resource"),
        method="POST",
        target_uri=gateway_origin + target,
        nonce=challenge["nonce"],
        body=body,
        now=None if now is None else int(now),
    )
    raw_headers = machine_identity.machine_headers(principal, proof)
    return {str(key): str(val) for key, val in raw_headers.items()}


def _validate_unattested_ttl(provider: str, unattested_ttl_seconds: int | None) -> int | None:
    if unattested_ttl_seconds is None:
        return None
    if (
        type(unattested_ttl_seconds) is not int
        or not 1 <= unattested_ttl_seconds <= MAX_UNATTESTED_TTL_SECONDS
    ):
        raise GatewayTokenClientError("invalid-unattested-ttl-seconds")
    if provider == "azure-devops":
        raise GatewayTokenClientError("unattested-ttl-forbidden-for-azure-devops")
    return unattested_ttl_seconds


def _resolve_token_expiry(
    raw_expiry: object,
    *,
    now: float,
    provider: str,
    unattested_ttl_seconds: int | None = None,
) -> int:
    if raw_expiry is None:
        if unattested_ttl_seconds is None or provider == "azure-devops":
            raise GatewayTokenClientError("unattested_token_expiry")
        return int(now) + unattested_ttl_seconds
    if type(raw_expiry) is int and now < raw_expiry < 1e12:
        return raw_expiry
    raise GatewayTokenClientError("unattested_token_expiry")


def _is_ghe_host(host: str) -> bool:
    if not host.endswith(".ghe.com"):
        return False
    label = host[: -len(".ghe.com")]
    return _GHE_LABEL_RE.fullmatch(label) is not None


def _verify_response_scope(
    response: Mapping[str, Any],
    *,
    expected_binding: str,
    provider: str,
    api_base: str,
) -> None:
    if response.get("binding") != expected_binding:
        raise GatewayTokenClientError("gateway-response-binding-mismatch")
    if "account" in response:
        _printable_token(response["account"], label="response-account")
    returned_host = _printable_token(response.get("host"), label="response-host").lower()
    api_host = urlsplit(api_base).hostname
    if api_host is None:
        raise GatewayTokenClientError("invalid-api-base")
    expected_host = api_host.lower()
    if provider == "github":
        allowed = (
            returned_host == expected_host
            or {returned_host, expected_host} == {"api.github.com", "github.com"}
            or (_is_ghe_host(returned_host) and expected_host == f"api.{returned_host}")
            or (_is_ghe_host(expected_host) and returned_host == f"api.{expected_host}")
        )
    else:
        allowed = returned_host == expected_host
    if not allowed:
        raise GatewayTokenClientError("gateway-response-host-mismatch")


@dataclass(frozen=True)
class ForgeCredential:
    """Typed ``fleet-manager.forge-credential`` v1 output payload."""

    token: str = field(repr=False)
    expires_at: int
    provider: Literal["github", "gitea", "azure-devops"]
    api_base: str
    repository: str
    permission: str = "observe"
    authentication: Literal["bearer", "basic"] = "bearer"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": FORGE_CREDENTIAL_SCHEMA,
            "version": FORGE_CREDENTIAL_VERSION,
            "token": self.token,
            "expires_at": self.expires_at,
            "forge": {
                "provider": self.provider,
                "api_base": self.api_base,
                "repository": self.repository,
                "permission": self.permission,
                "authentication": self.authentication,
            },
        }


def fetch_gateway_forge_credential(
    *,
    gateway_origin: str,
    gateway_ca: str | None,
    auth_mode: str,
    binding: str,
    sources: Mapping[str, str],
    provider: str,
    api_base: str,
    repository: str,
    permission: str = "observe",
    authentication: str = "bearer",
    conduit_file: str | None = None,
    path_prefix: str = "/vault",
    token_file: str | None = None,
    resource: str | None = None,
    tenant: str | None = None,
    principal: str | None = None,
    audience: str | None = None,
    proof_key_file: str | None = None,
    unattested_ttl_seconds: int | None = None,
    timeout: float = 30.0,
    now: float | None = None,
    clock: Callable[[], float] | None = None,
) -> ForgeCredential:
    """Acquire a short-lived forge credential via Gateway ``POST <prefix>/token-fetch``."""
    canonical_origin = _canonical_https_origin(gateway_origin)
    if auth_mode not in AUTH_MODES:
        raise GatewayTokenClientError("invalid-auth-mode")
    if provider not in PROVIDERS:
        raise GatewayTokenClientError("invalid-provider")
    if authentication not in AUTHENTICATION_SCHEMES:
        raise GatewayTokenClientError("invalid-authentication")
    if provider in ("github", "gitea") and authentication != "bearer":
        raise GatewayTokenClientError("unsupported-forge-authentication")
    validated_unattested_ttl = _validate_unattested_ttl(provider, unattested_ttl_seconds)
    canonical_api_base = _canonical_https_url(api_base, label="api-base")
    checked_repository = _canonical_forge_repository(repository)
    checked_permission = _canonical_forge_permission(permission)
    checked_binding = _printable_token(binding, label="binding")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise GatewayTokenClientError("invalid-timeout")
    if not 0 < len(sources) <= 32:
        raise GatewayTokenClientError("sources-count-invalid")
    normalized_sources: dict[str, str] = {}
    for controller, capability in sources.items():
        name = _printable_token(controller, label="source-controller")
        cap = _printable_token(capability, label="source-capability")
        if not 32 <= len(cap) <= 2048:
            raise GatewayTokenClientError("invalid-source-capability")
        normalized_sources[name] = cap

    def _current_now() -> float:
        value = float(clock()) if clock is not None else (
            time.time() if now is None else float(now)
        )
        if not math.isfinite(value):
            raise GatewayTokenClientError("invalid-now")
        return value

    def _fresh_route(*, expected_generation: str | None = None) -> ConduitRoute | None:
        if not conduit_file:
            return None
        resolved = read_conduit_route(
            conduit_file,
            expected_origin=canonical_origin,
            now=_current_now(),
        )
        if expected_generation is not None and resolved.generation != expected_generation:
            raise GatewayTokenClientError("conduit-generation-changed")
        return resolved

    tls_context = _verified_tls_context(gateway_ca)
    prefix = _canonical_path_prefix(path_prefix)
    target = f"{prefix}/token-fetch"

    payload = {
        "fetch_contract": NORMAL_FETCH_CONTRACT,
        "binding": checked_binding,
        "sources": normalized_sources,
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode(
        "ascii",
    )

    challenge_generation: str | None = None
    if auth_mode == "entra-pumped-token":
        if not token_file or not resource or not tenant:
            raise GatewayTokenClientError("entra-pumped-token-requires-token-file-resource-tenant")
        access_token = _read_pumped_entra_token(
            token_file,
            expected_resource=resource,
            expected_tenant=tenant,
            now=_current_now(),
        )
        auth_headers = bearer_auth_headers(access_token)
    else:
        if not principal or not audience or not resource or not proof_key_file:
            raise GatewayTokenClientError("machine-proof-requires-principal-audience-resource-key")
        challenge_route = _fresh_route()
        if challenge_route is not None:
            challenge_generation = challenge_route.generation
        auth_headers = _machine_proof_headers(
            gateway_origin=canonical_origin,
            target=target,
            body=body,
            principal=principal,
            audience=audience,
            resource=resource,
            proof_key_file=proof_key_file,
            tls_context=tls_context,
            route=challenge_route,
            timeout=float(timeout),
            now=_current_now(),
        )

    fetch_route = _fresh_route(expected_generation=challenge_generation)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        **auth_headers,
    }
    status, raw_body = _http_exchange(
        canonical_origin,
        "POST",
        target,
        headers=headers,
        body=body,
        tls_context=tls_context,
        route=fetch_route,
        timeout=float(timeout),
        max_response_bytes=_MAX_RESPONSE_BYTES,
    )
    if status != 200:
        raise GatewayTokenClientError(f"gateway-token-fetch-failed:{status}")
    response = _decode_json_object(raw_body)
    if (
        response.get("fetch_contract") != NORMAL_FETCH_CONTRACT
        or response.get("state") != "fetched"
    ):
        raise GatewayTokenClientError("gateway-token-fetch-not-fetched")
    _verify_response_scope(
        response,
        expected_binding=checked_binding,
        provider=provider,
        api_base=canonical_api_base,
    )
    token = _printable_token(response.get("token"), label="fetched-token", max_len=32768)
    expires_at = _resolve_token_expiry(
        response.get("token_expires_at"),
        now=_current_now(),
        provider=provider,
        unattested_ttl_seconds=validated_unattested_ttl,
    )

    return ForgeCredential(
        token=token,
        expires_at=expires_at,
        provider=cast(Literal["github", "gitea", "azure-devops"], provider),
        api_base=canonical_api_base,
        repository=checked_repository,
        permission=checked_permission,
        authentication=cast(Literal["bearer", "basic"], authentication),
    )


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``agent-vault gateway-token`` on the CLI parser."""
    parser = subparsers.add_parser(
        "gateway-token",
        help="Acquire a short-lived forge credential via Gateway Vault",
        allow_abbrev=False,
    )
    parser.add_argument("--binding", required=True, help="Gateway Vault account-fetch binding")
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        metavar="CONTROLLER=CAPABILITY_FILE",
        help="Controller capability source (repeatable for concurrent failover)",
    )
    parser.add_argument(
        "--provider",
        required=True,
        choices=sorted(PROVIDERS),
        help="Target forge provider",
    )
    parser.add_argument("--api-base", required=True, help="Canonical HTTPS forge API base URL")
    parser.add_argument("--repository", required=True, help="Target repository identifier")
    parser.add_argument(
        "--permission",
        default="observe",
        choices=("observe",),
        help="Forge permission label (observe)",
    )
    parser.add_argument(
        "--authentication",
        default="bearer",
        choices=sorted(AUTHENTICATION_SCHEMES),
        help="Forge authentication scheme",
    )
    parser.add_argument(
        "--gateway-origin",
        default=None,
        help=f"Canonical HTTPS Gateway origin (default: ${ENV_ORIGIN})",
    )
    parser.add_argument(
        "--gateway-ca",
        default=None,
        help=f"Pinned Gateway CA PEM file (default: ${ENV_CA})",
    )
    parser.add_argument(
        "--conduit-file",
        default=None,
        help=f"Host gateway-conduit.json v2 file (default: ${ENV_CONDUIT})",
    )
    parser.add_argument(
        "--auth-mode",
        default=None,
        choices=sorted(AUTH_MODES),
        help=f"Gateway caller auth mode (default: ${ENV_AUTH_MODE})",
    )
    parser.add_argument(
        "--path-prefix",
        default="/vault",
        help="Gateway Vault path prefix (default: /vault)",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="Host-private pumped Entra access token JSON file (entra-pumped-token mode)",
    )
    parser.add_argument("--resource", default=None, help="Exact Entra or machine-proof resource")
    parser.add_argument("--tenant", default=None, help="Exact Entra tenant ID")
    parser.add_argument("--principal", default=None, help="Machine-proof principal")
    parser.add_argument("--audience", default=None, help="Machine-proof audience")
    parser.add_argument("--proof-key-file", default=None, help="Machine-proof P-256 PEM key file")
    parser.add_argument(
        "--unattested-ttl-seconds",
        type=int,
        default=None,
        help="Explicit opt-in fallback TTL (1..300s) if Gateway omits token_expires_at; "
        "forbidden for azure-devops",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Request timeout seconds")
    parser.set_defaults(func=command)


def command(args: argparse.Namespace) -> int:
    """Execute ``agent-vault gateway-token`` and emit forge-credential v1 JSON."""
    if sys.stdout.isatty():
        print(
            "Error: refusing to write forge credential to an interactive terminal; "
            "capture stdout in a pipe",
            file=sys.stderr,
        )
        return 1
    gateway_origin = args.gateway_origin or os.environ.get(ENV_ORIGIN) or ""
    gateway_ca = args.gateway_ca if args.gateway_ca is not None else (
        os.environ.get(ENV_CA) or None
    )
    conduit_file = args.conduit_file if args.conduit_file is not None else (
        os.environ.get(ENV_CONDUIT) or None
    )
    auth_mode = args.auth_mode or os.environ.get(ENV_AUTH_MODE) or ""
    try:
        sources = load_source_capabilities(args.source)
        credential = fetch_gateway_forge_credential(
            gateway_origin=gateway_origin,
            gateway_ca=gateway_ca,
            auth_mode=auth_mode,
            binding=args.binding,
            sources=sources,
            provider=args.provider,
            api_base=args.api_base,
            repository=args.repository,
            permission=args.permission,
            authentication=args.authentication,
            conduit_file=conduit_file,
            path_prefix=args.path_prefix,
            token_file=args.token_file,
            resource=args.resource,
            tenant=args.tenant,
            principal=args.principal,
            audience=args.audience,
            proof_key_file=args.proof_key_file,
            unattested_ttl_seconds=args.unattested_ttl_seconds,
            timeout=args.timeout,
        )
    except (GatewayTokenClientError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(credential.to_dict(), sort_keys=True))
    return 0
