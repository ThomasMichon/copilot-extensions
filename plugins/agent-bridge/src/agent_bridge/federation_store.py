"""In-memory centralized fleet state cache and liveness tracker for Hub mode."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock
from typing import Any

from pydantic import ValidationError

from .events import EventLog, SseEvent
from .federation_bridge_projection import (
    BridgeInventoryPublication,
    apply_source_ages,
    expired_bridge_inventory_sources,
    extract_source_ages,
    spoke_route_host,
    validate_bridge_inventory_report,
)
from .federation_freshness import (
    CAPABILITY,
    EVENT,
    VERSION,
    CoveragePublication,
    supports_freshness,
)
from .federation_freshness_store import RetainedCoverage
from .federation_store_models import (
    AmbiguousTargetError,
    SpokeRecord,
    SpokeStatus,
    StreamKey,
    _annotate,
    _item_key,
    _split_qualified_agent,
)
from .federation_store_queries import _FederationHubQueriesMixin
from .federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS,
    BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
    COLLECTION_SNAPSHOTS,
    COLLECTION_SNAPSHOTS_VERSION,
    FLEET_BRIDGE_REFLECTION,
    FLEET_BRIDGE_REFLECTION_VERSION,
    HelloAckFrame,
    HelloFrame,
    LiveSessionEventFrame,
    SessionEventFrame,
    SnapshotCompleteness,
    SnapshotFrame,
    StateDeltaFrame,
    sanitize_represented_event,
    supports_bridge_inventory_snapshots,
    supports_collection_snapshots,
    supports_fleet_bridge_reflection,
)


def _snapshot_rows(
    rows: list[dict[str, Any]], keys: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    return {key: dict(row) for row in rows if (key := _item_key(row, keys)) is not None}


class FederationHubStore(_FederationHubQueriesMixin):
    """Thread-safe in-memory state cache, cursor tracker, and fan-out EventLogs."""

    def __init__(
        self,
        *,
        hub_id: str = "hub-default",
        heartbeat_timeout_s: float = 45.0,
        disconnect_evict_s: float = 300.0,
        max_events_per_session: int = 2000,
        max_fleet_events: int = 2000,
        max_retired_logs: int = 256,
        max_retired_watermarks: int = 4096,
        heartbeat_interval_s: float = 15.0,
    ) -> None:
        self.hub_id = hub_id
        self.hub_epoch = secrets.token_hex(8)
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.disconnect_evict_s = disconnect_evict_s
        self.max_events_per_session = max_events_per_session
        self.max_retired_logs = max(0, max_retired_logs)
        self.max_retired_watermarks = max(0, max_retired_watermarks)
        self.heartbeat_interval_s = heartbeat_interval_s

        self._lock = Lock()
        self._spoke_locks: dict[str, Lock] = {}
        self._spokes: dict[str, SpokeRecord] = {}
        # Namespaced by (spoke_id, session_id) so colliding IDs never mix histories.
        self._session_logs: dict[StreamKey, EventLog] = {}
        self._live_logs: dict[StreamKey, EventLog] = {}
        self._retired_session_logs: OrderedDict[StreamKey, None] = OrderedDict()
        self._retired_live_logs: OrderedDict[StreamKey, None] = OrderedDict()
        # Accepted replay watermarks keyed by (spoke_id, epoch, session_id).
        # Retired watermarks stay bounded independently of EventLog payloads so
        # evicted logs still reject duplicate replays.
        self._seen_session_seqs: dict[tuple[str, str, str], int] = {}
        self._seen_live_seqs: dict[tuple[str, str, str], int] = {}
        self._retired_session_watermarks: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._retired_live_watermarks: OrderedDict[tuple[str, str, str], None] = OrderedDict()

        self._session_owner: dict[str, str] = {}
        self._live_owner: dict[str, str] = {}
        self._worktree_owner: dict[str, str] = {}
        self._agent_owners: dict[str, list[str]] = {}
        self._reflection_broker: Any = None
        self.fleet_event_log = EventLog(
            db=None,
            session_id=f"federation:{hub_id}",
            telemetry_source="federation",
            max_events=max_fleet_events,
        )

    def set_reflection_broker(self, broker: Any) -> None:
        with self._lock:
            self._reflection_broker = broker

    def _notify_reflection_locked(
        self, spoke: SpokeRecord, *, action: str = "upsert", **kwargs: Any,
    ) -> None:
        if self._reflection_broker is not None:
            self._reflection_broker.publish_spoke_locked(spoke, action=action, **kwargs)

    def _emit_fleet(self, event: str, data: dict[str, Any]) -> SseEvent:
        return self.fleet_event_log.append(event, data)

    def _emit_coverage_locked(self, spoke: SpokeRecord, *, status: str | None = None) -> None:
        self._emit_fleet(EVENT, spoke.coverage.render(
            spoke.spoke_id, spoke.epoch, status or spoke.status, time.monotonic(),
        ))

    def inventory_freshness(self) -> dict[str, Any]:
        """Read retained observations and their matching fleet cursor atomically."""
        with self._lock:
            now = time.monotonic()
            return {
                "version": VERSION,
                "hub_epoch": self.hub_epoch,
                "after": self.fleet_event_log.latest_id,
                "missing_coverage": "unconfirmed",
                "spokes": [
                    spoke.coverage.render(spoke.spoke_id, spoke.epoch, spoke.status, now)
                    for spoke in sorted(self._spokes.values(), key=lambda row: row.spoke_id)
                    if supports_freshness(spoke.capabilities)
                ],
            }

    @contextmanager
    def _acquire_spoke_lock(self, spoke_id: str, *, create: bool = False) -> Iterator[bool]:
        """Acquire the current per-spoke lock, retrying if eviction replaced it."""
        while True:
            with self._lock:
                lock = self._spoke_locks.get(spoke_id)
                if lock is None:
                    if not create:
                        yield False
                        return
                    lock = Lock()
                    self._spoke_locks[spoke_id] = lock
            with lock:
                with self._lock:
                    current = self._spoke_locks.get(spoke_id)
                    if current is lock:
                        still_valid = True
                    elif current is None and create:
                        self._spoke_locks[spoke_id] = lock
                        still_valid = True
                    else:
                        still_valid = False
                if still_valid:
                    yield True
                    return
                if not create:
                    yield False
                    return

    def _rebuild_indexes_locked(self) -> None:
        self._session_owner.clear()
        self._live_owner.clear()
        self._worktree_owner.clear()
        self._agent_owners.clear()
        ordered = sorted(
            self._spokes.values(),
            key=lambda s: (
                0 if s.status == "connected" else 1 if s.status == "stale" else 2,
                s.spoke_id,
            ),
        )
        for spoke in ordered:
            for name in spoke.agents:
                self._agent_owners.setdefault(name, []).append(spoke.spoke_id)
            for wt_id in spoke.worktrees:
                self._worktree_owner.setdefault(wt_id, spoke.spoke_id)
            for sid, row in spoke.sessions.items():
                self._session_owner.setdefault(sid, spoke.spoke_id)
                acp_id = row.get("acp_session_id")
                if isinstance(acp_id, str) and acp_id:
                    self._session_owner.setdefault(acp_id, spoke.spoke_id)
            for sid in spoke.live_sessions:
                self._live_owner.setdefault(sid, spoke.spoke_id)

    def _purge_spoke_streams_locked(self, spoke_id: str) -> None:
        for stream_key in [k for k in self._session_logs if k[0] == spoke_id]:
            self._session_logs.pop(stream_key, None)
            self._retired_session_logs.pop(stream_key, None)
        for stream_key in [k for k in self._live_logs if k[0] == spoke_id]:
            self._live_logs.pop(stream_key, None)
            self._retired_live_logs.pop(stream_key, None)
        for wm_key in [k for k in self._seen_session_seqs if k[0] == spoke_id]:
            self._seen_session_seqs.pop(wm_key, None)
            self._retired_session_watermarks.pop(wm_key, None)
        for wm_key in [k for k in self._seen_live_seqs if k[0] == spoke_id]:
            self._seen_live_seqs.pop(wm_key, None)
            self._retired_live_watermarks.pop(wm_key, None)

    def _record_retired_watermark_locked(
        self,
        watermarks: OrderedDict[tuple[str, str, str], None],
        seen: dict[tuple[str, str, str], int],
        wm_key: tuple[str, str, str],
    ) -> None:
        if wm_key not in seen:
            return
        watermarks.pop(wm_key, None)
        watermarks[wm_key] = None
        while len(watermarks) > self.max_retired_watermarks:
            oldest, _ = watermarks.popitem(last=False)
            seen.pop(oldest, None)

    def _retire_session_stream_locked(self, spoke_id: str, session_id: str) -> None:
        stream_key: StreamKey = (spoke_id, session_id)
        spoke = self._spokes.get(spoke_id)
        if spoke is not None:
            wm_key = (spoke_id, spoke.epoch, session_id)
            self._record_retired_watermark_locked(
                self._retired_session_watermarks, self._seen_session_seqs, wm_key
            )
        if stream_key not in self._session_logs:
            if spoke is not None:
                spoke.session_cursors.pop(session_id, None)
            return
        self._retired_session_logs.pop(stream_key, None)
        self._retired_session_logs[stream_key] = None
        while len(self._retired_session_logs) > self.max_retired_logs:
            evicted_key, _ = self._retired_session_logs.popitem(last=False)
            self._session_logs.pop(evicted_key, None)
            evicted_spoke = self._spokes.get(evicted_key[0])
            if evicted_spoke is not None:
                evicted_spoke.session_cursors.pop(evicted_key[1], None)

    def _retire_live_stream_locked(self, spoke_id: str, session_id: str) -> None:
        stream_key: StreamKey = (spoke_id, session_id)
        spoke = self._spokes.get(spoke_id)
        if spoke is not None:
            wm_key = (spoke_id, spoke.epoch, session_id)
            self._record_retired_watermark_locked(
                self._retired_live_watermarks, self._seen_live_seqs, wm_key
            )
        if stream_key not in self._live_logs:
            if spoke is not None:
                spoke.live_cursors.pop(session_id, None)
            return
        self._retired_live_logs.pop(stream_key, None)
        self._retired_live_logs[stream_key] = None
        while len(self._retired_live_logs) > self.max_retired_logs:
            evicted_key, _ = self._retired_live_logs.popitem(last=False)
            self._live_logs.pop(evicted_key, None)
            evicted_spoke = self._spokes.get(evicted_key[0])
            if evicted_spoke is not None:
                evicted_spoke.live_cursors.pop(evicted_key[1], None)

    def register_spoke(
        self,
        hello: HelloFrame,
        *,
        now: float | None = None,
        allow_reflection: bool = False,
    ) -> HelloAckFrame:
        """Register or reconnect a spoke and return ingested cursor watermarks."""
        ts = time.time() if now is None else now
        negotiated = supports_freshness(hello.capabilities)
        collections_negotiated = supports_collection_snapshots(hello.capabilities)
        bridge_inventory_negotiated = supports_bridge_inventory_snapshots(hello.capabilities)
        reflection_negotiated = (
            allow_reflection and supports_fleet_bridge_reflection(hello.capabilities)
        )
        with self._acquire_spoke_lock(hello.spoke_id, create=True):
            with self._lock:
                existing = self._spokes.get(hello.spoke_id)
                had_coverage = existing is not None and supports_freshness(existing.capabilities)
                same_epoch = existing is not None and existing.epoch == hello.epoch
                if existing is None:
                    spoke = SpokeRecord(
                        spoke_id=hello.spoke_id,
                        epoch=hello.epoch,
                        machine=hello.machine,
                        environment=hello.environment,
                        route_host=hello.route_host,
                        bridge_version=hello.bridge_version,
                        http_protocol_version=hello.http_protocol_version,
                        capabilities=dict(hello.capabilities),
                        status="connected",
                        connected_at=ts,
                        last_heartbeat_at=ts,
                    )
                    self._spokes[hello.spoke_id] = spoke
                else:
                    existing.machine = hello.machine
                    existing.environment = hello.environment
                    existing.route_host = hello.route_host
                    existing.bridge_version = hello.bridge_version
                    existing.http_protocol_version = hello.http_protocol_version
                    existing.capabilities = dict(hello.capabilities)
                    existing.status = "connected"
                    existing.connected_at = ts
                    existing.last_heartbeat_at = ts
                    existing.disconnected_at = None
                    if not same_epoch:
                        existing.epoch = hello.epoch
                        existing.coverage.revision = 0
                        existing.bridge_inventory.revision = 0
                        existing.bridge_inventory.report = None
                        existing.bridge_inventory.received_mono = None
                        existing.bridge_inventory.received_at = None
                        existing.bridge_inventory.error_reason = None
                        existing.bridge_inventory.expired_sources.clear()
                        existing.last_snapshot_at = None
                        existing.collection_completeness = None
                        existing.agents.clear()
                        existing.worktrees.clear()
                        existing.sessions.clear()
                        existing.live_sessions.clear()
                        existing.pending_questions.clear()
                        existing.pending_prompts.clear()
                        existing.session_cursors.clear()
                        existing.live_cursors.clear()
                        self._purge_spoke_streams_locked(hello.spoke_id)
                    spoke = existing
                if collections_negotiated and spoke.collection_completeness is None:
                    spoke.collection_completeness = SnapshotCompleteness(
                        agents="incomplete",
                        worktrees="incomplete",
                        sessions="incomplete",
                        live_sessions="incomplete",
                    )
                elif not collections_negotiated:
                    spoke.collection_completeness = None
                known_cursors = dict(spoke.session_cursors) if same_epoch else {}
                live_cursors = dict(spoke.live_cursors) if same_epoch else {}
                self._rebuild_indexes_locked()
                summary = spoke.to_summary()
                spoke.coverage.retained = None
                if negotiated or had_coverage:
                    self._emit_coverage_locked(spoke, status=None if negotiated else "unsupported")
                self._notify_reflection_locked(spoke, action="upsert")
                self._emit_fleet("spoke_connected", {"spoke": summary, "resumed_epoch": same_epoch})

            return HelloAckFrame(
                hub_id=self.hub_id,
                hub_epoch=self.hub_epoch,
                heartbeat_interval_s=self.heartbeat_interval_s,
                known_cursors=known_cursors,
                live_cursors=live_cursors,
                capabilities={
                    **({CAPABILITY: VERSION} if negotiated else {}),
                    **(
                        {COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION}
                        if collections_negotiated else {}
                    ),
                    **(
                        {BRIDGE_INVENTORY_SNAPSHOTS: BRIDGE_INVENTORY_SNAPSHOTS_VERSION}
                        if bridge_inventory_negotiated else {}
                    ),
                    **(
                        {FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION}
                        if reflection_negotiated else {}
                    ),
                } or None,
            )

    def apply_snapshot(self, frame: SnapshotFrame, *, now: float | None = None) -> bool:
        """Replace only authoritative collections for the spoke's active epoch."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return False
                completeness = frame.completeness
                if completeness is not None and not supports_collection_snapshots(
                    spoke.capabilities,
                ):
                    return False
                recovered = spoke.status != "connected"
                spoke.status = "connected"
                spoke.last_heartbeat_at = ts
                spoke.last_snapshot_at = ts
                spoke.disconnected_at = None

                old_sessions = set(spoke.sessions)
                old_live_sessions = set(spoke.live_sessions)

                spoke.collection_completeness = completeness
                if completeness is None or completeness.agents == "complete":
                    spoke.agents = _snapshot_rows(frame.agents, ("name",))
                if completeness is None or completeness.worktrees == "complete":
                    spoke.worktrees = _snapshot_rows(frame.worktrees, ("id", "worktree_id"))
                if completeness is None or completeness.sessions == "complete":
                    spoke.sessions = _snapshot_rows(frame.sessions, ("session_id", "id"))
                if completeness is None or completeness.live_sessions == "complete":
                    spoke.live_sessions = _snapshot_rows(frame.live_sessions, ("session_id", "id"))
                for sid in old_sessions - set(spoke.sessions):
                    self._retire_session_stream_locked(frame.spoke_id, sid)
                for sid in spoke.sessions:
                    self._retired_session_logs.pop((frame.spoke_id, sid), None)
                    self._retired_session_watermarks.pop((frame.spoke_id, spoke.epoch, sid), None)
                for sid in old_live_sessions - set(spoke.live_sessions):
                    self._retire_live_stream_locked(frame.spoke_id, sid)
                for sid in spoke.live_sessions:
                    self._retired_live_logs.pop((frame.spoke_id, sid), None)
                    self._retired_live_watermarks.pop((frame.spoke_id, spoke.epoch, sid), None)
                if completeness is None:
                    spoke.pending_questions = {
                        sid: [dict(q) for q in items]
                        for sid, items in frame.pending_questions.items()
                    }
                    spoke.pending_prompts = {
                        sid: [dict(p) for p in items]
                        for sid, items in frame.pending_prompts.items()
                    }
                # Intentionally do NOT advance session_cursors/live_cursors from
                # snapshot watermarks: replay acknowledgements must reflect only
                # events actually ingested into the hub's event logs.
                self._rebuild_indexes_locked()
                summary = spoke.to_summary()
                if recovered and supports_freshness(spoke.capabilities):
                    self._emit_coverage_locked(spoke)
                if recovered:
                    self._notify_reflection_locked(spoke, action="upsert")
                self._emit_fleet(
                    "spoke_snapshot",
                    {
                        "spoke_id": frame.spoke_id, "epoch": frame.epoch, "counts": summary["counts"],
                        **(
                            {"collection_completeness": completeness.model_dump()}
                            if completeness is not None else {}
                        ),
                    },
                )
            return True

    def apply_delta(self, frame: StateDeltaFrame, *, now: float | None = None) -> bool:
        """Apply an incremental upsert or remove delta for a spoke's active epoch."""
        if frame.kind == CAPABILITY:
            return self._apply_coverage(frame)
        if frame.kind == "bridge_inventory":
            return self._apply_bridge_inventory(frame, now=now)
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return False
                spoke.last_heartbeat_at = ts
                needs_rebuild = False
                if spoke.status == "stale":
                    spoke.status = "connected"
                    needs_rebuild = True
                    if supports_freshness(spoke.capabilities):
                        self._emit_coverage_locked(spoke)
                    self._notify_reflection_locked(spoke, action="upsert")

                mapping_by_kind: dict[str, dict[str, Any]] = {
                    "agent": spoke.agents,
                    "worktree": spoke.worktrees,
                    "session": spoke.sessions,
                    "live_session": spoke.live_sessions,
                    "pending_questions": spoke.pending_questions,
                    "pending_prompts": spoke.pending_prompts,
                }
                bucket = mapping_by_kind[frame.kind]
                if frame.action == "remove":
                    existed = bucket.pop(frame.key, None) is not None
                    if existed and frame.kind not in ("pending_questions", "pending_prompts"):
                        needs_rebuild = True
                    if frame.kind == "session":
                        self._retire_session_stream_locked(frame.spoke_id, frame.key)
                    elif frame.kind == "live_session":
                        self._retire_live_stream_locked(frame.spoke_id, frame.key)
                else:
                    if frame.kind in ("pending_questions", "pending_prompts"):
                        bucket[frame.key] = (
                            [dict(x) for x in frame.item] if isinstance(frame.item, list) else []
                        )
                    elif isinstance(frame.item, dict):
                        previous = bucket.get(frame.key)
                        bucket[frame.key] = dict(frame.item)
                        if previous is None:
                            needs_rebuild = True
                        elif frame.kind == "session" and previous.get("acp_session_id") != frame.item.get("acp_session_id"):
                            needs_rebuild = True
                        if frame.kind == "session":
                            self._retired_session_logs.pop((frame.spoke_id, frame.key), None)
                            self._retired_session_watermarks.pop(
                                (frame.spoke_id, spoke.epoch, frame.key), None
                            )
                        elif frame.kind == "live_session":
                            self._retired_live_logs.pop((frame.spoke_id, frame.key), None)
                            self._retired_live_watermarks.pop(
                                (frame.spoke_id, spoke.epoch, frame.key), None
                            )
                if needs_rebuild:
                    self._rebuild_indexes_locked()
                self._emit_fleet(
                    "state_delta",
                    {
                        "spoke_id": frame.spoke_id,
                        "epoch": frame.epoch,
                        "kind": frame.kind,
                        "action": frame.action,
                        "key": frame.key,
                        "item": frame.item if frame.action == "upsert" else None,
                    },
                )
            return True

    def ingest_session_event(
        self, frame: SessionEventFrame, *, now: float | None = None
    ) -> SseEvent | None:
        """Ingest one managed-session event, serialized per spoke with epoch coordination."""
        ts = time.time() if now is None else now
        stream_key: StreamKey = (frame.spoke_id, frame.session_id)
        dedup_key = (frame.spoke_id, frame.epoch, frame.session_id)
        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return None
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return None
                spoke.last_heartbeat_at = ts
                if spoke.status == "stale":
                    spoke.status = "connected"
                    self._rebuild_indexes_locked()
                    self._notify_reflection_locked(spoke, action="upsert")
                if frame.seq <= self._seen_session_seqs.get(dedup_key, 0):
                    return None
                event_log = self._session_logs.get(stream_key)
                if event_log is None:
                    event_log = EventLog(
                        db=None,
                        session_id=frame.session_id,
                        telemetry_source="federated",
                        max_events=self.max_events_per_session,
                    )
                    self._session_logs[stream_key] = event_log

            payload = {
                **frame.data,
                "spoke_id": frame.spoke_id,
                "epoch": frame.epoch,
                "spoke_seq": frame.seq,
            }
            sse_event = event_log.append(frame.event, payload, timestamp=frame.timestamp)

            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return None
                self._seen_session_seqs[dedup_key] = frame.seq
                sess_row = spoke.sessions.get(frame.session_id)
                if sess_row is not None:
                    spoke.session_cursors[frame.session_id] = max(
                        spoke.session_cursors.get(frame.session_id, 0), frame.seq
                    )
                else:
                    self._retire_session_stream_locked(frame.spoke_id, frame.session_id)
                wt_id = (sess_row or {}).get("worktree_id") or ((sess_row or {}).get("target") or {}).get("worktree_id")

            fleet_payload: dict[str, Any] = {
                "spoke_id": frame.spoke_id, "epoch": frame.epoch, "session_id": frame.session_id,
                "hub_event_id": sse_event.id, "event": frame.event, "data": payload,
            }
            if wt_id:
                fleet_payload["worktree_id"] = wt_id
            self._emit_fleet("session_event", fleet_payload)
            return sse_event

    def ingest_live_event(
        self, frame: LiveSessionEventFrame, *, now: float | None = None
    ) -> SseEvent | None:
        """Ingest one represented live-session event, serialized per spoke with epoch coordination."""
        ts = time.time() if now is None else now
        safe_data = sanitize_represented_event(frame.event, frame.data)
        stream_key: StreamKey = (frame.spoke_id, frame.session_id)
        dedup_key = (frame.spoke_id, frame.epoch, frame.session_id)
        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return None
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return None
                spoke.last_heartbeat_at = ts
                if spoke.status == "stale":
                    spoke.status = "connected"
                    self._rebuild_indexes_locked()
                    self._notify_reflection_locked(spoke, action="upsert")
                if frame.seq <= self._seen_live_seqs.get(dedup_key, 0):
                    return None
                event_log = self._live_logs.get(stream_key)
                if event_log is None:
                    event_log = EventLog(
                        db=None,
                        session_id=frame.session_id,
                        worktree_id=frame.worktree_id,
                        telemetry_source="represented",
                        max_events=self.max_events_per_session,
                    )
                    self._live_logs[stream_key] = event_log

            payload = {
                **safe_data,
                "spoke_id": frame.spoke_id,
                "epoch": frame.epoch,
                "spoke_seq": frame.seq,
                **({"worktree_id": frame.worktree_id} if frame.worktree_id else {}),
            }
            sse_event = event_log.append(frame.event, payload, timestamp=frame.timestamp)

            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return None
                self._seen_live_seqs[dedup_key] = frame.seq
                if frame.event == "session_ended":
                    spoke.live_sessions.pop(frame.session_id, None)
                    self._rebuild_indexes_locked()
                    self._retire_live_stream_locked(frame.spoke_id, frame.session_id)
                elif frame.session_id in spoke.live_sessions:
                    spoke.live_cursors[frame.session_id] = max(
                        spoke.live_cursors.get(frame.session_id, 0), frame.seq
                    )
                else:
                    self._retire_live_stream_locked(frame.spoke_id, frame.session_id)

            self._emit_fleet(
                "live_session_event",
                {
                    "spoke_id": frame.spoke_id,
                    "epoch": frame.epoch,
                    "session_id": frame.session_id,
                    "worktree_id": frame.worktree_id,
                    "hub_event_id": sse_event.id,
                    "event": frame.event,
                    "data": payload,
                },
            )
            return sse_event

    def _apply_coverage(self, frame: StateDeltaFrame) -> bool:
        if frame.key != frame.spoke_id or frame.action != "upsert":
            return False
        received_at = time.monotonic()
        try:
            publication = CoveragePublication.model_validate(frame.item)
        except ValidationError:
            return False
        with self._acquire_spoke_lock(frame.spoke_id) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if (
                    spoke is None or spoke.epoch != frame.epoch or spoke.status != "connected"
                    or not supports_freshness(spoke.capabilities)
                    or publication.revision <= spoke.coverage.revision
                ):
                    return False
                spoke.coverage.revision = publication.revision
                spoke.coverage.retained = RetainedCoverage(publication, received_at)
                self._emit_coverage_locked(spoke)
                return True

    def _apply_bridge_inventory(
        self, frame: StateDeltaFrame, *, now: float | None = None,
    ) -> bool:
        if frame.key != frame.spoke_id:
            return False
        ts = time.time() if now is None else now
        received_mono = time.monotonic()
        try:
            pub = BridgeInventoryPublication.model_validate(frame.item)
        except ValidationError:
            return False
        if frame.action == "upsert":
            if pub.report is not None:
                try:
                    validate_bridge_inventory_report(pub.report)
                except ValueError:
                    return False
            elif not pub.lease_renew:
                return False
        elif frame.action != "remove":
            return False

        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if (
                    spoke is None
                    or spoke.epoch != frame.epoch
                    or spoke.status != "connected"
                    or not supports_bridge_inventory_snapshots(spoke.capabilities)
                    or pub.revision <= spoke.bridge_inventory.revision
                ):
                    return False
                state = spoke.bridge_inventory
                if frame.action == "remove":
                    state.revision = pub.revision
                    state.report = None
                    state.received_mono = None
                    state.received_at = None
                    state.sample_elapsed_s = 0.0
                    state.error_reason = (pub.reason or "bridge_inventory_unavailable").strip()
                    state.expired_sources.clear()
                    event_action = "invalidated"
                    self._notify_reflection_locked(spoke, action="upsert", now_mono=received_mono)
                elif pub.lease_renew:
                    if state.report is None:
                        return False
                    required_ages = set(extract_source_ages(state.report))
                    provided_ages = pub.source_ages or {}
                    if required_ages and not required_ages.issubset(provided_ages):
                        return False
                    state.revision = pub.revision
                    if provided_ages or pub.source_timestamps:
                        state.report = apply_source_ages(
                            state.report,
                            provided_ages,
                            pub.source_timestamps,
                        )
                    state.sample_elapsed_s = pub.sample_elapsed_s
                    state.received_mono = received_mono
                    state.received_at = ts
                    state.last_valid_at = ts
                    state.error_reason = None
                    state.expired_sources.clear()
                    event_action = "lease_renewed"
                    self._notify_reflection_locked(
                        spoke,
                        action="lease_renew",
                        now_mono=received_mono,
                        source_ages=provided_ages,
                        source_timestamps=pub.source_timestamps,
                    )
                else:
                    if pub.report is None:
                        return False
                    state.revision = pub.revision
                    state.report = dict(pub.report)
                    state.sample_elapsed_s = pub.sample_elapsed_s
                    state.received_mono = received_mono
                    state.received_at = ts
                    state.last_valid_at = ts
                    state.error_reason = None
                    state.expired_sources.clear()
                    event_action = "updated"
                    self._notify_reflection_locked(spoke, action="upsert", now_mono=received_mono)
                spoke.last_heartbeat_at = ts
                self._emit_fleet(
                    "bridge_inventory",
                    {
                        "spoke_id": spoke.spoke_id,
                        "route_host": spoke_route_host(spoke),
                        "epoch": spoke.epoch,
                        "revision": state.revision,
                        "action": event_action,
                        "bridge_count": (
                            len(state.report.get("bridges", []))
                            if isinstance(state.report, dict)
                            else 0
                        ),
                        **({"reason": state.error_reason} if state.error_reason else {}),
                    },
                )
                return True

    def needs_bridge_inventory_baseline(
        self, spoke_id: str, *, epoch: str | None = None,
    ) -> bool:
        """True when a connected capable spoke lacks a retained base bridge inventory report."""
        with self._lock:
            spoke = self._spokes.get(spoke_id)
            if spoke is None or spoke.status != "connected":
                return False
            if epoch is not None and spoke.epoch != epoch:
                return False
            if not supports_bridge_inventory_snapshots(spoke.capabilities):
                return False
            return (
                spoke.bridge_inventory.report is None
                and spoke.bridge_inventory.error_reason is None
            )

    def record_heartbeat(
        self, spoke_id: str, *, epoch: str | None = None, now: float | None = None
    ) -> bool:
        """Refresh a spoke's heartbeat timestamp and heal stale -> connected."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(spoke_id)
                if spoke is None:
                    return False
                if epoch is not None and spoke.epoch != epoch:
                    return False
                spoke.last_heartbeat_at = ts
                if spoke.status == "stale":
                    spoke.status = "connected"
                    self._rebuild_indexes_locked()
                    if supports_freshness(spoke.capabilities):
                        self._emit_coverage_locked(spoke)
                    self._notify_reflection_locked(spoke, action="upsert")
                    self._emit_fleet("spoke_recovered", {"spoke_id": spoke_id})
            return True

    def mark_disconnected(
        self, spoke_id: str, *, epoch: str | None = None, now: float | None = None
    ) -> bool:
        """Mark a spoke disconnected (ignoring stale disconnect events from an older epoch)."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(spoke_id)
                if spoke is None:
                    return False
                if epoch is not None and spoke.epoch != epoch:
                    return False
                if spoke.status == "disconnected":
                    return False
                spoke.status = "disconnected"
                spoke.disconnected_at = ts
                spoke.bridge_inventory.report = None
                spoke.bridge_inventory.received_mono = None
                spoke.bridge_inventory.received_at = None
                spoke.bridge_inventory.expired_sources.clear()
                self._rebuild_indexes_locked()
                spoke.coverage.retained = None
                if supports_freshness(spoke.capabilities):
                    self._emit_coverage_locked(spoke)
                self._notify_reflection_locked(spoke, action="upsert")
                self._emit_fleet("spoke_disconnected", {"spoke_id": spoke_id, "disconnected_at": ts})
            return True

    def reap_liveness(
        self, *, now: float | None = None, now_mono: float | None = None
    ) -> dict[str, int]:
        """Transition silent spokes to stale and evict expired disconnected spokes."""
        ts = time.time() if now is None else now
        mono = time.monotonic() if now_mono is None else now_mono
        stale_candidates: list[str] = []
        evict_candidates: list[str] = []
        staled = 0
        evicted = 0
        with self._lock:
            for spoke_id, spoke in list(self._spokes.items()):
                if (
                    spoke.status == "connected"
                    and ts - spoke.last_heartbeat_at > self.heartbeat_timeout_s
                ):
                    stale_candidates.append(spoke_id)
                elif (
                    spoke.status == "disconnected"
                    and spoke.disconnected_at is not None
                    and ts - spoke.disconnected_at > self.disconnect_evict_s
                ):
                    evict_candidates.append(spoke_id)
                else:
                    if (coverage := spoke.coverage.retained) is not None:
                        expired = coverage.expired_at(mono)
                        if expired != coverage.expired:
                            coverage.expired = expired
                            self._emit_coverage_locked(spoke)
                    if spoke.status == "connected":
                        current_expired = expired_bridge_inventory_sources(
                            spoke.bridge_inventory, mono
                        )
                        newly_expired = current_expired - spoke.bridge_inventory.expired_sources
                        if newly_expired:
                            spoke.bridge_inventory.expired_sources.update(newly_expired)
                            self._notify_reflection_locked(
                                spoke,
                                action="source_expired",
                                now_mono=mono,
                                expired_sources=sorted(newly_expired),
                            )
                            self._emit_fleet(
                                "bridge_inventory",
                                {
                                    "spoke_id": spoke.spoke_id,
                                    "route_host": spoke_route_host(spoke),
                                    "epoch": spoke.epoch,
                                    "revision": spoke.bridge_inventory.revision,
                                    "action": "expired",
                                    "expired_sources": sorted(newly_expired),
                                },
                            )

        # Serialize every liveness transition and its fleet notification under
        # the per-spoke lock so stale/evicted can never publish after recovery.
        for spoke_id in stale_candidates:
            with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
                if not acquired:
                    continue
                with self._lock:
                    candidate = self._spokes.get(spoke_id)
                    if (
                        candidate is not None
                        and candidate.status == "connected"
                        and ts - candidate.last_heartbeat_at > self.heartbeat_timeout_s
                    ):
                        candidate.status = "stale"
                        candidate.bridge_inventory.report = None
                        candidate.bridge_inventory.received_mono = None
                        candidate.bridge_inventory.received_at = None
                        candidate.bridge_inventory.expired_sources.clear()
                        self._rebuild_indexes_locked()
                        candidate.coverage.retained = None
                        if supports_freshness(candidate.capabilities):
                            self._emit_coverage_locked(candidate)
                        self._notify_reflection_locked(candidate, action="upsert", now_mono=mono)
                        self._emit_fleet("spoke_stale", {"spoke_id": spoke_id})
                        staled += 1

        for spoke_id in evict_candidates:
            with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
                if not acquired:
                    continue
                with self._lock:
                    candidate = self._spokes.get(spoke_id)
                    if (
                        candidate is not None
                        and candidate.status == "disconnected"
                        and candidate.disconnected_at is not None
                        and ts - candidate.disconnected_at > self.disconnect_evict_s
                    ):
                        self._spokes.pop(spoke_id, None)
                        self._purge_spoke_streams_locked(spoke_id)
                        self._rebuild_indexes_locked()
                        if supports_freshness(candidate.capabilities):
                            self._emit_coverage_locked(candidate, status="evicted")
                        self._notify_reflection_locked(candidate, action="remove", now_mono=mono)
                        self._emit_fleet("spoke_evicted", {"spoke_id": spoke_id})
                        evicted += 1
                        self._spoke_locks.pop(spoke_id, None)

        return {"staled": staled, "evicted": evicted}


__all__ = [
    "AmbiguousTargetError",
    "FederationHubStore",
    "SpokeRecord",
    "SpokeStatus",
    "StreamKey",
    "_annotate",
    "_item_key",
    "_split_qualified_agent",
]
