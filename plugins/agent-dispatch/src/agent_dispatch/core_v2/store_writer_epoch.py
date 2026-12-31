"""Fence the supervisor's persistent SQLite handle at its existing store lock."""

from __future__ import annotations

import threading

from ..epoch_task_queue import open_epoch_store_connection
from ..queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused


class StoreWriterEpoch:
    """Keep admission across each outer operation and all of its nested calls."""

    def __init__(self, epoch: QueueWriterEpoch) -> None:
        self._epoch = epoch
        self._lock = threading.RLock()
        self._depth = 0
        self._closed = False
        self.connection = open_epoch_store_connection(epoch)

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
