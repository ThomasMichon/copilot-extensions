"""Ordinary supervisor SQLite connection setup."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

from ..queue_writer_epoch import require_unenrolled_queue


def _tighten_files(database: Path, suffixes: tuple[str, ...]) -> None:
    if sys.platform != "win32":
        for suffix in suffixes:
            path = Path(f"{database}{suffix}")
            if path.exists():
                os.chmod(path, 0o600)


def open_ordinary_store(database: Path) -> sqlite3.Connection:
    require_unenrolled_queue(database)
    database.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        if not database.exists():
            fd = os.open(database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        else:
            os.chmod(database, 0o600)
        _tighten_files(database, ("-wal", "-shm"))
    return sqlite3.connect(str(database), isolation_level=None, check_same_thread=False)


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
