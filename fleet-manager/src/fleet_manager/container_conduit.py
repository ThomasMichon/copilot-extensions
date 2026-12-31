"""Uniform container-to-Gateway conduit contract across all hosting topologies."""

from __future__ import annotations

import json
import math
import os
import stat
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

SCHEMA: Literal["fleet-manager.container-gateway-conduit"] = (
    "fleet-manager.container-gateway-conduit"
)
VERSION: Literal[1] = 1
CONDUIT_OBSERVATION_SCHEMA: Literal["fleet-manager.gateway-conduit"] = (
    "fleet-manager.gateway-conduit"
)
CONDUIT_OBSERVATION_VERSION: Literal[2] = 2
MAX_CONDUIT_EXPIRY_WINDOW_SECONDS = 10.0

ConduitMode = Literal["internal-network", "host-socket-proxy"]
AuthMode = Literal["machine-proof", "entra-pumped-token"]

MODES: frozenset[str] = frozenset({"internal-network", "host-socket-proxy"})
AUTH_MODES: frozenset[str] = frozenset({"machine-proof", "entra-pumped-token"})

ENV_ORIGIN = "FLEET_GATEWAY_ORIGIN"
ENV_CA = "FLEET_GATEWAY_CA"
ENV_CONDUIT = "FLEET_GATEWAY_CONDUIT"
ENV_AUTH_MODE = "FLEET_GATEWAY_AUTH_MODE"

_ALLOWED_SPEC_KEYS = frozenset({
    "schema",
    "version",
    "mode",
    "gateway_origin",
    "gateway_ca",
    "auth_mode",
    "conduit_file",
    "socket_path",
    "token_file",
    "resource",
    "tenant",
    "observation",
})
_OBS_COMMON_KEYS = frozenset({
    "schema",
    "version",
    "gateway_origin",
    "generation",
    "state",
    "expires_at",
})
_OBS_LOOPBACK_KEYS = frozenset({"connect_host", "connect_port"})
_OBS_SOCKET_KEYS = frozenset({"socket_path"})
_PUMPED_TOKEN_KEYS = frozenset({"token", "expires_at", "resource", "tenant"})
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class ConduitError(ValueError):
    """Fail-closed error for invalid container conduit configuration or inputs."""


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConduitError("duplicate-json-field")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ConduitError(f"non-finite-json-constant:{token}")


