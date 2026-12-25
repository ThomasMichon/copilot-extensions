"""Value-only Connection Owner beacon identity and freshness."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any

_LIVE_STALE_INTERVALS = 3
_LIVE_STALE_FLOOR = 45.0
_LIVE_FUTURE_TOLERANCE = 5.0


def sanitize_relay_ports(raw: Any) -> dict[str, int]:
    """Validate a CodeSpace -> TCP port mapping from a liveness beacon."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(cs): int(port)
        for cs, port in sorted(raw.items())
        if isinstance(cs, str)
        and isinstance(port, int)
        and not isinstance(port, bool)
        and 1 <= port <= 65535
    }


def channel_host_port_drifted(channel: Any) -> bool:
    """True when a live relay channel's host target differs from the current live port."""
    established = getattr(channel, "_established_host_port", None)
    resolver = getattr(channel, "_resolve_host_port", None)
    if not isinstance(established, int) or established <= 0 or not callable(resolver):
        return False
    try:
        current = int(resolver() or 0)
    except Exception:
        return False
    return current > 0 and current != established


def active_relay_ports_of(channels: dict[str, Any]) -> dict[str, int]:
    """CodeSpace -> remote listen port for each currently-live relay channel."""
    ports: dict[str, int] = {}
    for cs, channel in channels.items():
        if not channel.is_alive:
            continue
        port = getattr(channel, "relay_port", getattr(channel, "_relay_port", None))
        if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
            ports[cs] = port
    return ports


@dataclass
class OwnerLiveness:
    """A snapshot of the running Connection Owner daemon's liveness beacon."""

    pid: int
    host: str
    heartbeat_at: float
    interval: float
    process_started_at: float = 0.0
    process_identity: str | None = None
    active: tuple[str, ...] = ()
    active_relay_ports: dict[str, int] = field(default_factory=dict)
    bridge_forwards: tuple[str, ...] = ()
    version: str = ""
    owner_control_version: int = 0
    runtime_identity: str = ""
    state: str = "active"
    work_lease_version: int = 0
    portable_mux_version: int = 0

    def staleness_threshold(self) -> float:
        return max(_LIVE_STALE_FLOOR, _LIVE_STALE_INTERVALS * max(self.interval, 0.0))

    def is_fresh(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        age = now - self.heartbeat_at
        if age < 0:
            return age >= -_LIVE_FUTURE_TOLERANCE
        return age <= self.staleness_threshold()
