"""Uniform user-space service federation envelope across fleet domains."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from . import ConfigurationError

SCHEMA: Literal["copilot-extensions.service-federation"] = (
    "copilot-extensions.service-federation"
)
VERSION: Literal[1] = 1

FederationDomain = Literal["vault", "pull-requests", "dispatch", "index", "chat"]
FederationMode = Literal[
    "local-only",
    "federated-read",
    "federated-read-direct-write",
    "federated-central",
    "credential-custodian",
]
UnavailablePolicy = Literal["pause", "fail", "local-fallback"]

DOMAINS: frozenset[str] = frozenset({"vault", "pull-requests", "dispatch", "index", "chat"})
MODES: frozenset[str] = frozenset({
    "local-only",
    "federated-read",
    "federated-read-direct-write",
    "federated-central",
    "credential-custodian",
})
ON_UNAVAILABLE: frozenset[str] = frozenset({"pause", "fail", "local-fallback"})

_GATEWAY_KEYS = frozenset({"origin", "conduit_file", "ca_file", "slot", "path_prefix"})
_CONFIG_KEYS = frozenset({
    "schema",
    "version",
    "domain",
    "mode",
    "gateway",
    "on_unavailable",
    "post_write_refresh_hint",
})
_PATH_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError("duplicate service federation field")
        result[key] = value
    return result


def _reject_constant(token: str) -> Any:
    raise ConfigurationError(f"non-finite JSON constant in service federation config: {token}")


def _canonical_https_origin(value: object) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= 2048
        or not value.startswith("https://")
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
        or any(ch in value for ch in ("?", "#", "\\", "%"))
    ):
        raise ConfigurationError("gateway origin must be a canonical HTTPS origin")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError("gateway origin must be a canonical HTTPS origin") from exc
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
        raise ConfigurationError("gateway origin must be a canonical HTTPS origin")
    return value


def _optional_absolute_path(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if (
        type(value) is not str
        or not 0 < len(value) <= 4096
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ConfigurationError(f"invalid gateway {label}")
    is_posix_abs = value.startswith("/") and not value.startswith("//")
    is_native_abs = Path(value).is_absolute()
    if not (is_posix_abs or is_native_abs):
        raise ConfigurationError(f"gateway {label} must be an absolute path")
    if ".." in value.replace("\\", "/").split("/") or ".." in Path(value).parts:
        raise ConfigurationError(f"gateway {label} cannot contain parent traversal")
    return value


def _slot(value: object) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= 128
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise ConfigurationError("gateway slot must be a bounded printable identifier")
    return value


def _path_prefix(value: object) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= 512
        or _PATH_PREFIX_RE.fullmatch(value) is None
        or "//" in value
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise ConfigurationError("gateway path_prefix must be a canonical root-relative path")
    return value


@dataclass(frozen=True)
class GatewayRoute:
    """Single-Gateway routing descriptor for a federated service domain."""

    origin: str
    slot: str
    path_prefix: str
    conduit_file: str | None = None
    ca_file: str | None = None

    def __post_init__(self) -> None:
        _canonical_https_origin(self.origin)
        _slot(self.slot)
        _path_prefix(self.path_prefix)
        _optional_absolute_path(self.conduit_file, label="conduit_file")
        _optional_absolute_path(self.ca_file, label="ca_file")

    @classmethod
    def parse(cls, raw: object) -> GatewayRoute:
        if type(raw) is not dict:
            raise ConfigurationError("gateway routing must be an object")
        unknown = set(raw) - _GATEWAY_KEYS
        if unknown:
            raise ConfigurationError("unknown gateway routing field")
        for required in ("origin", "slot", "path_prefix"):
            if required not in raw:
                raise ConfigurationError(f"gateway routing requires {required}")
        return cls(
            origin=_canonical_https_origin(raw["origin"]),
            conduit_file=_optional_absolute_path(raw.get("conduit_file"), label="conduit_file"),
            ca_file=_optional_absolute_path(raw.get("ca_file"), label="ca_file"),
            slot=_slot(raw["slot"]),
            path_prefix=_path_prefix(raw["path_prefix"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "conduit_file": self.conduit_file,
            "ca_file": self.ca_file,
            "slot": self.slot,
            "path_prefix": self.path_prefix,
        }


@dataclass(frozen=True)
class ServiceFederationConfig:
    """Uniform user-space service federation envelope (schema v1)."""

    domain: FederationDomain
    mode: FederationMode
    on_unavailable: UnavailablePolicy
    gateway: GatewayRoute | None = None
    post_write_refresh_hint: bool | None = None
    schema: Literal["copilot-extensions.service-federation"] = SCHEMA
    version: Literal[1] = VERSION

    def __post_init__(self) -> None:
        if self.schema != SCHEMA or type(self.version) is not int or self.version != VERSION:
            raise ConfigurationError("unsupported service federation schema or version")
        if self.domain not in DOMAINS:
            raise ConfigurationError(f"unsupported service federation domain: {self.domain!r}")
        if self.mode not in MODES:
            raise ConfigurationError(f"unsupported service federation mode: {self.mode!r}")
        if self.on_unavailable not in ON_UNAVAILABLE:
            raise ConfigurationError(
                f"unsupported on_unavailable policy: {self.on_unavailable!r}",
            )
        if self.mode == "local-only":
            if self.gateway is not None:
                raise ConfigurationError("local-only mode forbids gateway routing")
        else:
            if type(self.gateway) is not GatewayRoute:
                raise ConfigurationError("federated modes require single-Gateway routing")
        if (
            self.domain == "dispatch"
            and self.mode == "federated-central"
            and self.on_unavailable == "local-fallback"
        ):
            raise ConfigurationError(
                "dispatch in federated-central mode refuses local-fallback",
            )
        if self.post_write_refresh_hint is not None:
            if type(self.post_write_refresh_hint) is not bool:
                raise ConfigurationError("post_write_refresh_hint must be a boolean")
            if not (
                self.domain == "pull-requests"
                and self.mode == "federated-read-direct-write"
            ):
                raise ConfigurationError(
                    "post_write_refresh_hint is valid only for pull-requests in "
                    "federated-read-direct-write mode",
                )

    @classmethod
    def parse(cls, raw: object) -> ServiceFederationConfig:
        if type(raw) is not dict:
            raise ConfigurationError("service federation configuration must be an object")
        unknown = set(raw) - _CONFIG_KEYS
        if unknown:
            raise ConfigurationError("unknown service federation configuration field")
        if (
            raw.get("schema") != SCHEMA
            or type(raw.get("version")) is not int
            or raw["version"] != VERSION
        ):
            raise ConfigurationError("unsupported service federation schema or version")
        domain = raw.get("domain")
        if type(domain) is not str or domain not in DOMAINS:
            raise ConfigurationError("invalid service federation domain")
        mode = raw.get("mode")
        if type(mode) is not str or mode not in MODES:
            raise ConfigurationError("invalid service federation mode")
        on_unavailable = raw.get("on_unavailable")
        if type(on_unavailable) is not str or on_unavailable not in ON_UNAVAILABLE:
            raise ConfigurationError("explicit on_unavailable policy is required")

        raw_gateway = raw.get("gateway")
        gateway: GatewayRoute | None = None
        if raw_gateway is not None:
            gateway = GatewayRoute.parse(raw_gateway)

        raw_hint = raw.get("post_write_refresh_hint")
        hint: bool | None = None
        if "post_write_refresh_hint" in raw:
            if type(raw_hint) is not bool:
                raise ConfigurationError("post_write_refresh_hint must be a boolean")
            hint = raw_hint

        return cls(
            schema=SCHEMA,
            version=VERSION,
            domain=cast(FederationDomain, domain),
            mode=cast(FederationMode, mode),
            gateway=gateway,
            on_unavailable=cast(UnavailablePolicy, on_unavailable),
            post_write_refresh_hint=hint,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "version": self.version,
            "domain": self.domain,
            "mode": self.mode,
            "on_unavailable": self.on_unavailable,
        }
        if self.gateway is not None:
            payload["gateway"] = self.gateway.to_dict()
        if self.post_write_refresh_hint is not None:
            payload["post_write_refresh_hint"] = self.post_write_refresh_hint
        return payload


def read_service_federation(path: Path | str, *, limit: int = 65536) -> ServiceFederationConfig:
    """Read and validate one ordinary service-federation JSON file."""
    target = Path(path)
    if not target.is_absolute():
        raise ConfigurationError("service federation path must be absolute")
    try:
        info = target.lstat()
    except OSError as exc:
        raise ConfigurationError(f"cannot stat service federation file: {exc}") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTR)
    ):
        raise ConfigurationError("service federation file must be an ordinary file")
    try:
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise ConfigurationError("service federation file was replaced during read")
            body = stream.read(limit + 1)
    except ConfigurationError:
        raise
    except OSError as exc:
        raise ConfigurationError(f"cannot read service federation file: {exc}") from exc
    if not body or len(body) > limit:
        raise ConfigurationError("service federation file size out of bounds")
    try:
        decoded = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ConfigurationError(f"invalid service federation JSON: {exc}") from exc
    return ServiceFederationConfig.parse(decoded)
