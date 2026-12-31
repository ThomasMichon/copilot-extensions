"""Ordinary Dispatch SQLite handles participate in first-enrollment exclusion."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from .queue_writer_epoch import WriterEpochRefused, acquire_legacy_writer


class LegacyConnection(sqlite3.Connection):
    _legacy_writer_fd: int | None = None

    def close(self) -> None:
        super().close()
        if self._legacy_writer_fd is not None:
            fd, self._legacy_writer_fd = self._legacy_writer_fd, None
            os.close(fd)


def open_legacy_connection(
    path: Path | str, *, factory: type[sqlite3.Connection] = sqlite3.Connection,
    timeout: float = 5.0, isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
    check_same_thread: bool = True,
    prepare: Callable[[Path], None] | None = None,
) -> sqlite3.Connection:
    if sys.platform != "linux" or str(path) == ":memory:":
        if prepare is not None:
            prepare(Path(path))
        return sqlite3.connect(
            str(path), timeout=timeout, isolation_level=isolation_level,
            check_same_thread=check_same_thread, factory=factory,
        )
    if factory is sqlite3.Connection:
        factory = LegacyConnection
    if not issubclass(factory, LegacyConnection):
        raise WriterEpochRefused("ordinary queue connection must retain writer admission")
    database = Path(path).resolve()
    fd = acquire_legacy_writer(database)
    try:
        if prepare is not None:
            prepare(database)
        connection = sqlite3.connect(
            str(database), timeout=timeout, isolation_level=isolation_level,
            check_same_thread=check_same_thread, factory=factory,
        )
    except BaseException:
        os.close(fd)
        raise
    connection._legacy_writer_fd = fd
    return connection
