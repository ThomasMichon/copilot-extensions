"""Durable launch lineage that survives clearing the active launch on stop."""

from __future__ import annotations

import sqlite3
import json
import logging
from typing import TYPE_CHECKING

from .transports import HostRegistration

if TYPE_CHECKING:
    from .actor import SessionActor
    from .session_view import CoreV2SessionRecord, SessionRegistryStore

log = logging.getLogger(__name__)


def init_launch_lineage(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS v2_launch_lineage (
            session_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS v2_verified_launch_births (
            session_id TEXT NOT NULL, launch_id TEXT NOT NULL, created_at REAL NOT NULL,
            venue_id TEXT NOT NULL, pid INTEGER NOT NULL, ticks INTEGER NOT NULL,
            boot TEXT NOT NULL, pidns TEXT NOT NULL, PRIMARY KEY (session_id, launch_id)
        );
        CREATE TABLE IF NOT EXISTS v2_owned_launch_origins (
            session_id TEXT PRIMARY KEY, launch_id TEXT NOT NULL, created_at REAL NOT NULL, venue_id TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS v2_owned_launch_origin_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_owned_launch_origins WHERE session_id = OLD.session_id;
        END;
        CREATE TRIGGER IF NOT EXISTS v2_verified_launch_birth_delete
        AFTER DELETE ON v2_sessions
        BEGIN
            DELETE FROM v2_verified_launch_births WHERE session_id = OLD.session_id;
        END;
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


def _write_custody(registry: SessionRegistryStore, statement: str, args: tuple[object, ...]) -> int:
    with registry._lock:
        conn = registry._conn
        previous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        conn.execute("PRAGMA synchronous=FULL")
        try:
            return conn.execute(statement, args).rowcount
        finally:
            conn.execute(f"PRAGMA synchronous={previous:d}")


def configure_end_launch_birth(
    actor: SessionActor, registry: SessionRegistryStore, record: CoreV2SessionRecord,
) -> None:
    """Keep process birth evidence for new authenticated launches, never a stop address."""
    actor.set_end_retirement_hold(record.exact_end_phase is not None)
    sid, created, venue = record.session_id, record.created_at, record.venue_id

    def own_launch(launch_id: str) -> bool:
        try:
            return _write_custody(
                registry,
                "INSERT INTO v2_owned_launch_origins SELECT ?, ?, ?, ? "
                "WHERE EXISTS (SELECT 1 FROM v2_sessions WHERE session_id=? AND created_at=? AND venue_id=?) "
                "ON CONFLICT(session_id) DO UPDATE SET launch_id=excluded.launch_id, "
                "created_at=excluded.created_at, venue_id=excluded.venue_id",
                (sid, launch_id, created, venue, sid, created, venue),
            ) == 1
        except sqlite3.Error:
            log.warning("Owned launch origin could not be retained", exc_info=True)
            return False

    def remember(reg: HostRegistration) -> None:
        if (
            reg.session_id != sid or reg.host_pid <= 1 or not reg.host_start_ticks
            or not reg.boot_id or not reg.pidns
        ):
            return
        proof = HostRegistration(
            sid, reg.launch_id, 0, reg.host_pid, reg.host_start_ticks, reg.boot_id, reg.pidns,
        )
        try:
            with registry._lock:
                owned = registry._conn.execute(
                    "SELECT 1 FROM v2_owned_launch_origins WHERE session_id=? AND launch_id=? "
                    "AND created_at=? AND venue_id=?", (sid, reg.launch_id, created, venue),
                ).fetchone()
                if owned is None:
                    return
                recorded = retained_launch_birth(registry, record, reg.launch_id)
                if recorded is None:
                    inserted = _write_custody(
                        registry,
                        "INSERT OR IGNORE INTO v2_verified_launch_births "
                        "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM v2_sessions s "
                        "JOIN v2_owned_launch_origins o USING (session_id, created_at, venue_id) "
                        "WHERE s.session_id=? AND s.created_at=? AND s.venue_id=? AND o.launch_id=?)",
                        (
                            sid, reg.launch_id, created, venue, reg.host_pid, reg.host_start_ticks,
                            reg.boot_id, reg.pidns, sid, created, venue, reg.launch_id,
                        ),
                    )
                    recorded = proof if inserted == 1 else retained_launch_birth(registry, record, reg.launch_id)
        except sqlite3.Error:
            log.warning("Verified launch birth could not be retained", exc_info=True)
            return
        if recorded is not None:
            actor._verified_launch_birth = recorded

    actor._record_launch_origin = own_launch
    actor._remember_launch_birth = remember
    if record.launch_id is not None:
        actor._verified_launch_birth = retained_launch_birth(registry, record, record.launch_id)


def retained_launch_birth(
    registry: SessionRegistryStore, record: CoreV2SessionRecord, launch_id: str,
) -> HostRegistration | None:
    with registry._lock:
        row = registry._conn.execute(
            "SELECT pid, ticks, boot, pidns FROM v2_verified_launch_births "
            "WHERE session_id = ? AND launch_id = ? AND created_at = ? AND venue_id = ?",
            (record.session_id, launch_id, record.created_at, record.venue_id),
        ).fetchone()
    if row is None:
        return None
    return HostRegistration(record.session_id, launch_id, 0, row["pid"], row["ticks"], row["boot"], row["pidns"])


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
