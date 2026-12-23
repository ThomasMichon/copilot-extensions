"""Bounded multi-segment in-place log rotation for resident daemons."""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from ._daemon_instance_owner import _creation_attributes, mkdir_private

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3
MAX_BACKUP_COUNT = 20
MAX_BYTES_ENV = "COPILOT_EXTENSIONS_DAEMON_LOG_MAX_BYTES"
BACKUP_COUNT_ENV = "COPILOT_EXTENSIONS_DAEMON_LOG_BACKUPS"
_LOG_MODE = 0o600
_LOG_DIR_MODE = 0o700
_COPY_CHUNK_BYTES = 65536
_LOCK_RETRY_DEADLINE_S = 2.0
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _rotation_guard(path: Path, *, blocking: bool = False) -> Iterator[bool]:
    """Serialize rotations and guarded appends per path across threads and processes."""
    tlock = _thread_lock_for(path)
    if not tlock.acquire(blocking=blocking):
        yield False
        return
    lock_path = path.with_name(f".{path.name}.rotate.lock")
    fd = -1
    file_locked = False
    try:
        if _is_symlink(lock_path):
            yield False
            return
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(lock_path, flags, _LOG_MODE)
            fchmod = getattr(os, "fchmod", None)
            if os.name == "posix" and fchmod is not None:
                if os.fstat(fd).st_mode & 0o077:
                    fchmod(fd, _LOG_MODE)
            deadline = time.monotonic() + (_LOCK_RETRY_DEADLINE_S if blocking else 0.0)
            while True:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    file_locked = True
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline:
                        break
                    time.sleep(0.005)
        except OSError:
            file_locked = False
        yield file_locked
    finally:
        if file_locked and fd >= 0:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tlock.release()


def configured_max_bytes(default: int = DEFAULT_MAX_BYTES) -> int:
    """Resolve the per-segment byte cap from environment or fallback default."""
    raw = os.environ.get(MAX_BYTES_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return default
        if value > 0:
            return value
    return default


def configured_backup_count(default: int = DEFAULT_BACKUP_COUNT) -> int:
    """Resolve the rotated backup count (``.1``..``.N``) from environment or default."""
    raw = os.environ.get(BACKUP_COUNT_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return default
        if 0 <= value <= MAX_BACKUP_COUNT:
            return value
    return default


def _same_open_file(fd: int, target_stat: os.stat_result) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), target_stat)
    except OSError:
        return False


def _is_plain_regular_file(path: Path) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return st


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _prune_surplus_backups(log_path: Path, backup_count: int) -> None:
    """Remove numbered ``.N`` backups above ``backup_count`` without following symlinks."""
    prefix = f"{log_path.name}."
    try:
        entries = list(log_path.parent.iterdir())
    except OSError:
        return
    for candidate in entries:
        name = candidate.name
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix):]
        if not suffix.isdigit():
            continue
        if int(suffix) <= backup_count:
            continue
        if _is_plain_regular_file(candidate) is not None:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


def _shift_backups(log_path: Path, backup_count: int) -> bool:
    """Preflight all backup slots for symlinks before shifting ``.1``..``.(N-1)``."""
    for idx in range(1, backup_count + 1):
        if _is_symlink(log_path.with_name(f"{log_path.name}.{idx}")):
            return False
    for idx in range(backup_count - 1, 0, -1):
        src = log_path.with_name(f"{log_path.name}.{idx}")
        dst = log_path.with_name(f"{log_path.name}.{idx + 1}")
        if _is_plain_regular_file(src) is not None:
            os.replace(src, dst)
    return True


