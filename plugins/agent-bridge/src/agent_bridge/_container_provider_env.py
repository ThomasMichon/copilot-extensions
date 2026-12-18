"""Propagate bound ``agent-containers`` installation environment to exec children."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CONTAINER_PROVIDER_ENV_KEYS = frozenset({
    "AGENT_CONTAINERS_HOME",
    "AGENT_CONTAINERS_STATE_DIR",
    "AGENT_CONTAINERS_CONFIG",
    "AGENT_CONTAINERS_DRIVERS_DIR",
    "AGENT_CONTAINERS_PAYLOAD_ROOT",
    "COPILOT_EXTENSIONS_CONTEXT",
})


def extract_container_provider_env(venue: Mapping[str, Any] | None) -> dict[str, str | None] | None:
    """Return validated ``runtime_proxy.provider_environment`` or ``None`` when absent."""
    if not isinstance(venue, Mapping):
        return None
    binding = venue.get("runtime_proxy")
    if not isinstance(binding, Mapping):
        return None
    scope = binding.get("provider_environment")
    if scope is None:
        return None
    if (
        not isinstance(scope, Mapping)
        or set(scope.keys()) != CONTAINER_PROVIDER_ENV_KEYS
        or any(
            value is not None and (not isinstance(value, str) or "\0" in value)
            for value in scope.values()
        )
    ):
        raise RuntimeError("Invalid bound runtime proxy installation environment")
    return {str(key): value for key, value in scope.items()}


def apply_container_provider_env(
    venue: Mapping[str, Any] | None,
    env: dict[str, str],
) -> list[str]:
    """Apply ``runtime_proxy.provider_environment`` onto *env* and return keys to unset."""
    scope = extract_container_provider_env(venue)
    if scope is None:
        return []
    unset: list[str] = ["PYTHONPATH", "PYTHONHOME"]
    for key in unset:
        env.pop(key, None)
    for key, value in scope.items():
        if value is None:
            env.pop(key, None)
            unset.append(key)
        else:
            env[key] = value
    return unset
