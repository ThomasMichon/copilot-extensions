"""Wire protocol envelopes and two-writer safety sanitization for federation."""

from __future__ import annotations

import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, model_validator

COLLECTION_SNAPSHOTS = "collection_snapshots"
COLLECTION_SNAPSHOTS_VERSION = 1
BRIDGE_INVENTORY_SNAPSHOTS = "bridge_inventory_snapshots"
BRIDGE_INVENTORY_SNAPSHOTS_VERSION = 1
FLEET_BRIDGE_REFLECTION = "fleet_bridge_reflection"
FLEET_BRIDGE_REFLECTION_VERSION = 1
CollectionStatus = Literal["complete", "incomplete"]


def supports_collection_snapshots(capabilities: dict[str, Any] | None) -> bool:
    value = (capabilities or {}).get(COLLECTION_SNAPSHOTS)
    return type(value) is int and value == COLLECTION_SNAPSHOTS_VERSION


def supports_bridge_inventory_snapshots(capabilities: dict[str, Any] | None) -> bool:
    value = (capabilities or {}).get(BRIDGE_INVENTORY_SNAPSHOTS)
    return type(value) is int and value == BRIDGE_INVENTORY_SNAPSHOTS_VERSION


def supports_fleet_bridge_reflection(capabilities: dict[str, Any] | None) -> bool:
    value = (capabilities or {}).get(FLEET_BRIDGE_REFLECTION)
    return type(value) is int and value == FLEET_BRIDGE_REFLECTION_VERSION

FEDERATION_PROTOCOL_VERSION = 1
FEDERATION_CAPABILITY = "agent_bridge_federation"
FEDERATION_CAPABILITY_VERSION = 1

_PERMISSION_EVENT_NAMES = frozenset({
    "permission_request",
    "permission.requested",
    "permission_resolved",
    "permission.completed",
})
_FORBIDDEN_REPRESENTED_PERMISSION_KEYS = frozenset(
    {"requestId", "request_id", "correlation_id", "correlationId"}
)


def _strip_permission_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_permission_ids(v)
            for k, v in value.items()
            if k not in _FORBIDDEN_REPRESENTED_PERMISSION_KEYS
        }
    if isinstance(value, list):
        return [_strip_permission_ids(item) for item in value]
    return value


def sanitize_represented_event(event: str, data: dict[str, Any]) -> dict[str, Any]:
    """Enforce the two-writer safety boundary on represented live-session events.

    A represented interactive session's permission prompts must remain strictly
    read-only: never forward any correlation or request identifier that could
    allow a remote viewer to answer on behalf of the terminal owner.
    """
    if event not in _PERMISSION_EVENT_NAMES:
        return dict(data)
    cleaned = _strip_permission_ids(data)
    if not isinstance(cleaned, dict):
        cleaned = {}
    cleaned["read_only"] = True
    return cleaned


class HelloFrame(BaseModel):
    type: Literal["hello"] = "hello"
    protocol_version: int = FEDERATION_PROTOCOL_VERSION
    spoke_id: str = Field(min_length=1)
    machine: str | None = None
    environment: str | None = None
    route_host: str | None = None
    bridge_version: str = ""
    http_protocol_version: int = 0
    epoch: str = Field(min_length=1)
    capabilities: dict[str, Any] = Field(default_factory=dict)


class HelloAckFrame(BaseModel):
    type: Literal["hello_ack"] = "hello_ack"
    protocol_version: int = FEDERATION_PROTOCOL_VERSION
    hub_id: str = Field(min_length=1)
    hub_epoch: str = Field(min_length=1)
    heartbeat_interval_s: float = 15.0
    known_cursors: dict[str, int] = Field(default_factory=dict)
    live_cursors: dict[str, int] = Field(default_factory=dict)
    capabilities: dict[str, Any] | None = None


class SnapshotCompleteness(BaseModel):
    model_config = {"extra": "forbid", "frozen": True}

    agents: CollectionStatus
    worktrees: CollectionStatus
    sessions: CollectionStatus
    live_sessions: CollectionStatus


class SnapshotFrame(BaseModel):
    type: Literal["snapshot"] = "snapshot"
    spoke_id: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    agents: list[dict[str, Any]] = Field(default_factory=list)
    worktrees: list[dict[str, Any]] = Field(default_factory=list)
    sessions: list[dict[str, Any]] = Field(default_factory=list)
    live_sessions: list[dict[str, Any]] = Field(default_factory=list)
    pending_questions: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    pending_prompts: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    cursors: dict[str, int] = Field(default_factory=dict)
    live_cursors: dict[str, int] = Field(default_factory=dict)
    completeness: SnapshotCompleteness | None = None
    ts: float = Field(default_factory=time.time)


DeltaKind = Literal[
    "agent",
    "worktree",
    "session",
    "live_session",
    "pending_questions",
    "pending_prompts",
    "inventory_freshness",
    "bridge_inventory",
]


