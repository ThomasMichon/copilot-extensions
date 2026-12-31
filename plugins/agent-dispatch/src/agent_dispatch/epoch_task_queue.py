"""Receiver opt-in for holding queue writer authority across actual connections."""

from __future__ import annotations

import os
import sqlite3
import threading
from types import TracebackType
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, TypeVar, overload
from weakref import WeakSet

from .assignment_workspace import RelationshipWriter
from .queue import TaskQueue, _ClosingConnection, _PooledConnection
from .queue_common import CreationOutcome, Task, _BUSY_TIMEOUT_MS
from .queue_writer_epoch import QueueWriterAccess, QueueWriterLease, WriterEpochRefused

_Cursor = TypeVar("_Cursor", bound=sqlite3.Cursor)
_OPEN_LEASE: ContextVar[tuple[TaskQueue | None, QueueWriterLease]] = ContextVar("queue_open_lease")


class _EpochConnection(sqlite3.Connection):
    def __init__(self, _database: str, *args: Any, **kwargs: Any) -> None:
        # A previously prepared statement must not bypass checkout admission.
        _, lease = _OPEN_LEASE.get()
        lease.verify_database()
        kwargs["cached_statements"] = 0
        kwargs["uri"] = True
        namespace = lease.retain_namespace()
        try:
            super().__init__(lease.database.as_uri() + "?mode=rw", *args, **kwargs)
            try:
                main = super().execute("PRAGMA database_list").fetchone()
                if main is None or main[1] != "main" or Path(main[2]) != lease.database:
                    raise WriterEpochRefused("queue writer database changed")
                lease.verify_database()
            except BaseException:
                super().close()
                raise
        except BaseException:
            os.close(namespace)
            raise
        self._namespace_fd: int | None = namespace
        self._epoch_lock = threading.Lock()
        self._epoch_lease: QueueWriterLease | None = None
        self._epoch_owner: tuple[int, threading.Thread] | None = None
        self._cursors: WeakSet[sqlite3.Cursor] = WeakSet()

    @overload
    def cursor(self, factory: None = None) -> sqlite3.Cursor: ...

    @overload
    def cursor(self, factory: Callable[[sqlite3.Connection], _Cursor]) -> _Cursor: ...

    def cursor(self, factory: Callable[[sqlite3.Connection], sqlite3.Cursor] | None = None) -> sqlite3.Cursor:
        if factory is not None and factory is not sqlite3.Cursor:
            raise WriterEpochRefused("writer checkout requires native SQLite cursors")
        cursor = super().cursor()
        self._cursors.add(cursor)
        return cursor

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        return self.cursor().executescript(sql_script)

    def finish_cursors(self) -> None:
        # RETURNING statements can still commit during finalization even when
        # SQLite reports that no explicit transaction is active.
        for cursor in tuple(self._cursors):
            cursor.close()
            self._cursors.discard(cursor)

    def bind_epoch(self, lease: QueueWriterLease) -> None:
        with self._epoch_lock:
            if self._epoch_lease is not None:
                raise WriterEpochRefused("queue connection already holds a writer checkout")
            self.set_authorizer(self._authorize_epoch)
            self._epoch_lease = lease
            self._epoch_owner = (os.getpid(), threading.current_thread())

    def _authorize_epoch(self, _action: int, *_details: str | None) -> int:
        with self._epoch_lock:
            if self._epoch_lease is not None and self._epoch_owner == (os.getpid(), threading.current_thread()):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def release_epoch(self) -> None:
        with self._epoch_lock:
            lease, self._epoch_lease = self._epoch_lease, None
            self._epoch_owner = None
            if lease is not None:
                lease.close()

    def close(self) -> None:
        self.finish_cursors()
        super().close()
        with self._epoch_lock:
            namespace, self._namespace_fd = self._namespace_fd, None
            if namespace is not None:
                os.close(namespace)
        self.release_epoch()


class _EpochClosingConnection(_ClosingConnection, _EpochConnection):
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        self.finish_cursors()
        return super().__exit__(exc_type, exc_value, traceback)


