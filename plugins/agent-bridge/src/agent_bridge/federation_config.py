"""Configuration models for opt-in agent-bridge hub-and-spoke federation."""

from __future__ import annotations

import hmac
import os
import shlex
import subprocess
from typing import Any
from urllib.parse import urlparse, urlunparse

from agent_procutil import no_window_kwargs  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, field_validator, model_validator

from .federation_gateway_client import FederationGatewayConfig

_ALLOWED_ENDPOINT_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_TOKEN_COMMAND_TIMEOUT_S = 10.0
_AUTH_SCHEME_WORD = "Bear" + "er"
_AUTH_SCHEME_PREFIX = _AUTH_SCHEME_WORD + " "


def build_federation_auth_headers(token: str) -> dict[str, str]:
    """Build an Authorization header for federation HTTP/WS requests."""
    cleaned = token.strip()
    if not cleaned:
        return {}
    return {"Authorization": _AUTH_SCHEME_PREFIX + cleaned}


def extract_federation_token(header_value: str | None) -> str:
    """Extract a token from an Authorization header value, or return empty string."""
    if not header_value:
        return ""
    parts = header_value.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == _AUTH_SCHEME_WORD.lower():
        return parts[1].strip()
    return ""


def _validate_endpoint_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_ENDPOINT_SCHEMES:
        raise ValueError(
            f"federation endpoint scheme must be one of {sorted(_ALLOWED_ENDPOINT_SCHEMES)}"
        )
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("federation endpoint must include a hostname")
    # Accessing parsed.port validates numeric syntax and 0..65535 range.
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("federation endpoint port must be between 1 and 65535")
    return cleaned.rstrip("/")


