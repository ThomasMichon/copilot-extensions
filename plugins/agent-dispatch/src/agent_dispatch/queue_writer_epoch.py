"""Opt-in queue writer epochs held for the lifetime of a SQLite operation."""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .queue_records import TaskError


class WriterEpochRefused(TaskError):
    """The queue cannot establish the expected writer generation."""


class WriterEpochTransferUnconfirmed(WriterEpochRefused):
    """Some enrolled writer markers may have changed; never replay blindly."""


def _lock_file(database: Path) -> Path:
    if not database.is_absolute() or database.resolve() != database:
        raise WriterEpochRefused("writer epoch requires a canonical queue path")
    return database.with_name(f"{database.name}.writer-epoch.lock")


def _namespace_lock(database: Path) -> Path:
    return database.with_name(f"{database.name}.writer-namespace.lock")


def require_unenrolled_queue(database: Path) -> None:
    """Prevent ordinary startup from opening a queue with explicit epoch custody."""
    if sys.platform != "linux":
        return
    try:
        lock = _lock_file(database.resolve())
    except (OSError, RuntimeError):
        raise WriterEpochRefused("queue writer enrollment cannot be inspected") from None
    for marker in (lock, lock.with_suffix("")):
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise WriterEpochRefused("queue writer enrollment cannot be inspected") from None
        raise WriterEpochRefused("queue has a selected writer epoch; ordinary startup refused")


def _database_identity(database: Path) -> tuple[int, int]:
    info = database.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise WriterEpochRefused("writer epoch requires an ordinary queue database")
    return info.st_dev, info.st_ino


def _open_lock(path: Path, *, shared: bool, create: bool = False) -> int:
    if sys.platform != "linux":
        raise WriterEpochRefused("queue writer epochs are unavailable on this platform")
    import fcntl

    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    fd = -1
    try:
        fd = os.open(path, flags, 0o600)
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1
            or not os.path.samestat(info, path.lstat())
        ):
            raise WriterEpochRefused("queue writer epoch file is not owner-bound")
        return fd
    except (OSError, WriterEpochRefused):
        if fd >= 0:
            os.close(fd)
        raise WriterEpochRefused("queue writer epoch custody is unavailable") from None


def _read(path: Path) -> tuple[int, tuple[int, int]]:
    if sys.platform != "linux":
        raise WriterEpochRefused("queue writer epochs are unavailable on this platform")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1
            or not os.path.samestat(info, path.lstat())
        ):
            raise WriterEpochRefused("queue writer epoch is unconfirmed")
        data = stream.read(65)
    if re.fullmatch(rb"[1-9][0-9]{0,18} [0-9]{1,20} [0-9]{1,20}\n", data) is None:
        raise WriterEpochRefused("queue writer epoch is unconfirmed")
    epoch, device, inode = map(int, data.split())
    return epoch, (device, inode)


