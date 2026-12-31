"""Spoke-side in-memory cache of Hub-reflected fleet Bridge inventory."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal

from .federation_bridge_projection import (
    apply_source_ages,
    extract_source_ages,
    validate_bridge_inventory_report,
)
from .federation_wire import (
    FleetReflectionDeltaFrame,
    FleetReflectionSnapshotFrame,
    HelloAckFrame,
    ReflectedSpokeEntry,
    supports_fleet_bridge_reflection,
)

ReflectionState = Literal[
    "starting",
    "pending",
    "ready",
    "resyncing",
    "disconnected",
    "unsupported",
]


@dataclass
class ReflectedSpokeState:
    """Monotonically aged remote spoke observation retained in local spoke memory."""

    spoke_id: str
    route_host: str
    epoch: str
    status: Literal["connected", "stale", "disconnected"]
    bridge_inventory_supported: bool
    revision: int
    base_elapsed_s: float
    received_mono: float
    report: dict[str, Any] | None = None
    error_reason: str | None = None
    last_seen: str | None = None
    expired_sources: set[str] = field(default_factory=set)

    def copy(self, *, copy_report: bool = False) -> ReflectedSpokeState:
        return ReflectedSpokeState(
            spoke_id=self.spoke_id,
            route_host=self.route_host,
            epoch=self.epoch,
            status=self.status,
            bridge_inventory_supported=self.bridge_inventory_supported,
            revision=self.revision,
            base_elapsed_s=self.base_elapsed_s,
            received_mono=self.received_mono,
            report=(
                copy.deepcopy(self.report)
                if (copy_report and self.report is not None)
                else self.report
            ),
            error_reason=self.error_reason,
            last_seen=self.last_seen,
            expired_sources=set(self.expired_sources),
        )


@dataclass(frozen=True)
class ReflectionSnapshot:
    """Point-in-time immutable read of the spoke's local reflection cache."""

    state: ReflectionState
    reason: str | None
    hub_id: str | None
    hub_epoch: str | None
    last_seq: int
    now_mono: float
    spokes: tuple[ReflectedSpokeState, ...]


def _coerce_entry(entry: ReflectedSpokeEntry, now_mono: float) -> ReflectedSpokeState:
    report: dict[str, Any] | None = None
    error_reason = entry.error_reason
    if entry.status == "connected" and entry.report is not None:
        try:
            report = validate_bridge_inventory_report(copy.deepcopy(entry.report))
        except (ValueError, TypeError):
            report = None
            error_reason = "invalid_bridge_inventory"
    return ReflectedSpokeState(
        spoke_id=entry.spoke_id,
        route_host=entry.route_host,
        epoch=entry.epoch,
        status=entry.status,
        bridge_inventory_supported=entry.bridge_inventory_supported,
        revision=entry.revision,
        base_elapsed_s=max(0.0, float(entry.elapsed_s)),
        received_mono=now_mono,
        report=report,
        error_reason=error_reason,
        last_seen=entry.last_seen,
        expired_sources=set(entry.expired_sources),
    )


