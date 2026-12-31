"""Durable assignment retention while an exact end owns retirement."""

from __future__ import annotations

import sqlite3
import time

_HOLD_PATH = "$.exact_end_retirement"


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


def retain_assignment(conn: sqlite3.Connection, session_id: str) -> int:
    if retirement_held(conn, session_id=session_id):
        return 0
    revision = time.time_ns()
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
    conn.execute(
        "UPDATE sessions SET config_json=json_remove(config_json, ?) WHERE id=? "
        "AND CASE WHEN json_valid(config_json) THEN json_extract(config_json, ?) END = ?",
        (_HOLD_PATH, session_id, _HOLD_PATH, revision),
    )


def remove_retirement_hold_for_deletion(conn: sqlite3.Connection, session_id: str, *, release_ownership: bool) -> None:
    if not retirement_held(conn, session_id=session_id):
        return
    if not release_ownership:
        raise RuntimeError("Exact end must release the retained assignment in the deletion transaction")
    conn.execute("UPDATE sessions SET config_json=json_remove(config_json, ?) WHERE id=?", (_HOLD_PATH, session_id))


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
