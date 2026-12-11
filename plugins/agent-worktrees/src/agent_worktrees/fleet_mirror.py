"""DB-first read-only fleet mirror store for replicated peer environment rosters.

Each execution environment keeps write authority strictly in its own local
``worktrees-current.sqlite3`` projection. This sibling SQLite store holds
read-only replicated snapshots and deltas from remote peer environments, keyed
by ``(origin_env_id, project, worktree_id)``, so local consumers read warm
multi-environment state in O(rows) without per-consumer SSH connections.

Feed ingestion enforces the negotiated ``worktrees_feed`` contract version 1
baseline (complete declared row counts, unique identities, matching frame
projection metadata) and fences every mutation against elected monitor writer
ownership during overlapping handover.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from . import config as cfg
from .worktrees_projection import _decode_row, _encode_row, _identity
from .worktrees_projection_index import ProjectionError

SCHEMA_VERSION = 1
SUPPORTED_FEED_CONTRACT_VERSION = 1
MAX_ORIGIN_ENV_BYTES = 128
MAX_STAGE_ID_BYTES = 128
MAX_ERROR_BYTES = 512
MAX_PEERS = 64
MAX_ROWS_PER_PEER = 512
MAX_STAGES = 16
CONN_STATES = frozenset({"live", "stale", "disconnected"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fleet_mirror_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    schema_version INTEGER NOT NULL,
    mirror_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_mirror_owner (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    generation TEXT NOT NULL,
    writer_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_mirror_peer (
    origin_env_id TEXT NOT NULL,
    project TEXT NOT NULL,
    origin_generation TEXT NOT NULL,
    origin_revision INTEGER NOT NULL,
    conn_state TEXT NOT NULL,
    observed_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    last_error TEXT,
    row_count INTEGER NOT NULL,
    PRIMARY KEY (origin_env_id, project)
);
CREATE TABLE IF NOT EXISTS fleet_mirror_row (
    origin_env_id TEXT NOT NULL,
    project TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (origin_env_id, project, worktree_id)
);
CREATE TABLE IF NOT EXISTS fleet_mirror_stage (
    stage_id TEXT PRIMARY KEY,
    origin_env_id TEXT NOT NULL,
    project TEXT NOT NULL,
    origin_generation TEXT NOT NULL,
    origin_revision INTEGER NOT NULL,
    observed_at REAL NOT NULL,
    expected_count INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_mirror_stage_row (
    stage_id TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (stage_id, worktree_id)
);
"""


class FleetMirrorError(ValueError):
    """Validation or contract error for fleet mirror operations."""

    def __init__(self, message: str, *, code: str = "invalid-request") -> None:
        super().__init__(message)
        self.code = code


