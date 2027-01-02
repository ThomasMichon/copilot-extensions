"""Local evidence that a routed Bridge generation opened the retirement stores."""

from __future__ import annotations

import os
import hashlib
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil._daemon_instance_identity import birth_identity
from zdd import diagnostics

from .core_v2.store_identity import StoreIdentity, observe_store
from .db_end_retirement import exact_end_operation_db

if TYPE_CHECKING:
    from zdd.routing import Endpoint

    from .db import Database
    from .session_manager import SessionManager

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


def operation_owner_identity(manager: SessionManager) -> StoreIdentity | None:
    from .core_v2.facade import CoreV2SessionFacade

    if not isinstance(manager, CoreV2SessionFacade):
        return None
    owned = manager.engine._store.owner_store_identity
    if owned is None or manager._registry.owner_store_identity != owned:
        raise ValueError("the Core V2 writer has no opened store identity")
    return owned


def bind_runtime_retirement_store(db: Database, port: int, manager: SessionManager) -> None:
    try:
        operations = operation_owner_identity(manager)
    except ValueError:
        return
    bind_retirement_store(db, port, operations=operations)


def bind_retirement_store(db: Database, port: int, *, operations: StoreIdentity | None) -> None:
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
        name, legacy, observed_id = _store_ids(path)
        expected = exact_end_operation_db(path)
        if legacy != original or (operations is None) != (observed_id is None):
            return
        if operations is not None and (expected.resolve() != operations[0] or observed_id != operations[1]):
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS exact_end_writer_store ("
            "port INTEGER NOT NULL, pid INTEGER NOT NULL, start TEXT NOT NULL, birth TEXT NOT NULL, "
            "filename TEXT NOT NULL, legacy TEXT NOT NULL, operations TEXT NOT NULL, PRIMARY KEY (port, pid, start))"
        )
        conn.execute(
            "INSERT INTO exact_end_writer_store VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(port, pid, start) DO NOTHING",
            (port, pid, start, birth, name, repr(legacy), repr(observed_id)),
        )


def _new_core_has_retirement(path: Path) -> bool:
    from .core_v2.end_retirement import REGISTRY_RETIREMENT_SELECT
    from .core_v2.operations import OPERATION_RETIREMENT_SELECT

    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
        conn.execute("BEGIN")
        return (
            conn.execute(REGISTRY_RETIREMENT_SELECT).fetchone() is not None
            or conn.execute(OPERATION_RETIREMENT_SELECT).fetchone() is not None
        )


def same_retirement_store(path: Path, owner: Endpoint, *, original_exited: bool = False) -> bool:
    """Verify every store the predecessor opened before relying on its custody."""
    pid, start = owner.pid, owner.process_start_time
    if not pid or not start or (not original_exited and diagnostics.process_start_time(pid) != start):
        return False
    try:
        ids = _store_ids(path)
        name, legacy, operations = ids
        birth = None if original_exited else birth_identity(pid)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            row = conn.execute(
                "SELECT filename, legacy, operations, birth FROM exact_end_writer_store "
                "WHERE port=? AND pid=? AND start=?",
                (owner.port, pid, start),
            ).fetchone()
        if row is None or row[:2] != (name, repr(legacy)):
            return False
        if row[2] != repr(operations) and (
            row[2] != repr(None) or _new_core_has_retirement(exact_end_operation_db(path))
        ):
            return False
        return (
            _store_ids(path) == ids
            and (original_exited or (row[3] == birth and diagnostics.process_start_time(pid) == start
                                     and birth_identity(pid) == birth))
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        return False


@contextmanager
def conditional_retirement_admission(
    db: Database, predecessor: Endpoint, *, operations: StoreIdentity | None,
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
                try:
                    observed = observe_store(exact_end_operation_db(path))
                except FileNotFoundError:
                    observed = None
                if observed != operations:
                    return STORE_UNCONFIRMED
                return "Exact retirement keeps the current predecessor active" if held() else None

            yield refuse
    except (OSError, sqlite3.Error, ValueError):
        raise routing.ActivePublicationRefused(STORE_UNCONFIRMED) from None
