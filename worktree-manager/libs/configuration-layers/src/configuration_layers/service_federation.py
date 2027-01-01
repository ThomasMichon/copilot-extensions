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

FederationDomain = Literal["vault", "pull-requests", "dispatch", "index", "chat", "bridge"]
FederationMode = Literal[
    "local-only",
    "federated-read",
    "federated-read-direct-write",
    "federated-central",
    "credential-custodian",
]
UnavailablePolicy = Literal["pause", "fail", "local-fallback"]
AuthKind = Literal["machine-proof", "az-login", "vault-capability"]

DOMAINS: frozenset[str] = frozenset({"vault", "pull-requests", "dispatch", "index", "chat", "bridge"})
MODES: frozenset[str] = frozenset({
    "local-only",
    "federated-read",
    "federated-read-direct-write",
    "federated-central",
    "credential-custodian",
})
ON_UNAVAILABLE: frozenset[str] = frozenset({"pause", "fail", "local-fallback"})
AUTH_KINDS: frozenset[str] = frozenset({"machine-proof", "az-login", "vault-capability"})

_GATEWAY_KEYS = frozenset({"origin", "conduit_file", "ca_file", "slot", "path_prefix"})
_AUTH_KEYS_BY_KIND: dict[str, frozenset[str]] = {
    "machine-proof": frozenset({"kind", "principal", "audience", "resource", "proof_key_file"}),
    "az-login": frozenset({"kind", "resource", "tenant", "token_file"}),
    "vault-capability": frozenset({"kind", "binding", "capability_file", "resource", "tenant"}),
}
_CONFIG_KEYS = frozenset({
    "schema",
    "version",
    "domain",
    "mode",
    "gateway",
    "auth",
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


def _printable_field(value: object, *, label: str, max_len: int = 2048) -> str:
    if (
        type(value) is not str
        or not 0 < len(value) <= max_len
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise ConfigurationError(f"invalid service federation {label}")
    return value


def _nonwildcard_field(value: object, *, label: str) -> str:
    text = _printable_field(value, label=label)
    if text == "*":
        raise ConfigurationError(f"wildcard service federation {label} is forbidden")
    return text


def _optional_printable_field(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    return _printable_field(value, label=label)


def _optional_nonwildcard_field(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    return _nonwildcard_field(value, label=label)


@dataclass(frozen=True)
class FederationAuth:
    """Typed authentication descriptor for a federated service domain."""

    kind: AuthKind
    principal: str | None = None
    audience: str | None = None
    resource: str | None = None
    tenant: str | None = None
    proof_key_file: str | None = None
    token_file: str | None = None
    binding: str | None = None
    capability_file: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in AUTH_KINDS:
            raise ConfigurationError(f"unsupported service federation auth kind: {self.kind!r}")
        _optional_printable_field(self.principal, label="auth.principal")
        _optional_printable_field(self.audience, label="auth.audience")
        _optional_nonwildcard_field(self.resource, label="auth.resource")
        _optional_nonwildcard_field(self.tenant, label="auth.tenant")
        _optional_absolute_path(self.proof_key_file, label="auth.proof_key_file")
        _optional_absolute_path(self.token_file, label="auth.token_file")
        _optional_printable_field(self.binding, label="auth.binding")
        _optional_absolute_path(self.capability_file, label="auth.capability_file")
        if self.kind == "machine-proof":
            if any(
                val is not None
                for val in (self.tenant, self.token_file, self.binding, self.capability_file)
            ):
                raise ConfigurationError("machine-proof auth contains unsupported field")
        elif self.kind == "az-login":
            if self.resource is None or self.tenant is None:
                raise ConfigurationError("az-login auth requires non-wildcard resource and tenant")
            if any(
                val is not None
                for val in (self.principal, self.audience, self.proof_key_file, self.binding,
                            self.capability_file)
            ):
                raise ConfigurationError("az-login auth contains unsupported field")
        else:
            if any(
                val is not None
                for val in (self.principal, self.audience, self.proof_key_file, self.token_file)
            ):
                raise ConfigurationError("vault-capability auth contains unsupported field")

    @classmethod
    def parse(cls, raw: object) -> FederationAuth:
        if type(raw) is not dict:
            raise ConfigurationError("service federation auth must be an object")
        kind = raw.get("kind")
        if type(kind) is not str or kind not in AUTH_KINDS:
            raise ConfigurationError("invalid service federation auth kind")
        unknown = set(raw) - _AUTH_KEYS_BY_KIND[kind]
        if unknown:
            raise ConfigurationError("unknown service federation auth field")
        return cls(
            kind=cast(AuthKind, kind),
            principal=_optional_printable_field(raw.get("principal"), label="auth.principal"),
            audience=_optional_printable_field(raw.get("audience"), label="auth.audience"),
            resource=_optional_nonwildcard_field(raw.get("resource"), label="auth.resource"),
            tenant=_optional_nonwildcard_field(raw.get("tenant"), label="auth.tenant"),
            proof_key_file=_optional_absolute_path(
                raw.get("proof_key_file"), label="auth.proof_key_file",
            ),
            token_file=_optional_absolute_path(raw.get("token_file"), label="auth.token_file"),
            binding=_optional_printable_field(raw.get("binding"), label="auth.binding"),
            capability_file=_optional_absolute_path(
                raw.get("capability_file"), label="auth.capability_file",
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": self.kind}
        for name in (
            "principal",
            "audience",
            "resource",
            "tenant",
            "proof_key_file",
            "token_file",
            "binding",
            "capability_file",
        ):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        return payload


@dataclass(frozen=True)
class ServiceFederationConfig:
    """Uniform user-space service federation envelope (schema v1)."""

    domain: FederationDomain
    mode: FederationMode
    on_unavailable: UnavailablePolicy
    gateway: GatewayRoute | None = None
    auth: FederationAuth | None = None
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
            if self.auth is not None:
                raise ConfigurationError("local-only mode forbids auth configuration")
        else:
            if type(self.gateway) is not GatewayRoute:
                raise ConfigurationError("federated modes require single-Gateway routing")
            if self.auth is not None and type(self.auth) is not FederationAuth:
                raise ConfigurationError("invalid service federation auth")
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

        raw_auth = raw.get("auth")
        auth: FederationAuth | None = None
        if raw_auth is not None:
            auth = FederationAuth.parse(raw_auth)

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
            auth=auth,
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
        if self.auth is not None:
            payload["auth"] = self.auth.to_dict()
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