class FederationSpokeConfig(BaseModel):
    """Spoke-side configuration connecting a local agent-bridge daemon to a hub."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    endpoint: str | None = Field(
        default=None,
        description="Base HTTP(S) or WS(S) URL of the federated hub endpoint.",
    )
    gateway: FederationGatewayConfig | None = Field(
        default=None,
        description="Optional shared Fleet Gateway configuration (machine-key-v1).",
    )
    gateway_federation_file: str | None = Field(
        default=None,
        description=(
            "Optional absolute path to a copilot-extensions.service-federation/v1 "
            "bridge envelope file."
        ),
    )
    token: str | None = Field(
        default=None,
        description="Optional inline spoke auth token (prefer token_env or token_command).",
    )
    token_env: str | None = Field(
        default=None,
        description="Environment variable holding the spoke auth token.",
    )
    token_command: str | list[str] | None = Field(
        default=None,
        description="Command returning the spoke auth token on stdout.",
    )
    spoke_id: str | None = Field(
        default=None,
        description="Explicit spoke identifier; defaults to local execution space or hostname.",
    )
    machine: str | None = Field(
        default=None,
        description="Optional human-readable machine label reported to the hub.",
    )
    environment: str | None = Field(
        default=None,
        description="Optional environment label (e.g. linux, wsl, windows, container).",
    )
    route_host: str | None = Field(
        default=None,
        description=(
            "Optional explicit execution route alias for fleet projection (defaults to spoke_id)."
        ),
    )
    heartbeat_interval_s: float = Field(default=15.0, gt=0.0, allow_inf_nan=False)
    reconnect_min_s: float = Field(default=1.0, gt=0.0, allow_inf_nan=False)
    reconnect_max_s: float = Field(default=30.0, gt=0.0, allow_inf_nan=False)
    snapshot_interval_s: float = Field(default=60.0, ge=0.0, allow_inf_nan=False)
    rpc_timeout_s: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    verify_tls: bool = True
    enabled: bool = True
    reflect_fleet_bridges: bool = Field(
        default=False,
        description=(
            "Opt in to receiving Hub-reflected fleet Bridge inventory over the "
            "persistent federation WebSocket so local fleet reads avoid SSH fan-out."
        ),
    )

    @field_validator("endpoint")
    @classmethod
    def _check_endpoint(cls, value: str | None) -> str | None:
        return _validate_endpoint_url(value)

    @model_validator(mode="after")
    def _check_backoff_bounds(self) -> FederationSpokeConfig:
        if self.reconnect_max_s < self.reconnect_min_s:
            raise ValueError("reconnect_max_s must be >= reconnect_min_s")
        if self.gateway is not None and self.gateway_federation_file is not None:
            raise ValueError("gateway and gateway_federation_file are mutually exclusive")
        if self.uses_gateway:
            if not self.verify_tls:
                raise ValueError("shared Fleet Gateway mode requires verify_tls=True")
            if self.endpoint is not None or any(
                val is not None for val in (self.token, self.token_env, self.token_command)
            ):
                raise ValueError(
                    "shared Fleet Gateway mode cannot be combined with direct endpoint or tokens"
                )
        return self

    @property
    def uses_gateway(self) -> bool:
        """True when spoke connects through the shared Fleet Gateway."""
        return bool(self.gateway is not None or self.gateway_federation_file)

    @property
    def is_active(self) -> bool:
        """True when federation is enabled and either endpoint or Gateway is configured."""
        return bool(self.enabled and (self.endpoint or self.uses_gateway))

    def resolve_gateway_config(self) -> FederationGatewayConfig:
        """Resolve the active shared Fleet Gateway client configuration."""
        if self.gateway is not None:
            return self.gateway
        if self.gateway_federation_file is not None:
            return FederationGatewayConfig.from_service_federation_file(
                self.gateway_federation_file
            )
        raise ValueError("shared Fleet Gateway configuration is not set")

    def http_base_url(self, ws_suffix: str = "/api/v1/federation/ws") -> str:
        """Return the normalized http(s) base URL for the hub."""
        if not self.endpoint:
            raise ValueError("federation endpoint is not configured")
        parsed = urlparse(self.endpoint)
        scheme_map = {"ws": "http", "wss": "https", "http": "http", "https": "https"}
        scheme = scheme_map[parsed.scheme.lower()]
        path = parsed.path.rstrip("/")
        norm_suffix = ws_suffix if ws_suffix.startswith("/") else f"/{ws_suffix}"
        if path.endswith(norm_suffix):
            path = path[: -len(norm_suffix)].rstrip("/")
        return urlunparse(parsed._replace(scheme=scheme, path=path, query="", fragment=""))

    def ws_url(self, suffix: str = "/api/v1/federation/ws") -> str:
        """Return the WebSocket ingress URL for the hub, preserving any path prefix."""
        if not self.endpoint:
            raise ValueError("federation endpoint is not configured")
        parsed = urlparse(self.endpoint)
        scheme_map = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}
        scheme = scheme_map[parsed.scheme.lower()]
        base_path = parsed.path.rstrip("/")
        norm_suffix = suffix if suffix.startswith("/") else f"/{suffix}"
        if base_path.endswith(norm_suffix):
            full_path = base_path
        else:
            full_path = f"{base_path}{norm_suffix}"
        return urlunparse(parsed._replace(scheme=scheme, path=full_path, query="", fragment=""))

    def resolve_token(self, *, env: dict[str, str] | None = None) -> str:
        """Resolve spoke auth token: token_command -> token_env -> inline token."""
        environ = os.environ if env is None else env
        if self.token_command:
            argv = (
                shlex.split(self.token_command)
                if isinstance(self.token_command, str)
                else list(self.token_command)
            )
            if not argv:
                raise ValueError("federation.token_command must not be empty")
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=_TOKEN_COMMAND_TIMEOUT_S,
                check=False,
                **no_window_kwargs(),
            )
            if proc.returncode != 0:
                detail = str(proc.stderr or "").strip() or f"exit status {proc.returncode}"
                raise RuntimeError(f"federation token_command failed: {detail}")
            resolved = str(proc.stdout or "").strip()
            if resolved:
                return resolved
        if self.token_env:
            from_env = environ.get(self.token_env, "").strip()
            if from_env:
                return from_env
        return (self.token or "").strip()


class FederationHubConfig(BaseModel):
    """Configuration for running agent-bridge in zero-agent federated hub mode."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    host: str = "0.0.0.0"
    port: int = Field(default=9285, ge=0, le=65535)
    hub_id: str = Field(default="hub-default", min_length=1)
    caller_token: str | None = Field(default=None, repr=False)
    caller_tokens: dict[str, str] = Field(default_factory=dict, repr=False)
    spoke_token: str | None = None
    spoke_tokens: dict[str, str] = Field(default_factory=dict)
    heartbeat_timeout_s: float = Field(default=45.0, gt=0.0, allow_inf_nan=False)
    disconnect_evict_s: float = Field(default=300.0, ge=0.0, allow_inf_nan=False)
    max_events_per_session: int = Field(default=2000, ge=1)
    max_fleet_events: int = Field(default=2000, ge=1)
    rpc_timeout_s: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    reflection_spokes: list[str] = Field(
        default_factory=list,
        description=(
            "Explicit allowlist of spoke_ids authorized to receive Hub-reflected "
            "fleet Bridge inventory over WebSocket."
        ),
    )
    reflection_allow_all_spokes: bool = Field(
        default=False,
        description=(
            "Explicit opt-in authorizing all authenticated spokes to receive "
            "Hub-reflected fleet Bridge inventory."
        ),
    )
    allow_insecure_no_auth: bool = False
    gateway_auth_only: bool = False

    def validate_auth_ready(self) -> None:
        """Fail closed unless explicit auth mode is configured cleanly."""
        if self.gateway_auth_only:
            if (
                self.allow_insecure_no_auth
                or self.reflection_allow_all_spokes
                or self.caller_token
                or self.caller_tokens
                or self.spoke_token
                or self.spoke_tokens
            ):
                raise ValueError(
                    "gateway_auth_only cannot be combined with token auth or insecure flags"
                )
            return
        if self.allow_insecure_no_auth:
            return
        caller_secrets = self._caller_secrets()
        if not caller_secrets:
            raise ValueError(
                "Federation hub requires caller_token or caller_tokens"
            )
        if any(not name.strip() or not token.strip() for name, token in self.caller_tokens.items()):
            raise ValueError("Federation hub caller_tokens requires non-empty names and tokens")
        if len(set(caller_secrets)) != len(caller_secrets):
            raise ValueError("Federation hub caller credentials must be distinct")
        spoke_secrets = {
            token.strip()
            for token in (self.spoke_token or "", *self.spoke_tokens.values())
            if token.strip()
        }
        if not spoke_secrets:
            raise ValueError(
                "Federation hub requires spoke_token or spoke_tokens "
                "(or AGENT_BRIDGE_HUB_SPOKE_TOKEN)"
            )
        if spoke_secrets.intersection(caller_secrets):
            raise ValueError("Federation hub caller and spoke credentials must be distinct")

    def _caller_secrets(self) -> tuple[str, ...]:
        return tuple(
            token.strip()
            for token in (self.caller_token or "", *self.caller_tokens.values())
            if token.strip()
        )

    def authorize_caller(self, provided_token: str) -> bool:
        """Verify a caller token in constant time."""
        if self.gateway_auth_only:
            return False
        if self.allow_insecure_no_auth:
            return True
        if not provided_token:
            return False
        provided = provided_token.encode()
        matched = False
        for expected in self._caller_secrets():
            matched |= hmac.compare_digest(provided, expected.encode())
        return matched

    def authorize_spoke(self, provided_token: str, *, spoke_id: str | None = None) -> bool:
        """Verify a spoke token against per-spoke and shared tokens in constant time."""
        if self.gateway_auth_only:
            return False
        if self.allow_insecure_no_auth:
            return True
        if not provided_token:
            return False
        if spoke_id and spoke_id in self.spoke_tokens:
            expected = self.spoke_tokens[spoke_id].strip()
            if expected and hmac.compare_digest(provided_token, expected):
                return True
        if spoke_id is None:
            for candidate in self.spoke_tokens.values():
                expected = candidate.strip()
                if expected and hmac.compare_digest(provided_token, expected):
                    return True
        shared = (self.spoke_token or "").strip()
        if shared and hmac.compare_digest(provided_token, shared):
            return True
        return False

    def authorize_spoke_reflection(
        self,
        spoke_id: str,
        *,
        provided_token: str | None = None,
        gateway_authorized: bool = False,
    ) -> bool:
        """Fail closed unless *spoke_id* is explicitly authorized for fleet reflection.

        Per-spoke allowlist entries require an identity-bound per-spoke credential
        from ``spoke_tokens`` that is distinct from any shared ``spoke_token`` or
        other spoke's token so an ingestion-only spoke cannot impersonate an
        allowlisted ID. Shared credentials are only accepted under the explicit
        ``reflection_allow_all_spokes`` policy. In Gateway-only mode, a matched
        ``GatewayVerifiedAuth`` identity satisfies identity binding while still
        requiring *spoke_id* to appear in ``reflection_spokes``.
        """
        if self.gateway_auth_only:
            if not gateway_authorized:
                return False
            cleaned = spoke_id.strip()
            return bool(cleaned) and any(
                entry.strip() == cleaned for entry in self.reflection_spokes if entry.strip()
            )
        if self.reflection_allow_all_spokes:
            return True
        cleaned = spoke_id.strip()
        if not cleaned:
            return False
        if not any(entry.strip() == cleaned for entry in self.reflection_spokes if entry.strip()):
            return False
        if self.allow_insecure_no_auth:
            return True
        if provided_token is None:
            return False
        expected = self.spoke_tokens.get(cleaned, "").strip()
        if not expected or not hmac.compare_digest(provided_token, expected):
            return False
        shared = (self.spoke_token or "").strip()
        if shared and hmac.compare_digest(expected, shared):
            return False
        for other_id, other_token in self.spoke_tokens.items():
            other_clean = other_token.strip()
            if other_id != cleaned and other_clean and hmac.compare_digest(expected, other_clean):
                return False
        return True

    @classmethod
    def from_env(
        cls,
        *,
        env: dict[str, str] | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> FederationHubConfig:
        """Construct hub configuration from AGENT_BRIDGE_HUB_* env vars and overrides."""
        environ = os.environ if env is None else env
        data: dict[str, Any] = {}
        if environ.get("AGENT_BRIDGE_HUB_HOST"):
            data["host"] = environ["AGENT_BRIDGE_HUB_HOST"].strip()
        if environ.get("AGENT_BRIDGE_HUB_PORT"):
            data["port"] = int(environ["AGENT_BRIDGE_HUB_PORT"].strip())
        if environ.get("AGENT_BRIDGE_HUB_ID"):
            data["hub_id"] = environ["AGENT_BRIDGE_HUB_ID"].strip()
        if environ.get("AGENT_BRIDGE_HUB_CALLER_TOKEN"):
            data["caller_token"] = environ["AGENT_BRIDGE_HUB_CALLER_TOKEN"].strip()
        if environ.get("AGENT_BRIDGE_HUB_SPOKE_TOKEN"):
            data["spoke_token"] = environ["AGENT_BRIDGE_HUB_SPOKE_TOKEN"].strip()
        if environ.get("AGENT_BRIDGE_HUB_HEARTBEAT_TIMEOUT_S"):
            data["heartbeat_timeout_s"] = float(
                environ["AGENT_BRIDGE_HUB_HEARTBEAT_TIMEOUT_S"].strip()
            )
        if environ.get("AGENT_BRIDGE_HUB_DISCONNECT_EVICT_S"):
            data["disconnect_evict_s"] = float(
                environ["AGENT_BRIDGE_HUB_DISCONNECT_EVICT_S"].strip()
            )
        if environ.get("AGENT_BRIDGE_HUB_MAX_EVENTS_PER_SESSION"):
            data["max_events_per_session"] = int(
                environ["AGENT_BRIDGE_HUB_MAX_EVENTS_PER_SESSION"].strip()
            )
        if environ.get("AGENT_BRIDGE_HUB_RPC_TIMEOUT_S"):
            data["rpc_timeout_s"] = float(
                environ["AGENT_BRIDGE_HUB_RPC_TIMEOUT_S"].strip()
            )
        if environ.get("AGENT_BRIDGE_HUB_REFLECTION_SPOKES"):
            data["reflection_spokes"] = [
                item.strip()
                for item in environ["AGENT_BRIDGE_HUB_REFLECTION_SPOKES"].split(",")
                if item.strip()
            ]
        raw_allow_all = environ.get("AGENT_BRIDGE_HUB_REFLECTION_ALLOW_ALL", "").strip().lower()
        if raw_allow_all in {"1", "true", "yes"}:
            data["reflection_allow_all_spokes"] = True
        elif raw_allow_all in {"0", "false", "no"}:
            data["reflection_allow_all_spokes"] = False
        if overrides:
            for key, value in overrides.items():
                if value is not None:
                    data[key] = value
        return cls(**data)
