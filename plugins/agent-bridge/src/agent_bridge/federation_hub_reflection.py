"""Hub-side authorized WebSocket fleet Bridge inventory reflection broker."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .federation_bridge_projection import spoke_route_host
from .federation_wire import (
    FleetReflectionDeltaFrame,
    ReflectedSpokeEntry,
    supports_bridge_inventory_snapshots,
)

if TYPE_CHECKING:
    from .federation_store import FederationHubStore
    from .federation_store_models import SpokeRecord

log = logging.getLogger("agent-bridge.hub.reflection")

DEFAULT_MAX_PENDING_DELTAS = 64
DEFAULT_MAX_PENDING_BYTES = 16 * 1024 * 1024
DEFAULT_SEND_TIMEOUT_S = 10.0
DEFAULT_MAX_SNAPSHOT_FRAME_BYTES = 4 * 1024 * 1024


def _finite_add(a: float, b: float) -> float:
    total = a + b
    return total if math.isfinite(total) else sys.float_info.max


def _iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def build_reflected_spoke_entry(
    spoke: SpokeRecord, *, now_mono: float, copy_report: bool = True,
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
        elapsed_s = _finite_add(
            max(0.0, state.sample_elapsed_s), max(0.0, now_mono - state.received_mono),
        )
        # Hub store replaces state.report atomically rather than mutating in place,
        # so internal reflection serialization can safely reference it without copying.
        report = copy.deepcopy(state.report) if copy_report else state.report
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
                    "elapsed_s": _finite_add(float(entry.get("elapsed_s") or 0.0), wait_s),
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
                        "elapsed_s": _finite_add(float(entry.get("elapsed_s") or 0.0), wait_s),
                    },
                }
        elif action == "lease_renew" and payload.get("elapsed_s") is not None:
            return {
                **payload,
                "elapsed_s": _finite_add(float(payload["elapsed_s"]), wait_s),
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
    pending_snapshots: deque[tuple[dict[str, Any], float, int]] = field(default_factory=deque)
    pending_deltas: deque[tuple[dict[str, Any], float, int]] = field(default_factory=deque)
    pending_bytes: int = 0
    resync_needed: bool = False
    stop_after_drain: bool = False
    closed: bool = False
    task: asyncio.Task[None] | None = None

    def clear_pending(self) -> None:
        self.pending_snapshots.clear()
        self.pending_deltas.clear()
        self.pending_bytes = 0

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
    count- and byte-bounded queue, async writer task, and send timeout so one
    slow spoke can never stall or exhaust memory on the Hub.
    """

    def __init__(
        self,
        store: FederationHubStore,
        *,
        max_pending_deltas: int = DEFAULT_MAX_PENDING_DELTAS,
        max_pending_bytes: int = DEFAULT_MAX_PENDING_BYTES,
        send_timeout_s: float = DEFAULT_SEND_TIMEOUT_S,
        max_snapshot_frame_bytes: int = DEFAULT_MAX_SNAPSHOT_FRAME_BYTES,
    ) -> None:
        self._store = store
        self._max_pending_deltas = max(1, max_pending_deltas)
        self._max_pending_bytes = max(2048, max_pending_bytes)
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
    ) -> tuple[list[tuple[dict[str, Any], int]], bool]:
        """Build bounded snapshot chunks; returns ``(chunks, fits_budget)``.

        Both entry payloads (including metadata-only entries after stripping
        reports) and full chunk envelopes are accounted against
        ``max_pending_bytes``. If even a metadata-only roster cannot fit,
        returns ``([], False)`` so the caller emits an explicit ``unavailable``
        notice instead of exceeding the budget or silently dropping spokes.
        """
        entries = [
            build_reflected_spoke_entry(spoke, now_mono=now_mono, copy_report=False)
            for spoke in sorted(self._store._spokes.values(), key=lambda s: s.spoke_id)
            if spoke.spoke_id != exclude_spoke_id
        ]
        empty_envelope = {
            "type": "fleet_reflection_snapshot",
            "hub_id": self._store.hub_id,
            "hub_epoch": self._store.hub_epoch,
            "seq": seq,
            "chunk_index": 9999,
            "chunk_count": 9999,
            "spokes": [],
        }
        envelope_overhead = _serialized_size(empty_envelope)
        frame_limit = min(self._max_snapshot_frame_bytes, self._max_pending_bytes)
        frame_budget = frame_limit - envelope_overhead
        if frame_budget < 64:
            return [], False

        def _estimate_total_bytes(sizes: list[int]) -> int:
            """O(N) pure-integer upper bound on packed chunk bytes (no JSON serialization)."""
            if not sizes:
                return envelope_overhead
            cur = 0
            total = 0
            for sz in sizes:
                sep = 1 if cur > 0 else 0
                if cur > 0 and cur + sep + sz > frame_budget:
                    total += envelope_overhead + cur
                    cur = sz
                else:
                    cur += sep + sz
            total += envelope_overhead + cur
            return total

        def _pack_once(
            items: list[tuple[ReflectedSpokeEntry, dict[str, Any], int]],
        ) -> tuple[list[tuple[dict[str, Any], int]], int]:
            groups: list[list[dict[str, Any]]] = []
            current: list[dict[str, Any]] = []
            current_bytes = 0
            for _entry, ed, sz in items:
                sep = 1 if current else 0
                if current and current_bytes + sep + sz > frame_budget:
                    groups.append(current)
                    current = [ed]
                    current_bytes = sz
                else:
                    current.append(ed)
                    current_bytes += sep + sz
            if current or not groups:
                groups.append(current)
            chunk_count = len(groups)
            packed: list[tuple[dict[str, Any], int]] = []
            total = 0
            for idx, chunk_dicts in enumerate(groups):
                payload: dict[str, Any] = {
                    "type": "fleet_reflection_snapshot",
                    "hub_id": self._store.hub_id,
                    "hub_epoch": self._store.hub_epoch,
                    "seq": seq,
                    "chunk_index": idx,
                    "chunk_count": chunk_count,
                    "spokes": chunk_dicts,
                }
                actual_bytes = _serialized_size(payload)
                packed.append((payload, actual_bytes))
                total += actual_bytes
            return packed, total

        # Serialize each entry ONCE; strip single entries that cannot fit in one frame.
        prepared: list[tuple[ReflectedSpokeEntry, dict[str, Any], int]] = []
        sizes: list[int] = []
        for entry in entries:
            ed = entry.model_dump(mode="json")
            sz = _serialized_size(ed)
            if entry.report is not None and sz > frame_budget:
                entry = entry.model_copy(
                    update={"report": None, "error_reason": "bridge_inventory_oversized"}
                )
                ed = entry.model_dump(mode="json")
                sz = _serialized_size(ed)
            prepared.append((entry, ed, sz))
            sizes.append(sz)

        # Strip largest reports in O(N) using cached sizes before packing once.
        if _estimate_total_bytes(sizes) > self._max_pending_bytes:
            by_size = sorted(
                (
                    (idx, sizes[idx]) for idx, (entry, _ed, _sz) in enumerate(prepared)
                    if entry.report is not None
                ),
                key=lambda pair: pair[1],
                reverse=True,
            )
            for idx, _sz in by_size:
                entry = prepared[idx][0].model_copy(
                    update={"report": None, "error_reason": "bridge_inventory_oversized"}
                )
                ed = entry.model_dump(mode="json")
                new_sz = _serialized_size(ed)
                prepared[idx] = (entry, ed, new_sz)
                sizes[idx] = new_sz
                if _estimate_total_bytes(sizes) <= self._max_pending_bytes:
                    break

        packed, total_bytes = _pack_once(prepared)
        if total_bytes > self._max_pending_bytes or any(
            chunk_bytes > frame_limit for _p, chunk_bytes in packed
        ):
            return [], False
        return packed, True

    def _enqueue_snapshot_or_unavailable_locked(
        self, sub: _ReflectionSubscriber, *, now_mono: float,
    ) -> None:
        chunks, fits = self._build_snapshot_chunks_locked(
            exclude_spoke_id=sub.spoke_id,
            seq=sub.seq,
            now_mono=now_mono,
        )
        if fits:
            for chunk, chunk_bytes in chunks:
                sub.pending_snapshots.append((chunk, now_mono, chunk_bytes))
                sub.pending_bytes += chunk_bytes
            return
        notice = FleetReflectionDeltaFrame(
            hub_id=self._store.hub_id,
            hub_epoch=self._store.hub_epoch,
            seq=max(1, sub.seq),
            action="unavailable",
            reason="reflection_snapshot_budget_exceeded",
        ).model_dump(mode="json", exclude_none=True)
        notice_bytes = _serialized_size(notice)
        sub.clear_pending()
        sub.pending_snapshots.append((notice, now_mono, notice_bytes))
        sub.pending_bytes = notice_bytes
        sub.stop_after_drain = True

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
                    existing.clear_pending()
                    self._subscribers.pop(key, None)
                    superseded.append(existing)
            now_mono = time.monotonic()
            sub.seq = 1
            self._enqueue_snapshot_or_unavailable_locked(sub, now_mono=now_mono)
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
            candidate.clear_pending()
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
            sub.clear_pending()
            sub.resync_needed = True
            sub.signal_wake()
            return True

    def _build_shared_delta_body_locked(
        self,
        spoke: SpokeRecord,
        *,
        action: str,
        mono: float,
        source_ages: dict[str, float] | None,
        source_timestamps: dict[str, dict[str, str | float | int | None]] | None,
        expired_sources: list[str] | None,
    ) -> tuple[dict[str, Any], int]:
        """Serialize the common delta payload once so subscribers only wrap a shallow seq."""
        state = spoke.bridge_inventory
        route_host = spoke_route_host(spoke)
        last_seen = _iso_utc(state.last_valid_at or spoke.last_heartbeat_at)
        if action == "remove":
            sample = FleetReflectionDeltaFrame(
                hub_id=self._store.hub_id,
                hub_epoch=self._store.hub_epoch,
                seq=1,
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
            elapsed_s = _finite_add(max(0.0, state.sample_elapsed_s), residence)
            sample = FleetReflectionDeltaFrame(
                hub_id=self._store.hub_id,
                hub_epoch=self._store.hub_epoch,
                seq=1,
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
            sample = FleetReflectionDeltaFrame(
                hub_id=self._store.hub_id,
                hub_epoch=self._store.hub_epoch,
                seq=1,
                action="source_expired",
                spoke_id=spoke.spoke_id,
                epoch=spoke.epoch,
                route_host=route_host,
                revision=state.revision,
                expired_sources=sorted(expired_sources or ()),
            )
        else:
            base_entry = build_reflected_spoke_entry(spoke, now_mono=mono, copy_report=False)
            max_entry_bytes = max(
                512, min(self._max_snapshot_frame_bytes, self._max_pending_bytes) - 512,
            )
            if (
                base_entry.report is not None
                and _serialized_size(base_entry.model_dump(mode="json")) > max_entry_bytes
            ):
                base_entry = base_entry.model_copy(
                    update={"report": None, "error_reason": "bridge_inventory_oversized"}
                )
            sample = FleetReflectionDeltaFrame(
                hub_id=self._store.hub_id,
                hub_epoch=self._store.hub_epoch,
                seq=1,
                action="upsert",
                spoke_id=spoke.spoke_id,
                entry=base_entry,
            )
        body = sample.model_dump(mode="json", exclude_none=True)
        payload_bytes = _serialized_size(body) + 16
        return body, payload_bytes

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
        targets = [
            sub for sub in self._subscribers.values()
            if (
                not sub.closed
                and not sub.stop_after_drain
                and sub.spoke_id != spoke.spoke_id
                and not sub.resync_needed
            )
        ]
        if not targets:
            return
        mono = time.monotonic() if now_mono is None else now_mono
        shared_body, payload_bytes = self._build_shared_delta_body_locked(
            spoke,
            action=action,
            mono=mono,
            source_ages=source_ages,
            source_timestamps=source_timestamps,
            expired_sources=expired_sources,
        )

        for sub in targets:
            if (
                len(sub.pending_deltas) >= self._max_pending_deltas
                or sub.pending_bytes + payload_bytes > self._max_pending_bytes
            ):
                sub.clear_pending()
                sub.resync_needed = True
                sub.signal_wake()
                continue
            sub.seq += 1
            sub.pending_deltas.append(({**shared_body, "seq": sub.seq}, mono, payload_bytes))
            sub.pending_bytes += payload_bytes
            sub.signal_wake()

    async def _writer_loop(self, sub: _ReflectionSubscriber) -> None:
        try:
            while not sub.closed:
                await sub.wake.wait()
                sub.wake.clear()
                while not sub.closed:
                    item: tuple[dict[str, Any], float, int] | None = None
                    with self._store._lock:
                        if sub.closed:
                            return
                        if sub.resync_needed:
                            now_mono = time.monotonic()
                            sub.seq += 1
                            sub.clear_pending()
                            sub.resync_needed = False
                            self._enqueue_snapshot_or_unavailable_locked(sub, now_mono=now_mono)
                        if sub.pending_snapshots:
                            item = sub.pending_snapshots.popleft()
                            sub.pending_bytes = max(0, sub.pending_bytes - item[2])
                        elif sub.pending_deltas:
                            item = sub.pending_deltas.popleft()
                            sub.pending_bytes = max(0, sub.pending_bytes - item[2])
                        elif sub.stop_after_drain:
                            sub.closed = True
                            if self._subscribers.get(id(sub.conn)) is sub:
                                self._subscribers.pop(id(sub.conn), None)
                            return
                    if item is None:
                        break
                    raw_payload, created_mono, _item_bytes = item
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
            sub.clear_pending()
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
                sub.clear_pending()
        for sub in subs:
            sub.signal_wake()
            if sub.task is not None and not sub.task.done():
                sub.task.cancel()


__all__ = [
    "DEFAULT_MAX_PENDING_BYTES",
    "DEFAULT_MAX_PENDING_DELTAS",
    "DEFAULT_MAX_SNAPSHOT_FRAME_BYTES",
    "DEFAULT_SEND_TIMEOUT_S",
    "FederationHubReflectionBroker",
    "build_reflected_spoke_entry",
]
