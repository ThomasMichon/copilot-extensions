"""Configuration types, parsers, and validators for resilient stdio upstreams."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import ServerSpec

RECONNECT_MODES = ("none", "on-demand")


@dataclass
class CatalogCacheSpec:
    """Optional on-disk snapshot cache for ``initialize`` + ``tools/list``."""

    enabled: bool = False
    path: str | None = None
    ttl: float = 86400.0  # seconds; <= 0 disables expiry


def parse_catalog_cache(raw: Any) -> CatalogCacheSpec:
    """Parse ``server.catalog_cache`` (bool, mapping, or None)."""
    from .config import ConfigError

    if raw is None:
        return CatalogCacheSpec()
    if isinstance(raw, bool):
        return CatalogCacheSpec(enabled=raw)
    if not isinstance(raw, dict):
        raise ConfigError("server.catalog_cache must be a boolean or a mapping")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("server.catalog_cache.enabled must be a boolean")
    path = raw.get("path")
    if path is not None and not isinstance(path, str):
        raise ConfigError("server.catalog_cache.path must be a string")
    raw_ttl = raw.get("ttl", 86400.0)
    if isinstance(raw_ttl, bool):
        raise ConfigError("server.catalog_cache.ttl must be a finite non-negative number")
    try:
        ttl = float(raw_ttl)
    except (TypeError, ValueError):
        raise ConfigError(
            f"server.catalog_cache.ttl must be a finite non-negative number, got {raw_ttl!r}"
        ) from None
    return CatalogCacheSpec(enabled=enabled, path=path, ttl=ttl)


def parse_retry_read_only_tools(raw: Any) -> list[str]:
    """Parse ``server.retry_read_only_tools`` (list of glob patterns)."""
    from .config import ConfigError

    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ConfigError("server.retry_read_only_tools must be a list of non-empty strings")
    return list(raw)


def parse_upstream_idle_timeout(raw: Any) -> float:
    """Parse ``server.upstream_idle_timeout`` (finite non-negative seconds)."""
    from .config import ConfigError

    if raw is None:
        return 0.0
    if isinstance(raw, bool):
        raise ConfigError("server.upstream_idle_timeout must be a finite non-negative number")
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise ConfigError(
            f"server.upstream_idle_timeout must be a finite non-negative number, got {raw!r}"
        ) from None


def parse_stdio_resilience(raw_server: dict[str, Any]) -> dict[str, Any]:
    """Parse all optional stdio-resilience fields from a ``server`` mapping."""
    return {
        "reconnect": str(raw_server.get("reconnect", "none")),
        "lazy": raw_server.get("lazy", False),
        "upstream_idle_timeout": parse_upstream_idle_timeout(
            raw_server.get("upstream_idle_timeout")
        ),
        "catalog_cache": parse_catalog_cache(raw_server.get("catalog_cache")),
        "retry_read_only_tools": parse_retry_read_only_tools(
            raw_server.get("retry_read_only_tools")
        ),
    }


def validate_stdio_resilience(server: ServerSpec) -> list[str]:
    """Validate stdio-resilience fields on ``server``."""
    errors: list[str] = []
    if server.reconnect not in RECONNECT_MODES:
        errors.append(
            f"server.reconnect '{server.reconnect}' must be one of {RECONNECT_MODES}"
        )
    if not isinstance(server.lazy, bool):
        errors.append("server.lazy must be a boolean")
    if not math.isfinite(server.upstream_idle_timeout) or server.upstream_idle_timeout < 0:
        errors.append("server.upstream_idle_timeout must be a finite number >= 0")
    if not math.isfinite(server.catalog_cache.ttl) or server.catalog_cache.ttl < 0:
        errors.append("server.catalog_cache.ttl must be a finite number >= 0")

    has_any = (
        server.reconnect != "none"
        or bool(server.lazy)
        or server.upstream_idle_timeout > 0
        or server.catalog_cache.enabled
        or bool(server.retry_read_only_tools)
    )
    if has_any and server.type != "stdio":
        errors.append(
            "server.reconnect/lazy/upstream_idle_timeout/catalog_cache/retry_read_only_tools "
            f"are only supported for transport 'stdio' (got '{server.type}')"
        )
    if server.upstream_idle_timeout > 0 and server.reconnect != "on-demand":
        errors.append(
            "server.upstream_idle_timeout > 0 requires server.reconnect: 'on-demand'"
        )
    return errors
