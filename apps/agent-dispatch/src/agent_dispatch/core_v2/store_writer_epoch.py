"""Fence the supervisor's persistent SQLite handle at its existing store lock."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from types import TracebackType

from ..epoch_task_queue import open_epoch_store_connection
from ..legacy_writer_admission import FirstEnrollmentAdmission
from ..queue_writer_epoch import (
    QueueWriterAccess,
    QueueWriterEpoch,
    QueueWriterLease,
    WriterEpochRefused,
    _database_identity,
)
from .store_connection import configure_connection, open_ordinary_store


def _tighten_file(fd: int, owner: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner:
        raise WriterEpochRefused("supervisor queue file is not owner-bound")
    if stat.S_IMODE(info.st_mode) != 0o600:
        # Use the pinned O_PATH handle without opening and dropping SQLite's locks.
        os.chmod(f"/proc/self/fd/{fd}", 0o600)


def _tighten_epoch_files(lease: QueueWriterLease) -> None:
    if sys.platform != "linux":
        raise WriterEpochRefused("supervisor queue writer epochs require Linux")
    owner = os.getuid()
    lease.verify_database()
    _tighten_file(lease.database_fd, owner)
    for suffix in ("-wal", "-shm"):
        try:
            fd = os.open(f"{lease.database}{suffix}", os.O_PATH | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            _tighten_file(fd, owner)
        finally:
            os.close(fd)
    lease.verify_database()


class StoreWriterEpoch:
    """Keep admission across each outer operation and all of its nested calls."""

    def __init__(self, epoch: QueueWriterAccess) -> None:
        self._epoch = epoch
        self._lock = threading.RLock()
        self._depth = 0
        self._closed = False
        self.connection = open_epoch_store_connection(epoch, prepare=_tighten_epoch_files)

    def tighten_permissions(self) -> None:
        lease = self._epoch.acquire()
        try:
            _tighten_epoch_files(lease)
        finally:
            lease.close()

    def __enter__(self) -> None:
        self._lock.acquire()
        try:
            if self._closed:
                raise WriterEpochRefused("supervisor queue handle is closed")
            if not self._depth:
                lease = self._epoch.acquire()
                try:
                    self.connection.bind_epoch(lease)
                except BaseException:
                    lease.close()
                    raise
            self._depth += 1
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, exc_type: object, _value: object, _traceback: object) -> None:
        try:
            self._depth -= 1
            if self._depth:
                return
            try:
                self.connection.finish_cursors()
                if self.connection.in_transaction:
                    self.connection.rollback()
                    if exc_type is None:
                        raise WriterEpochRefused("supervisor queue operation did not settle its transaction")
            except BaseException:
                self.connection.close()
                self._closed = True
                raise
            finally:
                self.connection.release_epoch()
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            if self._depth:
                raise WriterEpochRefused("supervisor queue operation is still active")
            if not self._closed:
                self.connection.close()
                self._closed = True


def _legacy_database_path(path: Path) -> Path:
    if sys.platform != "linux" or path.resolve() != path.absolute():
        raise WriterEpochRefused("first enrollment requires a canonical Linux supervisor database")
    return path.absolute()


class FirstEnrollmentStoreLock:
    """Keep the store's existing lock boundary while replacing its SQLite handle."""

    def __init__(self, path: Path, admission: FirstEnrollmentAdmission) -> None:
        self._path = _legacy_database_path(path)
        self._admission = admission
        self._raw_lock = threading.RLock()
        self._scopes: list[ExitStack] = []
        self._epoch: StoreWriterEpoch | None = None
        self._closed = False
        self._legacy_identity = _database_identity(self._path)
        self.connection = open_ordinary_store(self._path)
        try:
            if _database_identity(self._path) != self._legacy_identity:
                raise WriterEpochRefused("legacy supervisor database changed during checkout")
        except BaseException:
            self.connection.close()
            raise

    def __enter__(self) -> None:
        with ExitStack() as stack:
            stack.enter_context(self._raw_lock)
            if self._closed:
                raise WriterEpochRefused("legacy supervisor queue handle is closed")
            stack.enter_context(self._epoch if self._epoch is not None else self._admission.checkout())
            self._scopes.append(stack.pop_all())

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self._scopes.pop().__exit__(kind, exc, tb)

    def close(self) -> None:
        with self._raw_lock:
            if self._scopes:
                raise WriterEpochRefused("supervisor queue operation is still active")
            if self._closed:
                return
            if self._epoch is None:
                self.connection.close()
            else:
                self._epoch.close()
            self._closed = True

    def close_for_enrollment(self) -> None:
        self._admission.require_closing()
        self.close()

    @contextmanager
    def transition(self, attempt: str, epoch: QueueWriterEpoch) -> Iterator[sqlite3.Connection]:
        self._admission.require_closed(attempt)
        with self._raw_lock:
            if not self._closed or self._epoch is not None or epoch.database != self._path:
                raise WriterEpochRefused("legacy supervisor is not closed for the selected writer epoch")
            with closing(epoch.acquire()) as lease:
                lease.confirm_first_enrollment(attempt, self._legacy_identity)
                replacement = StoreWriterEpoch(epoch)
                try:
                    with replacement:
                        configure_connection(replacement.connection)
                        replacement.tighten_permissions()
                    yield replacement.connection
                except BaseException:
                    replacement.close()
                    raise
                self._epoch = replacement
                self._closed = False