class MirrorResyncRequired(FleetMirrorError):
    """Delta cursor/generation did not match persisted peer state; resync with a snapshot."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="resync-required")


class MirrorOwnershipSuperseded(FleetMirrorError):
    """Another elected resident now owns this fleet mirror database."""

    def __init__(self, message: str = "fleet mirror ownership superseded") -> None:
        super().__init__(message, code="superseded")


def validate_origin_env_id(value: object) -> str:
    """Validate a peer execution-environment identifier."""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > MAX_ORIGIN_ENV_BYTES
        or value in {".", ".."}
        or any(bad in value for bad in ("/", "\\", "\x00"))
        or any(ch.isspace() for ch in value)
    ):
        raise FleetMirrorError("invalid origin_env_id")
    return value


def validate_stage_id(value: object) -> str:
    """Validate a chunked snapshot staging identifier."""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > MAX_STAGE_ID_BYTES
        or any(ch.isspace() for ch in value)
        or "\x00" in value
    ):
        raise FleetMirrorError("invalid stage_id")
    return value


def validate_project(value: object) -> str:
    """Validate a project slug against agent-worktrees rules."""
    try:
        project = _identity(value, name="project")
    except ProjectionError as exc:
        raise FleetMirrorError(str(exc)) from exc
    if cfg._PROJECT_NAME_RE.fullmatch(project) is None:
        raise FleetMirrorError("invalid project")
    return project


def _validate_generation(value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8")) > 256 or "\x00" in value:
        raise FleetMirrorError("invalid origin generation")
    if not allow_empty and not value:
        raise FleetMirrorError("origin generation must be non-empty")
    return value


def _validate_revision(value: object) -> int:
    if type(value) is not int or value < 0 or value >= 2**63:
        raise FleetMirrorError("invalid origin revision")
    return value


def _validate_count(value: object, *, name: str) -> int:
    if type(value) is not int or value < 0 or value > MAX_ROWS_PER_PEER:
        raise FleetMirrorError(f"invalid {name}")
    return value


def _validate_timestamp(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FleetMirrorError(f"invalid {name}")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise FleetMirrorError(f"invalid {name}")
    return result


def _validate_conn_state(value: object) -> str:
    if not isinstance(value, str) or value not in CONN_STATES:
        raise FleetMirrorError(f"invalid conn_state: must be one of {sorted(CONN_STATES)}")
    return value


def _validate_error(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise FleetMirrorError("invalid error message")
    encoded = value.encode("utf-8")
    if len(encoded) > MAX_ERROR_BYTES:
        return encoded[:MAX_ERROR_BYTES].decode("utf-8", errors="ignore")
    return value


def _encode_checked_row(row: object) -> tuple[str, str]:
    if not isinstance(row, dict):
        raise FleetMirrorError("worktree row must be an object")
    try:
        return _encode_row(row)
    except ProjectionError as exc:
        raise FleetMirrorError(str(exc)) from exc


def _projection_tuple(frame: Mapping[str, Any], *, label: str) -> tuple[str, int, float]:
    proj = frame.get("projection")
    if not isinstance(proj, Mapping):
        raise FleetMirrorError(f"{label} missing projection metadata")
    return (
        _validate_generation(proj.get("generation")),
        _validate_revision(proj.get("revision")),
        _validate_timestamp(proj.get("observed_at"), name="observed_at"),
    )


class FleetMirrorStore:
    """Thread-safe, ownership-fenced SQLite mirror of peer environment rosters."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        now: Callable[[], float] = time.time,
        on_change: Callable[[int], None] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._now = now
        self._on_change = on_change
        self._lock = threading.RLock()
        self._initialized = False
        self._writer_id: str | None = None
        self._generation: str | None = None
        self._authority_check: Callable[[], bool] | None = None

    def set_change_listener(self, callback: Callable[[int], None] | None) -> None:
        """Register or replace the post-commit change notification callback."""
        with self._lock:
            self._on_change = callback

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if not self._initialized:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO fleet_mirror_meta (singleton, schema_version, mirror_seq) "
                "VALUES (1, ?, 0)",
                (SCHEMA_VERSION,),
            )
            self._initialized = True
        return conn

    def activate(
        self,
        *,
        generation: str,
        authority_check: Callable[[], bool] | None = None,
    ) -> str:
        """Claim elected writer ownership for this resident monitor instance."""
        clean_gen = _validate_generation(generation)
        if authority_check is not None and not authority_check():
            raise MirrorOwnershipSuperseded("caller is not the elected monitor resident")
        writer_id = uuid.uuid4().hex
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if authority_check is not None and not authority_check():
                        raise MirrorOwnershipSuperseded("caller lost election before claiming mirror ownership")
                    conn.execute(
                        "INSERT INTO fleet_mirror_owner (singleton, generation, writer_id) "
                        "VALUES (1, ?, ?) "
                        "ON CONFLICT(singleton) DO UPDATE SET "
                        "generation = excluded.generation, writer_id = excluded.writer_id",
                        (clean_gen, writer_id),
                    )
                    conn.execute("DELETE FROM fleet_mirror_stage_row")
                    conn.execute("DELETE FROM fleet_mirror_stage")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            self._generation = clean_gen
            self._writer_id = writer_id
            self._authority_check = authority_check
        return writer_id

    def _assert_writer_authority(self, conn: sqlite3.Connection) -> None:
        if self._authority_check is not None and not self._authority_check():
            raise MirrorOwnershipSuperseded("resident is no longer the elected monitor")
        row = conn.execute(
            "SELECT generation, writer_id FROM fleet_mirror_owner WHERE singleton = 1"
        ).fetchone()
        if self._writer_id is not None:
            if row is None or str(row[1]) != self._writer_id or str(row[0]) != self._generation:
                raise MirrorOwnershipSuperseded("fleet mirror writer superseded by newer resident")
        elif row is not None:
            raise MirrorOwnershipSuperseded("fleet mirror is owned by an elected resident")

    def _bump_seq(self, conn: sqlite3.Connection) -> int:
        conn.execute("UPDATE fleet_mirror_meta SET mirror_seq = mirror_seq + 1 WHERE singleton = 1")
        row = conn.execute("SELECT mirror_seq FROM fleet_mirror_meta WHERE singleton = 1").fetchone()
        return int(row[0]) if row is not None else 0

    def _enforce_peer_capacity(self, conn: sqlite3.Connection, origin_env_id: str, project: str) -> None:
        exists = conn.execute(
            "SELECT 1 FROM fleet_mirror_peer WHERE origin_env_id = ? AND project = ?",
            (origin_env_id, project),
        ).fetchone()
        if exists is not None:
            return
        count_row = conn.execute("SELECT COUNT(*) FROM fleet_mirror_peer").fetchone()
        if count_row is not None and int(count_row[0]) >= MAX_PEERS:
            raise FleetMirrorError("fleet mirror peer limit reached", code="capacity-exceeded")

    def _notify(self, seq: int) -> None:
        cb = self._on_change
        if cb is not None:
            cb(seq)

    def current_seq(self) -> int:
        """Return the current monotonic mirror sequence number."""
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT mirror_seq FROM fleet_mirror_meta WHERE singleton = 1"
                ).fetchone()
                return int(row[0]) if row is not None else 0

    def cursor(self, origin_env_id: str, project: str) -> dict[str, Any] | None:
        """Return persisted cursor metadata for one ``(origin_env_id, project)`` peer."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        with self._lock:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT origin_generation, origin_revision, conn_state, observed_at, "
                    "last_seen_at, last_error, row_count "
                    "FROM fleet_mirror_peer WHERE origin_env_id = ? AND project = ?",
                    (origin_env_id, project),
                ).fetchone()
                if row is None:
                    return None
                return {
                    "origin_env_id": origin_env_id,
                    "project": project,
                    "origin_generation": str(row[0]),
                    "origin_revision": int(row[1]),
                    "conn_state": str(row[2]),
                    "observed_at": float(row[3]),
                    "last_seen_at": float(row[4]),
                    "last_error": row[5],
                    "row_count": int(row[6]),
                }

    def apply_snapshot(
        self,
        origin_env_id: str,
        project: str,
        *,
        generation: str,
        revision: int,
        observed_at: float,
        rows: Iterable[dict[str, Any]],
        expected_count: int | None = None,
    ) -> int:
        """Atomically replace one peer environment's mirrored project roster."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        generation = _validate_generation(generation)
        revision = _validate_revision(revision)
        observed_at = _validate_timestamp(observed_at, name="observed_at")
        checked_expected = (
            None if expected_count is None else _validate_count(expected_count, name="expected_count")
        )
        encoded_rows: dict[str, str] = {}
        for item in rows:
            wid, payload = _encode_checked_row(item)
            if wid in encoded_rows:
                raise FleetMirrorError(f"duplicate worktree id in snapshot: {wid}")
            if len(encoded_rows) >= MAX_ROWS_PER_PEER:
                raise FleetMirrorError("peer row count exceeds bound", code="capacity-exceeded")
            encoded_rows[wid] = payload
        if checked_expected is not None and len(encoded_rows) != checked_expected:
            raise FleetMirrorError(
                f"incomplete snapshot: expected {checked_expected} rows, received {len(encoded_rows)}"
            )
        seen_at = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    conn.execute(
                        "DELETE FROM fleet_mirror_row WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    )
                    if encoded_rows:
                        conn.executemany(
                            "INSERT INTO fleet_mirror_row "
                            "(origin_env_id, project, worktree_id, payload) VALUES (?, ?, ?, ?)",
                            [(origin_env_id, project, wid, payload) for wid, payload in encoded_rows.items()],
                        )
                    conn.execute(
                        "INSERT INTO fleet_mirror_peer "
                        "(origin_env_id, project, origin_generation, origin_revision, conn_state, "
                        "observed_at, last_seen_at, last_error, row_count) "
                        "VALUES (?, ?, ?, ?, 'live', ?, ?, NULL, ?) "
                        "ON CONFLICT(origin_env_id, project) DO UPDATE SET "
                        "origin_generation = excluded.origin_generation, "
                        "origin_revision = excluded.origin_revision, "
                        "conn_state = 'live', "
                        "observed_at = excluded.observed_at, "
                        "last_seen_at = excluded.last_seen_at, "
                        "last_error = NULL, "
                        "row_count = excluded.row_count",
                        (origin_env_id, project, generation, revision, observed_at, seen_at, len(encoded_rows)),
                    )
                    seq = self._bump_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self._notify(seq)
        return seq

    def stage_snapshot_begin(
        self,
        stage_id: str,
        origin_env_id: str,
        project: str,
        *,
        generation: str,
        revision: int,
        observed_at: float,
        expected_count: int,
    ) -> None:
        """Start a bounded multi-chunk snapshot staging transaction for large rosters."""
        stage_id = validate_stage_id(stage_id)
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        generation = _validate_generation(generation)
        revision = _validate_revision(revision)
        observed_at = _validate_timestamp(observed_at, name="observed_at")
        expected_count = _validate_count(expected_count, name="expected_count")
        now_ts = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    existing = conn.execute(
                        "SELECT 1 FROM fleet_mirror_stage WHERE stage_id = ?", (stage_id,)
                    ).fetchone()
                    if existing is None:
                        cnt = conn.execute("SELECT COUNT(*) FROM fleet_mirror_stage").fetchone()
                        if cnt is not None and int(cnt[0]) >= MAX_STAGES:
                            raise FleetMirrorError("snapshot staging limit reached", code="capacity-exceeded")
                    conn.execute("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", (stage_id,))
                    conn.execute(
                        "INSERT INTO fleet_mirror_stage "
                        "(stage_id, origin_env_id, project, origin_generation, origin_revision, "
                        "observed_at, expected_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(stage_id) DO UPDATE SET "
                        "origin_env_id = excluded.origin_env_id, project = excluded.project, "
                        "origin_generation = excluded.origin_generation, "
                        "origin_revision = excluded.origin_revision, "
                        "observed_at = excluded.observed_at, "
                        "expected_count = excluded.expected_count, "
                        "created_at = excluded.created_at",
                        (stage_id, origin_env_id, project, generation, revision, observed_at, expected_count, now_ts),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def stage_snapshot_chunk(self, stage_id: str, rows: Iterable[dict[str, Any]]) -> int:
        """Append one bounded batch of rows to an active snapshot stage."""
        stage_id = validate_stage_id(stage_id)
        encoded_rows: dict[str, str] = {}
        for item in rows:
            wid, payload = _encode_checked_row(item)
            if wid in encoded_rows:
                raise FleetMirrorError(f"duplicate worktree id in snapshot chunk: {wid}")
            encoded_rows[wid] = payload
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    stage = conn.execute(
                        "SELECT expected_count FROM fleet_mirror_stage WHERE stage_id = ?",
                        (stage_id,),
                    ).fetchone()
                    if stage is None:
                        raise FleetMirrorError("unknown snapshot stage_id")
                    expected = int(stage[0])
                    if encoded_rows:
                        existing_ids = {
                            str(r[0])
                            for r in conn.execute(
                                "SELECT worktree_id FROM fleet_mirror_stage_row WHERE stage_id = ?",
                                (stage_id,),
                            ).fetchall()
                        }
                        overlap = existing_ids.intersection(encoded_rows)
                        if overlap:
                            raise FleetMirrorError(
                                f"duplicate worktree id across snapshot chunks: {sorted(overlap)[0]}"
                            )
                        if len(existing_ids) + len(encoded_rows) > min(expected, MAX_ROWS_PER_PEER):
                            raise FleetMirrorError("staged row count exceeds declared expected_count")
                        conn.executemany(
                            "INSERT INTO fleet_mirror_stage_row (stage_id, worktree_id, payload) "
                            "VALUES (?, ?, ?)",
                            [(stage_id, wid, payload) for wid, payload in encoded_rows.items()],
                        )
                    count_row = conn.execute(
                        "SELECT COUNT(*) FROM fleet_mirror_stage_row WHERE stage_id = ?",
                        (stage_id,),
                    ).fetchone()
                    staged_count = int(count_row[0]) if count_row is not None else 0
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        return staged_count

    def stage_snapshot_commit(self, stage_id: str) -> int:
        """Atomically promote a complete staged snapshot into the live mirror tables."""
        stage_id = validate_stage_id(stage_id)
        seen_at = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    stage = conn.execute(
                        "SELECT origin_env_id, project, origin_generation, origin_revision, "
                        "observed_at, expected_count FROM fleet_mirror_stage WHERE stage_id = ?",
                        (stage_id,),
                    ).fetchone()
                    if stage is None:
                        raise FleetMirrorError("unknown snapshot stage_id")
                    origin_env_id, project, generation, revision, observed_at, expected_count = (
                        str(stage[0]), str(stage[1]), str(stage[2]), int(stage[3]), float(stage[4]), int(stage[5]),
                    )
                    staged = conn.execute(
                        "SELECT worktree_id, payload FROM fleet_mirror_stage_row WHERE stage_id = ?",
                        (stage_id,),
                    ).fetchall()
                    if len(staged) != expected_count:
                        raise FleetMirrorError(
                            f"incomplete staged snapshot: expected {expected_count} rows, staged {len(staged)}"
                        )
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    conn.execute(
                        "DELETE FROM fleet_mirror_row WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    )
                    if staged:
                        conn.executemany(
                            "INSERT INTO fleet_mirror_row "
                            "(origin_env_id, project, worktree_id, payload) VALUES (?, ?, ?, ?)",
                            [(origin_env_id, project, str(wid), str(payload)) for wid, payload in staged],
                        )
                    conn.execute(
                        "INSERT INTO fleet_mirror_peer "
                        "(origin_env_id, project, origin_generation, origin_revision, conn_state, "
                        "observed_at, last_seen_at, last_error, row_count) "
                        "VALUES (?, ?, ?, ?, 'live', ?, ?, NULL, ?) "
                        "ON CONFLICT(origin_env_id, project) DO UPDATE SET "
                        "origin_generation = excluded.origin_generation, "
                        "origin_revision = excluded.origin_revision, "
                        "conn_state = 'live', "
                        "observed_at = excluded.observed_at, "
                        "last_seen_at = excluded.last_seen_at, "
                        "last_error = NULL, "
                        "row_count = excluded.row_count",
                        (origin_env_id, project, generation, revision, observed_at, seen_at, len(staged)),
                    )
                    conn.execute("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", (stage_id,))
                    conn.execute("DELETE FROM fleet_mirror_stage WHERE stage_id = ?", (stage_id,))
                    seq = self._bump_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self._notify(seq)
        return seq

    def apply_delta(
        self,
        origin_env_id: str,
        project: str,
        *,
        generation: str,
        base_revision: int,
        revision: int,
        observed_at: float,
        upserts: Iterable[dict[str, Any]] = (),
        deletes: Iterable[str] = (),
        expected_count: int | None = None,
        expected_ids: set[str] | None = None,
    ) -> int:
        """Apply a cursor-checked incremental delta to one peer's mirrored roster."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        generation = _validate_generation(generation)
        base_revision = _validate_revision(base_revision)
        revision = _validate_revision(revision)
        if revision < base_revision:
            raise FleetMirrorError("delta revision must be >= base_revision")
        observed_at = _validate_timestamp(observed_at, name="observed_at")
        checked_expected = (
            None if expected_count is None else _validate_count(expected_count, name="expected_count")
        )
        encoded_upserts: dict[str, str] = {}
        for item in upserts:
            wid, payload = _encode_checked_row(item)
            if wid in encoded_upserts:
                raise FleetMirrorError(f"duplicate worktree id in delta upserts: {wid}")
            encoded_upserts[wid] = payload
        delete_ids: set[str] = set()
        for raw_id in deletes:
            try:
                wid = _identity(raw_id, name="worktree id")
            except ProjectionError as exc:
                raise FleetMirrorError(str(exc)) from exc
            if wid in delete_ids:
                raise FleetMirrorError(f"duplicate worktree id in delta deletes: {wid}")
            if wid in encoded_upserts:
                raise FleetMirrorError(f"worktree id present in both delta upserts and deletes: {wid}")
            delete_ids.add(wid)
        seen_at = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    peer = conn.execute(
                        "SELECT origin_generation, origin_revision FROM fleet_mirror_peer "
                        "WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    ).fetchone()
                    if peer is None:
                        raise MirrorResyncRequired("no baseline snapshot for peer; snapshot required")
                    cur_gen, cur_rev = str(peer[0]), int(peer[1])
                    if cur_gen != generation or cur_rev != base_revision:
                        raise MirrorResyncRequired(
                            f"cursor mismatch (stored={cur_gen}@{cur_rev}, delta_base={generation}@{base_revision})"
                        )
                    if delete_ids:
                        conn.executemany(
                            "DELETE FROM fleet_mirror_row "
                            "WHERE origin_env_id = ? AND project = ? AND worktree_id = ?",
                            [(origin_env_id, project, wid) for wid in delete_ids],
                        )
                    if encoded_upserts:
                        conn.executemany(
                            "INSERT INTO fleet_mirror_row "
                            "(origin_env_id, project, worktree_id, payload) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(origin_env_id, project, worktree_id) DO UPDATE SET "
                            "payload = excluded.payload",
                            [(origin_env_id, project, wid, payload) for wid, payload in encoded_upserts.items()],
                        )
                    final_ids = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT worktree_id FROM fleet_mirror_row "
                            "WHERE origin_env_id = ? AND project = ?",
                            (origin_env_id, project),
                        ).fetchall()
                    }
                    row_count = len(final_ids)
                    if row_count > MAX_ROWS_PER_PEER:
                        raise FleetMirrorError("peer row count exceeds bound", code="capacity-exceeded")
                    if checked_expected is not None and row_count != checked_expected:
                        raise FleetMirrorError(
                            f"incomplete delta: expected {checked_expected} rows, resulting count is {row_count}"
                        )
                    if expected_ids is not None and final_ids != expected_ids:
                        raise FleetMirrorError("delta resulting row identities do not match declared order")
                    conn.execute(
                        "UPDATE fleet_mirror_peer SET origin_revision = ?, conn_state = 'live', "
                        "observed_at = ?, last_seen_at = ?, last_error = NULL, row_count = ? "
                        "WHERE origin_env_id = ? AND project = ?",
                        (revision, observed_at, seen_at, row_count, origin_env_id, project),
                    )
                    seq = self._bump_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self._notify(seq)
        return seq

    def apply_feed_transaction(
        self,
        origin_env_id: str,
        project: str,
        frames: Iterable[Mapping[str, Any]],
    ) -> int:
        """Ingest one complete negotiated-v1 ``worktrees_feed`` transaction."""
        frame_list = list(frames)
        if len(frame_list) < 2:
            raise FleetMirrorError("feed transaction requires at least header and commit frames")
        head_frame = frame_list[0]
        tail_frame = frame_list[-1]
        if not isinstance(head_frame, Mapping) or not isinstance(tail_frame, Mapping):
            raise FleetMirrorError("feed transaction frames must be objects")
        contract_version = head_frame.get("contract_version", SUPPORTED_FEED_CONTRACT_VERSION)
        if type(contract_version) is not int or contract_version != SUPPORTED_FEED_CONTRACT_VERSION:
            raise FleetMirrorError(
                f"fleet mirror requires negotiated v{SUPPORTED_FEED_CONTRACT_VERSION} feed contract",
                code="unsupported-contract",
            )
        kind = head_frame.get("type")
        if kind not in {"begin", "update"}:
            raise FleetMirrorError("feed transaction must start with 'begin' or 'update'")
        expected_end = "done" if kind == "begin" else "commit"
        if tail_frame.get("type") != expected_end:
            raise FleetMirrorError(f"feed transaction must end with '{expected_end}'")
        head_proj = _projection_tuple(head_frame, label="feed header")
        tail_proj = _projection_tuple(tail_frame, label="feed tail")
        if tail_proj != head_proj:
            raise FleetMirrorError("feed tail projection does not match header")
        generation, revision, observed_at = head_proj
        if head_frame.get("cursor") != revision or tail_frame.get("cursor") != revision:
            raise FleetMirrorError("feed transaction cursor mismatch")
        if "selected_count" not in head_frame:
            raise FleetMirrorError("feed transaction header missing selected_count")
        selected_count = _validate_count(head_frame["selected_count"], name="selected_count")

        upserts: list[dict[str, Any]] = []
        deletes: list[str] = []
        order_ids: list[str] = []
        seen_order_ids: set[str] = set()
        saw_order = False
        for body in frame_list[1:-1]:
            if not isinstance(body, Mapping):
                raise FleetMirrorError("feed body frame must be an object")
            if _projection_tuple(body, label="feed body") != head_proj:
                raise FleetMirrorError("feed body projection does not match header")
            body_type = body.get("type")
            if body_type == "worktree":
                wt = body.get("wt")
                if not isinstance(wt, dict):
                    raise FleetMirrorError("worktree frame missing 'wt' object")
                upserts.append(wt)
            elif body_type == "delete":
                wid = body.get("id")
                if not isinstance(wid, str):
                    raise FleetMirrorError("delete frame missing 'id'")
                deletes.append(wid)
            elif body_type == "order":
                saw_order = True
                raw_ids = body.get("ids")
                if not isinstance(raw_ids, list):
                    raise FleetMirrorError("order frame missing 'ids' list")
                for raw_id in raw_ids:
                    try:
                        cid = _identity(raw_id, name="order id")
                    except ProjectionError as exc:
                        raise FleetMirrorError(str(exc)) from exc
                    if cid in seen_order_ids:
                        raise FleetMirrorError(f"duplicate id in order frames: {cid}")
                    seen_order_ids.add(cid)
                    order_ids.append(cid)
            else:
                raise FleetMirrorError(f"unexpected frame inside v1 feed transaction: {body_type!r}")
        if saw_order and len(order_ids) != selected_count:
            raise FleetMirrorError(
                f"order frames declare {len(order_ids)} ids, expected selected_count={selected_count}"
            )
        if kind == "begin":
            if deletes:
                raise FleetMirrorError("snapshot ('begin') transaction cannot contain delete frames")
            return self.apply_snapshot(
                origin_env_id,
                project,
                generation=generation,
                revision=revision,
                observed_at=observed_at,
                rows=upserts,
                expected_count=selected_count,
            )
        base_cursor = head_frame.get("base_cursor")
        if type(base_cursor) is not int:
            raise FleetMirrorError("update transaction missing integer base_cursor")
        return self.apply_delta(
            origin_env_id,
            project,
            generation=generation,
            base_revision=base_cursor,
            revision=revision,
            observed_at=observed_at,
            upserts=upserts,
            deletes=deletes,
            expected_count=selected_count,
            expected_ids=seen_order_ids if saw_order else None,
        )

    def set_connection_state(
        self,
        origin_env_id: str,
        project: str,
        conn_state: str,
        *,
        error: str | None = None,
    ) -> int:
        """Update peer liveness state without discarding retained last-good rows."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        conn_state = _validate_conn_state(conn_state)
        clean_error = _validate_error(error)
        now_ts = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    existing = conn.execute(
                        "SELECT 1 FROM fleet_mirror_peer WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "INSERT INTO fleet_mirror_peer "
                            "(origin_env_id, project, origin_generation, origin_revision, conn_state, "
                            "observed_at, last_seen_at, last_error, row_count) "
                            "VALUES (?, ?, '', 0, ?, 0.0, ?, ?, 0)",
                            (origin_env_id, project, conn_state, now_ts, clean_error),
                        )
                    else:
                        conn.execute(
                            "UPDATE fleet_mirror_peer SET conn_state = ?, last_error = ?, "
                            "last_seen_at = CASE WHEN ? = 'live' THEN ? ELSE last_seen_at END "
                            "WHERE origin_env_id = ? AND project = ?",
                            (conn_state, clean_error, conn_state, now_ts, origin_env_id, project),
                        )
                    seq = self._bump_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self._notify(seq)
        return seq

    def remove_peer(self, origin_env_id: str, project: str) -> int:
        """Explicitly remove a decommissioned peer's mirrored rows and metadata."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    conn.execute(
                        "DELETE FROM fleet_mirror_row WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    )
                    conn.execute(
                        "DELETE FROM fleet_mirror_peer WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    )
                    seq = self._bump_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        self._notify(seq)
        return seq

    def read_fleet(
        self,
        *,
        project: str | None = None,
        origin_env_id: str | None = None,
    ) -> dict[str, Any]:
        """Read one consistent snapshot of the mirrored fleet state in O(rows)."""
        clean_project = None if project is None else validate_project(project)
        clean_origin = None if origin_env_id is None else validate_origin_env_id(origin_env_id)
        clauses: list[str] = []
        params: list[Any] = []
        if clean_origin is not None:
            clauses.append("origin_env_id = ?")
            params.append(clean_origin)
        if clean_project is not None:
            clauses.append("project = ?")
            params.append(clean_project)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN DEFERRED")
                try:
                    meta = conn.execute(
                        "SELECT schema_version, mirror_seq FROM fleet_mirror_meta WHERE singleton = 1"
                    ).fetchone()
                    schema_version = int(meta[0]) if meta is not None else SCHEMA_VERSION
                    mirror_seq = int(meta[1]) if meta is not None else 0
                    peer_rows = conn.execute(
                        "SELECT origin_env_id, project, origin_generation, origin_revision, "
                        "conn_state, observed_at, last_seen_at, last_error, row_count "
                        f"FROM fleet_mirror_peer{where} ORDER BY origin_env_id, project",
                        params,
                    ).fetchall()
                    wt_rows = conn.execute(
                        "SELECT origin_env_id, project, worktree_id, payload "
                        f"FROM fleet_mirror_row{where} ORDER BY origin_env_id, project, worktree_id",
                        params,
                    ).fetchall()
                finally:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
        peers = [
            {
                "origin_env_id": str(r[0]),
                "project": str(r[1]),
                "origin_generation": str(r[2]),
                "origin_revision": int(r[3]),
                "conn_state": str(r[4]),
                "observed_at": float(r[5]),
                "last_seen_at": float(r[6]),
                "last_error": r[7],
                "row_count": int(r[8]),
            }
            for r in peer_rows
        ]
        worktrees: list[dict[str, Any]] = []
        for origin, proj_name, wid, payload in wt_rows:
            try:
                decoded = _decode_row(str(wid), str(payload))
            except ProjectionError as exc:
                raise FleetMirrorError(str(exc), code="corrupt-mirror") from exc
            worktrees.append({
                "origin_env_id": str(origin),
                "project": str(proj_name),
                "wt": decoded,
            })
        return {
            "schema_version": schema_version,
            "mirror_seq": mirror_seq,
            "peers": peers,
            "worktrees": worktrees,
        }
