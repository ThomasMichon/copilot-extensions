"""Bounded, TTL-reclaimed chunked snapshot staging for large fleet mirror rosters."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from typing import TYPE_CHECKING, Any

from . import worktrees_reporting
from .worktrees_projection_index import ProjectionError

if TYPE_CHECKING:
    from .fleet_mirror import FleetMirrorStore

STAGE_TTL_SECONDS = 300.0
MAX_STAGES = 16


def _reclaim_expired_stages(conn: sqlite3.Connection, *, cutoff_ts: float) -> None:
    expired = [
        str(r[0])
        for r in conn.execute(
            "SELECT stage_id FROM fleet_mirror_stage WHERE created_at < ?",
            (cutoff_ts,),
        ).fetchall()
    ]
    if not expired:
        return
    conn.executemany("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", [(sid,) for sid in expired])
    conn.executemany("DELETE FROM fleet_mirror_stage WHERE stage_id = ?", [(sid,) for sid in expired])


def stage_snapshot_begin(
    store: FleetMirrorStore,
    stage_id: str,
    origin_env_id: str,
    project: str,
    *,
    generation: str,
    revision: int,
    observed_at: float,
    expected_count: int,
    ttl_seconds: float = STAGE_TTL_SECONDS,
) -> None:
    """Start a bounded multi-chunk snapshot staging transaction, reclaiming expired stages first."""
    from .fleet_mirror import (
        FleetMirrorError,
        _validate_count,
        _validate_generation,
        _validate_revision,
        _validate_timestamp,
        validate_origin_env_id,
        validate_project,
        validate_stage_id,
    )

    stage_id = validate_stage_id(stage_id)
    origin_env_id = validate_origin_env_id(origin_env_id)
    project = validate_project(project)
    generation = _validate_generation(generation)
    revision = _validate_revision(revision)
    observed_at = _validate_timestamp(observed_at, name="observed_at")
    expected_count = _validate_count(expected_count, name="expected_count")
    now_ts = float(store._now())
    with store._lock:
        with closing(store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store._assert_writer_authority(conn)
                store._enforce_peer_capacity(conn, origin_env_id, project)
                _reclaim_expired_stages(conn, cutoff_ts=now_ts - float(ttl_seconds))
                existing = conn.execute(
                    "SELECT 1 FROM fleet_mirror_stage WHERE stage_id = ?", (stage_id,)
                ).fetchone()
                if existing is None:
                    cnt = conn.execute("SELECT COUNT(*) FROM fleet_mirror_stage").fetchone()
                    if cnt is not None and int(cnt[0]) >= MAX_STAGES:
                        raise FleetMirrorError("snapshot staging limit reached", code="capacity-exceeded")
                peer = conn.execute(
                    "SELECT origin_generation, origin_revision FROM fleet_mirror_peer "
                    "WHERE origin_env_id = ? AND project = ?",
                    (origin_env_id, project),
                ).fetchone()
                base_generation = "" if peer is None else str(peer[0])
                base_revision = 0 if peer is None else int(peer[1])
                conn.execute("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", (stage_id,))
                conn.execute(
                    "INSERT INTO fleet_mirror_stage "
                    "(stage_id, origin_env_id, project, origin_generation, origin_revision, "
                    "observed_at, expected_count, base_generation, base_revision, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(stage_id) DO UPDATE SET "
                    "origin_env_id = excluded.origin_env_id, project = excluded.project, "
                    "origin_generation = excluded.origin_generation, "
                    "origin_revision = excluded.origin_revision, "
                    "observed_at = excluded.observed_at, "
                    "expected_count = excluded.expected_count, "
                    "base_generation = excluded.base_generation, "
                    "base_revision = excluded.base_revision, "
                    "created_at = excluded.created_at",
                    (
                        stage_id, origin_env_id, project, generation, revision,
                        observed_at, expected_count, base_generation, base_revision, now_ts,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise


def stage_snapshot_chunk(
    store: FleetMirrorStore,
    stage_id: str,
    rows: Iterable[dict[str, Any]],
) -> int:
    """Append one bounded batch of rows to an active stage; identical retries are idempotent."""
    from .fleet_mirror import (
        MAX_ROWS_PER_PEER,
        FleetMirrorError,
        _encode_checked_row,
        validate_stage_id,
    )

    stage_id = validate_stage_id(stage_id)
    encoded_rows: dict[str, str] = {}
    for item in rows:
        wid, payload = _encode_checked_row(item)
        if wid in encoded_rows:
            if encoded_rows[wid] != payload:
                raise FleetMirrorError(f"conflicting duplicate worktree id in snapshot chunk: {wid}")
            continue
        encoded_rows[wid] = payload
    with store._lock:
        with closing(store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store._assert_writer_authority(conn)
                stage = conn.execute(
                    "SELECT expected_count FROM fleet_mirror_stage WHERE stage_id = ?",
                    (stage_id,),
                ).fetchone()
                if stage is None:
                    raise FleetMirrorError("unknown snapshot stage_id")
                expected = int(stage[0])
                existing = {
                    str(r[0]): str(r[1])
                    for r in conn.execute(
                        "SELECT worktree_id, payload FROM fleet_mirror_stage_row WHERE stage_id = ?",
                        (stage_id,),
                    ).fetchall()
                }
                new_rows: list[tuple[str, str, str]] = []
                for wid, payload in encoded_rows.items():
                    if wid in existing:
                        if existing[wid] != payload:
                            raise FleetMirrorError(f"conflicting payload for staged worktree id: {wid}")
                        continue
                    new_rows.append((stage_id, wid, payload))
                if len(existing) + len(new_rows) > min(expected, MAX_ROWS_PER_PEER):
                    raise FleetMirrorError("staged row count exceeds declared expected_count")
                if new_rows:
                    conn.executemany(
                        "INSERT INTO fleet_mirror_stage_row (stage_id, worktree_id, payload) "
                        "VALUES (?, ?, ?)",
                        new_rows,
                    )
                staged_count = len(existing) + len(new_rows)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return staged_count


def stage_snapshot_abort(store: FleetMirrorStore, stage_id: str) -> bool:
    """Explicitly abort and reclaim one staged snapshot."""
    from .fleet_mirror import validate_stage_id

    stage_id = validate_stage_id(stage_id)
    with store._lock:
        with closing(store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store._assert_writer_authority(conn)
                conn.execute("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", (stage_id,))
                cur = conn.execute("DELETE FROM fleet_mirror_stage WHERE stage_id = ?", (stage_id,))
                removed = cur.rowcount > 0
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return removed


def stage_snapshot_commit(
    store: FleetMirrorStore,
    stage_id: str,
    *,
    reject_stale: Callable[[sqlite3.Connection, str, str, str, int], None],
) -> int:
    """Atomically promote a complete staged snapshot into the live mirror tables."""
    from .fleet_mirror import FleetMirrorError, validate_stage_id

    stage_id = validate_stage_id(stage_id)
    seen_at = float(store._now())
    with store._lock:
        with closing(store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store._assert_writer_authority(conn)
                stage = conn.execute(
                    "SELECT origin_env_id, project, origin_generation, origin_revision, "
                    "observed_at, expected_count, base_generation, base_revision "
                    "FROM fleet_mirror_stage WHERE stage_id = ?",
                    (stage_id,),
                ).fetchone()
                if stage is None:
                    raise FleetMirrorError("unknown or invalidated snapshot stage_id", code="stale-snapshot")
                (
                    origin_env_id, project, generation, revision,
                    observed_at, expected_count, base_generation, _base_revision,
                ) = (
                    str(stage[0]), str(stage[1]), str(stage[2]), int(stage[3]),
                    float(stage[4]), int(stage[5]), str(stage[6]), int(stage[7]),
                )
                staged = conn.execute(
                    "SELECT worktree_id, payload FROM fleet_mirror_stage_row WHERE stage_id = ?",
                    (stage_id,),
                ).fetchall()
                if len(staged) != expected_count:
                    raise FleetMirrorError(
                        f"incomplete staged snapshot: expected {expected_count} rows, staged {len(staged)}"
                    )
                cur_peer = conn.execute(
                    "SELECT origin_generation FROM fleet_mirror_peer "
                    "WHERE origin_env_id = ? AND project = ?",
                    (origin_env_id, project),
                ).fetchone()
                if (
                    cur_peer is not None
                    and str(cur_peer[0]) != base_generation
                    and str(cur_peer[0]) != generation
                ):
                    raise FleetMirrorError(
                        f"staged snapshot superseded by intervening generation {cur_peer[0]!r}",
                        code="stale-snapshot",
                    )
                reject_stale(conn, origin_env_id, project, generation, revision)
                store._enforce_peer_capacity(conn, origin_env_id, project)
                store._invalidate_peer_stages(conn, origin_env_id, project, keep_stage_id=stage_id)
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
                    "row_count = excluded.row_count, "
                    "reporting_context_json = NULL, "
                    "charter_included = 0, "
                    "selection_json = NULL",
                    (origin_env_id, project, generation, revision, observed_at, seen_at, len(staged)),
                )
                conn.execute("DELETE FROM fleet_mirror_stage_row WHERE stage_id = ?", (stage_id,))
                conn.execute("DELETE FROM fleet_mirror_stage WHERE stage_id = ?", (stage_id,))
                seq = store._bump_seq(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    store._notify(seq)
    return seq


def encode_reporting_context(value: object) -> str | None:
    """Validate and compact-serialize an optional peer ``reporting_context`` mapping."""
    from .fleet_mirror import FleetMirrorError

    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise FleetMirrorError("reporting_context must be an object")
    plain = dict(value)
    try:
        worktrees_reporting.validate(plain)
    except ProjectionError as exc:
        raise FleetMirrorError(str(exc)) from exc
    return json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def decode_reporting_context(raw: object) -> dict[str, Any] | None:
    """Deserialize and validate a persisted ``reporting_context_json`` cell."""
    from .fleet_mirror import FleetMirrorError

    if raw is None:
        return None
    if not isinstance(raw, str):
        raise FleetMirrorError("corrupt reporting_context payload", code="corrupt-mirror")
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ProjectionError("reporting_context must be an object")
        worktrees_reporting.validate(parsed)
    except (ValueError, ProjectionError) as exc:
        raise FleetMirrorError(str(exc), code="corrupt-mirror") from exc
    return parsed


def update_reporting_context(
    store: FleetMirrorStore,
    origin_env_id: str,
    project: str,
    *,
    generation: str,
    revision: int,
    reporting_context: Mapping[str, Any],
) -> int:
    """Persist heartbeat reporting_context for matching generation/revision without altering freshness."""
    from .fleet_mirror import (
        _validate_generation,
        _validate_revision,
        validate_origin_env_id,
        validate_project,
    )

    origin_env_id = validate_origin_env_id(origin_env_id)
    project = validate_project(project)
    generation = _validate_generation(generation)
    revision = _validate_revision(revision)
    encoded_ctx = encode_reporting_context(reporting_context)
    changed = False
    with store._lock:
        with closing(store._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store._assert_writer_authority(conn)
                row = conn.execute(
                    "SELECT origin_generation, origin_revision, reporting_context_json "
                    "FROM fleet_mirror_peer WHERE origin_env_id = ? AND project = ?",
                    (origin_env_id, project),
                ).fetchone()
                same_ctx = False
                if row is not None and row[2] == encoded_ctx:
                    same_ctx = True
                elif row is not None and row[2] is not None:
                    same_ctx = decode_reporting_context(row[2]) == dict(reporting_context)
                if (
                    row is not None
                    and str(row[0]) == generation
                    and int(row[1]) == revision
                    and not same_ctx
                ):
                    conn.execute(
                        "UPDATE fleet_mirror_peer SET reporting_context_json = ? "
                        "WHERE origin_env_id = ? AND project = ?",
                        (encoded_ctx, origin_env_id, project),
                    )
                    seq = store._bump_seq(conn)
                    changed = True
                else:
                    meta = conn.execute(
                        "SELECT mirror_seq FROM fleet_mirror_meta WHERE singleton = 1"
                    ).fetchone()
                    seq = int(meta[0]) if meta is not None else 0
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    if changed:
        store._notify(seq)
    return seq


_SELECTION_KEYS = frozenset({
    "worktree_id", "codename", "status_filter", "platform_filter", "include_missing",
})


def ensure_peer_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add additive columns to an existing ``fleet_mirror_peer`` table."""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(fleet_mirror_peer)").fetchall()}
    for name, ddl in (
        ("reporting_context_json", "TEXT"),
        ("charter_included", "INTEGER NOT NULL DEFAULT 0"),
        ("selection_json", "TEXT"),
    ):
        if name not in cols:
            try:
                conn.execute(f"ALTER TABLE fleet_mirror_peer ADD COLUMN {name} {ddl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise


def encode_selection(value: object) -> str | None:
    """Validate and compact-serialize an optional peer subscription ``selection`` mapping."""
    from .fleet_mirror import FleetMirrorError
    from .worktrees_projection_index import Selection

    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _SELECTION_KEYS:
        raise FleetMirrorError("selection must contain canonical feed selection keys")
    include_missing = value.get("include_missing")
    if type(include_missing) is not bool:
        raise FleetMirrorError("selection.include_missing must be a boolean")
    plain: dict[str, Any] = {}
    for key in ("worktree_id", "codename", "status_filter", "platform_filter"):
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise FleetMirrorError(f"selection.{key} must be a string or null")
        plain[key] = item
    plain["include_missing"] = include_missing
    try:
        Selection(**plain)
    except ProjectionError as exc:
        raise FleetMirrorError(str(exc)) from exc
    return json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def decode_selection(raw: object) -> dict[str, Any] | None:
    """Deserialize and validate a persisted ``selection_json`` cell."""
    from .fleet_mirror import FleetMirrorError

    if raw is None:
        return None
    if not isinstance(raw, str):
        raise FleetMirrorError("corrupt selection payload", code="corrupt-mirror")
    try:
        parsed = json.loads(raw)
        encode_selection(parsed)
    except (ValueError, FleetMirrorError) as exc:
        raise FleetMirrorError(str(exc), code="corrupt-mirror") from exc
    assert isinstance(parsed, dict)
    return parsed


