"""Local evidence that a routed Bridge generation opened the retirement stores."""

from __future__ import annotations

import os
import hashlib
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil._daemon_instance_identity import birth_identity
from zdd import diagnostics

from .db_end_retirement import exact_end_operation_db

if TYPE_CHECKING:
    from zdd.routing import Endpoint

    from .db import Database

STORE_UNCONFIRMED = "predecessor retirement store could not be verified"


def _file_id(path: Path) -> tuple[int, int]:
    entry = path.lstat()
    if not stat.S_ISREG(entry.st_mode) or not entry.st_ino:
        raise ValueError("retirement store is not an identifiable regular file")
    return entry.st_dev, entry.st_ino


def _store_ids(path: Path) -> tuple[str, tuple[int, int], tuple[int, int] | None]:
    legacy = _file_id(path)
    try:
        operations = _file_id(exact_end_operation_db(path))
    except FileNotFoundError:
        operations = None
    address = os.fsencode(os.path.normcase(str(path.resolve(strict=True))))
    return hashlib.sha256(address).hexdigest(), legacy, operations


def bind_retirement_store(db: Database, port: int) -> None:
    """Record the writable owner's native birth and original on-disk files."""
    opened = db.owner_database_identity
    pid = os.getpid()
    start = diagnostics.process_start_time(pid)
    if opened is None or not start:
        return
    try:
        birth = birth_identity(pid)
    except (OSError, RuntimeError, ValueError):
        return
    path, original = opened
    with db._runtime_transaction(write=True, full_sync=True) as conn:
        name, legacy, operations = _store_ids(path)
        if legacy != original:
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS exact_end_writer_store ("
            "port INTEGER PRIMARY KEY, pid INTEGER NOT NULL, start TEXT NOT NULL, birth TEXT NOT NULL, "
            "filename TEXT NOT NULL, legacy TEXT NOT NULL, operations TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO exact_end_writer_store VALUES (?, ?, ?, ?, ?, ?, ?)",
            (port, pid, start, birth, name, repr(legacy), repr(operations)),
        )


def same_retirement_store(path: Path, owner: Endpoint) -> bool:
    """Refuse absent, replaced, differently mounted or differently attributed stores."""
    from contextlib import closing

    pid, start = owner.pid, owner.process_start_time
    if not pid or not start or diagnostics.process_start_time(pid) != start:
        return False
    try:
        ids = _store_ids(path)
        name, legacy, operations = ids
        birth = birth_identity(pid)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            row = conn.execute(
                "SELECT filename, legacy, operations FROM exact_end_writer_store "
                "WHERE port=? AND pid=? AND start=? AND birth=?",
                (owner.port, pid, start, birth),
            ).fetchone()
        return (
            row == (name, repr(legacy), repr(operations)) and _store_ids(path) == ids
            and diagnostics.process_start_time(pid) == start and birth_identity(pid) == birth
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        return False


@contextmanager
def conditional_retirement_admission(
    db: Database, predecessor: Endpoint,
) -> Iterator[Callable[[], str | None]]:
    """Capture only the serving database; hold its writer slot through publication."""
    from zdd import routing

    from .db_end_retirement import source_retirement_admission

    opened = db.owner_database_identity
    if opened is None:
        raise routing.ActivePublicationRefused(STORE_UNCONFIRMED)
    path, original = opened
    try:
        with source_retirement_admission(path) as held:
            def refuse() -> str | None:
                if _file_id(path) != original or not same_retirement_store(path, predecessor):
                    return STORE_UNCONFIRMED
                return "Exact retirement keeps the current predecessor active" if held() else None

            yield refuse
    except (OSError, sqlite3.Error, ValueError):
        raise routing.ActivePublicationRefused(STORE_UNCONFIRMED) from None
