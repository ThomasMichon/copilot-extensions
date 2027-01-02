"""Durable assignment retention while an exact end owns retirement."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
import sqlite3
import time
import os

if TYPE_CHECKING:
    from zdd.routing import Endpoint

_HOLD_PATH = "$.exact_end_retirement"
EndRecoveryWriteGuard = Callable[[], AbstractContextManager[None]]


@contextmanager
def source_retirement_admission(
    path: Path, *, timeout: float = .25, successor: Endpoint | None = None,
) -> Iterator[Callable[[], bool]]:
    """Keep assignment holds from changing during Source publication or a central-only signal."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=timeout, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")

        def held() -> bool:
            has_guard = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_end_legacy_guard'"
            ).fetchone()
            blocked = (
                (has_guard is not None and conn.execute("SELECT 1 FROM exact_end_legacy_guard LIMIT 1").fetchone() is not None)
                or conn.execute(f"SELECT 1 FROM sessions s WHERE {retirement_held_sql()} LIMIT 1").fetchone() is not None
                or _core_retirement_held(path, timeout=timeout)
            )
            if not blocked or successor is None:
                return blocked
            from .retirement_owner import holds_belong_to_successor

            return not holds_belong_to_successor(conn, path, successor)

        yield held
    finally:
        conn.close()


def exact_end_operation_db(path: Path) -> Path:
    return path.expanduser().parent / "core_v2.db"


def core_retirement_present(path: Path, *, timeout: float) -> bool:
    from .core_v2.end_retirement import REGISTRY_RETIREMENT_SELECT
    from .core_v2.operations import OPERATION_RETIREMENT_SELECT

    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=timeout)) as conn:
        conn.execute("BEGIN")
        return (
            conn.execute(REGISTRY_RETIREMENT_SELECT).fetchone() is not None
            or conn.execute(OPERATION_RETIREMENT_SELECT).fetchone() is not None
        )


def _core_retirement_held(legacy_path: Path, *, timeout: float) -> bool:
    path = exact_end_operation_db(legacy_path)
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        return core_retirement_present(path, timeout=timeout)
    except (OSError, sqlite3.Error, ValueError):
        return True


@contextmanager
def exact_end_writer_admission(root: Path | None, *, expected_port: int | None = None) -> Iterator[None]:
    if root is None:
        yield
        return
    from zdd import diagnostics, routing
    from .core_v2.transports import TransportUnavailableError

    with routing.routing_lock(root, deadline=time.monotonic()):
        table = routing.read_table(root, strict=True) or {}
        raw = table.get("active")
        endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        pid = os.getpid()
        if (
            endpoint is None or endpoint.pid != pid or not endpoint.process_start_time
            or diagnostics.process_start_time(pid) != endpoint.process_start_time
            or (expected_port is not None and endpoint.port != expected_port)
        ):
            raise TransportUnavailableError("session-end-writer-demoted")
        yield


def _ensure_rollback_guards(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS exact_end_legacy_guard (session_id TEXT PRIMARY KEY NOT NULL)"
    )
    incumbent = "SELECT 1 FROM exact_end_legacy_guard WHERE session_id=OLD.session_id"
    occupied = (
        "SELECT 1 FROM worktree_ownership w "
        "JOIN exact_end_legacy_guard g ON g.session_id=w.session_id "
        "WHERE w.worktree_id=NEW.worktree_id"
    )
    live_occupied = f"{occupied} AND NEW.status='live'"
    retained_session = "SELECT 1 FROM exact_end_legacy_guard WHERE session_id=OLD.id"
    guards = {
        "delete_ownership": ("DELETE ON worktree_ownership", incumbent),
        "update_ownership": (
            "UPDATE OF session_id, worktree_id ON worktree_ownership",
            incumbent + " AND (NEW.session_id!=OLD.session_id OR NEW.worktree_id!=OLD.worktree_id)",
        ),
        "replace_ownership": (
            "INSERT ON worktree_ownership", f"{occupied} AND w.session_id!=NEW.session_id",
        ),
        "register_live": ("INSERT ON live_sessions", live_occupied),
        "refresh_live": ("UPDATE OF status, worktree_id ON live_sessions", live_occupied),
        "delete_session": ("DELETE ON sessions", retained_session),
        "update_config": (
            "UPDATE OF config_json ON sessions",
            f"{retained_session} AND NOT ({retirement_held_sql('NEW')})",
        ),
    }
    for name, (event, predicate) in guards.items():
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS exact_end_guard_{name} BEFORE {event} "
            f"WHEN EXISTS ({predicate}) "
            "BEGIN SELECT RAISE(ABORT, 'exact end retains placement'); END"
        )


def retirement_held_sql(alias: str = "s") -> str:
    config = f"{alias}.config_json" if alias else "config_json"
    return f"(CASE WHEN json_valid({config}) THEN json_type({config}, '{_HOLD_PATH}') = 'integer' END) IS 1"


