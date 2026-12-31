"""Durable assignment retention while an exact end owns retirement."""

from __future__ import annotations

import sqlite3

_HOLD_PATH = "$.exact_end_retirement"


def retirement_held_sql(alias: str = "s") -> str:
    config = f"{alias}.config_json" if alias else "config_json"
    return f"(CASE WHEN json_valid({config}) THEN json_extract({config}, '{_HOLD_PATH}') END) IS 1"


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


def retain_assignment(conn: sqlite3.Connection, session_id: str) -> None:
    if retirement_held(conn, session_id=session_id):
        return
    config = "COALESCE(NULLIF(config_json, ''), '{}')"
    cursor = conn.execute(
        f"UPDATE sessions SET config_json=json_set({config}, ?, 1) WHERE id=? "
        f"AND CASE WHEN json_valid({config}) THEN json_type({config})='object' ELSE 0 END",
        (_HOLD_PATH, session_id),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("Could not preserve the exact-end worktree assignment")


def remove_retirement_hold_for_deletion(conn: sqlite3.Connection, session_id: str, *, release_ownership: bool) -> None:
    if not retirement_held(conn, session_id=session_id):
        return
    if not release_ownership:
        raise RuntimeError("Exact end must release the retained assignment in the deletion transaction")
    conn.execute("UPDATE sessions SET config_json=json_remove(config_json, ?) WHERE id=?", (_HOLD_PATH, session_id))
