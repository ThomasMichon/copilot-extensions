"""Local evidence that a routed Bridge generation opened the retirement stores."""

from __future__ import annotations

import os
import hashlib
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil._daemon_instance_identity import birth_identity
from zdd import diagnostics

from .core_v2.store_identity import StoreIdentity, observe_store
from .db_end_retirement import core_retirement_present, exact_end_operation_db

if TYPE_CHECKING:
    from zdd.conditional import BoundPublicationAdmission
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


def storage_boundary(root: Path, database: Path) -> str:
    directory = root.lstat()
    if not stat.S_ISDIR(directory.st_mode) or not directory.st_ino:
        raise ValueError("Bridge state root is not an identifiable directory")
    address = os.path.normcase(str(root.resolve(strict=True)))
    state = (address, directory.st_dev, directory.st_ino, _store_ids(database))
    return hashlib.sha256(os.fsencode(repr(state))).hexdigest()


def attest_selected_storage(
    root: Path, database: Path, endpoint: Endpoint, *, exact_operations: bool = False,
) -> str | None:
    """Commit a storage boundary with selection only when the incoming stores were opened."""
    try:
        boundary = storage_boundary(root, database)
        if same_retirement_store(database, endpoint, exact_operations=exact_operations) and storage_boundary(root, database) == boundary:
            return boundary
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        pass
    return None


class StoragePublication:
    """Keep the incoming storage admission in the same route transaction."""

    def __init__(self, root: Path, database: Path) -> None:
        self.root, self.database = root, database
        self.required_boundary: str | None = None

    def attest(self, endpoint: Endpoint) -> str | None:
        from zdd.routing import ActivePublicationRefused

        boundary = attest_selected_storage(self.root, self.database, endpoint)
        if self.required_boundary is not None and boundary != self.required_boundary:
            raise ActivePublicationRefused("incoming retirement store could not be verified")
        return boundary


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


def same_retirement_store(
    path: Path, owner: Endpoint, *, original_exited: bool = False, exact_operations: bool = False,
) -> bool:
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
            exact_operations or row[2] != repr(None) or core_retirement_present(exact_end_operation_db(path), timeout=.05)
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
    db: Database, predecessor: Endpoint, *, operations: StoreIdentity | None, root: Path,
) -> Iterator[BoundPublicationAdmission]:
    """Capture only the serving database; hold its writer slot through publication."""
    from zdd import routing
    from zdd.conditional import BoundPublicationAdmission

    from .db_end_retirement import source_retirement_admission

    opened = db.owner_database_identity
    if opened is None:
        raise routing.ActivePublicationRefused(STORE_UNCONFIRMED)
    path, original = opened
    boundary: str | None = None
    try:
        with source_retirement_admission(path) as held:
            def refuse() -> str | None:
                nonlocal boundary
                boundary = None
                expected_boundary = storage_boundary(root, path)
                if _file_id(path) != original or not same_retirement_store(path, predecessor):
                    return STORE_UNCONFIRMED
                try:
                    observed = observe_store(exact_end_operation_db(path))
                except FileNotFoundError:
                    observed = None
                if observed != operations or storage_boundary(root, path) != expected_boundary:
                    return STORE_UNCONFIRMED
                if held():
                    return "Exact retirement keeps the current predecessor active"
                boundary = expected_boundary
                return None

            def attest(successor: Endpoint) -> str:
                if boundary is None or attest_selected_storage(root, path, successor, exact_operations=True) != boundary:
                    raise routing.ActivePublicationRefused("incoming retirement store could not be verified")
                return boundary

            yield BoundPublicationAdmission(root.resolve(), refuse, attest)
    except (OSError, sqlite3.Error, ValueError):
        raise routing.ActivePublicationRefused(STORE_UNCONFIRMED) from None
