"""DB-first read-only fleet mirror store for replicated peer environment rosters.

Each execution environment keeps write authority strictly in its own local
``worktrees-current.sqlite3`` projection. This sibling SQLite store holds
read-only replicated snapshots and deltas from remote peer environments, keyed
by ``(origin_env_id, project, worktree_id)``, so local consumers (Picker,
scriptable terminals, agents) read warm multi-environment state in O(rows)
without opening per-consumer SSH connections.
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from . import config as cfg
from .worktrees_projection import _decode_row, _encode_row, _identity
from .worktrees_projection_index import ProjectionError

SCHEMA_VERSION = 1
MAX_ORIGIN_ENV_BYTES = 128
MAX_ERROR_BYTES = 512
MAX_PEERS = 64
MAX_ROWS_PER_PEER = 512
CONN_STATES = frozenset({"live", "stale", "disconnected"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fleet_mirror_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    schema_version INTEGER NOT NULL,
    mirror_seq INTEGER NOT NULL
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


def _validate_timestamp(value: object, *, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or float(value) < 0:
        raise FleetMirrorError(f"invalid {name}")
    return float(value)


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


class FleetMirrorStore:
    """Thread-safe, transactional SQLite mirror of peer environment rosters."""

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
                    "origin_generation": row[0],
                    "origin_revision": int(row[1]),
                    "conn_state": row[2],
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
    ) -> int:
        """Atomically replace one peer environment's mirrored project roster."""
        origin_env_id = validate_origin_env_id(origin_env_id)
        project = validate_project(project)
        generation = _validate_generation(generation)
        revision = _validate_revision(revision)
        observed_at = _validate_timestamp(observed_at, name="observed_at")
        encoded_rows: dict[str, str] = {}
        for item in rows:
            wid, payload = _encode_checked_row(item)
            if len(encoded_rows) >= MAX_ROWS_PER_PEER and wid not in encoded_rows:
                raise FleetMirrorError("peer row count exceeds bound", code="capacity-exceeded")
            encoded_rows[wid] = payload
        seen_at = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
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
        encoded_upserts: dict[str, str] = {}
        for item in upserts:
            wid, payload = _encode_checked_row(item)
            encoded_upserts[wid] = payload
        delete_ids: list[str] = []
        for raw_id in deletes:
            try:
                wid = _identity(raw_id, name="worktree id")
            except ProjectionError as exc:
                raise FleetMirrorError(str(exc)) from exc
            if wid not in encoded_upserts:
                delete_ids.append(wid)
        seen_at = float(self._now())
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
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
                    count_row = conn.execute(
                        "SELECT COUNT(*) FROM fleet_mirror_row WHERE origin_env_id = ? AND project = ?",
                        (origin_env_id, project),
                    ).fetchone()
                    row_count = int(count_row[0]) if count_row is not None else 0
                    if row_count > MAX_ROWS_PER_PEER:
                        raise FleetMirrorError("peer row count exceeds bound", code="capacity-exceeded")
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
        """Ingest one complete ``worktrees_feed`` transaction (``begin..done`` or ``update..commit``)."""
        frame_list = list(frames)
        if len(frame_list) < 2:
            raise FleetMirrorError("feed transaction requires at least header and commit frames")
        head_frame = frame_list[0]
        tail_frame = frame_list[-1]
        if not isinstance(head_frame, Mapping) or not isinstance(tail_frame, Mapping):
            raise FleetMirrorError("feed transaction frames must be objects")
        kind = head_frame.get("type")
        if kind not in {"begin", "update"}:
            raise FleetMirrorError("feed transaction must start with 'begin' or 'update'")
        expected_end = "done" if kind == "begin" else "commit"
        if tail_frame.get("type") != expected_end:
            raise FleetMirrorError(f"feed transaction must end with '{expected_end}'")
        proj = head_frame.get("projection")
        if not isinstance(proj, Mapping):
            raise FleetMirrorError("feed transaction header missing projection metadata")
        generation = _validate_generation(proj.get("generation"))
        revision = _validate_revision(proj.get("revision"))
        observed_at = _validate_timestamp(proj.get("observed_at"), name="observed_at")
        if head_frame.get("cursor") != revision or tail_frame.get("cursor") != revision:
            raise FleetMirrorError("feed transaction cursor mismatch")
        upserts: list[dict[str, Any]] = []
        deletes: list[str] = []
        for body in frame_list[1:-1]:
            if not isinstance(body, Mapping):
                raise FleetMirrorError("feed body frame must be an object")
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
            elif body_type in {"observation", "order"}:
                continue
            else:
                raise FleetMirrorError(f"unexpected frame inside feed transaction: {body_type!r}")
        if kind == "begin":
            if deletes:
                raise FleetMirrorError("snapshot ('begin') transaction cannot contain delete frames")
            return self.apply_snapshot(
                origin_env_id, project,
                generation=generation, revision=revision, observed_at=observed_at,
                rows=upserts,
            )
        base_cursor = head_frame.get("base_cursor")
        if type(base_cursor) is not int:
            raise FleetMirrorError("update transaction missing integer base_cursor")
        return self.apply_delta(
            origin_env_id, project,
            generation=generation, base_revision=base_cursor, revision=revision,
            observed_at=observed_at, upserts=upserts, deletes=deletes,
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
        """Read the mirrored fleet state in O(rows) from local SQLite."""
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
