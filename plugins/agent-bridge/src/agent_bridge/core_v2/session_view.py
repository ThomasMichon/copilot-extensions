"""Session-compatible view, durable registry, and pending queue for ``core_v2``.

Provides the ``Session`` read contract required by existing HTTP/CLI routes
(``_session_info``, ``StartSessionResponse``, SSE ``EventLog``, shutdown
iteration) alongside the thread-safe SQLite store for ``core_v2`` session
records, create-key deduplication, turn-key deduplication, and durable FIFO
pending prompts.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_bridge.events import EventLog
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

from .actor import SessionSnapshot, SessionState
from .actor_types import (
    SessionSubscriberState,
    canonical_payload_hash as canonical_payload_hash,
    deserialize_spawn_target as deserialize_spawn_target,
    serialize_spawn_target as serialize_spawn_target,
)
from .end_retirement import decode_metadata
from .operations import OperationConflictError

STATE_TO_STATUS: dict[SessionState, SessionStatus] = {
    SessionState.IDLE: SessionStatus.IDLE,
    SessionState.RUNNING: SessionStatus.RUNNING,
    SessionState.DISCONNECTED: SessionStatus.IDLE,
    SessionState.STOPPED: SessionStatus.STOPPED,
}


@dataclass(frozen=True)
class CoreV2SessionRecord:
    """Durable metadata row for one ``core_v2``-owned session."""

    session_id: str
    venue_id: str
    launch_id: str | None
    secret_hex: str = field(repr=False)
    acp_session_id: str | None
    cwd: str
    last_acked: int
    state: SessionState
    metadata: dict[str, Any]
    created_at: float
    updated_at: float
    turn_count: int = 0
    background_recovery_enabled: bool = True
    exact_end_phase: str | None = None


class CoreV2SessionView:
    """``Session``-compatible view of a ``core_v2`` session for existing HTTP/CLI routes."""

    def __init__(
        self, *, session_id: str, name: str, target: SpawnTarget, status: SessionStatus,
        state: SessionState, venue_id: str, launch_id: str | None, acp_session_id: str | None,
        cwd: str, last_acked: int, queued_prompts: int, last_error: str | None,
        created_at: float, updated_at: float, turn_count: int = 0,
        agent_name: str | None = None, caller_id: str | None = None, caller_session_id: str | None = None,
        pid: int | None = None, event_log: EventLog | None = None, client: Any = None,
        prompt_task: Any = None, progress: dict[str, Any] | None = None,
        context_size: int | None = None, context_used: int | None = None,
        usage_model: str | None = None, last_usage_at: float | None = None,
        last_output_at: float | None = None, subscriber_state: SessionSubscriberState | None = None,
        stopping: bool = False, resume_queued: bool = False,
        adopted_turn: bool = False, reattach_pending: bool = False,
    ) -> None:
        self.session_id = session_id
        self.name = name
        self.target = target
        self.agent_name = agent_name
        self.caller_id = caller_id
        self.caller_session_id = caller_session_id
        self.status = status
        self.state = state
        self.venue_id = venue_id
        self.launch_id = launch_id
        self.acp_session_id = acp_session_id
        self.cwd = cwd
        self.last_acked = last_acked
        self.queued_prompts = queued_prompts
        self.last_error = last_error
        self.pid = pid
        self.turn_count = turn_count
        self.context_size: int | None = context_size
        self.context_used: int | None = context_used
        self.usage_model: str | None = usage_model
        self.last_usage_at: float | None = last_usage_at
        self.created_at = created_at
        self.updated_at = updated_at
        self.last_output_at: float | None = last_output_at
        self.last_heartbeat_at: float | None = None
        self._subscriber_state = subscriber_state if subscriber_state is not None else SessionSubscriberState()
        self.event_log = event_log if event_log is not None else EventLog()
        self.client = client
        self._prompt_task = prompt_task
        self.progress: dict[str, Any] = dict(progress or {})
        self.stopping, self.resume_queued = bool(stopping), bool(resume_queued)
        self.adopted_turn, self.reattach_pending = bool(adopted_turn), bool(reattach_pending)
        self.engine_kind = "core_v2"

    @property
    def subscriber_count(self) -> int:
        return self._subscriber_state.subscriber_count

    @subscriber_count.setter
    def subscriber_count(self, value: int) -> None:
        self._subscriber_state.subscriber_count = max(0, int(value))

    @property
    def active_background_tasks(self) -> list[str]:
        tasks = getattr(self.client, "active_background_tasks", None) if self.client is not None else None
        return list(tasks) if isinstance(tasks, list) else []

    @property
    def active_background_shells(self) -> list[str]:
        shells = getattr(self.client, "active_background_shells", None) if self.client is not None else None
        return list(shells) if isinstance(shells, list) else []

    @property
    def active_schedules(self) -> list[str]:
        scheds = getattr(self.client, "active_schedules", None) if self.client is not None else None
        return list(scheds) if isinstance(scheds, list) else []

    @property
    def has_active_background_tasks(self) -> bool:
        return bool(self.active_background_tasks or self.active_background_shells or self.active_schedules)

    @property
    def context_pct(self) -> float | None:
        if self.context_size and self.context_used is not None:
            return round((self.context_used / self.context_size) * 100.0, 1)
        return None

    def touch(self) -> None:
        self.updated_at = self._subscriber_state.touch()

    def is_at_rest(self) -> bool:
        return False

    def liveness_state(self) -> str | None:
        if self.state is SessionState.DISCONNECTED:
            return "disconnected"
        return None

    def public_state(self) -> tuple[SessionStatus, bool, str | None]:
        at_rest = self.is_at_rest()
        return (
            SessionStatus.IDLE if at_rest else self.status,
            at_rest,
            None if at_rest else self.liveness_state(),
        )


def build_session_view(
    record: CoreV2SessionRecord,
    *,
    snapshot: SessionSnapshot | None = None,
    event_log: EventLog | None = None,
    client: Any = None,
    pid: int | None = None,
    pending_queue_count: int = 0,
    prompt_task: Any = None,
    progress: dict[str, Any] | None = None,
    subscriber_state: SessionSubscriberState | None = None,
    stopping: bool = False,
    starting: bool = False,
    resume_queued: bool = False,
    adopted_turn: bool = False,
    reattach_pending: bool = False,
) -> CoreV2SessionView:
    """Build a ``CoreV2SessionView`` from durable record + optional live actor snapshot."""
    meta = record.metadata
    state = snapshot.state if snapshot is not None else record.state
    is_stopping = stopping or (snapshot is not None and snapshot.stopping)
    is_starting = not is_stopping and (starting or (snapshot is not None and snapshot.starting))
    if is_stopping:
        status = SessionStatus.IDLE
    elif is_starting:
        status = SessionStatus.STARTING
    elif (adopted_turn or reattach_pending) and (
        state in (SessionState.IDLE, SessionState.DISCONNECTED)
        or (reattach_pending and state is SessionState.STOPPED and record.background_recovery_enabled)
    ):
        status = SessionStatus.RUNNING
    else:
        status = STATE_TO_STATUS[state]
    queued = (snapshot.queued_prompts if snapshot is not None else 0) + max(0, pending_queue_count)
    def _s(k: str) -> str | None:
        return v if isinstance(v := meta.get(k), str) and v else None

    def _i(k: str) -> int | None:
        return int(v) if isinstance(v := meta.get(k), int) and not isinstance(v, bool) else None

    def _f(k: str) -> float | None:
        return float(v) if isinstance(v := meta.get(k), (int, float)) else None
    merged_progress: dict[str, Any] = {}
    if isinstance(meta.get("progress"), Mapping):
        merged_progress.update(meta["progress"])
    if progress:
        merged_progress.update(progress)
    eff_updated_at = max(record.updated_at, subscriber_state.last_activity_at if subscriber_state else 0.0)
    return CoreV2SessionView(
        session_id=record.session_id,
        name=_s("name") or record.session_id,
        target=deserialize_spawn_target(meta.get("target"), record.cwd),
        status=status,
        state=state,
        venue_id=snapshot.venue_id if snapshot is not None else record.venue_id,
        launch_id=snapshot.launch_id if snapshot is not None else record.launch_id,
        acp_session_id=record.acp_session_id,
        cwd=record.cwd,
        last_acked=snapshot.last_acked if snapshot is not None else record.last_acked,
        queued_prompts=queued,
        last_error=snapshot.last_error if snapshot is not None else None,
        created_at=record.created_at,
        updated_at=eff_updated_at,
        turn_count=record.turn_count,
        agent_name=_s("agent_name"),
        caller_id=_s("caller_id"),
        caller_session_id=_s("caller_session_id"),
        pid=pid,
        event_log=event_log,
        client=client,
        prompt_task=prompt_task,
        progress=merged_progress,
        context_size=_i("context_size"),
        context_used=_i("context_used"),
        usage_model=_s("usage_model"),
        last_usage_at=_f("last_usage_at"),
        last_output_at=_f("last_output_at"),
        subscriber_state=subscriber_state,
        stopping=is_stopping,
        resume_queued=resume_queued,
        adopted_turn=adopted_turn,
        reattach_pending=reattach_pending,
    )


class SessionRegistryStore:
    """Thread-safe SQLite store for ``core_v2`` sessions, dedup keys, and pending prompts."""

    def __init__(self, db_path: Path | str) -> None:
        from .store_identity import ensure_store_identity, verify_open_store
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        identity = ensure_store_identity(self._db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self.owner_store_identity = verify_open_store(identity, self._db_path)
        if sys.platform != "win32" and self._db_path.exists():
            os.chmod(self._db_path, 0o600)

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_sessions (
                session_id TEXT PRIMARY KEY,
                venue_id TEXT NOT NULL,
                launch_id TEXT,
                secret_hex TEXT NOT NULL,
                acp_session_id TEXT,
                cwd TEXT NOT NULL,
                last_acked INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                turn_count INTEGER NOT NULL DEFAULT 0,
                background_recovery_enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        from .end_retirement import init_end_retirement_index
        from .session_lineage import init_launch_lineage

        init_end_retirement_index(self._conn)
        init_launch_lineage(self._conn)
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(v2_sessions)")}
        if "turn_count" not in cols:
            self._conn.execute("ALTER TABLE v2_sessions ADD COLUMN turn_count INTEGER NOT NULL DEFAULT 0")
        if "background_recovery_enabled" not in cols:
            self._conn.execute(
                "ALTER TABLE v2_sessions ADD COLUMN background_recovery_enabled INTEGER NOT NULL DEFAULT 1"
            )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_create_keys (
                dedup_key TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL,
                session_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                normalized_payload_hash TEXT
            )
            """
        )
        if "normalized_payload_hash" not in {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(v2_create_keys)")}:
            self._conn.execute("ALTER TABLE v2_create_keys ADD COLUMN normalized_payload_hash TEXT")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_turn_keys (
                session_id TEXT NOT NULL,
                dedup_key TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, dedup_key)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_turns (
                session_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                dedup_key TEXT,
                status TEXT NOT NULL DEFAULT 'admitted',
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, turn_index)
            )
            """
        )
        turn_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(v2_turns)")}
        if "status" not in turn_cols:
            self._conn.execute(
                "ALTER TABLE v2_turns ADD COLUMN status TEXT NOT NULL DEFAULT 'admitted'"
            )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_pending_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                caller_id TEXT,
                prompt TEXT NOT NULL,
                dedup_key TEXT,
                payload_hash TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_v2_pending_dedup
            ON v2_pending_prompts (session_id, dedup_key)
            WHERE dedup_key IS NOT NULL
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_ended_sessions (
                session_id TEXT PRIMARY KEY,
                ended_at REAL NOT NULL
            )
            """
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def has_any_sessions(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM v2_sessions LIMIT 1").fetchone()
            return row is not None

    def is_ended(self, session_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM v2_ended_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return row is not None

    def remove_session(self, session_id: str) -> None:
        """Atomically retire an ended session while preserving create-key tombstones."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO v2_ended_sessions (session_id, ended_at) VALUES (?, ?)",
                    (session_id, now),
                )
                self._conn.execute("DELETE FROM v2_pending_prompts WHERE session_id = ?", (session_id,))
                self._conn.execute("DELETE FROM v2_turns WHERE session_id = ?", (session_id,))
                self._conn.execute("DELETE FROM v2_turn_keys WHERE session_id = ?", (session_id,))
                self._conn.execute("DELETE FROM v2_sessions WHERE session_id = ?", (session_id,))
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def lookup_create_key(self, dedup_key: str) -> str | None:
        """Return the ``session_id`` already bound to ``dedup_key``, or ``None``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM v2_create_keys WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            return str(row["session_id"]) if row is not None else None

    def resolve_create_key(
        self,
        dedup_key: str,
        payload_hash: str,
        candidate_session_id: str,
        *, normalized_payload_hash: str | None = None, must_exist: bool = False,
    ) -> str:
        """Check an existing key or atomically bind it, unless read-only lookup is required."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN" if must_exist else "BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT payload_hash, normalized_payload_hash, session_id FROM v2_create_keys WHERE dedup_key = ?",
                    (dedup_key,),
                ).fetchone()
                if row is not None:
                    if str(row["payload_hash"]) != payload_hash and (
                        normalized_payload_hash is None or row["normalized_payload_hash"] != normalized_payload_hash
                    ):
                        raise OperationConflictError(
                            scope="facade:create",
                            dedup_key=dedup_key,
                            existing_kind="create",
                            requested_kind="create",
                        )
                    self._conn.execute("COMMIT")
                    return str(row["session_id"])
                if must_exist:
                    raise KeyError(dedup_key)
                self._conn.execute(
                    "INSERT INTO v2_create_keys (dedup_key, payload_hash, normalized_payload_hash, session_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (dedup_key, payload_hash, normalized_payload_hash, candidate_session_id, now),
                )
                self._conn.execute("COMMIT")
                return candidate_session_id
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def allocate_turn_index(
        self,
        session_id: str,
        *,
        prompt: str | None = None,
        dedup_key: str | None = None,
        payload_hash: str | None = None,
        initial_status: str = "admitted",
    ) -> tuple[int, bool]:
        """Atomically allocate a zero-based ``turn_index`` (or return prior index for ``dedup_key``).

        Returns ``(turn_index, is_new)``. Raises ``OperationConflictError``
        if ``dedup_key`` was previously bound to a different prompt payload.
        """
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if dedup_key is not None:
                    existing = self._conn.execute(
                        "SELECT payload_hash, turn_index FROM v2_turn_keys "
                        "WHERE session_id = ? AND dedup_key = ?",
                        (session_id, dedup_key),
                    ).fetchone()
                    if existing is not None:
                        if payload_hash is not None and str(existing["payload_hash"]) != payload_hash:
                            raise OperationConflictError(
                                scope=f"session:{session_id}",
                                dedup_key=dedup_key,
                                existing_kind="submit",
                                requested_kind="submit",
                            )
                        self._conn.execute("COMMIT")
                        return int(existing["turn_index"]), False
                row = self._conn.execute(
                    "SELECT turn_count FROM v2_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Session {session_id} not found")
                turn_index = int(row["turn_count"] or 0)
                self._conn.execute(
                    "UPDATE v2_sessions SET turn_count = ?, updated_at = ? WHERE session_id = ?",
                    (turn_index + 1, now, session_id),
                )
                if prompt is not None:
                    self._conn.execute(
                        "INSERT INTO v2_turns "
                        "(session_id, turn_index, prompt, dedup_key, status, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (session_id, turn_index, prompt, dedup_key, initial_status, now),
                    )
                if dedup_key is not None:
                    self._conn.execute(
                        "INSERT INTO v2_turn_keys "
                        "(session_id, dedup_key, payload_hash, turn_index, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (session_id, dedup_key, payload_hash or "", turn_index, now),
                    )
                self._conn.execute("COMMIT")
                return turn_index, True
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def update_turn_status(self, session_id: str, turn_index: int, status: str) -> None:
        """Advance durable dispatch/settlement status on a ``v2_turns`` record."""
        with self._lock:
            self._conn.execute(
                "UPDATE v2_turns SET status = ? WHERE session_id = ? AND turn_index = ?",
                (status, session_id, int(turn_index)),
            )

    def has_admitted_turn(self, session_id: str, turn_index: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM v2_turns WHERE session_id = ? AND turn_index = ?",
                (session_id, turn_index),
            ).fetchone()
        return row is not None and row["status"] in {"admitted", "dispatched", "completed", "failed", "interrupted", "unknown_interrupted"}

    def release_uncommitted_turn(self, session_id: str, turn_index: int, dedup_key: str | None) -> None:
        """Delete a non-executable ``pending_receipt`` turn reservation and its key."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "DELETE FROM v2_turns WHERE session_id = ? AND turn_index = ? AND status = 'pending_receipt'",
                    (session_id, int(turn_index)),
                )
                if cur.rowcount > 0:
                    if dedup_key is not None:
                        self._conn.execute("DELETE FROM v2_turn_keys WHERE session_id = ? AND dedup_key = ?", (session_id, dedup_key))
                    self._conn.execute("UPDATE v2_sessions SET turn_count = turn_count - 1 WHERE session_id = ? AND turn_count = ?", (session_id, int(turn_index) + 1))
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_pending_receipt_turns(self, session_id: str) -> list[dict[str, Any]]:
        """Return non-executable ``pending_receipt`` reservations awaiting reconciliation."""
        with self._lock:
            rows = self._conn.execute("SELECT turn_index, prompt, dedup_key FROM v2_turns WHERE session_id = ? AND status = 'pending_receipt' ORDER BY turn_index ASC", (session_id,)).fetchall()
            return [dict(r) for r in rows]

    def peek_next_admitted_turn(self, session_id: str) -> dict[str, Any] | None:
        """Return the oldest admitted-but-never-dispatched turn for ``session_id``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT turn_index, prompt, dedup_key, created_at FROM v2_turns "
                "WHERE session_id = ? AND status = 'admitted' ORDER BY turn_index ASC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "turn_index": int(row["turn_index"]),
                "prompt": str(row["prompt"]),
                "dedup_key": str(row["dedup_key"]) if row["dedup_key"] is not None else None,
                "created_at": float(row["created_at"]),
            }

    def list_turns_by_status(self, session_id: str, status: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT turn_index, prompt, dedup_key, status, created_at FROM v2_turns "
                "WHERE session_id = ? AND status = ? ORDER BY turn_index ASC",
                (session_id, status),
            ).fetchall()
            return [
                {
                    "turn_index": int(r["turn_index"]),
                    "prompt": str(r["prompt"]),
                    "dedup_key": str(r["dedup_key"]) if r["dedup_key"] is not None else None,
                    "status": str(r["status"]),
                    "created_at": float(r["created_at"]),
                }
                for r in rows
            ]

    def enqueue_pending_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        caller_id: str | None = None,
        dedup_key: str | None = None,
    ) -> tuple[int, int]:
        """Durably enqueue a busy follow-up prompt; returns ``(queue_id, 1-based position)``."""
        now = time.time()
        p_hash = canonical_payload_hash({"prompt": prompt})
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if dedup_key is not None:
                    existing = self._conn.execute(
                        "SELECT id, payload_hash FROM v2_pending_prompts "
                        "WHERE session_id = ? AND dedup_key = ?",
                        (session_id, dedup_key),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["payload_hash"] or "") != p_hash:
                            raise OperationConflictError(
                                scope=f"session:{session_id}",
                                dedup_key=dedup_key,
                                existing_kind="queue_prompt",
                                requested_kind="queue_prompt",
                            )
                        qid = int(existing["id"])
                        pos_row = self._conn.execute(
                            "SELECT COUNT(*) AS pos FROM v2_pending_prompts "
                            "WHERE session_id = ? AND id <= ?",
                            (session_id, qid),
                        ).fetchone()
                        self._conn.execute("COMMIT")
                        return qid, int(pos_row["pos"]) if pos_row is not None else 1
                cur = self._conn.execute(
                    "INSERT INTO v2_pending_prompts "
                    "(session_id, caller_id, prompt, dedup_key, payload_hash, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (session_id, caller_id, prompt, dedup_key, p_hash, now),
                )
                qid = int(cur.lastrowid or 0)
                pos_row = self._conn.execute(
                    "SELECT COUNT(*) AS pos FROM v2_pending_prompts "
                    "WHERE session_id = ? AND id <= ?",
                    (session_id, qid),
                ).fetchone()
                self._conn.execute("COMMIT")
                return qid, int(pos_row["pos"]) if pos_row is not None else 1
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_pending_prompts(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, session_id, caller_id, prompt, created_at FROM v2_pending_prompts "
                "WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "caller_id": str(r["caller_id"]) if r["caller_id"] is not None else None,
                    "prompt": str(r["prompt"]),
                    "created_at": float(r["created_at"]),
                }
                for r in rows
            ]

    def count_pending_prompts(self, session_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM v2_pending_prompts WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def peek_next_pending_prompt(self, session_id: str) -> dict[str, Any] | None:
        """Read the oldest queued prompt without deleting it."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, session_id, caller_id, prompt, dedup_key, created_at "
                "FROM v2_pending_prompts WHERE session_id = ? ORDER BY id ASC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "id": int(row["id"]),
                "session_id": str(row["session_id"]),
                "caller_id": str(row["caller_id"]) if row["caller_id"] is not None else None,
                "prompt": str(row["prompt"]),
                "dedup_key": str(row["dedup_key"]) if row["dedup_key"] is not None else None,
                "created_at": float(row["created_at"]),
            }

    def commit_pending_prompt_as_turn(
        self,
        session_id: str,
        queue_id: int,
        *,
        prompt: str,
        dedup_key: str | None = None,
        payload_hash: str | None = None,
    ) -> tuple[int, bool] | None:
        """Atomically transfer a queued row into ``v2_turns`` and remove it from the queue.

        Returns ``None`` if the queued row was already removed/cleared concurrently;
        otherwise returns ``(turn_index, is_new)``.
        """
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                queued_row = self._conn.execute(
                    "SELECT id FROM v2_pending_prompts WHERE session_id = ? AND id = ?",
                    (session_id, int(queue_id)),
                ).fetchone()
                if queued_row is None:
                    self._conn.execute("COMMIT")
                    return None
                if dedup_key is not None:
                    existing = self._conn.execute(
                        "SELECT payload_hash, turn_index FROM v2_turn_keys "
                        "WHERE session_id = ? AND dedup_key = ?",
                        (session_id, dedup_key),
                    ).fetchone()
                    if existing is not None:
                        if payload_hash is not None and str(existing["payload_hash"]) != payload_hash:
                            raise OperationConflictError(
                                scope=f"session:{session_id}",
                                dedup_key=dedup_key,
                                existing_kind="submit",
                                requested_kind="submit",
                            )
                        self._conn.execute(
                            "DELETE FROM v2_pending_prompts WHERE session_id = ? AND id = ?",
                            (session_id, int(queue_id)),
                        )
                        self._conn.execute("COMMIT")
                        return int(existing["turn_index"]), False
                row = self._conn.execute(
                    "SELECT turn_count FROM v2_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Session {session_id} not found")
                turn_index = int(row["turn_count"] or 0)
                self._conn.execute(
                    "UPDATE v2_sessions SET turn_count = ?, updated_at = ? WHERE session_id = ?",
                    (turn_index + 1, now, session_id),
                )
                self._conn.execute(
                    "INSERT INTO v2_turns (session_id, turn_index, prompt, dedup_key, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (session_id, turn_index, prompt, dedup_key, now),
                )
                if dedup_key is not None:
                    self._conn.execute(
                        "INSERT INTO v2_turn_keys "
                        "(session_id, dedup_key, payload_hash, turn_index, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (session_id, dedup_key, payload_hash or "", turn_index, now),
                    )
                self._conn.execute(
                    "DELETE FROM v2_pending_prompts WHERE session_id = ? AND id = ?",
                    (session_id, int(queue_id)),
                )
                self._conn.execute("COMMIT")
                return turn_index, True
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def remove_pending_prompt(self, session_id: str, queue_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM v2_pending_prompts WHERE session_id = ? AND id = ?",
                (session_id, int(queue_id)),
            )
            return cur.rowcount > 0

    def clear_pending_prompts(self, session_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM v2_pending_prompts WHERE session_id = ?",
                (session_id,),
            )
            return int(cur.rowcount)

    def _row_to_record(self, row: sqlite3.Row) -> CoreV2SessionRecord:
        meta, exact_end_phase = decode_metadata(str(row["metadata_json"] or "{}"))
        try:
            state = SessionState(str(row["state"]))
        except ValueError:
            state = SessionState.DISCONNECTED
        return CoreV2SessionRecord(
            session_id=str(row["session_id"]),
            venue_id=str(row["venue_id"]),
            launch_id=str(row["launch_id"]) if row["launch_id"] is not None else None,
            secret_hex=str(row["secret_hex"]),
            acp_session_id=(
                str(row["acp_session_id"]) if row["acp_session_id"] is not None else None
            ),
            cwd=str(row["cwd"]),
            last_acked=int(row["last_acked"] or 0),
            state=state,
            metadata=meta,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            turn_count=int(row["turn_count"] or 0),
            background_recovery_enabled=bool(row["background_recovery_enabled"]),
            exact_end_phase=exact_end_phase,
        )

    def upsert(
        self,
        *,
        session_id: str,
        venue_id: str,
        secret_hex: str,
        cwd: str,
        state: SessionState = SessionState.DISCONNECTED,
        launch_id: str | None = None,
        acp_session_id: str | None = None,
        last_acked: int = 0,
        metadata: Mapping[str, Any] | None = None,
        background_recovery_enabled: bool = True,
    ) -> CoreV2SessionRecord:
        now = time.time()
        meta_json = json.dumps(dict(metadata or {}), sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO v2_sessions (
                    session_id, venue_id, launch_id, secret_hex, acp_session_id,
                    cwd, last_acked, state, metadata_json, turn_count,
                    background_recovery_enabled, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    venue_id=excluded.venue_id,
                    launch_id=COALESCE(excluded.launch_id, v2_sessions.launch_id),
                    acp_session_id=COALESCE(excluded.acp_session_id, v2_sessions.acp_session_id),
                    cwd=excluded.cwd,
                    last_acked=MAX(v2_sessions.last_acked, excluded.last_acked),
                    state=excluded.state,
                    metadata_json=excluded.metadata_json,
                    background_recovery_enabled=excluded.background_recovery_enabled,
                    updated_at=excluded.updated_at
                """,
                (
                    session_id,
                    venue_id,
                    launch_id,
                    secret_hex,
                    acp_session_id,
                    cwd,
                    int(last_acked),
                    state.value,
                    meta_json,
                    1 if background_recovery_enabled else 0,
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM v2_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"v2_sessions upsert failed for {session_id!r}")
            return self._row_to_record(row)

    def update_acp_session_id(self, session_id: str, acp_session_id: str) -> None:
        """Persist the ACP conversation ID immediately once ``new_session()`` succeeds."""
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE v2_sessions SET acp_session_id = ?, updated_at = ? WHERE session_id = ?",
                (acp_session_id, now, session_id),
            )

    def get_by_acp_session_id(self, acp_session_id: str) -> CoreV2SessionRecord | None:
        """Look up a ``core_v2`` session by its native ACP conversation ID."""
        if not acp_session_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM v2_sessions WHERE acp_session_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (acp_session_id,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def merge_metadata(self, session_id: str, patch: Mapping[str, Any]) -> None:
        """Atomically merge key/value entries into a session's durable ``metadata_json``."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT metadata_json FROM v2_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return
                raw = str(row["metadata_json"] or "{}")
                if decode_metadata(raw)[1] == "unqualified":
                    raise ValueError("Cannot change unqualified retirement metadata")
                meta = json.loads(raw)
                meta.update(patch)
                self._conn.execute(
                    "UPDATE v2_sessions SET metadata_json = ?, updated_at = ? WHERE session_id = ?",
                    (json.dumps(meta, sort_keys=True, separators=(",", ":")), now, session_id),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def update_runtime(
        self,
        session_id: str,
        *,
        state: SessionState,
        launch_id: str | None,
        last_acked: int,
        acp_session_id: str | None = None,
        background_recovery_enabled: bool | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            if background_recovery_enabled is None:
                self._conn.execute(
                    """
                    UPDATE v2_sessions
                    SET state = ?,
                        launch_id = ?,
                        last_acked = ?,
                        acp_session_id = COALESCE(?, acp_session_id),
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (state.value, launch_id, int(last_acked), acp_session_id, now, session_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE v2_sessions
                    SET state = ?,
                        launch_id = ?,
                        last_acked = ?,
                        acp_session_id = COALESCE(?, acp_session_id),
                        background_recovery_enabled = ?,
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        state.value,
                        launch_id,
                        int(last_acked),
                        acp_session_id,
                        1 if background_recovery_enabled else 0,
                        now,
                        session_id,
                    ),
                )

    def get(self, session_id: str) -> CoreV2SessionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM v2_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_all(self) -> list[CoreV2SessionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM v2_sessions ORDER BY created_at DESC"
            ).fetchall()
            return [self._row_to_record(row) for row in rows]