def _stage_tail_from_fd(
    log_path: Path, src_fd: int, size: int, max_bytes: int,
) -> Path:
    """Copy up to ``max_bytes`` of the tail from an open descriptor into a staged file."""
    staged = log_path.with_name(f".{log_path.name}.{os.getpid()}.{secrets.token_hex(4)}.1.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    staged_fd = os.open(staged, flags, _LOG_MODE)
    try:
        dst_stream = os.fdopen(staged_fd, "wb")
    except BaseException:
        try:
            os.close(staged_fd)
        except OSError:
            pass
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        with dst_stream as dst:
            fchmod = getattr(os, "fchmod", None)
            if os.name == "posix" and fchmod is not None:
                fchmod(dst.fileno(), _LOG_MODE)
            remaining = min(size, max_bytes)
            os.lseek(src_fd, size - remaining if size > remaining else 0, os.SEEK_SET)
            while remaining > 0:
                chunk = os.read(src_fd, min(_COPY_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
    except BaseException:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return staged


def _stage_tail_snapshot(log_path: Path, size: int, max_bytes: int) -> Path:
    """Copy up to ``max_bytes`` of the tail into a private staged temp file."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(log_path, flags)
    try:
        return _stage_tail_from_fd(log_path, src_fd, size, max_bytes)
    finally:
        os.close(src_fd)


def _open_exclusive_windows(path: Path) -> int | None:
    """Open ``path`` exclusively on Windows (share mode 0); return None if busy."""
    if sys.platform != "win32":
        return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ | GENERIC_WRITE with dwShareMode=0 fails with ERROR_SHARING_VIOLATION
    # if any incumbent daemon still holds an open handle to this log file.
    handle = kernel.CreateFileW(
        str(path), 0x80000000 | 0x40000000, 0, None, 3, 0x00000080 | 0x00200000, None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        return None
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        kernel.CloseHandle(handle)
        return None


def rotate_daemon_log_before_open(
    log_file: str | Path,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> bool:
    """Windows launch-time rotation: rotate only when no other handle holds the log open."""
    if sys.platform != "win32":
        return False
    path = Path(log_file)
    limit = configured_max_bytes() if max_bytes is None else int(max_bytes)
    backups = configured_backup_count() if backup_count is None else int(backup_count)
    if limit <= 0 or backups < 0:
        return False
    initial = _is_plain_regular_file(path)
    if initial is None or initial.st_size < limit:
        return False
    with _rotation_guard(path) as acquired:
        if not acquired:
            return False
        fd = _open_exclusive_windows(path)
        if fd is None:
            return False
        staged: Path | None = None
        try:
            target_stat = os.fstat(fd)
            if not stat.S_ISREG(target_stat.st_mode) or target_stat.st_size < limit:
                return False
            if backups >= 1:
                staged = _stage_tail_from_fd(path, fd, target_stat.st_size, limit)
                if not _shift_backups(path, backups):
                    staged.unlink(missing_ok=True)
                    return False
                os.replace(staged, path.with_name(f"{path.name}.1"))
                staged = None
            _prune_surplus_backups(path, backups)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            return True
        except OSError:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def rotate_open_daemon_log(log_file: str | Path, stream: Any) -> bool:
    """POSIX launch-time rotation on an already-tightened O_APPEND stream (fail-open)."""
    if sys.platform == "win32":
        return False
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    if not isinstance(fd, int) or fd < 0:
        return False
    try:
        limit = configured_max_bytes()
        if os.fstat(fd).st_size < limit:
            return False
        return rotate_live_log(log_file, max_bytes=limit, streams=(stream,))
    except OSError:
        return False


def _matching_stream_fds(
    active_streams: tuple[Any, ...], target_stat: os.stat_result,
) -> list[int]:
    matched_fds: list[int] = []
    for stream in active_streams:
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        if not isinstance(fd, int) or fd < 0:
            continue
        if _same_open_file(fd, target_stat):
            matched_fds.append(fd)
    return matched_fds


def _open_posix_daemon_log(log_file: str) -> BinaryIO:
    os.makedirs(os.path.dirname(log_file), mode=_LOG_DIR_MODE, exist_ok=True)

    def opener(path: str, flags: int) -> int:
        return os.open(path, flags, _LOG_MODE)

    stream = open(log_file, "ab", opener=opener)
    try:
        fd = stream.fileno()
        if os.name == "posix" and os.fstat(fd).st_mode & 0o077:
            getattr(os, "fchmod")(fd, _LOG_MODE)
    except BaseException:
        stream.close()
        raise
    return stream


def open_append_daemon_log(log_file: str | Path) -> BinaryIO:
    """Open a daemon capture log with OS-level atomic append semantics.

    On Windows, opens via ``CreateFileW`` with ``FILE_APPEND_DATA | SYNCHRONIZE``
    (omitting ``FILE_WRITE_DATA``) so the kernel appends every write at current
    EOF even across concurrent generations and external in-place truncations,
    avoiding stale-offset NUL padding. New log parents and files grant explicit
    access to TokenUser; existing permissions are not rewritten. On POSIX,
    a missing parent is created ``0700`` and the log is tightened to ``0600``
    before the daemon can write to it.
    """
    path_str = os.fspath(log_file)
    if sys.platform != "win32":
        return _open_posix_daemon_log(path_str)

    import ctypes
    import msvcrt
    from ctypes import wintypes

    parent = Path(path_str).parent
    if parent != Path(".") and not parent.is_dir():
        mkdir_private(parent, parents=True, exist_ok=True)
    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    def opener(target: str, _flags: int) -> int:
        # FILE_APPEND_DATA (0x4) | SYNCHRONIZE (0x100000), share R|W|D (7), OPEN_ALWAYS (4)
        invalid = ctypes.c_void_p(-1).value
        deadline = time.monotonic() + _LOCK_RETRY_DEADLINE_S
        with _creation_attributes(directory=False) as attributes:
            while True:
                handle = kernel.CreateFileW(
                    target, 0x0004 | 0x00100000, 7, ctypes.byref(attributes), 4, 0x00000080, None,
                )
                if handle is not None and handle != invalid:
                    break
                err = ctypes.get_last_error()
                if err != 32 or time.monotonic() >= deadline:
                    raise ctypes.WinError(err)
                time.sleep(0.01)
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY | os.O_APPEND)
        except BaseException:
            kernel.CloseHandle(handle)
            raise

    return open(path_str, "ab", opener=opener)


def _rotate_under_guard(
    path: Path,
    *,
    limit: int,
    backups: int,
    active_streams: tuple[Any, ...],
    require_stream_match: bool,
) -> bool:
    for stream in active_streams:
        try:
            stream.flush()
        except OSError:
            pass
    target_stat = _is_plain_regular_file(path)
    if target_stat is None or target_stat.st_size < limit:
        return False

    matched_fds = _matching_stream_fds(active_streams, target_stat)
    if require_stream_match and not matched_fds:
        return False

    staged: Path | None = None
    if backups >= 1:
        try:
            staged = _stage_tail_snapshot(path, target_stat.st_size, limit)
            if not _shift_backups(path, backups):
                staged.unlink(missing_ok=True)
                return False
            os.replace(staged, path.with_name(f"{path.name}.1"))
            staged = None
        except OSError:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
    _prune_surplus_backups(path, backups)

    truncated = False
    for fd in matched_fds:
        if not truncated:
            try:
                os.ftruncate(fd, 0)
                truncated = True
            except OSError:
                continue
        try:
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            pass

    if not truncated:
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = -1
        try:
            fd = os.open(path, flags)
            if not _same_open_file(fd, target_stat):
                return False
            os.ftruncate(fd, 0)
            truncated = True
        except OSError:
            return False
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return truncated


def append_and_rotate_log(
    log_path: Path | str,
    data: bytes,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
) -> bool:
    """Append ``data`` and rotate if oversized under one serialized per-path guard.

    Returns True when the log was rotated after appending ``data``.
    """
    path = Path(log_path)
    limit = configured_max_bytes() if max_bytes is None else int(max_bytes)
    backups = configured_backup_count() if backup_count is None else int(backup_count)
    with _rotation_guard(path, blocking=True) as acquired:
        if not acquired:
            raise TimeoutError(f"log rotation lock unavailable for {path}")
        with path.open("ab") as stream:
            stream.write(data)
            stream.flush()
        if limit <= 0 or backups < 0:
            return False
        return _rotate_under_guard(
            path,
            limit=limit,
            backups=backups,
            active_streams=(),
            require_stream_match=False,
        )


def rotate_live_log(
    log_path: Path | str,
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    streams: Iterable[Any] | None = None,
    require_stream_match: bool = False,
) -> bool:
    """Split an oversized daemon log into ``.1``..``.N`` backups and truncate in place."""
    path = Path(log_path)
    limit = configured_max_bytes() if max_bytes is None else int(max_bytes)
    backups = configured_backup_count() if backup_count is None else int(backup_count)
    if limit <= 0 or backups < 0:
        return False

    active_streams = tuple(
        stream for stream in (streams if streams is not None else (sys.stdout, sys.stderr))
        if stream is not None
    )
    for stream in active_streams:
        try:
            stream.flush()
        except OSError:
            pass

    initial_stat = _is_plain_regular_file(path)
    if initial_stat is None or initial_stat.st_size < limit:
        return False

    with _rotation_guard(path) as acquired:
        if not acquired:
            return False
        return _rotate_under_guard(
            path,
            limit=limit,
            backups=backups,
            active_streams=active_streams,
            require_stream_match=require_stream_match,
        )
