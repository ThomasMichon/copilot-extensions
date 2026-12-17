"""In-memory centralized fleet state cache and liveness tracker for Hub mode."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal

from .events import EventLog, SseEvent
from .federation_wire import (
    HelloAckFrame,
    HelloFrame,
    LiveSessionEventFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    sanitize_represented_event,
)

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

    def to_summary(self) -> dict[str, Any]:
        return {
            "spoke_id": self.spoke_id,
            "machine": self.machine,
            "environment": self.environment,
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


class FederationHubStore:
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
        self.fleet_event_log = EventLog(
            db=None,
            session_id=f"federation:{hub_id}",
            telemetry_source="federation",
            max_events=max_fleet_events,
        )

    def _emit_fleet(self, event: str, data: dict[str, Any]) -> SseEvent:
        return self.fleet_event_log.append(event, data)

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

    def register_spoke(self, hello: HelloFrame, *, now: float | None = None) -> HelloAckFrame:
        """Register or reconnect a spoke and return ingested cursor watermarks."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(hello.spoke_id, create=True):
            with self._lock:
                existing = self._spokes.get(hello.spoke_id)
                same_epoch = existing is not None and existing.epoch == hello.epoch
                if existing is None:
                    spoke = SpokeRecord(
                        spoke_id=hello.spoke_id,
                        epoch=hello.epoch,
                        machine=hello.machine,
                        environment=hello.environment,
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
                    existing.bridge_version = hello.bridge_version
                    existing.http_protocol_version = hello.http_protocol_version
                    existing.capabilities = dict(hello.capabilities)
                    existing.status = "connected"
                    existing.connected_at = ts
                    existing.last_heartbeat_at = ts
                    existing.disconnected_at = None
                    if not same_epoch:
                        existing.epoch = hello.epoch
                        existing.last_snapshot_at = None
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
                known_cursors = dict(spoke.session_cursors) if same_epoch else {}
                live_cursors = dict(spoke.live_cursors) if same_epoch else {}
                self._rebuild_indexes_locked()
                summary = spoke.to_summary()

            self._emit_fleet("spoke_connected", {"spoke": summary, "resumed_epoch": same_epoch})
            return HelloAckFrame(
                hub_id=self.hub_id,
                hub_epoch=self.hub_epoch,
                heartbeat_interval_s=self.heartbeat_interval_s,
                known_cursors=known_cursors,
                live_cursors=live_cursors,
            )

    def apply_snapshot(self, frame: SnapshotFrame, *, now: float | None = None) -> bool:
        """Atomically replace a spoke's cached fleet state for its active epoch."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(frame.spoke_id, create=False) as acquired:
            if not acquired:
                return False
            with self._lock:
                spoke = self._spokes.get(frame.spoke_id)
                if spoke is None or spoke.epoch != frame.epoch:
                    return False
                spoke.status = "connected"
                spoke.last_heartbeat_at = ts
                spoke.last_snapshot_at = ts
                spoke.disconnected_at = None

                old_sessions = set(spoke.sessions)
                old_live_sessions = set(spoke.live_sessions)

                spoke.agents = {
                    key: dict(row)
                    for row in frame.agents
                    if (key := _item_key(row, ("name",))) is not None
                }
                spoke.worktrees = {
                    key: dict(row)
                    for row in frame.worktrees
                    if (key := _item_key(row, ("id", "worktree_id"))) is not None
                }
                spoke.sessions = {
                    key: dict(row)
                    for row in frame.sessions
                    if (key := _item_key(row, ("session_id", "id"))) is not None
                }
                spoke.live_sessions = {
                    key: dict(row)
                    for row in frame.live_sessions
                    if (key := _item_key(row, ("session_id", "id"))) is not None
                }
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

            self._emit_fleet(
                "spoke_snapshot",
                {"spoke_id": frame.spoke_id, "epoch": frame.epoch, "counts": summary["counts"]},
            )
            return True

    def apply_delta(self, frame: StateDeltaFrame, *, now: float | None = None) -> bool:
        """Apply an incremental upsert or remove delta for a spoke's active epoch."""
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

    def record_heartbeat(
        self, spoke_id: str, *, epoch: str | None = None, now: float | None = None
    ) -> bool:
        """Refresh a spoke's heartbeat timestamp and heal stale -> connected."""
        ts = time.time() if now is None else now
        with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
            if not acquired:
                return False
            healed = False
            with self._lock:
                spoke = self._spokes.get(spoke_id)
                if spoke is None:
                    return False
                if epoch is not None and spoke.epoch != epoch:
                    return False
                spoke.last_heartbeat_at = ts
                if spoke.status == "stale":
                    spoke.status = "connected"
                    healed = True
                    self._rebuild_indexes_locked()
            if healed:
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
                self._rebuild_indexes_locked()
            self._emit_fleet("spoke_disconnected", {"spoke_id": spoke_id, "disconnected_at": ts})
            return True

    def reap_liveness(self, *, now: float | None = None) -> dict[str, int]:
        """Transition silent spokes to stale and evict expired disconnected spokes."""
        ts = time.time() if now is None else now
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

        # Serialize every liveness transition and its fleet notification under
        # the per-spoke lock so stale/evicted can never publish after recovery.
        for spoke_id in stale_candidates:
            with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
                if not acquired:
                    continue
                transitioned = False
                with self._lock:
                    candidate = self._spokes.get(spoke_id)
                    if (
                        candidate is not None
                        and candidate.status == "connected"
                        and ts - candidate.last_heartbeat_at > self.heartbeat_timeout_s
                    ):
                        candidate.status = "stale"
                        self._rebuild_indexes_locked()
                        transitioned = True
                if transitioned:
                    staled += 1
                    self._emit_fleet("spoke_stale", {"spoke_id": spoke_id})

        for spoke_id in evict_candidates:
            with self._acquire_spoke_lock(spoke_id, create=False) as acquired:
                if not acquired:
                    continue
                transitioned = False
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
                        transitioned = True
                if transitioned:
                    evicted += 1
                    self._emit_fleet("spoke_evicted", {"spoke_id": spoke_id})
                    with self._lock:
                        if spoke_id not in self._spokes:
                            self._spoke_locks.pop(spoke_id, None)

        return {"staled": staled, "evicted": evicted}

    # -- Read queries --------------------------------------------------------

    def list_spokes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                spoke.to_summary()
                for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id)
            ]

    def summary_counts(self) -> dict[str, int]:
        with self._lock:
            connected = sum(1 for s in self._spokes.values() if s.status == "connected")
            stale = sum(1 for s in self._spokes.values() if s.status == "stale")
            disconnected = sum(1 for s in self._spokes.values() if s.status == "disconnected")
            return {
                "connected_spokes": connected,
                "stale_spokes": stale,
                "disconnected_spokes": disconnected,
                "total_spokes": len(self._spokes),
            }

    def list_agents(self, *, project: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for name in sorted(spoke.agents):
                    item = spoke.agents[name]
                    if project is not None and item.get("project") not in (None, "", project):
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def _resolve_agent_target_locked(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> tuple[str | None, str]:
        if spoke_id is not None:
            return self._resolve_agent_spoke_locked(agent_name, spoke_id=spoke_id), agent_name
        # Prefer exact matches first so namespaced agent names containing ':'
        # (e.g. 'ssh:host-a') resolve directly before falling back to '<spoke>:<agent>'.
        if agent_name in self._agent_owners:
            return self._resolve_agent_spoke_locked(agent_name, spoke_id=None), agent_name
        parsed_spoke, bare_name = _split_qualified_agent(agent_name, None)
        if parsed_spoke is not None:
            return self._resolve_agent_spoke_locked(bare_name, spoke_id=parsed_spoke), bare_name
        return None, agent_name

    def get_agent(self, agent_name: str, *, spoke_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            resolved_spoke, resolved_name = self._resolve_agent_target_locked(
                agent_name, spoke_id=spoke_id
            )
            if resolved_spoke is None:
                return None
            spoke = self._spokes.get(resolved_spoke)
            if spoke is None or resolved_name not in spoke.agents:
                return None
            return _annotate(spoke.agents[resolved_name], spoke)

    def _resolve_agent_spoke_locked(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> str | None:
        if spoke_id is not None:
            spoke = self._spokes.get(spoke_id)
            if spoke is not None and agent_name in spoke.agents:
                return spoke_id
            return None
        owners = self._agent_owners.get(agent_name, [])
        if not owners:
            return None
        if len(owners) == 1:
            return owners[0]
        # Prefer connected spokes when resolving; raise if multiple spokes share the top tier.
        top_status = self._spokes[owners[0]].status
        top_owners = [sid for sid in owners if self._spokes[sid].status == top_status]
        if len(top_owners) == 1:
            return top_owners[0]
        raise AmbiguousTargetError(agent_name, top_owners)

    def list_worktrees(self, *, agent: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for wt_id in sorted(spoke.worktrees):
                    item = spoke.worktrees[wt_id]
                    if (
                        agent is not None
                        and item.get("agent_name") != agent
                        and item.get("agent") != agent
                    ):
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def list_sessions(
        self, *, status: str | None = None, worktree_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for sid in sorted(spoke.sessions):
                    item = spoke.sessions[sid]
                    if status is not None and str(item.get("status", "")).lower() != status.lower():
                        continue
                    if worktree_id is not None and item.get("worktree_id") != worktree_id:
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def get_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            target_spoke = spoke_id or self._session_owner.get(session_id)
            if target_spoke is None:
                return None
            spoke = self._spokes.get(target_spoke)
            if spoke is None:
                return None
            if session_id in spoke.sessions:
                return _annotate(spoke.sessions[session_id], spoke)
            for row in spoke.sessions.values():
                if row.get("acp_session_id") == session_id:
                    return _annotate(row, spoke)
            return None

    def list_live_sessions(
        self, *, worktree_id: str | None = None, include_dead: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            for spoke in sorted(self._spokes.values(), key=lambda s: s.spoke_id):
                for sid in sorted(spoke.live_sessions):
                    item = spoke.live_sessions[sid]
                    item_status = str(item.get("status") or "live").lower()
                    if not include_dead and item_status in {"expired", "taken-over", "ended"}:
                        continue
                    if worktree_id is not None and item.get("worktree_id") != worktree_id:
                        continue
                    rows.append(_annotate(item, spoke))
            return rows

    def get_live_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            target_spoke = spoke_id or self._live_owner.get(session_id)
            if target_spoke is None:
                return None
            spoke = self._spokes.get(target_spoke)
            if spoke is None or session_id not in spoke.live_sessions:
                return None
            return _annotate(spoke.live_sessions[session_id], spoke)

    def resolve_live_session(self, handle: str) -> dict[str, Any] | None:
        """Resolve an exact live session_id or worktree_id across all spokes."""
        exact = self.get_live_session(handle)
        if exact is not None:
            return exact
        matches = self.list_live_sessions(worktree_id=handle, include_dead=False)
        if not matches:
            return None
        return max(matches, key=lambda r: float(r.get("updated_at") or 0.0))

    def get_session_event_log(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> EventLog | None:
        with self._lock:
            target_spoke = spoke_id if spoke_id is not None else self._session_owner.get(session_id)
            if target_spoke is not None:
                log = self._session_logs.get((target_spoke, session_id))
                if log is not None:
                    return log
                # Resolve acp_session_id alias to its canonical session_id on the owning spoke.
                spoke = self._spokes.get(target_spoke)
                if spoke is not None:
                    for canonical_id, row in spoke.sessions.items():
                        if row.get("acp_session_id") == session_id:
                            return self._session_logs.get((target_spoke, canonical_id))
                return None
            # Only search retired logs when no active owner is known.
            for (_s_id, sid), log in reversed(self._session_logs.items()):
                if sid == session_id:
                    return log
            return None

    def get_live_event_log(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> EventLog | None:
        with self._lock:
            target_spoke = spoke_id if spoke_id is not None else self._live_owner.get(session_id)
            if target_spoke is not None:
                return self._live_logs.get((target_spoke, session_id))
            for (_s_id, sid), log in reversed(self._live_logs.items()):
                if sid == session_id:
                    return log
            return None

    def is_represented_live_session(
        self, session_id: str, *, spoke_id: str | None = None
    ) -> bool:
        with self._lock:
            if spoke_id is not None:
                spoke = self._spokes.get(spoke_id)
                if spoke is not None and session_id in spoke.live_sessions:
                    return True
                return (spoke_id, session_id) in self._live_logs
            if session_id in self._live_owner:
                return True
            return any(sid == session_id for _s_id, sid in self._live_logs)

    def resolve_spoke_for_session(self, session_id: str) -> str | None:
        with self._lock:
            owner = self._session_owner.get(session_id)
            if owner is not None:
                return owner
            for s_id, sid in reversed(self._session_logs):
                if sid == session_id:
                    return s_id
            return None

    def resolve_spoke_for_live_session(self, handle: str) -> str | None:
        """Resolve owning spoke consistently with resolve_live_session()."""
        resolved = self.resolve_live_session(handle)
        if resolved is not None:
            owner = resolved.get("spoke_id")
            if isinstance(owner, str) and owner:
                return owner
        with self._lock:
            for s_id, sid in reversed(self._live_logs):
                if sid == handle:
                    return s_id
        return None

    def resolve_spoke_for_worktree(self, worktree_id: str) -> str | None:
        with self._lock:
            owner = self._worktree_owner.get(worktree_id)
            if owner is not None:
                return owner
        resolved_live = self.resolve_live_session(worktree_id)
        if resolved_live is not None:
            owner = resolved_live.get("spoke_id")
            if isinstance(owner, str) and owner:
                return owner
        with self._lock:
            for spoke in self._spokes.values():
                for row in spoke.sessions.values():
                    if row.get("worktree_id") == worktree_id:
                        return spoke.spoke_id
            return None

    def resolve_spoke_for_agent(
        self, agent_name: str, *, spoke_id: str | None = None
    ) -> str | None:
        with self._lock:
            resolved_spoke, _ = self._resolve_agent_target_locked(agent_name, spoke_id=spoke_id)
            return resolved_spoke

    def is_spoke_connected(self, spoke_id: str) -> bool:
        with self._lock:
            spoke = self._spokes.get(spoke_id)
            return spoke is not None and spoke.status == "connected"

    def has_active_epoch(self, spoke_id: str, epoch: str) -> bool:
        with self._lock:
            spoke = self._spokes.get(spoke_id)
            return spoke is not None and spoke.epoch == epoch and spoke.status != "disconnected"
