"""Fence the supervisor's persistent SQLite handle at its existing store lock."""

from __future__ import annotations

import os
import stat
import sys
import threading

from ..epoch_task_queue import open_epoch_store_connection
from ..queue_writer_epoch import QueueWriterAccess, QueueWriterLease, WriterEpochRefused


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
