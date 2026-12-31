"""Ordinary supervisor SQLite connection setup."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

from ..legacy_sqlite_connection import open_legacy_connection
from ..queue_writer_epoch import require_unenrolled_queue
from .schema import migrate_core_v2_schema


def _tighten_files(database: Path, suffixes: tuple[str, ...]) -> None:
    if sys.platform != "win32":
        for suffix in suffixes:
            path = Path(f"{database}{suffix}")
            if path.exists():
                os.chmod(path, 0o600)


def open_ordinary_store(database: Path) -> sqlite3.Connection:
    require_unenrolled_queue(database)
    database.parent.mkdir(parents=True, exist_ok=True)
    return open_legacy_connection(
        database, isolation_level=None, check_same_thread=False, prepare=_prepare_ordinary_files,
    )


def _prepare_ordinary_files(database: Path) -> None:
    if sys.platform != "win32":
        if not database.exists():
            fd = os.open(database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        else:
            os.chmod(database, 0o600)
        _tighten_files(database, ("-wal", "-shm"))


def tighten_ordinary_store(database: Path) -> None:
    _tighten_files(database, ("", "-wal", "-shm"))


def configure_connection(connection: sqlite3.Connection) -> None:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    for attempt in range(10):
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 9:
                raise
            time.sleep(0.05 * (attempt + 1))
    connection.execute("PRAGMA synchronous=NORMAL")


def initialize_schema(connection: sqlite3.Connection) -> tuple[bool, frozenset[str], frozenset[str], bool]:
    migrate_core_v2_schema(connection)
    att_cols = {str(row["name"]) for row in connection.execute("PRAGMA table_info(task_attachments)")}
    task_cols = {str(row["name"]) for row in connection.execute("PRAGMA table_info(tasks)")}
    legacy = frozenset(task_cols & {"owner_session_id", "attempts", "lease_expires_at", "generation", "completed_by"})
    admission = frozenset(task_cols & {
        "hold_reason", "awaiting_steer", "kind", "execution_mode", "requires", "excludes",
        "target_worktree", "target_session_id",
    })
    relevance = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'task_relevance_closeouts' LIMIT 1"
    ).fetchone() is not None
    return "session_id" in att_cols, legacy, admission, relevance
