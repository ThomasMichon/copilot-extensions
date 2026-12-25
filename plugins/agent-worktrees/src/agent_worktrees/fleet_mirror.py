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
from . import fleet_mirror_staging as _staging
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
    reporting_context_json TEXT,
    charter_included INTEGER NOT NULL DEFAULT 0,
    selection_json TEXT,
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
    base_generation TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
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
            _staging.ensure_peer_columns(conn)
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
                    invalidated = conn.execute(
                        "UPDATE fleet_mirror_peer SET conn_state = 'stale', "
                        "last_error = COALESCE(last_error, 'monitor restarted') "
                        "WHERE conn_state = 'live'"
                    )
                    if invalidated.rowcount > 0:
                        self._bump_seq(conn)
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

    def _invalidate_peer_stages(
        self,
        conn: sqlite3.Connection,
        origin_env_id: str,
        project: str,
        *,
        keep_stage_id: str | None = None,
    ) -> None:
        if keep_stage_id is None:
            rows = conn.execute(
                "SELECT stage_id FROM fleet_mirror_stage WHERE origin_env_id = ? AND project = ?",
                (origin_env_id, project),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT stage_id FROM fleet_mirror_stage "
                "WHERE origin_env_id = ? AND project = ? AND stage_id != ?",
                (origin_env_id, project, keep_stage_id),
            ).fetchall()
        stale_ids = [(str(r[0]),) for r in rows]
        if not stale_ids:
            return
        conn.executemany("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", stale_ids)
        conn.executemany("DELETE FROM fleet_mirror_stage WHERE stage_id = ?", stale_ids)

    def _reject_stale_snapshot(
        self,
        conn: sqlite3.Connection,
        origin_env_id: str,
        project: str,
        generation: str,
        revision: int,
    ) -> None:
        existing = conn.execute(
            "SELECT origin_generation, origin_revision FROM fleet_mirror_peer "
            "WHERE origin_env_id = ? AND project = ?",
            (origin_env_id, project),
        ).fetchone()
        if existing is not None and str(existing[0]) == generation and int(existing[1]) > revision:
            raise FleetMirrorError(
                f"stale snapshot rejected (stored={generation}@{existing[1]}, incoming={generation}@{revision})",
                code="stale-snapshot",
            )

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
        conn_state: str = "live",
        error: str | None = None,
        reporting_context: Mapping[str, Any] | None = None,
        charter_included: bool = False,
        selection: Mapping[str, Any] | None = None,
    ) -> int:
        """Atomically replace one peer environment's mirrored project roster."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        generation = _validate_generation(generation)
        revision = _validate_revision(revision)
        observed_at = _validate_timestamp(observed_at, name="observed_at")
        clean_conn_state = _validate_conn_state(conn_state)
        clean_error = _validate_error(error)
        encoded_ctx = _staging.encode_reporting_context(reporting_context)
        encoded_sel = _staging.encode_selection(selection)
        if type(charter_included) is not bool:
            raise FleetMirrorError("charter_included must be a boolean")
        charter_flag = 1 if charter_included else 0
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
                    self._reject_stale_snapshot(conn, origin_env_id, project, generation, revision)
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    self._invalidate_peer_stages(conn, origin_env_id, project)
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
                        "observed_at, last_seen_at, last_error, row_count, reporting_context_json, "
                        "charter_included, selection_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(origin_env_id, project) DO UPDATE SET "
                        "origin_generation = excluded.origin_generation, "
                        "origin_revision = excluded.origin_revision, "
                        "conn_state = excluded.conn_state, "
                        "observed_at = excluded.observed_at, "
                        "last_seen_at = excluded.last_seen_at, "
                        "last_error = excluded.last_error, "
                        "row_count = excluded.row_count, "
                        "reporting_context_json = excluded.reporting_context_json, "
                        "charter_included = excluded.charter_included, "
                        "selection_json = excluded.selection_json",
                        (
                            origin_env_id, project, generation, revision, clean_conn_state,
                            observed_at, seen_at, clean_error, len(encoded_rows), encoded_ctx,
                            charter_flag, encoded_sel,
                        ),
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
        ttl_seconds: float | None = None,
    ) -> None:
        """Start a bounded multi-chunk snapshot staging transaction for large rosters."""
        from . import fleet_mirror_staging as staging

        staging.stage_snapshot_begin(
            self,
            stage_id,
            origin_env_id,
            project,
            generation=generation,
            revision=revision,
            observed_at=observed_at,
            expected_count=expected_count,
            ttl_seconds=staging.STAGE_TTL_SECONDS if ttl_seconds is None else ttl_seconds,
        )

    def stage_snapshot_chunk(self, stage_id: str, rows: Iterable[dict[str, Any]]) -> int:
        """Append one bounded batch of rows to an active snapshot stage."""
        from . import fleet_mirror_staging as staging

        return staging.stage_snapshot_chunk(self, stage_id, rows)

    def stage_snapshot_abort(self, stage_id: str) -> bool:
        """Explicitly abort and reclaim one staged snapshot."""
        from . import fleet_mirror_staging as staging

        return staging.stage_snapshot_abort(self, stage_id)

    def stage_snapshot_commit(self, stage_id: str) -> int:
        """Atomically promote a complete staged snapshot into the live mirror tables."""
        from . import fleet_mirror_staging as staging

        return staging.stage_snapshot_commit(self, stage_id, reject_stale=self._reject_stale_snapshot)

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
        conn_state: str = "live",
        error: str | None = None,
        reporting_context: Mapping[str, Any] | None = None,
        charter_included: bool = False,
        selection: Mapping[str, Any] | None = None,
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
        clean_conn_state = _validate_conn_state(conn_state)
        clean_error = _validate_error(error)
        encoded_ctx = _staging.encode_reporting_context(reporting_context)
        encoded_sel = _staging.encode_selection(selection)
        if type(charter_included) is not bool:
            raise FleetMirrorError("charter_included must be a boolean")
        charter_flag = 1 if charter_included else 0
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
                        "UPDATE fleet_mirror_peer SET origin_revision = ?, conn_state = ?, "
                        "observed_at = ?, last_seen_at = ?, last_error = ?, row_count = ?, "
                        "reporting_context_json = COALESCE(?, reporting_context_json), "
                        "charter_included = CASE WHEN charter_included = 1 AND ? = 1 THEN 1 ELSE 0 END, "
                        "selection_json = CASE WHEN selection_json IS NOT NULL AND ? IS NOT NULL "
                        "AND selection_json = ? THEN selection_json ELSE NULL END "
                        "WHERE origin_env_id = ? AND project = ?",
                        (
                            revision, clean_conn_state, observed_at, seen_at,
                            clean_error, row_count, encoded_ctx, charter_flag,
                            encoded_sel, encoded_sel, origin_env_id, project,
                        ),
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
        tx_conn_state = "live"
        tx_error: str | None = None
        raw_avail = head_frame.get("availability")
        if isinstance(raw_avail, Mapping):
            avail_status = raw_avail.get("status")
            if isinstance(avail_status, str) and avail_status in {"stale", "degraded", "unavailable"}:
                tx_conn_state = "stale"
                raw_reason = raw_avail.get("reason")
                tx_error = raw_reason if isinstance(raw_reason, str) and raw_reason else f"peer availability {avail_status}"
        tx_reporting_context: Mapping[str, Any] | None = None
        if "reporting_context" in head_frame:
            raw_ctx = head_frame["reporting_context"]
            if not isinstance(raw_ctx, Mapping):
                raise FleetMirrorError("feed header reporting_context must be an object")
            tx_reporting_context = raw_ctx
        tx_charter_included = False
        if "charter_included" in head_frame:
            raw_charter = head_frame["charter_included"]
            if type(raw_charter) is not bool:
                raise FleetMirrorError("feed header charter_included must be a boolean")
            tx_charter_included = raw_charter
        tx_selection: Mapping[str, Any] | None = None
        if "selection" in head_frame:
            raw_sel = head_frame["selection"]
            if not isinstance(raw_sel, Mapping):
                raise FleetMirrorError("feed header selection must be an object")
            tx_selection = raw_sel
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
                conn_state=tx_conn_state,
                error=tx_error,
                reporting_context=tx_reporting_context,
                charter_included=tx_charter_included,
                selection=tx_selection,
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
            conn_state=tx_conn_state,
            error=tx_error,
            reporting_context=tx_reporting_context,
            charter_included=tx_charter_included,
            selection=tx_selection,
        )

    def set_connection_state(
        self,
        origin_env_id: str,
        project: str,
        conn_state: str,
        *,
        error: str | None = None,
    ) -> int:
        """Update peer liveness state without discarding retained last-good rows (no-op if unchanged)."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        conn_state = _validate_conn_state(conn_state)
        clean_error = _validate_error(error)
        now_ts = float(self._now())
        changed = False
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self._assert_writer_authority(conn)
                    self._enforce_peer_capacity(conn, origin_env_id, project)
                    existing = conn.execute(
                        "SELECT conn_state, last_error FROM fleet_mirror_peer "
                        "WHERE origin_env_id = ? AND project = ?",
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
                        seq = self._bump_seq(conn)
                        changed = True
                    elif str(existing[0]) == conn_state and existing[1] == clean_error:
                        meta = conn.execute(
                            "SELECT mirror_seq FROM fleet_mirror_meta WHERE singleton = 1"
                        ).fetchone()
                        seq = int(meta[0]) if meta is not None else 0
                    else:
                        conn.execute(
                            "UPDATE fleet_mirror_peer SET conn_state = ?, last_error = ?, "
                            "last_seen_at = CASE WHEN ? = 'live' THEN ? ELSE last_seen_at END "
                            "WHERE origin_env_id = ? AND project = ?",
                            (conn_state, clean_error, conn_state, now_ts, origin_env_id, project),
                        )
                        seq = self._bump_seq(conn)
                        changed = True
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        if changed:
            self._notify(seq)
        return seq

    def update_reporting_context(
        self, origin_env_id: str, project: str, *,
        generation: str, revision: int, reporting_context: Mapping[str, Any],
    ) -> int:
        """Persist heartbeat reporting_context for matching generation/revision without altering freshness."""
        return _staging.update_reporting_context(
            self, origin_env_id, project,
            generation=generation, revision=revision, reporting_context=reporting_context,
        )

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
                        "conn_state, observed_at, last_seen_at, last_error, row_count, "
                        "reporting_context_json, charter_included, selection_json "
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
        peers: list[dict[str, Any]] = []
        for r in peer_rows:
            entry: dict[str, Any] = {
                "origin_env_id": str(r[0]),
                "project": str(r[1]),
                "origin_generation": str(r[2]),
                "origin_revision": int(r[3]),
                "conn_state": str(r[4]),
                "observed_at": float(r[5]),
                "last_seen_at": float(r[6]),
                "last_error": r[7],
                "row_count": int(r[8]),
                "charter_included": bool(r[10]),
            }
            ctx = _staging.decode_reporting_context(r[9])
            if ctx is not None:
                entry["reporting_context"] = ctx
            sel = _staging.decode_selection(r[11])
            if sel is not None:
                entry["selection"] = sel
            peers.append(entry)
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