class _EpochPooledConnection(_PooledConnection, _EpochConnection):
    def close(self) -> None:
        self.finish_cursors()
        try:
            super().close()
        finally:
            self.release_epoch()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        self.finish_cursors()
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.release_epoch()


def open_epoch_store_connection(
    epoch: QueueWriterAccess, *, prepare: Callable[[QueueWriterLease], None],
) -> _EpochConnection:
    """Open a long-lived store handle with no admitted SQLite operation outstanding."""
    lease = epoch.acquire()
    context = _OPEN_LEASE.set((None, lease))
    try:
        prepare(lease)
        connection = sqlite3.connect(
            str(epoch.database), isolation_level=None, check_same_thread=False,
            factory=_EpochConnection,
        )
        try:
            connection.set_authorizer(connection._authorize_epoch)
        except BaseException:
            connection.close()
            raise
        return connection
    finally:
        _OPEN_LEASE.reset(context)
        lease.close()


@contextmanager
def epoch_store_checkout(epoch: QueueWriterAccess, *, timeout: float) -> Iterator[sqlite3.Connection]:
    """Keep side-store writer and namespace custody until SQLite actually closes."""
    lease = epoch.acquire()
    context = _OPEN_LEASE.set((None, lease))
    try:
        connection = sqlite3.connect(
            str(epoch.database), timeout=timeout, isolation_level=None, factory=_EpochConnection,
        )
    except BaseException:
        lease.close()
        raise
    finally:
        _OPEN_LEASE.reset(context)
    try:
        connection.bind_epoch(lease)
    except BaseException:
        try:
            connection.close()
        finally:
            lease.close()
        raise
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class EpochTaskQueue(TaskQueue):
    """Run the actual TaskQueue operations under a receiver's explicit writer epoch."""

    def __init__(
        self,
        epoch: QueueWriterAccess,
        *,
        worker_admission: Callable[[], None] | None = None,
        relationship_writer: RelationshipWriter | None = None,
        relationship_authority: str | None = None,
        reuse_connections: bool = False,
    ) -> None:
        self._writer_epoch = epoch
        super().__init__(
            epoch.database, worker_admission=worker_admission,
            relationship_writer=relationship_writer, relationship_authority=relationship_authority,
            reuse_connections=reuse_connections,
        )

    @property
    def writer_epoch(self) -> QueueWriterAccess:
        return self._writer_epoch

    def create(self, title: str, **kwargs: Any) -> Task | CreationOutcome:
        # Creation may spill a committed payload and re-read its result
        # after the first transaction; neither may outlive writer admission.
        lease = self._writer_epoch.acquire()
        try:
            return super().create(title, **kwargs)
        finally:
            lease.close()

    def _sqlite_connect(
        self, *, factory: type[sqlite3.Connection], check_same_thread: bool,
    ) -> sqlite3.Connection:
        return sqlite3.connect(
            self.db_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None,
            factory=factory, check_same_thread=check_same_thread,
        )

    def _open_connection(
        self, *, factory: type[sqlite3.Connection], check_same_thread: bool = True,
        configure_wal: bool = True,
    ) -> sqlite3.Connection:
        pending = _OPEN_LEASE.get(None)
        inherited = pending is not None and pending[0] is self
        connection = _EpochPooledConnection if inherited and factory is _PooledConnection else _EpochClosingConnection

        def open_handle() -> sqlite3.Connection:
            return super(EpochTaskQueue, self)._open_connection(
                factory=connection, check_same_thread=check_same_thread, configure_wal=configure_wal,
            )

        return open_handle() if inherited else self._admit_connection(open_handle)

    def _connect(self) -> sqlite3.Connection:
        return self._admit_connection(super()._connect)

    def _admit_connection(self, connect: Callable[[], sqlite3.Connection]) -> sqlite3.Connection:
        # Hold authority even during the base connection setup's SQLite pragmas.
        lease = self._writer_epoch.acquire()
        context = _OPEN_LEASE.set((self, lease))
        try:
            conn = connect()
            assert isinstance(conn, _EpochConnection)
            try:
                lease.verify_database()
                conn.bind_epoch(lease)
            except BaseException:
                conn.close()
                raise
        except BaseException:
            lease.close()
            raise
        finally:
            _OPEN_LEASE.reset(context)
        return conn