def retirement_held(
    conn: sqlite3.Connection, *, session_id: str | None = None, worktree_id: str | None = None,
) -> bool:
    predicate = retirement_held_sql()
    if session_id is not None:
        row = conn.execute(f"SELECT 1 FROM sessions s WHERE s.id=? AND {predicate}", (session_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM worktree_ownership wo JOIN sessions s ON s.id=wo.session_id "
            f"WHERE wo.worktree_id=? AND {predicate}",
            (worktree_id,),
        ).fetchone()
    return row is not None


def retain_assignment(conn: sqlite3.Connection, session_id: str, *, revision: int | None = None) -> int:
    if conn.execute(
        "SELECT 1 FROM sessions WHERE status IN ('created', 'starting', 'running', 'idle', 'disconnected') "
        "AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(config_json) "
        "THEN json_extract(config_json, '$.placement_replaces') END) WHERE value=?)",
        (session_id,),
    ).fetchone() is not None:
        from .placement_admission import PlacementAdmissionError

        raise PlacementAdmissionError("handoff_in_progress", "Successor already owns a pending placement reservation")
    _ensure_rollback_guards(conn)
    conn.execute(
        "INSERT OR IGNORE INTO exact_end_legacy_guard (session_id) VALUES (?)", (session_id,),
    )
    if retirement_held(conn, session_id=session_id):
        if revision is not None and conn.execute(
            "SELECT 1 FROM sessions WHERE id=? AND json_extract(config_json, ?)=?",
            (session_id, _HOLD_PATH, revision),
        ).fetchone() is None:
            raise RuntimeError("Retained worktree assignment belongs to another exact end")
        return 0
    revision = time.time_ns() if revision is None else revision
    config = "COALESCE(NULLIF(config_json, ''), '{}')"
    cursor = conn.execute(
        f"UPDATE sessions SET config_json=json_set({config}, ?, ?) WHERE id=? "
        f"AND CASE WHEN json_valid({config}) THEN json_type({config})='object' ELSE 0 END",
        (_HOLD_PATH, revision, session_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("Could not preserve the exact-end worktree assignment")
    return revision


def withdraw_assignment(conn: sqlite3.Connection, session_id: str, revision: int) -> None:
    match = conn.execute(
        "SELECT 1 FROM sessions WHERE id=? "
        "AND CASE WHEN json_valid(config_json) THEN json_extract(config_json, ?) END = ?",
        (session_id, _HOLD_PATH, revision),
    ).fetchone()
    if match is None:
        return
    _drop_rollback_guard(conn, session_id)
    conn.execute(
        "UPDATE sessions SET config_json=json_remove(config_json, ?) WHERE id=? "
        "AND CASE WHEN json_valid(config_json) THEN json_extract(config_json, ?) END = ?",
        (_HOLD_PATH, session_id, _HOLD_PATH, revision),
    )


def remove_retirement_hold_for_deletion(
    conn: sqlite3.Connection, session_id: str, *, release_ownership: bool, retirement_prepared: bool,
) -> None:
    if not retirement_held(conn, session_id=session_id):
        return
    if not retirement_prepared:
        raise RuntimeError("Exact end must prepare retirement in the deletion transaction")
    if not release_ownership:
        raise RuntimeError("Exact end must release the retained assignment in the deletion transaction")
    _drop_rollback_guard(conn, session_id)
    conn.execute("UPDATE sessions SET config_json=json_remove(config_json, ?) WHERE id=?", (_HOLD_PATH, session_id))


def _drop_rollback_guard(conn: sqlite3.Connection, session_id: str) -> None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_end_legacy_guard'"
    ).fetchone() is not None:
        conn.execute("DELETE FROM exact_end_legacy_guard WHERE session_id=?", (session_id,))


def release_or_transfer_worktree_ownership_in_tx(
    conn: sqlite3.Connection, *, worktree_id: str | None = None,
    session_id: str | None = None, now: float | None = None,
) -> int:
    """Release ownership or transfer to a pending handoff successor."""
    if retirement_held(conn, session_id=session_id, worktree_id=worktree_id):
        return 0
    predicates, values = [], []
    if worktree_id is not None:
        predicates.append("worktree_id=?")
        values.append(worktree_id)
    if session_id is not None:
        predicates.append("session_id=?")
        values.append(session_id)
    if not values:
        return 0
    where = " AND ".join(predicates)
    if session_id is not None:
        replacement = conn.execute(
            "SELECT id FROM sessions "
            "WHERE target_type = 'local' "
            "AND status IN ('created', 'starting', 'running', 'idle') "
            "AND json_valid(config_json) = 1 "
            "AND json_type(config_json, '$.placement_replaces') = 'array' "
            "AND COALESCE(json_extract(config_json, '$.allow_additional_anchor'), 0) = 0 "
            "AND EXISTS ("
            "  SELECT 1 FROM json_each(json_extract(config_json, '$.placement_replaces')) "
            "  WHERE value = ?"
            ") "
            "ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if replacement is not None:
            ts = time.time() if now is None else now
            conn.execute(
                f"UPDATE worktree_ownership SET session_id=?, updated_at=? WHERE {where}",
                (replacement["id"], ts, *values),
            )
            return 0
    return conn.execute(f"DELETE FROM worktree_ownership WHERE {where}", values).rowcount
