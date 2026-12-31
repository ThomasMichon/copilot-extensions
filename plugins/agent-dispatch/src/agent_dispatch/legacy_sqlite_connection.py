"""Ordinary Dispatch SQLite handles participate in first-enrollment exclusion."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar, overload
from weakref import WeakSet

from .queue_writer_epoch import WriterEpochRefused, acquire_legacy_writer

_Cursor = TypeVar("_Cursor", bound=sqlite3.Cursor)


class _LegacyCursor(sqlite3.Cursor):
    _writer: LegacyConnection | None = None

    def close(self) -> None:
        writer = self._writer
        if writer is None:
            super().close()
            return
        with writer._legacy_mutex:
            super().close()
            if self._writer is writer:
                self._writer = None
                writer._finish_legacy_cursor(self)

    def __del__(self) -> None:
        if self._writer is not None:
            self.close()


class LegacyConnection(sqlite3.Connection):
    _legacy_writer_fd: int | None = None
    _legacy_thread: threading.Thread | None = None
    _legacy_collecting = False

    def _bind_legacy_writer(self, fd: int, *, check_same_thread: bool) -> None:
        self._legacy_mutex = threading.RLock()
        self._legacy_cursors: WeakSet[_LegacyCursor] = WeakSet()
        self._legacy_outstanding = 0
        self._legacy_thread = threading.current_thread() if check_same_thread else None
        self._legacy_writer_fd = fd

    def _finish_legacy_cursor(self, cursor: _LegacyCursor) -> None:
        with self._legacy_mutex:
            self._legacy_cursors.discard(cursor)
            self._legacy_outstanding -= 1
            if self._legacy_collecting and not self._legacy_outstanding:
                LegacyConnection.close(self)

    @overload
    def cursor(self, factory: None = None) -> sqlite3.Cursor: ...

    @overload
    def cursor(self, factory: Callable[[sqlite3.Connection], _Cursor]) -> _Cursor: ...

    def cursor(self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None = None) -> sqlite3.Cursor:
        if self._legacy_writer_fd is None:
            return super().cursor() if factory is None else super().cursor(factory)
        if self._legacy_thread is not None and self._legacy_thread is not threading.current_thread():
            raise sqlite3.ProgrammingError("ordinary queue connection belongs to another thread")
        if factory is not None and factory is not sqlite3.Cursor:
            raise WriterEpochRefused("ordinary queue connection requires tracked SQLite cursors")
        with self._legacy_mutex:
            cursor = super().cursor(_LegacyCursor)
            self._legacy_cursors.add(cursor)
            self._legacy_outstanding += 1
            cursor._writer = self
            return cursor

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        if self._legacy_writer_fd is None:
            return super().execute(sql, parameters)
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        if self._legacy_writer_fd is None:
            return super().executemany(sql, parameters)
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        if self._legacy_writer_fd is None:
            return super().executescript(sql_script)
        return self.cursor().executescript(sql_script)

    def close(self) -> None:
        if self._legacy_writer_fd is None:
            super().close()
            return
        with self._legacy_mutex:
            self._legacy_collecting = False
            for cursor in tuple(self._legacy_cursors):
                cursor.close()
            if self._legacy_outstanding:
                raise WriterEpochRefused("ordinary queue still has unsettled SQLite cursors")
            super().close()
            if self._legacy_writer_fd is not None:
                fd, self._legacy_writer_fd = self._legacy_writer_fd, None
                os.close(fd)

    def __del__(self) -> None:
        if self._legacy_writer_fd is not None:
            with self._legacy_mutex:
                # Cyclic GC can clear the weak cursor references before finalizers.
                self._legacy_collecting = True
                if not self._legacy_outstanding:
                    LegacyConnection.close(self)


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
            # The physical handle may be finalized by the GC thread.
            check_same_thread=False, factory=factory,
        )
        connection._bind_legacy_writer(fd, check_same_thread=check_same_thread)
    except BaseException:
        os.close(fd)
        raise
    return connection