def _decode_json_object(raw: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ConduitError("invalid-json-document") from exc
    if type(decoded) is not dict:
        raise ConduitError("json-document-must-be-object")
    return decoded


def _read_ordinary_file(
    path: Path | str,
    *,
    limit: int = 16384,
    require_owner_private: bool = False,
) -> bytes:
    target = Path(path)
    if not target.is_absolute():
        raise ConduitError("path-must-be-absolute")
    try:
        info = target.lstat()
    except OSError as exc:
        raise ConduitError("file-unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
    ):
        raise ConduitError("file-must-be-ordinary")
    if require_owner_private and hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise ConduitError("file-owner-mismatch")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ConduitError("file-permissions-too-broad")
    try:
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise ConduitError("file-replaced-during-read")
            if require_owner_private and hasattr(os, "getuid"):
                if opened.st_uid != os.getuid():
                    raise ConduitError("file-owner-mismatch")
                if stat.S_IMODE(opened.st_mode) & 0o077:
                    raise ConduitError("file-permissions-too-broad")
            body = stream.read(limit + 1)
    except ConduitError:
        raise
    except OSError as exc:
        raise ConduitError("file-read-failed") from exc
    if not body or len(body) > limit:
        raise ConduitError("file-size-invalid")
    return body


def _printable_token(value: object, *, label: str, max_len: int = 2048) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= max_len
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise ConduitError(f"invalid-{label}")
    return value


def _nonwildcard_text(value: object, *, label: str) -> str:
    text = _printable_token(value, label=label)
    if text == "*":
        raise ConduitError(f"wildcard-{label}-forbidden")
    return text


def _absolute_path_text(value: object, *, label: str) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= 4096
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ConduitError(f"invalid-{label}")
    is_posix_abs = value.startswith("/") and not value.startswith("//")
    is_native_abs = Path(value).is_absolute()
    if not (is_posix_abs or is_native_abs):
        raise ConduitError(f"{label}-must-be-absolute")
    normalized_parts = value.replace("\\", "/").split("/")
    if ".." in normalized_parts or ".." in Path(value).parts:
        raise ConduitError(f"{label}-traversal-forbidden")
    return value


def _canonical_https_origin(value: object) -> str:
    text = _printable_token(value, label="gateway-origin")
    if (
        not text.startswith("https://")
        or any(ch in text for ch in ("?", "#", "\\", "%"))
    ):
        raise ConduitError("invalid-gateway-origin")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise ConduitError("invalid-gateway-origin") from exc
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
        raise ConduitError("invalid-gateway-origin")
    return text


def _finite_timestamp(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConduitError(f"invalid-{label}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ConduitError(f"invalid-{label}")
    return numeric


def _resolve_now(now: float | None) -> float:
    if now is None:
        return time.time()
    return _finite_timestamp(now, label="now")


@dataclass(frozen=True)
class ConduitObservation:
    """Fresh host-owned ``gateway-conduit.json`` v2 observation."""

    schema: Literal["fleet-manager.gateway-conduit"]
    version: Literal[2]
    gateway_origin: str
    generation: str
    state: Literal["ready"]
    expires_at: float
    connect_host: str | None = None
    connect_port: int | None = None
    socket_path: str | None = None

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        expected_origin: str | None = None,
        now: float | None = None,
    ) -> ConduitObservation:
        if type(raw) is not dict:
            raise ConduitError("conduit-observation-must-be-object")
        keys = set(raw)
        valid_key_sets = (
            _OBS_COMMON_KEYS | _OBS_LOOPBACK_KEYS,
            _OBS_COMMON_KEYS | _OBS_SOCKET_KEYS,
            _OBS_COMMON_KEYS | _OBS_LOOPBACK_KEYS | _OBS_SOCKET_KEYS,
        )
        if keys not in valid_key_sets:
            raise ConduitError("conduit-observation-invalid-fields")
        if (
            raw["schema"] != CONDUIT_OBSERVATION_SCHEMA
            or type(raw["version"]) is not int
            or raw["version"] != CONDUIT_OBSERVATION_VERSION
        ):
            raise ConduitError("conduit-observation-unsupported")
        origin = _canonical_https_origin(raw["gateway_origin"])
        if expected_origin is not None and origin != _canonical_https_origin(expected_origin):
            raise ConduitError("conduit-observation-origin-mismatch")
        if raw["state"] != "ready":
            raise ConduitError("conduit-observation-not-ready")
        generation = _printable_token(raw["generation"], label="conduit-generation")
        now_value = _resolve_now(now)
        expires_at = _finite_timestamp(raw["expires_at"], label="conduit-expires-at")
        if not now_value < expires_at <= now_value + MAX_CONDUIT_EXPIRY_WINDOW_SECONDS:
            raise ConduitError("conduit-observation-expiry-out-of-bounds")
        connect_host: str | None = None
        connect_port: int | None = None
        if "connect_host" in raw:
            host = raw["connect_host"]
            port = raw["connect_port"]
            if (
                host not in ("127.0.0.1", "::1")
                or type(port) is not int
                or not 1 <= port <= 65535
            ):
                raise ConduitError("conduit-observation-invalid-loopback")
            connect_host = host
            connect_port = port
        socket_path: str | None = None
        if "socket_path" in raw:
            socket_path = _absolute_path_text(raw["socket_path"], label="socket-path")
        return cls(
            schema=CONDUIT_OBSERVATION_SCHEMA,
            version=CONDUIT_OBSERVATION_VERSION,
            gateway_origin=origin,
            generation=generation,
            state="ready",
            expires_at=expires_at,
            connect_host=connect_host,
            connect_port=connect_port,
            socket_path=socket_path,
        )


@dataclass(frozen=True)
class ContainerConduitSpec:
    """Typed container-to-Gateway conduit contract (schema v1)."""

    schema: Literal["fleet-manager.container-gateway-conduit"]
    version: Literal[1]
    mode: ConduitMode
    gateway_origin: str
    gateway_ca: str
    auth_mode: AuthMode
    conduit_file: str | None = None
    socket_path: str | None = None
    token_file: str | None = None
    resource: str | None = None
    tenant: str | None = None
    observation: ConduitObservation | None = None

    @classmethod
    def parse(
        cls,
        raw: object,
        *,
        now: float | None = None,
    ) -> ContainerConduitSpec:
        if type(raw) is not dict:
            raise ConduitError("conduit-spec-must-be-object")
        unknown = set(raw) - _ALLOWED_SPEC_KEYS
        if unknown:
            raise ConduitError("conduit-spec-unknown-fields")
        if (
            raw.get("schema") != SCHEMA
            or type(raw.get("version")) is not int
            or raw["version"] != VERSION
        ):
            raise ConduitError("conduit-spec-unsupported")
        mode = raw.get("mode")
        if type(mode) is not str or mode not in MODES:
            raise ConduitError("conduit-spec-invalid-mode")
        auth_mode = raw.get("auth_mode")
        if type(auth_mode) is not str or auth_mode not in AUTH_MODES:
            raise ConduitError("conduit-spec-invalid-auth-mode")
        gateway_origin = _canonical_https_origin(raw.get("gateway_origin"))
        gateway_ca = _absolute_path_text(raw.get("gateway_ca"), label="gateway-ca")

        raw_conduit_file = raw.get("conduit_file")
        raw_socket_path = raw.get("socket_path")
        raw_observation = raw.get("observation")
        conduit_file: str | None = None
        socket_path: str | None = None
        observation: ConduitObservation | None = None

        if mode == "internal-network":
            if (
                raw_conduit_file is not None
                or raw_socket_path is not None
                or raw_observation is not None
            ):
                raise ConduitError("internal-network-forbids-host-conduit-fields")
        else:
            if raw_conduit_file is None:
                raise ConduitError("host-socket-proxy-requires-conduit-file")
            conduit_file = _absolute_path_text(raw_conduit_file, label="conduit-file")
            if raw_socket_path is not None:
                socket_path = _absolute_path_text(raw_socket_path, label="socket-path")
            if raw_observation is not None:
                observation = ConduitObservation.parse(
                    raw_observation,
                    expected_origin=gateway_origin,
                    now=now,
                )
                if (
                    socket_path is not None
                    and observation.socket_path is not None
                    and observation.socket_path != socket_path
                ):
                    raise ConduitError("conduit-observation-socket-mismatch")

        raw_resource = raw.get("resource")
        raw_tenant = raw.get("tenant")
        raw_token_file = raw.get("token_file")
        resource: str | None = None
        tenant: str | None = None
        token_file: str | None = None

        if auth_mode == "entra-pumped-token":
            resource = _nonwildcard_text(raw_resource, label="resource")
            tenant = _nonwildcard_text(raw_tenant, label="tenant")
            if raw_token_file is not None:
                token_file = _absolute_path_text(raw_token_file, label="token-file")
        else:
            if raw_token_file is not None:
                raise ConduitError("machine-proof-forbids-token-file")
            if raw_resource is not None:
                resource = _nonwildcard_text(raw_resource, label="resource")
            if raw_tenant is not None:
                tenant = _nonwildcard_text(raw_tenant, label="tenant")

        return cls(
            schema=SCHEMA,
            version=VERSION,
            mode=cast(ConduitMode, mode),
            gateway_origin=gateway_origin,
            gateway_ca=gateway_ca,
            auth_mode=cast(AuthMode, auth_mode),
            conduit_file=conduit_file,
            socket_path=socket_path,
            token_file=token_file,
            resource=resource,
            tenant=tenant,
            observation=observation,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "version": self.version,
            "mode": self.mode,
            "gateway_origin": self.gateway_origin,
            "gateway_ca": self.gateway_ca,
            "auth_mode": self.auth_mode,
        }
        if self.conduit_file is not None:
            payload["conduit_file"] = self.conduit_file
        if self.socket_path is not None:
            payload["socket_path"] = self.socket_path
        if self.token_file is not None:
            payload["token_file"] = self.token_file
        if self.resource is not None:
            payload["resource"] = self.resource
        if self.tenant is not None:
            payload["tenant"] = self.tenant
        if self.observation is not None:
            obs: dict[str, Any] = {
                "schema": self.observation.schema,
                "version": self.observation.version,
                "gateway_origin": self.observation.gateway_origin,
                "generation": self.observation.generation,
                "state": self.observation.state,
                "expires_at": self.observation.expires_at,
            }
            if self.observation.connect_host is not None:
                obs["connect_host"] = self.observation.connect_host
                obs["connect_port"] = self.observation.connect_port
            if self.observation.socket_path is not None:
                obs["socket_path"] = self.observation.socket_path
            payload["observation"] = obs
        return payload


@dataclass(frozen=True)
class PumpedEntraToken:
    """Host-private pumped Entra access token bound to one exact resource and tenant."""

    token: str = field(repr=False)
    expires_at: float
    resource: str
    tenant: str


def read_conduit_observation(
    path: Path | str,
    *,
    expected_origin: str | None = None,
    now: float | None = None,
) -> ConduitObservation:
    """Read and validate a fresh ``gateway-conduit.json`` v2 file."""
    raw = _read_ordinary_file(path, limit=16384, require_owner_private=False)
    return ConduitObservation.parse(
        _decode_json_object(raw),
        expected_origin=expected_origin,
        now=now,
    )


def write_conduit_observation(
    path: Path | str,
    *,
    gateway_origin: str,
    connect_host: str | None = None,
    connect_port: int | None = None,
    socket_path: str | None = None,
    generation: str,
    ttl_seconds: float = 8,
    now: float | None = None,
) -> ConduitObservation:
    """Atomically publish a validated ``gateway-conduit.json`` v2 observation.

    Enforces ``1 <= ttl_seconds <= 10``, refuses symlinks/reparse points at the
    target path, writes to an exclusive owner-private (``0600`` on POSIX) sibling
    temp file with ``fsync``, and replaces atomically via ``os.replace``.
    """
    target = Path(path)
    if not target.is_absolute():
        raise ConduitError("path-must-be-absolute")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise ConduitError("conduit-ttl-out-of-bounds")
    ttl_value = float(ttl_seconds)
    if not math.isfinite(ttl_value) or not 1.0 <= ttl_value <= MAX_CONDUIT_EXPIRY_WINDOW_SECONDS:
        raise ConduitError("conduit-ttl-out-of-bounds")
    now_value = _resolve_now(now)
    payload: dict[str, Any] = {
        "schema": CONDUIT_OBSERVATION_SCHEMA,
        "version": CONDUIT_OBSERVATION_VERSION,
        "gateway_origin": gateway_origin,
        "generation": generation,
        "state": "ready",
        "expires_at": now_value + ttl_value,
    }
    if connect_host is not None or connect_port is not None:
        payload["connect_host"] = connect_host
        payload["connect_port"] = connect_port
    if socket_path is not None:
        payload["socket_path"] = socket_path
    observation = ConduitObservation.parse(
        payload,
        expected_origin=gateway_origin,
        now=now_value,
    )
    if os.path.lexists(target):
        try:
            existing = target.lstat()
        except OSError as exc:
            raise ConduitError("conduit-target-unavailable") from exc
        if (
            not stat.S_ISREG(existing.st_mode)
            or bool(getattr(existing, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
        ):
            raise ConduitError("file-must-be-ordinary")
    target.parent.mkdir(parents=True, exist_ok=True)
    body = (
        json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True) + "\n"
    ).encode("ascii")
    temp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(temp_path, flags, 0o600)
        try:
            fchmod = getattr(os, "fchmod", None)
            if os.name == "posix" and fchmod is not None:
                fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(body)
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_path, target)
    except ConduitError:
        raise
    except OSError as exc:
        raise ConduitError("conduit-write-failed") from exc
    finally:
        temp_path.unlink(missing_ok=True)
    return observation


def read_pumped_entra_token(
    path: Path | str,
    *,
    now: float | None = None,
    expected_resource: str | None = None,
    expected_tenant: str | None = None,
) -> PumpedEntraToken:
    """Safely read a host-private pumped Entra token JSON with exact resource/tenant binding."""
    now_value = _resolve_now(now)
    if expected_resource is not None:
        expected_resource = _nonwildcard_text(expected_resource, label="expected-resource")
    if expected_tenant is not None:
        expected_tenant = _nonwildcard_text(expected_tenant, label="expected-tenant")

    raw = _read_ordinary_file(path, limit=16384, require_owner_private=True)
    document = _decode_json_object(raw)
    if set(document) != _PUMPED_TOKEN_KEYS:
        raise ConduitError("pumped-token-invalid-fields")
    token = _printable_token(document["token"], label="pumped-token", max_len=8192)
    expires_at = _finite_timestamp(document["expires_at"], label="pumped-token-expires-at")
    if not now_value < expires_at < 1e12:
        raise ConduitError("pumped-token-expired")
    resource = _nonwildcard_text(document["resource"], label="resource")
    tenant = _nonwildcard_text(document["tenant"], label="tenant")
    if expected_resource is not None and resource != expected_resource:
        raise ConduitError("pumped-token-resource-mismatch")
    if expected_tenant is not None and tenant != expected_tenant:
        raise ConduitError("pumped-token-tenant-mismatch")
    return PumpedEntraToken(
        token=token,
        expires_at=expires_at,
        resource=resource,
        tenant=tenant,
    )


def render_container_env(spec: ContainerConduitSpec | Mapping[str, Any]) -> dict[str, str]:
    """Return the exact secret-free uniform container environment mapping."""
    resolved = spec if isinstance(spec, ContainerConduitSpec) else ContainerConduitSpec.parse(spec)
    return {
        ENV_ORIGIN: resolved.gateway_origin,
        ENV_CA: resolved.gateway_ca,
        ENV_CONDUIT: resolved.conduit_file or "",
        ENV_AUTH_MODE: resolved.auth_mode,
    }
