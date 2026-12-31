"""Durable launch lineage that survives clearing the active launch on stop."""

from __future__ import annotations

import sqlite3
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session_view import SessionRegistryStore


def init_launch_lineage(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS v2_launch_lineage (
            session_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_insert
        AFTER INSERT ON v2_sessions WHEN NEW.launch_id IS NOT NULL
        BEGIN
            INSERT INTO v2_launch_lineage VALUES (NEW.session_id, NEW.launch_id)
            ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_update
        AFTER UPDATE OF launch_id ON v2_sessions WHEN NEW.launch_id IS NOT NULL
        BEGIN
            INSERT INTO v2_launch_lineage VALUES (NEW.session_id, NEW.launch_id)
            ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_launch_lineage_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_launch_lineage WHERE session_id = OLD.session_id;
        END;
        INSERT OR IGNORE INTO v2_launch_lineage
            SELECT session_id, launch_id FROM v2_sessions WHERE launch_id IS NOT NULL;
    """)


def last_launch(registry: SessionRegistryStore, session_id: str) -> str | None:
    with registry._lock:
        row = registry._conn.execute(
            "SELECT launch_id FROM v2_launch_lineage WHERE session_id=?", (session_id,),
        ).fetchone()
    return str(row[0]) if row is not None else None


def last_launches(registry: SessionRegistryStore, session_ids: list[str]) -> dict[str, str]:
    with registry._lock:
        rows = registry._conn.execute(
            "SELECT lineage.session_id, lineage.launch_id FROM json_each(?) AS targets "
            "JOIN v2_launch_lineage AS lineage ON lineage.session_id = targets.value",
            (json.dumps(session_ids),),
        ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}
