"""Ordinary Dispatch SQLite handles participate in first-enrollment exclusion."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, TypeVar, overload
from weakref import WeakSet

from .queue_writer_epoch import WriterEpochRefused, acquire_legacy_writer

_Cursor = TypeVar("_Cursor", bound=sqlite3.Cursor)
_CONNECTION_METHODS = frozenset(
    name for name in dir(sqlite3.Connection)
    if not name.startswith("_") and name != "interrupt" and callable(getattr(sqlite3.Connection, name))
)
_CURSOR_METHODS = frozenset(
    name for name in dir(sqlite3.Cursor)
    if not name.startswith("_") and callable(getattr(sqlite3.Cursor, name))
)


def _thread_bound(method: Callable[..., Any], check: Callable[[], None]) -> Callable[..., Any]:
    @wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        check()
        return method(*args, **kwargs)

    return call


class _LegacyCursor(sqlite3.Cursor):
    _writer: LegacyConnection | None = None

    def _require_legacy_thread(self) -> None:
        if self._writer is not None:
            self._writer._require_legacy_thread()

    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if name in _CURSOR_METHODS and self._writer is not None and self._writer._legacy_thread is not None:
            return _thread_bound(value, self._require_legacy_thread)
        return value

    def __iter__(self) -> _LegacyCursor:
        self._require_legacy_thread()
        return self

    def __next__(self) -> Any:
        self._require_legacy_thread()
        return super().__next__()

    def close(self) -> None:
        self._require_legacy_thread()
        self._close_native()

    def _close_native(self) -> None:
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
            self._close_native()


class LegacyConnection(sqlite3.Connection):
    _legacy_writer_fd: int | None = None
    _legacy_thread: threading.Thread | None = None
    _legacy_collecting = False

    def _require_legacy_thread(self) -> None:
        if self._legacy_thread is not None and self._legacy_thread is not threading.current_thread():
            raise sqlite3.ProgrammingError("ordinary queue connection belongs to another thread")

    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if name in _CONNECTION_METHODS and self._legacy_thread is not None:
            return _thread_bound(value, self._require_legacy_thread)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        if name in {"autocommit", "isolation_level"}:
            self._require_legacy_thread()
        super().__setattr__(name, value)

    def __enter__(self) -> LegacyConnection:
        self._require_legacy_thread()
        super().__enter__()
        return self

    def __exit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> Literal[False]:
        self._require_legacy_thread()
        return super().__exit__(kind, exc, tb)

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
                self._close_native()

    @overload
    def cursor(self, factory: None = None) -> sqlite3.Cursor: ...

    @overload
    def cursor(self, factory: Callable[[sqlite3.Connection], _Cursor]) -> _Cursor: ...

    def cursor(self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None = None) -> sqlite3.Cursor:
        if self._legacy_writer_fd is None:
            return super().cursor() if factory is None else super().cursor(factory)
        self._require_legacy_thread()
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
        self._require_legacy_thread()
        self._close_native()

    def _close_native(self) -> None:
        if self._legacy_writer_fd is None:
            super().close()
            return
        with self._legacy_mutex:
            self._legacy_collecting = False
            for cursor in tuple(self._legacy_cursors):
                cursor._close_native()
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
                    self._close_native()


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
