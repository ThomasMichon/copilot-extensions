"""Data models and key helpers for FederationHubStore."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

from .federation_bridge_projection import BridgeInventoryState
from .federation_freshness_store import SpokeCoverage
from .federation_wire import SnapshotCompleteness

SpokeStatus = Literal["connected", "stale", "disconnected"]
StreamKey = tuple[str, str]


class AmbiguousTargetError(ValueError):
    """Raised when an unqualified agent name matches multiple spokes."""

    def __init__(self, target: str, spokes: list[str]) -> None:
        self.target = target
        self.spokes = list(spokes)
        super().__init__(
            f"Ambiguous federation target {target!r} across spokes: {', '.join(self.spokes)}"
        )


@dataclass
class SpokeRecord:
    """Cached state and liveness metadata for one connected or recent spoke."""

    spoke_id: str
    epoch: str
    machine: str | None = None
    environment: str | None = None
    route_host: str | None = None
    bridge_version: str = ""
    http_protocol_version: int = 0
    capabilities: dict[str, Any] = field(default_factory=dict)
    status: SpokeStatus = "connected"
    connected_at: float = field(default_factory=time.time)
    last_heartbeat_at: float = field(default_factory=time.time)
    last_snapshot_at: float | None = None
    disconnected_at: float | None = None
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    worktrees: dict[str, dict[str, Any]] = field(default_factory=dict)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    live_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_questions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pending_prompts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    session_cursors: dict[str, int] = field(default_factory=dict)
    live_cursors: dict[str, int] = field(default_factory=dict)
    coverage: SpokeCoverage = field(default_factory=SpokeCoverage)
    bridge_inventory: BridgeInventoryState = field(default_factory=BridgeInventoryState)
    collection_completeness: SnapshotCompleteness | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "spoke_id": self.spoke_id,
            "machine": self.machine,
            "environment": self.environment,
            "route_host": self.route_host,
            "bridge_version": self.bridge_version,
            "http_protocol_version": self.http_protocol_version,
            "epoch": self.epoch,
            "status": self.status,
            "stale": self.status != "connected",
            "connected_at": self.connected_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "last_snapshot_at": self.last_snapshot_at,
            "snapshot_received": self.last_snapshot_at is not None,
            "disconnected_at": self.disconnected_at,
            "capabilities": dict(self.capabilities),
            **(
                {"collection_completeness": self.collection_completeness.model_dump()}
                if self.collection_completeness is not None
                else {}
            ),
            "counts": {
                "agents": len(self.agents),
                "worktrees": len(self.worktrees),
                "sessions": len(self.sessions),
                "live_sessions": len(self.live_sessions),
            },
        }


def _annotate(item: dict[str, Any], spoke: SpokeRecord) -> dict[str, Any]:
    return {
        **item,
        "spoke_id": spoke.spoke_id,
        "spoke_status": spoke.status,
        "stale": spoke.status != "connected",
    }


def _item_key(item: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    for field_name in candidates:
        raw = item.get(field_name)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _split_qualified_agent(agent_name: str, spoke_id: str | None) -> tuple[str | None, str]:
    if spoke_id is not None:
        return spoke_id, agent_name
    if ":" in agent_name:
        prefix, rest = agent_name.split(":", 1)
        if prefix and rest:
            return prefix, rest
    return None, agent_name


__all__ = [
    "AmbiguousTargetError",
    "SpokeRecord",
    "SpokeStatus",
    "StreamKey",
    "_annotate",
    "_item_key",
    "_split_qualified_agent",
]