def _sync_parent(path: Path) -> None:
    if sys.platform != "linux":
        raise WriterEpochRefused("queue writer epochs are unavailable on this platform")
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _publish(path: Path, epoch: int, identity: tuple[int, int]) -> None:
    fd, filename = tempfile.mkstemp(prefix=".writer-epoch-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(f"{epoch} {identity[0]} {identity[1]}\n".encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        _sync_parent(path)
    finally:
        temporary.unlink(missing_ok=True)


def advance_writer_epoch(database: Path, *, previous: int | None, successor: int) -> None:
    """Publish a new epoch only after every admitted queue operation releases custody."""
    if sys.platform != "linux" or (
        type(successor) is not int or not 1 <= successor < 10**19
        or (previous is not None and (type(previous) is not int or not 1 <= previous < successor))
    ):
        raise WriterEpochRefused("queue writer epoch must strictly advance")
    lock = _lock_file(database)
    state = lock.with_suffix("")
    try:
        identity = _database_identity(database)
    except OSError:
        raise WriterEpochRefused("queue writer database is unavailable") from None
    fd = _open_lock(lock, shared=False, create=previous is None)
    try:
        if _database_identity(database) != identity:
            raise WriterEpochRefused("queue writer database changed")
        committed = os.pread(fd, 2, 0)
        if previous is None:
            if committed != b"" or (os.path.lexists(state) and _read(state) != (successor, identity)):
                raise WriterEpochRefused("queue writer epoch initialization is unconfirmed or complete")
        elif committed != b"A" or _read(state) != (previous, identity):
            raise WriterEpochRefused("queue writer epoch changed")
        _publish(state, successor, identity)
        if previous is None:
            if os.pwrite(fd, b"A", 0) != 1:
                raise WriterEpochRefused("queue writer epoch initialization is unconfirmed")
            os.fsync(fd)
    except OSError:
        raise WriterEpochRefused("queue writer epoch publication is unconfirmed") from None
    finally:
        os.close(fd)


def advance_enrolled_writer_epochs(
    databases: tuple[tuple[Path, tuple[int, int]], ...], *, previous: int, successor: int,
    before_publication: Callable[[], None],
) -> None:
    """Exclude every old checkout before publishing any member of an existing set."""
    if sys.platform != "linux" or (
        type(previous) is not int or type(successor) is not int or not 1 <= previous < successor < 10**19
        or not databases or len({identity for _, identity in databases}) != len(databases)
        or len({path for path, _ in databases}) != len(databases)
    ):
        raise WriterEpochRefused("writer transfer requires distinct enrolled databases and a newer epoch")
    staged: list[tuple[Path, tuple[int, int]]] = []
    with ExitStack() as stack:
        try:
            for path, identity in sorted(databases):
                lock = _lock_file(path)
                state = lock.with_suffix("")
                fd = _open_lock(lock, shared=False)
                stack.callback(os.close, fd)
                if (
                    _database_identity(path) != identity or os.pread(fd, 2, 0) != b"A"
                    or _read(state) != (previous, identity)
                ):
                    raise WriterEpochRefused("writer transfer predecessor custody changed")
                staged.append((state, identity))
        except OSError:
            raise WriterEpochRefused("writer transfer predecessor custody is unavailable") from None
        before_publication()
        try:
            for state, identity in staged:
                _publish(state, successor, identity)
        except OSError:
            raise WriterEpochTransferUnconfirmed("writer transfer publication is unconfirmed") from None


@contextmanager
def hold_queue_replacement(database: Path, *, expected_epoch: int) -> Iterator[None]:
    """Serialize a separately authorized namespace change against queue checkout."""
    if sys.platform != "linux" or type(expected_epoch) is not int or expected_epoch <= 0:
        raise WriterEpochRefused("queue replacement requires an exact writer epoch")
    lock = _lock_file(database)
    fd = _open_lock(lock, shared=False)
    try:
        try:
            if os.pread(fd, 2, 0) != b"A" or _read(lock.with_suffix("")) != (
                expected_epoch, _database_identity(database),
            ):
                raise WriterEpochRefused("queue replacement writer epoch changed")
        except OSError:
            raise WriterEpochRefused("queue replacement custody is unavailable") from None
        namespace = _open_lock(_namespace_lock(database), shared=False, create=True)
        try:
            yield
        finally:
            os.close(namespace)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class QueueWriterLease:
    database: Path
    lock_fd: int
    database_fd: int

    def retain_namespace(self) -> int:
        """Pin the SQLite/WAL namespace until the native connection actually closes."""
        return _open_lock(_namespace_lock(self.database), shared=True, create=True)

    def verify_database(self) -> None:
        try:
            same = os.path.samestat(self.database.lstat(), os.fstat(self.database_fd))
        except OSError:
            same = False
        if not same:
            raise WriterEpochRefused("queue writer database changed")

    def close(self) -> None:
        try:
            os.close(self.database_fd)
        finally:
            os.close(self.lock_fd)


class QueueWriterAccess(Protocol):
    """The store sees only its database and the admission for one checkout."""

    @property
    def database(self) -> Path: ...

    def acquire(self) -> QueueWriterLease: ...


@dataclass(frozen=True)
class QueueWriterEpoch:
    database: Path
    generation: int
    _pid: int = field(default_factory=os.getpid, init=False, repr=False)

    def acquire(self) -> QueueWriterLease:
        if sys.platform != "linux" or os.getpid() != self._pid or type(self.generation) is not int:
            raise WriterEpochRefused("queue writer epoch is not bound to this process")
        lock = _lock_file(self.database)
        fd = _open_lock(lock, shared=True)
        database_fd = -1
        try:
            path_flag = getattr(os, "O_PATH", 0)
            if not path_flag:
                raise WriterEpochRefused("queue identity descriptors are unavailable")
            # Closing a normal fd on this inode can drop SQLite's process locks.
            database_fd = os.open(self.database, path_flag | os.O_NOFOLLOW)
            info = os.fstat(database_fd)
            if os.pread(fd, 2, 0) != b"A" or _read(lock.with_suffix("")) != (
                self.generation, (info.st_dev, info.st_ino),
            ) or not stat.S_ISREG(info.st_mode):
                raise WriterEpochRefused("stale queue writer epoch")
            # A failed publisher can leave a visible marker or replacement.
            # Confirm both durable boundaries before letting SQLite start.
            os.fsync(fd)
            _sync_parent(lock)
            lease = QueueWriterLease(self.database, fd, database_fd)
            lease.verify_database()
            return lease
        except BaseException as exc:
            if database_fd >= 0:
                os.close(database_fd)
            os.close(fd)
            if isinstance(exc, OSError):
                raise WriterEpochRefused("queue writer epoch is unavailable") from None
            raise