class StateDeltaFrame(BaseModel):
    type: Literal["state_delta"] = "state_delta"
    spoke_id: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    kind: DeltaKind
    action: Literal["upsert", "remove"]
    key: str = Field(min_length=1)
    item: Any = None
    ts: float = Field(default_factory=time.time)


class SessionEventFrame(BaseModel):
    type: Literal["session_event"] = "session_event"
    spoke_id: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    seq: int = Field(ge=1)
    event: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: float = Field(default_factory=time.time)


class LiveSessionEventFrame(BaseModel):
    type: Literal["live_session_event"] = "live_session_event"
    spoke_id: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    worktree_id: str | None = None
    seq: int = Field(ge=1)
    event: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)
    timestamp: float = Field(default_factory=time.time)

    @model_validator(mode="after")
    def _enforce_two_writer_safety(self) -> LiveSessionEventFrame:
        self.data = sanitize_represented_event(self.event, self.data)
        return self


class PingFrame(BaseModel):
    type: Literal["ping"] = "ping"
    spoke_id: str | None = None
    ts: float = Field(default_factory=time.time)


class PongFrame(BaseModel):
    type: Literal["pong"] = "pong"
    spoke_id: str | None = None
    resync_bridge_inventory: bool = False
    ts: float = Field(default_factory=time.time)


class RpcRequestFrame(BaseModel):
    type: Literal["rpc_request"] = "rpc_request"
    rpc_id: str = Field(min_length=1)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1)
    query: dict[str, Any] = Field(default_factory=dict)
    body: Any = None
    timeout_s: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)


class RpcResponseFrame(BaseModel):
    type: Literal["rpc_response"] = "rpc_response"
    rpc_id: str = Field(min_length=1)
    status_code: int = Field(ge=100, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    error: str | None = None


class ReflectedSpokeEntry(BaseModel):
    model_config = {"extra": "forbid"}

    spoke_id: str = Field(min_length=1)
    route_host: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    status: Literal["connected", "stale", "disconnected"]
    bridge_inventory_supported: bool = False
    revision: int = Field(default=0, ge=0)
    elapsed_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    report: dict[str, Any] | None = None
    error_reason: str | None = None
    last_seen: str | None = None
    expired_sources: list[str] = Field(default_factory=list)


class FleetReflectionSnapshotFrame(BaseModel):
    type: Literal["fleet_reflection_snapshot"] = "fleet_reflection_snapshot"
    hub_id: str = Field(min_length=1)
    hub_epoch: str = Field(min_length=1)
    seq: int = Field(ge=0)
    chunk_index: int = Field(default=0, ge=0)
    chunk_count: int = Field(default=1, ge=1)
    spokes: list[ReflectedSpokeEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_chunk_bounds(self) -> FleetReflectionSnapshotFrame:
        if self.chunk_index >= self.chunk_count:
            raise ValueError("chunk_index must be < chunk_count")
        return self


class FleetReflectionDeltaFrame(BaseModel):
    type: Literal["fleet_reflection_delta"] = "fleet_reflection_delta"
    hub_id: str = Field(min_length=1)
    hub_epoch: str = Field(min_length=1)
    seq: int = Field(ge=1)
    action: Literal[
        "upsert", "lease_renew", "source_expired", "remove", "resync_required", "unavailable",
    ]
    spoke_id: str | None = None
    epoch: str | None = None
    route_host: str | None = None
    revision: int | None = Field(default=None, ge=0)
    elapsed_s: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    source_ages: dict[str, float] | None = None
    source_timestamps: dict[str, dict[str, str | float | int | None]] | None = None
    expired_sources: list[str] | None = None
    last_seen: str | None = None
    reason: str | None = None
    entry: ReflectedSpokeEntry | None = None


class FleetReflectionResyncFrame(BaseModel):
    type: Literal["fleet_reflection_resync"] = "fleet_reflection_resync"
    spoke_id: str = Field(min_length=1)
    hub_epoch: str | None = None
    last_seq: int = Field(default=0, ge=0)


WireFrame = Annotated[
    HelloFrame
    | HelloAckFrame
    | SnapshotFrame
    | StateDeltaFrame
    | SessionEventFrame
    | LiveSessionEventFrame
    | PingFrame
    | PongFrame
    | RpcRequestFrame
    | RpcResponseFrame
    | FleetReflectionSnapshotFrame
    | FleetReflectionDeltaFrame
    | FleetReflectionResyncFrame,
    Field(discriminator="type"),
]

_WIRE_FRAME_ADAPTER: TypeAdapter[WireFrame] = TypeAdapter(WireFrame)


def parse_wire_frame(payload: Any) -> WireFrame:
    """Validate and parse a JSON-decoded federation wire frame."""
    return _WIRE_FRAME_ADAPTER.validate_python(payload)


def parse_wire_frame_json(raw: str | bytes) -> WireFrame:
    """Validate and parse a raw JSON text/bytes federation wire frame."""
    return _WIRE_FRAME_ADAPTER.validate_json(raw)
