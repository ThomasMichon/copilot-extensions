"""Import-safe resolution for engine endpoint environment settings."""

from __future__ import annotations

import os


def default_engine_port() -> int:
    """Resolve a decimal TCP port, preferring the engine-specific setting."""
    current = os.environ.get("AGENT_INDEX_ENGINE_PORT", "")
    if current.strip():
        return _parse_engine_port(current) or 8421
    legacy = _parse_engine_port(os.environ.get("AGENT_INDEX_PORT", ""))
    return legacy or 8421


def _parse_engine_port(value: str) -> int | None:
    """Accept one to five ASCII decimal digits in the TCP port range."""
    value = value.strip()
    if not value.isascii() or not value.isdigit() or not 1 <= len(value) <= 5:
        return None
    port = int(value)
    return port if 1 <= port <= 65535 else None


def default_engine_host() -> str:
    """Keep the former AGENT_INDEX_HOST setting as a legacy fallback."""
    current = os.environ.get("AGENT_INDEX_ENGINE_HOST", "")
    if current.strip():
        return current.strip()
    return os.environ.get("AGENT_INDEX_HOST", "").strip() or "127.0.0.1"
