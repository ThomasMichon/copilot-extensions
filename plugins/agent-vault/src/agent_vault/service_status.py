"""Pure rendering for daemon, password-lifetime and cache-warming status."""

from __future__ import annotations

from collections.abc import Mapping

from .password_lifetime import format_password_lifetime
from .cache_warm_status import format_cache_warm


_SAFE_STATUS_FIELDS = (
    "pid",
    "cli",
    "cached",
    "ttl",
    "daemon_persistent",
    "accepting_work",
    "version",
    "memory",
    "cache_warm",
    "cache_maintenance",
    "serving_context",
    "password_lifetime",
    "federated_relay",
    "unlocked_vaults",
)


def service_status_payload(
    response: Mapping[str, object], *, status: str, transport: str,
) -> dict[str, object]:
    """Project strictly non-secret service metadata for ``ping --json``."""
    payload: dict[str, object] = {
        "ok": True,
        "running": True,
        "status": status,
        "transport": transport,
        "serving_context": {"state": "unverified"},
    }
    for field in _SAFE_STATUS_FIELDS:
        if field in response:
            payload[field] = response[field]
    return payload


def format_service_status(
    response: Mapping[str, object], *, status: str, transport: str,
) -> str:
    daemon_lifetime = (
        "daemon=persistent" if response.get("daemon_persistent") is True
        else f"daemon idle TTL {response['ttl']}s"
    )
    password_lifetime = format_password_lifetime(response.get("password_lifetime"))
    warming = (
        f", cache warm={format_cache_warm(response['cache_warm'])}" if "cache_warm" in response else ""
    )
    context = response.get("serving_context")
    owner = context.get("context", "unverified") if isinstance(context, Mapping) else "unverified"
    primary = context.get("primary_at_start", "unverified") if isinstance(context, Mapping) else "unverified"
    memory = response.get("memory")
    rss = memory.get("rss_bytes") if isinstance(memory, Mapping) else None
    resident = f", rss={rss / 1048576:.0f} MiB" if type(rss) is int else ""
    return (
        f"Vault service running - PID {response['pid']}, "
        f"{daemon_lifetime}, password lifetime={password_lifetime}, "
        f"{response['cached']} cached, "
        f"status={status}, via {transport}{resident}{warming}, serving context={owner}, "
        f"primary cache at start={primary}"
    )
