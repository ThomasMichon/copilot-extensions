"""Hub-side authorized WebSocket fleet Bridge inventory reflection broker."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .federation_bridge_projection import spoke_route_host
from .federation_wire import (
    FleetReflectionDeltaFrame,
    FleetReflectionSnapshotFrame,
    ReflectedSpokeEntry,
    supports_bridge_inventory_snapshots,
)

if TYPE_CHECKING:
    from .federation_store import FederationHubStore
    from .federation_store_models import SpokeRecord

log = logging.getLogger("agent-bridge.hub.reflection")

DEFAULT_MAX_PENDING_DELTAS = 64
DEFAULT_SEND_TIMEOUT_S = 10.0
DEFAULT_MAX_SNAPSHOT_FRAME_BYTES = 4 * 1024 * 1024
_MAX_SAFE_AGE_S = 1e12


def _iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def build_reflected_spoke_entry(
    spoke: SpokeRecord, *, now_mono: float
) -> ReflectedSpokeEntry:
    """Build a wire-safe reflected spoke entry with monotonic elapsed residence."""
    state = spoke.bridge_inventory
    report: dict[str, Any] | None = None
    elapsed_s = 0.0
    if (
        spoke.status == "connected"
        and state.report is not None
        and state.received_mono is not None
    ):
        elapsed_s = min(
            _MAX_SAFE_AGE_S,
            max(0.0, state.sample_elapsed_s) + max(0.0, now_mono - state.received_mono),
        )
        report = copy.deepcopy(state.report)
    last_seen = _iso_utc(state.last_valid_at or spoke.last_heartbeat_at)
    return ReflectedSpokeEntry(
        spoke_id=spoke.spoke_id,
        route_host=spoke_route_host(spoke),
        epoch=spoke.epoch,
        status=spoke.status,
        bridge_inventory_supported=supports_bridge_inventory_snapshots(spoke.capabilities),
        revision=state.revision,
        elapsed_s=elapsed_s,
        report=report,
        error_reason=state.error_reason,
        last_seen=last_seen,
        expired_sources=sorted(state.expired_sources),
    )


def _age_outbound_frame(
    payload: dict[str, Any], created_mono: float, now_mono: float,
) -> dict[str, Any]:
    """Add Hub outbound queue wait monotonically before writing to WebSocket."""
    wait_s = max(0.0, now_mono - created_mono)
    if wait_s <= 0.0:
        return payload
    frame_type = payload.get("type")
    if frame_type == "fleet_reflection_snapshot":
        aged_spokes = []
        for entry in payload.get("spokes", ()):
            if isinstance(entry, dict) and entry.get("report") is not None:
                aged_spokes.append({
                    **entry,
                    "elapsed_s": float(entry.get("elapsed_s") or 0.0) + wait_s,
                })
            else:
                aged_spokes.append(entry)
        return {**payload, "spokes": aged_spokes}
    if frame_type == "fleet_reflection_delta":
        action = payload.get("action")
        if action == "upsert" and isinstance(entry := payload.get("entry"), dict):
            if entry.get("report") is not None:
                return {
                    **payload,
                    "entry": {
                        **entry,
                        "elapsed_s": float(entry.get("elapsed_s") or 0.0) + wait_s,
                    },
                }
        elif action == "lease_renew" and payload.get("elapsed_s") is not None:
            return {
                **payload,
                "elapsed_s": float(payload["elapsed_s"]) + wait_s,
            }
    return payload


@dataclass
class _ReflectionSubscriber:
    """Per-connection reflection subscription bound to exact connection identity."""

    spoke_id: str
    conn: Any
    send_json: Callable[[Any], Awaitable[None]]
    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event
    on_stalled: Callable[[], None] | None = None
    use_deferred_aging: bool = False
    seq: int = 0
    pending_snapshots: deque[tuple[dict[str, Any], float]] = field(default_factory=deque)
    pending_deltas: deque[tuple[dict[str, Any], float]] = field(default_factory=deque)
    resync_needed: bool = False
    closed: bool = False
    task: asyncio.Task[None] | None = None

    def signal_wake(self) -> None:
        with contextlib.suppress(RuntimeError):
            self.loop.call_soon_threadsafe(self.wake.set)


def _serialized_size(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8"))


class FederationHubReflectionBroker:
    """Fan out Hub bridge-inventory transitions to authorized WebSocket spokes.

    All subscriber table and queue mutations serialize under ``store._lock`` so
    snapshot capture and subsequent deltas are strictly ordered without ever
    performing network I/O under the lock. Each subscriber has an isolated
    bounded queue, async writer task, and send timeout so one slow spoke can
    never stall the Hub or other spokes.
    """

    def __init__(
        self,
        store: FederationHubStore,
        *,
        max_pending_deltas: int = DEFAULT_MAX_PENDING_DELTAS,
        send_timeout_s: float = DEFAULT_SEND_TIMEOUT_S,
        max_snapshot_frame_bytes: int = DEFAULT_MAX_SNAPSHOT_FRAME_BYTES,
    ) -> None:
        self._store = store
        self._max_pending_deltas = max(1, max_pending_deltas)
        self._send_timeout_s = max(0.05, send_timeout_s)
        self._max_snapshot_frame_bytes = max(1024, max_snapshot_frame_bytes)
        self._subscribers: dict[int, _ReflectionSubscriber] = {}

    @property
    def subscriber_count(self) -> int:
        with self._store._lock:
            return len(self._subscribers)

    def _build_snapshot_chunks_locked(
        self,
        *,
        exclude_spoke_id: str,
        seq: int,
        now_mono: float,
    ) -> list[dict[str, Any]]:
        entries = [
            build_reflected_spoke_entry(spoke, now_mono=now_mono)
            for spoke in sorted(self._store._spokes.values(), key=lambda s: s.spoke_id)
            if spoke.spoke_id != exclude_spoke_id
        ]
        # Bound every outbound WS frame well under the 16 MiB client receive limit.
        budget = max(512, self._max_snapshot_frame_bytes - 512)
        groups: list[list[ReflectedSpokeEntry]] = []
        current: list[ReflectedSpokeEntry] = []
        current_bytes = 0
        for entry in entries:
            entry_size = _serialized_size(entry.model_dump(mode="json"))
            if entry_size > budget and entry.report is not None:
                entry = entry.model_copy(
                    update={
                        "report": None,
                        "error_reason": "bridge_inventory_oversized",
                    }
                )
                entry_size = _serialized_size(entry.model_dump(mode="json"))
            if current and current_bytes + entry_size + 2 > budget:
                groups.append(current)
                current = [entry]
                current_bytes = entry_size
            else:
                current.append(entry)
                current_bytes += entry_size + 2
        if current or not groups:
            groups.append(current)
        chunk_count = len(groups)
        return [
            FleetReflectionSnapshotFrame(
                hub_id=self._store.hub_id,
                hub_epoch=self._store.hub_epoch,
                seq=seq,
                chunk_index=idx,
                chunk_count=chunk_count,
                spokes=chunk,
            ).model_dump(mode="json")
            for idx, chunk in enumerate(groups)
        ]

    def subscribe(
        self,
        spoke_id: str,
        *,
        conn: Any,
        send_json: Callable[[Any], Awaitable[None]],
        on_stalled: Callable[[], None] | None = None,
        is_current: Callable[[], bool] | None = None,
        use_deferred_aging: bool = False,
    ) -> bool:
        """Atomically capture an initial fleet snapshot and begin streaming deltas."""
        loop = asyncio.get_running_loop()
        sub = _ReflectionSubscriber(
            spoke_id=spoke_id,
            conn=conn,
            send_json=send_json,
            loop=loop,
            wake=asyncio.Event(),
            on_stalled=on_stalled,
            use_deferred_aging=use_deferred_aging,
        )
        superseded: list[_ReflectionSubscriber] = []
        with self._store._lock:
            if is_current is not None and not is_current():
                return False
            for key, existing in list(self._subscribers.items()):
                if existing.spoke_id == spoke_id and existing.conn is not conn:
                    existing.closed = True
                    existing.pending_snapshots.clear()
                    existing.pending_deltas.clear()
                    self._subscribers.pop(key, None)
                    superseded.append(existing)
            now_mono = time.monotonic()
            sub.seq = 1
            for chunk in self._build_snapshot_chunks_locked(
                exclude_spoke_id=spoke_id,
                seq=sub.seq,
                now_mono=now_mono,
            ):
                sub.pending_snapshots.append((chunk, now_mono))
            self._subscribers[id(conn)] = sub

        for old in superseded:
            old.signal_wake()
            if old.task is not None and not old.task.done():
                old.task.cancel()

        sub.task = loop.create_task(
            self._writer_loop(sub),
            name=f"fed-hub-reflect-{spoke_id}",
        )
        sub.wake.set()
        return True

    def is_subscribed(self, spoke_id: str, *, conn: Any) -> bool:
        with self._store._lock:
            sub = self._subscribers.get(id(conn))
            return bool(
                sub is not None
                and sub.conn is conn
                and sub.spoke_id == spoke_id
                and not sub.closed
            )

    def unsubscribe(self, spoke_id: str, *, conn: Any) -> bool:
        """Unregister only the exact connection object *conn*."""
        sub: _ReflectionSubscriber | None = None
        with self._store._lock:
            candidate = self._subscribers.get(id(conn))
            if (
                candidate is None
                or candidate.conn is not conn
                or candidate.spoke_id != spoke_id
            ):
                return False
            candidate.closed = True
            candidate.pending_snapshots.clear()
            candidate.pending_deltas.clear()
            self._subscribers.pop(id(conn), None)
            sub = candidate
        sub.signal_wake()
        if sub.task is not None and not sub.task.done():
            sub.task.cancel()
        return True

    def request_resync(self, spoke_id: str, *, conn: Any) -> bool:
        """Schedule an atomic full snapshot resync for an authorized subscriber."""
        with self._store._lock:
            sub = self._subscribers.get(id(conn))
            if (
                sub is None
                or sub.conn is not conn
                or sub.spoke_id != spoke_id
                or sub.closed
            ):
                return False
            sub.pending_snapshots.clear()
            sub.pending_deltas.clear()
            sub.resync_needed = True
            sub.signal_wake()
            return True

    def publish_spoke_locked(
        self,
        spoke: SpokeRecord,
        *,
        action: str = "upsert",
        now_mono: float | None = None,
        source_ages: dict[str, float] | None = None,
        source_timestamps: dict[str, dict[str, str | float | int | None]] | None = None,
        expired_sources: list[str] | None = None,
    ) -> None:
        """Enqueue a reflection delta for all other subscribers (caller holds ``store._lock``)."""
        if not self._subscribers:
            return
        mono = time.monotonic() if now_mono is None else now_mono
        state = spoke.bridge_inventory
        route_host = spoke_route_host(spoke)
        last_seen = _iso_utc(state.last_valid_at or spoke.last_heartbeat_at)
        base_entry: ReflectedSpokeEntry | None = None
        if action == "upsert":
            base_entry = build_reflected_spoke_entry(spoke, now_mono=mono)
            if (
                base_entry.report is not None
                and _serialized_size(base_entry.model_dump(mode="json"))
                > max(512, self._max_snapshot_frame_bytes - 512)
            ):
                base_entry = base_entry.model_copy(
                    update={"report": None, "error_reason": "bridge_inventory_oversized"}
                )

        for sub in self._subscribers.values():
            if sub.closed or sub.spoke_id == spoke.spoke_id:
                continue
            if sub.resync_needed:
                continue
            if len(sub.pending_deltas) >= self._max_pending_deltas:
                sub.pending_snapshots.clear()
                sub.pending_deltas.clear()
                sub.resync_needed = True
                sub.signal_wake()
                continue
            sub.seq += 1
            if action == "remove":
                frame = FleetReflectionDeltaFrame(
                    hub_id=self._store.hub_id,
                    hub_epoch=self._store.hub_epoch,
                    seq=sub.seq,
                    action="remove",
                    spoke_id=spoke.spoke_id,
                    route_host=route_host,
                )
            elif action == "lease_renew":
                residence = (
                    max(0.0, mono - state.received_mono)
                    if state.received_mono is not None
                    else 0.0
                )
                elapsed_s = min(_MAX_SAFE_AGE_S, max(0.0, state.sample_elapsed_s) + residence)
                frame = FleetReflectionDeltaFrame(
                    hub_id=self._store.hub_id,
                    hub_epoch=self._store.hub_epoch,
                    seq=sub.seq,
                    action="lease_renew",
                    spoke_id=spoke.spoke_id,
                    epoch=spoke.epoch,
                    route_host=route_host,
                    revision=state.revision,
                    elapsed_s=elapsed_s,
                    source_ages=dict(source_ages) if source_ages is not None else None,
                    source_timestamps=(
                        copy.deepcopy(source_timestamps)
                        if source_timestamps is not None
                        else None
                    ),
                    last_seen=last_seen,
                )
            elif action == "source_expired":
                frame = FleetReflectionDeltaFrame(
                    hub_id=self._store.hub_id,
                    hub_epoch=self._store.hub_epoch,
                    seq=sub.seq,
                    action="source_expired",
                    spoke_id=spoke.spoke_id,
                    epoch=spoke.epoch,
                    route_host=route_host,
                    revision=state.revision,
                    expired_sources=sorted(expired_sources or ()),
                )
            else:
                frame = FleetReflectionDeltaFrame(
                    hub_id=self._store.hub_id,
                    hub_epoch=self._store.hub_epoch,
                    seq=sub.seq,
                    action="upsert",
                    spoke_id=spoke.spoke_id,
                    entry=base_entry,
                )
            sub.pending_deltas.append((frame.model_dump(mode="json", exclude_none=True), mono))
            sub.signal_wake()

    async def _writer_loop(self, sub: _ReflectionSubscriber) -> None:
        try:
            while not sub.closed:
                await sub.wake.wait()
                sub.wake.clear()
                while not sub.closed:
                    item: tuple[dict[str, Any], float] | None = None
                    with self._store._lock:
                        if sub.closed:
                            return
                        if sub.resync_needed:
                            now_mono = time.monotonic()
                            sub.seq += 1
                            sub.pending_deltas.clear()
                            sub.pending_snapshots.clear()
                            sub.resync_needed = False
                            for chunk in self._build_snapshot_chunks_locked(
                                exclude_spoke_id=sub.spoke_id,
                                seq=sub.seq,
                                now_mono=now_mono,
                            ):
                                sub.pending_snapshots.append((chunk, now_mono))
                        if sub.pending_snapshots:
                            item = sub.pending_snapshots.popleft()
                        elif sub.pending_deltas:
                            item = sub.pending_deltas.popleft()
                    if item is None:
                        break
                    raw_payload, created_mono = item
                    send_arg: Any = (
                        (lambda p=raw_payload, c=created_mono: _age_outbound_frame(
                            p, c, time.monotonic()
                        ))
                        if sub.use_deferred_aging
                        else _age_outbound_frame(raw_payload, created_mono, time.monotonic())
                    )
                    try:
                        await asyncio.wait_for(
                            sub.send_json(send_arg),
                            timeout=self._send_timeout_s,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning(
                            "Closing stalled/errored reflection subscriber %s: %s",
                            sub.spoke_id,
                            exc,
                        )
                        self._drop_stalled(sub)
                        return
        except asyncio.CancelledError:
            pass

    def _drop_stalled(self, sub: _ReflectionSubscriber) -> None:
        with self._store._lock:
            sub.closed = True
            sub.pending_snapshots.clear()
            sub.pending_deltas.clear()
            if self._subscribers.get(id(sub.conn)) is sub:
                self._subscribers.pop(id(sub.conn), None)
        if sub.on_stalled is not None:
            with contextlib.suppress(Exception):
                sub.on_stalled()

    def shutdown(self) -> None:
        """Close and cancel all active reflection subscribers on Hub shutdown."""
        with self._store._lock:
            subs = list(self._subscribers.values())
            self._subscribers.clear()
            for sub in subs:
                sub.closed = True
                sub.pending_snapshots.clear()
                sub.pending_deltas.clear()
        for sub in subs:
            sub.signal_wake()
            if sub.task is not None and not sub.task.done():
                sub.task.cancel()


__all__ = [
    "DEFAULT_MAX_PENDING_DELTAS",
    "DEFAULT_MAX_SNAPSHOT_FRAME_BYTES",
    "DEFAULT_SEND_TIMEOUT_S",
    "FederationHubReflectionBroker",
    "build_reflected_spoke_entry",
]
