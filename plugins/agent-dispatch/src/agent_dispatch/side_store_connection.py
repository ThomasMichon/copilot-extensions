"""Use the exact side-store epoch without changing unenrolled SQLite behavior."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .legacy_sqlite_connection import open_legacy_connection
from .queue_writer_epoch import QueueWriterAccess, WriterEpochRefused, require_unenrolled_queue


@contextmanager
def open_side_store(
    path: Path, epoch: QueueWriterAccess | None, *, busy_timeout_ms: int,
) -> Iterator[sqlite3.Connection]:
    timeout = busy_timeout_ms / 1000
    if epoch is None:
        require_unenrolled_queue(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = open_legacy_connection(path, timeout=timeout, isolation_level=None)
        with closing(connection), connection:
            yield connection
    else:
        if path != epoch.database:
            raise WriterEpochRefused("side store does not match its selected writer epoch")
        from .epoch_task_queue import epoch_store_checkout

        with epoch_store_checkout(epoch, timeout=timeout) as connection:
            yield connection
