"""Bounded registry snapshots and private atomic record replacement."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
import contextlib
import errno
import os
from pathlib import Path
import re
import sys
import time
from typing import BinaryIO, Literal
import uuid

_ERROR_SHARING_VIOLATION = 32
_STAGING_SHARING_WAIT_SECONDS = 2.0


def _fdopen(
    descriptor: int, mode: Literal["rb", "r+b", "wb"], *, buffering: int = -1,
) -> BinaryIO:
    try:
        return os.fdopen(descriptor, mode, buffering=buffering)
    except BaseException as error:
        try:
            os.close(descriptor)
        except OSError as cleanup:
            raise error from cleanup
        raise


def expanded_path(path: Path) -> Path:
    if sys.platform != "win32" or ".." in path.parts:
        return path
    import ctypes
    from ctypes import wintypes

    # Expand DOS names without following junctions or symbolic links.
    expand = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    expand.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    expand.restype = wintypes.DWORD
    size = expand(str(path), None, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    length = expand(str(path), buffer, size)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= size:
        raise OSError("daemon path changed during name expansion")
    return Path(buffer.value)


@contextlib.contextmanager
def file_lock(
    path: Path, *, custody: contextlib.AbstractContextManager[None],
    plain: Callable[[Path], os.stat_result], remaining: Callable[[float | None], float | None],
    open_private: Callable[[Path, int, int], int], clock: Callable[[], float],
    pause: Callable[[float], object], wait_seconds: float = 0, deadline: float | None = None,
) -> Iterator[None]:
    with custody:
        try:
            plain(path)
        except FileNotFoundError:
            pass
        remaining(deadline)
        descriptor = open_private(
            path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
        with _fdopen(descriptor, "r+b", buffering=0) as stream:
            before = os.fstat(stream.fileno())
            if not os.path.samestat(before, plain(path)):
                raise OSError("daemon instance lock replaced")
            lock_deadline = clock() + wait_seconds
            if deadline is not None:
                lock_deadline = min(lock_deadline, deadline)
            while True:
                try:
                    remaining(deadline)
                    if sys.platform == "win32":
                        import msvcrt
                        stream.seek(1 << 30)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN) or clock() >= lock_deadline:
                        raise
                    pause(max(0, min(.005, lock_deadline - clock())))
            if not os.path.samestat(before, plain(path)):
                raise OSError("daemon instance lock replaced")
            remaining(deadline)
            yield


def _open_snapshot(path: Path) -> BinaryIO:
    if sys.platform != "win32":
        return path.open("rb")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # A read-only snapshot must allow the canonical writer to replace its name.
    # OPEN_REPARSE_POINT leaves indirection visible to the caller's identity check.
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x00200080, None)
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())
        raise
    return _fdopen(descriptor, "rb")


def read_record(
    path: Path, *, plain: Callable[[Path], os.stat_result], maximum: int, identity: re.Pattern[str],
) -> dict[str, str]:
    before = plain(path)
    with _open_snapshot(path) as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise OSError("daemon instance record replaced")
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("daemon instance record exceeds its bound")
    record: dict[str, str] = {}
    for line in raw.splitlines():
        key, value = line.split(b"\t")
        name = key.decode("ascii")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) or name in record:
            raise ValueError("invalid daemon instance field")
        record[name] = base64.b64decode(value, validate=True).decode("utf-8", errors="surrogateescape")
    if (
        record.get("schema") not in ("1", "2") or record.get("instance_id") != path.stem
        or not identity.fullmatch(record.get("instance_id", ""))
    ):
        raise ValueError("invalid daemon instance record identity")
    return record


def _replace_snapshot(
    staging: Path, path: Path, *, remaining: Callable[[], float] | None = None,
) -> None:
    """Publish ``staging`` over ``path``.

    ``remaining`` reports the caller's budget in seconds on its own clock. It
    is consulted before every attempt, before every retry and immediately
    before publication; it may raise to refuse publication after a deadline.
    """
    if sys.platform != "win32":
        if remaining is not None:
            remaining()
        os.replace(staging, path)
        return
    import ctypes
    from ctypes import wintypes

    encoded = str(path.absolute()).encode("utf-16-le")

    class RenameInformation(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD),
            ("root", wintypes.HANDLE),
            ("length", wintypes.DWORD),
            ("name", wintypes.WCHAR * (len(encoded) // 2 + 1)),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # Antivirus and indexing services open a just-closed file briefly. Share
    # read/delete so their handles do not block the rename, and wait out a
    # holder that denies delete instead of failing the publication. Callers
    # with a deadline cap this wait to their own remaining budget.
    retry_deadline = time.monotonic() + _STAGING_SHARING_WAIT_SECONDS

    def budget() -> float:
        left = retry_deadline - time.monotonic()
        return left if remaining is None else min(left, remaining())

    while True:
        if remaining is not None:
            remaining()
        handle = kernel.CreateFileW(str(staging), 0x10000, 0x5, None, 3, 0x00200080, None)
        if handle is not None and handle != ctypes.c_void_p(-1).value:
            break
        code = ctypes.get_last_error()
        left = budget() if code == _ERROR_SHARING_VIOLATION else 0
        if left <= 0:
            raise ctypes.WinError(code)
        time.sleep(min(.01, left))
    try:
        if remaining is not None:
            remaining()
        information = RenameInformation()
        # FileRenameInfoEx: atomic replacement while old read snapshots remain
        # valid. MoveFileEx/os.replace refuses an open destination even with
        # delete sharing. Neither unlink-first nor in-place writes are safe.
        information.flags = 3  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
        information.length = len(encoded)
        ctypes.memmove(
            ctypes.addressof(information) + RenameInformation.name.offset, encoded, len(encoded),
        )
        if not kernel.SetFileInformationByHandle(
            handle, 22, ctypes.byref(information), ctypes.sizeof(information),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def write_record(
    path: Path, record: dict[str, str], *, plain: Callable[[Path], os.stat_result],
    maximum: int, open_private: Callable[[Path, int, int], int],
    remaining: Callable[[], float] | None = None,
) -> None:
    data = b"".join(
        key.encode("ascii") + b"\t" + base64.b64encode(
            str(value).encode("utf-8", errors="surrogateescape")
        ) + b"\n"
        for key, value in sorted(record.items())
    )
    if len(data) > maximum:
        raise ValueError("daemon instance record exceeds its bound")
    staging = path.with_name(path.name + "." + uuid.uuid4().hex + ".pending")
    try:
        fd = open_private(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with _fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(path):
            plain(path)
        _replace_snapshot(staging, path, remaining=remaining)
    finally:
        with contextlib.suppress(FileNotFoundError):
            staging.unlink()


def read_cursor(
    path: Path, *, plain: Callable[[Path], os.stat_result], header: bytes, identity: re.Pattern[str],
) -> str:
    try:
        info = plain(path)
    except FileNotFoundError:
        return ""
    with _open_snapshot(path) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise OSError("inventory cursor replaced")
        raw = stream.read(97)
    if not raw.startswith(header) or not raw.endswith(b"\n"):
        raise ValueError("invalid inventory cursor")
    key = raw[len(header):-1].decode("ascii")
    if key and not identity.fullmatch(key):
        raise ValueError("invalid inventory cursor")
    return key


def write_cursor(
    path: Path, key: str, *, plain: Callable[[Path], os.stat_result], header: bytes,
    open_private: Callable[[Path, int, int], int],
    remaining: Callable[[], float] | None = None,
) -> None:
    if os.path.lexists(path):
        plain(path)
    pending = path.parent / (".reconcile." + uuid.uuid4().hex + ".pending")
    try:
        fd = open_private(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(header + key.encode("ascii") + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(path):
            plain(path)
        _replace_snapshot(pending, path, remaining=remaining)
    finally:
        with contextlib.suppress(FileNotFoundError):
            pending.unlink()
