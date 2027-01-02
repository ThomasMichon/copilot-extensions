"""Freeze which regular SQLite file a Core V2 owner opened."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

StoreIdentity = tuple[Path, tuple[int, int]]


def observe_store(path: Path) -> StoreIdentity | None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return path.resolve(strict=True), (info.st_dev, info.st_ino)


def ensure_store_identity(path: Path) -> StoreIdentity | None:
    """Create the owner-only empty file when SQLite would otherwise create it."""
    if str(path) == ":memory:":
        return None
    try:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            return observe_store(path)
        try:
            info = os.fstat(fd)
            return path.resolve(strict=True), (info.st_dev, info.st_ino)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def verify_open_store(before: StoreIdentity | None, path: Path) -> StoreIdentity | None:
    try:
        return before if before is not None and observe_store(path) == before else None
    except (OSError, ValueError):
        return None


def store_writer_busy(exc: Exception) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", 0)
    return (code & 255) in (5, 6) or str(exc) in (
        "database is locked", "database table is locked", "retirement store is busy",
    )


@contextmanager
def nonwaiting_store(conn: sqlite3.Connection, lock: RLock) -> Iterator[None]:
    """Keep route-guarded transitions from waiting on a process or SQLite writer."""
    if not lock.acquire(blocking=False):
        raise sqlite3.OperationalError("retirement store is busy")
    try:
        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        conn.execute("PRAGMA busy_timeout=0")
        try:
            yield
        finally:
            conn.execute(f"PRAGMA busy_timeout={timeout}")
    finally:
        lock.release()


def owner_read_blocks(
    conn: sqlite3.Connection, lock: RLock, path: Path, identity: StoreIdentity | None, sql: str,
) -> bool:
    """Prove absence on the owning connection without waiting for a writer."""
    if not lock.acquire(blocking=False):
        return True
    try:
        if conn.in_transaction or verify_open_store(identity, path) is None:
            return True
        busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        conn.execute("PRAGMA busy_timeout=0")
        try:
            found = conn.execute(sql).fetchone() is not None
        finally:
            conn.execute(f"PRAGMA busy_timeout={busy_timeout}")
        return found or verify_open_store(identity, path) is None
    except sqlite3.Error:
        return True
    finally:
        lock.release()