class FederationReflectionCache:
    """Thread-safe spoke cache fed by Hub WebSocket reflection frames.

    Never compares wall-clock timestamps across machines: each entry retains the
    elapsed residence reported by the Hub plus local monotonic residence since
    receipt. On disconnect, cached remote state is immediately cleared so fleet
    reads never mistake stale pre-disconnect entries for current state.
    """

    def __init__(
        self,
        *,
        local_spoke_id: str,
        on_resync_needed: Callable[[str | None, int], Any] | None = None,
    ) -> None:
        self._local_spoke_id = local_spoke_id
        self._on_resync_needed = on_resync_needed
        self._lock = Lock()
        self._state: ReflectionState = "starting"
        self._reason: str | None = "reflection_starting"
        self._negotiated: bool = False
        self._hub_id: str | None = None
        self._hub_epoch: str | None = None
        self._last_seq: int = 0
        self._spokes: dict[str, ReflectedSpokeState] = {}
        self._pending_snapshot_seq: int | None = None
        self._pending_snapshot_count: int = 0
        self._pending_snapshot_chunks: dict[int, list[ReflectedSpokeState]] = {}

    @property
    def local_spoke_id(self) -> str:
        return self._local_spoke_id

    @property
    def negotiated(self) -> bool:
        with self._lock:
            return self._negotiated

    def _clear_pending_chunks_locked(self) -> None:
        self._pending_snapshot_seq = None
        self._pending_snapshot_count = 0
        self._pending_snapshot_chunks.clear()

    def on_connected(self, ack: HelloAckFrame, *, transport_mode: str) -> None:
        with self._lock:
            self._spokes.clear()
            self._clear_pending_chunks_locked()
            self._hub_id = ack.hub_id
            self._hub_epoch = ack.hub_epoch
            self._last_seq = 0
            if transport_mode != "ws":
                self._negotiated = False
                self._state = "unsupported"
                self._reason = "reflection_transport_unavailable"
            elif not supports_fleet_bridge_reflection(ack.capabilities):
                self._negotiated = False
                self._state = "unsupported"
                self._reason = "reflection_unsupported"
            else:
                self._negotiated = True
                self._state = "pending"
                self._reason = "reflection_pending"

    def on_disconnected(self) -> None:
        with self._lock:
            self._spokes.clear()
            self._clear_pending_chunks_locked()
            self._negotiated = False
            self._last_seq = 0
            self._state = "disconnected"
            self._reason = "hub_disconnected"

    def _trigger_resync_locked(self) -> tuple[str | None, int]:
        self._spokes.clear()
        self._clear_pending_chunks_locked()
        self._state = "resyncing"
        self._reason = "reflection_resyncing"
        return self._hub_epoch, self._last_seq

    def _request_resync(self, hub_epoch: str | None, last_seq: int) -> None:
        if self._on_resync_needed is not None:
            self._on_resync_needed(hub_epoch, last_seq)

    def apply_snapshot(
        self,
        frame: FleetReflectionSnapshotFrame,
        *,
        now_mono: float | None = None,
    ) -> bool:
        mono = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            if not self._negotiated:
                return False
            if frame.hub_id != self._hub_id or frame.hub_epoch != self._hub_epoch:
                return False
            if frame.seq < self._last_seq:
                return False
            entries = [
                _coerce_entry(entry, mono)
                for entry in frame.spokes
                if entry.spoke_id != self._local_spoke_id
            ]
            if frame.chunk_count == 1:
                self._clear_pending_chunks_locked()
                self._spokes = {item.spoke_id: item for item in entries}
                self._last_seq = frame.seq
                self._state = "ready"
                self._reason = None
                return True
            if (
                self._pending_snapshot_seq != frame.seq
                or self._pending_snapshot_count != frame.chunk_count
            ):
                self._pending_snapshot_seq = frame.seq
                self._pending_snapshot_count = frame.chunk_count
                self._pending_snapshot_chunks = {}
            self._pending_snapshot_chunks[frame.chunk_index] = entries
            if len(self._pending_snapshot_chunks) < frame.chunk_count:
                return True
            rebuilt: dict[str, ReflectedSpokeState] = {}
            for idx in range(frame.chunk_count):
                for item in self._pending_snapshot_chunks.get(idx, ()):
                    rebuilt[item.spoke_id] = item
            self._clear_pending_chunks_locked()
            self._spokes = rebuilt
            self._last_seq = frame.seq
            self._state = "ready"
            self._reason = None
            return True

    def apply_delta(
        self,
        frame: FleetReflectionDeltaFrame,
        *,
        now_mono: float | None = None,
    ) -> bool:
        mono = time.monotonic() if now_mono is None else now_mono
        resync_args: tuple[str | None, int] | None = None
        applied = False
        with self._lock:
            if not self._negotiated:
                return False
            if frame.hub_id != self._hub_id or frame.hub_epoch != self._hub_epoch:
                return False
            if frame.action == "unavailable":
                self._spokes.clear()
                self._clear_pending_chunks_locked()
                self._negotiated = False
                self._state = "unsupported"
                self._reason = frame.reason or "reflection_unavailable"
                return True
            if self._state != "ready":
                return False
            if frame.action == "resync_required" or frame.seq != self._last_seq + 1:
                resync_args = self._trigger_resync_locked()
            else:
                self._last_seq = frame.seq
                applied = self._apply_delta_locked(frame, mono)
                if not applied:
                    resync_args = self._trigger_resync_locked()
        if resync_args is not None:
            self._request_resync(*resync_args)
            return False
        return applied

    def _apply_delta_locked(
        self, frame: FleetReflectionDeltaFrame, now_mono: float
    ) -> bool:
        spoke_id = frame.spoke_id
        if spoke_id == self._local_spoke_id:
            return True
        if frame.action == "remove":
            if spoke_id:
                self._spokes.pop(spoke_id, None)
            return True
        if frame.action == "upsert":
            if frame.entry is None:
                return False
            if frame.entry.spoke_id == self._local_spoke_id:
                return True
            self._spokes[frame.entry.spoke_id] = _coerce_entry(frame.entry, now_mono)
            return True
        if frame.action == "lease_renew":
            if not spoke_id:
                return False
            existing = self._spokes.get(spoke_id)
            if (
                existing is None
                or existing.status != "connected"
                or (frame.epoch is not None and existing.epoch != frame.epoch)
                or frame.revision is None
                or frame.revision <= existing.revision
            ):
                return False
            if existing.report is None:
                if existing.error_reason in (
                    "bridge_inventory_oversized",
                    "invalid_bridge_inventory",
                ):
                    existing.revision = frame.revision
                    existing.base_elapsed_s = max(0.0, float(frame.elapsed_s or 0.0))
                    existing.received_mono = now_mono
                    if frame.last_seen is not None:
                        existing.last_seen = frame.last_seen
                    existing.expired_sources.clear()
                    return True
                return False
            provided_ages = frame.source_ages or {}
            required_ages = set(extract_source_ages(existing.report))
            if required_ages and not required_ages.issubset(provided_ages):
                return False
            if provided_ages or frame.source_timestamps:
                existing.report = apply_source_ages(
                    existing.report,
                    provided_ages,
                    frame.source_timestamps,
                )
            existing.revision = frame.revision
            existing.base_elapsed_s = max(0.0, float(frame.elapsed_s or 0.0))
            existing.received_mono = now_mono
            if frame.last_seen is not None:
                existing.last_seen = frame.last_seen
            existing.error_reason = None
            existing.expired_sources.clear()
            return True
        if frame.action == "source_expired":
            if not spoke_id:
                return False
            existing = self._spokes.get(spoke_id)
            if (
                existing is not None
                and (frame.epoch is None or existing.epoch == frame.epoch)
                and (frame.revision is None or existing.revision == frame.revision)
            ):
                existing.expired_sources.update(frame.expired_sources or ())
            return True
        return False

    def handle_frame(self, frame: Any) -> bool:
        if isinstance(frame, FleetReflectionSnapshotFrame):
            return self.apply_snapshot(frame)
        if isinstance(frame, FleetReflectionDeltaFrame):
            return self.apply_delta(frame)
        return False

    def known_route_names(self) -> set[str]:
        """Return casefolded route_host and spoke_id names without copying reports."""
        with self._lock:
            names: set[str] = set()
            for entry in self._spokes.values():
                names.add(entry.route_host.casefold())
                names.add(entry.spoke_id.casefold())
            return names

    def snapshot(
        self,
        *,
        now_mono: float | None = None,
        route_filter: Callable[[str], bool] | None = None,
    ) -> ReflectionSnapshot:
        """Capture a point-in-time view without deep-copying immutable reports under lock."""
        mono = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            return ReflectionSnapshot(
                state=self._state,
                reason=self._reason,
                hub_id=self._hub_id,
                hub_epoch=self._hub_epoch,
                last_seq=self._last_seq,
                now_mono=mono,
                spokes=tuple(
                    entry.copy(copy_report=False)
                    for entry in self._spokes.values()
                    if route_filter is None or route_filter(entry.route_host)
                ),
            )

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": True,
                "negotiated": self._negotiated,
                "state": self._state,
                "reason": self._reason,
                "hub_id": self._hub_id,
                "hub_epoch": self._hub_epoch,
                "seq": self._last_seq,
                "reflected_spokes": len(self._spokes),
            }


def attach_spoke_reflection(
    app: Any,
    *,
    spoke_id: str,
    enabled: bool,
    on_resync_needed: Callable[[str | None, int], Any],
) -> FederationReflectionCache | None:
    """Create and mount ``app.state.federation_reflection`` when opted in."""
    if not enabled:
        return None
    cache = FederationReflectionCache(
        local_spoke_id=spoke_id,
        on_resync_needed=on_resync_needed,
    )
    app.state.federation_reflection = cache
    return cache


__all__ = [
    "FederationReflectionCache",
    "ReflectedSpokeState",
    "ReflectionSnapshot",
    "ReflectionState",
    "attach_spoke_reflection",
]
