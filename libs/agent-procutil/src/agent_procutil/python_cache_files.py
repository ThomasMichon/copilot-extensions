"""No-follow, identity-checked operations on private cache entries."""
from __future__ import annotations

import contextlib
import os
import stat
import sys
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterator

from . import python_cache_permissions as permissions


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def ordinary(info: os.stat_result) -> bool:
    return (
        (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & 0x400
    )


def _windows_open(path: Path, *, delete: bool, read: bool = False) -> tuple[Any, Any]:
    import ctypes
    from ctypes import wintypes

    native: Any = ctypes
    kernel = native.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(
        str(path), 0x80 | (0x10000 if delete else 0) | (0x80000000 if read else 0), 3, None, 3,
        0x02000000 | 0x00200000, None,
    )
    if handle in (None, wintypes.HANDLE(-1).value):
        raise native.WinError(native.get_last_error())
    return kernel, handle


class Snapshot:
    """Handle-bound read-only snapshot verified without re-resolving its filename."""

    def __init__(
        self, size: int, *, fd: int | None = None, windows: tuple[Any, Any] | None = None,
        check_budget: Callable[[], None] | None = None,
    ) -> None:
        self.size = size
        self.fd = fd
        self.windows = windows
        self.check_budget = check_budget or (lambda: None)

    def read(self, limit: int) -> bytes:
        self.check_budget()
        if self.size > limit:
            raise ValueError("cache metadata exceeds its byte budget")
        requested = limit + 1
        if self.windows is not None:
            import ctypes
            from ctypes import wintypes

            kernel, handle = self.windows
            kernel.ReadFile.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
            ]
            kernel.ReadFile.restype = wintypes.BOOL
            chunks = bytearray()
            while len(chunks) < requested:
                self.check_budget()
                want = requested - len(chunks)
                buffer, count = ctypes.create_string_buffer(want), wintypes.DWORD()
                if not kernel.ReadFile(handle, buffer, want, ctypes.byref(count), None):
                    native: Any = ctypes
                    raise native.WinError(native.get_last_error())
                if count.value == 0:
                    break
                chunks.extend(buffer.raw[:count.value])
            if len(chunks) > limit:
                raise ValueError("cache metadata exceeds its byte budget")
            return bytes(chunks)
        assert self.fd is not None
        chunks = bytearray()
        while len(chunks) < requested:
            self.check_budget()
            piece = os.read(self.fd, requested - len(chunks))
            if not piece:
                break
            chunks.extend(piece)
        if len(chunks) > limit:
            raise ValueError("cache metadata exceeds its byte budget")
        return bytes(chunks)


@contextlib.contextmanager
def snapshot(parent: Entry, name: str, *, private: bool = True) -> Iterator[Snapshot]:
    """Open and verify a regular metadata file solely through its held handle/fd."""
    parent.check_budget()
    if not name or name in (".", "..") or Path(name).name != name or ":" in name:
        raise ValueError("cache entry name is not ordinary")
    path = parent.path / name
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _ByHandleFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        native: Any = ctypes
        kernel = native.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInfo),
        ]
        kernel.GetFileInformationByHandle.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # GENERIC_READ | READ_CONTROL with FILE_SHARE_READ | WRITE | DELETE so
        # concurrent FileRenameInfoEx publication succeeds while we read.
        handle = kernel.CreateFileW(
            str(path), 0x80020000, 7, None, 3, 0x00200080, None,
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            raise native.WinError(native.get_last_error())
        try:
            parent.check_budget()
            info = _ByHandleFileInfo()
            if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise native.WinError(native.get_last_error())
            attrs = int(info.dwFileAttributes)
            if (attrs & 0x400) or (attrs & 0x10):
                raise ValueError("cache snapshot is redirected or not a regular file")
            size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            permissions.check_open_file(handle=handle, private=private)
            yield Snapshot(size, windows=(kernel, handle), check_budget=parent.check_budget)
        finally:
            kernel.CloseHandle(handle)
        return

    descriptor = os.open(
        name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        dir_fd=parent.fd,
    )
    try:
        parent.check_budget()
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("cache snapshot is not a regular file")
        permissions.check_open_file(fd=descriptor, private=private)
        yield Snapshot(info.st_size, fd=descriptor, check_budget=parent.check_budget)
    finally:
        os.close(descriptor)


class Entry:
    def __init__(
        self, path: Path, info: os.stat_result, *, fd: Any = None, parent: Any = None,
        windows: Any = None, check_budget: Callable[[], None] | None = None,
    ) -> None:
        self.path, self.info = path, info
        self.fd, self.parent, self.windows = fd, parent, windows
        self.check_budget = check_budget or (lambda: None)

    def verify(self) -> os.stat_result:
        self.check_budget()
        named = self.path.lstat() if self.windows else os.stat(
            self.path.name, dir_fd=self.parent.fd, follow_symlinks=False,
        ) if self.parent else self.path.lstat()
        if not ordinary(named) or identity(named) != identity(self.info):
            raise ValueError("cache entry changed")
        return named

    def names(self) -> ContextManager[Iterator[os.DirEntry[str]]]:
        self.check_budget()
        return os.scandir(self.path if self.windows else self.fd)

    def read(self, limit: int, *, prefix: bool = False) -> bytes:
        self.check_budget()
        if not stat.S_ISREG(self.info.st_mode) or (
            self.info.st_size > limit and not prefix
        ) or prefix and not 0 < limit <= 4096:
            raise ValueError("cache metadata exceeds its byte budget")
        requested = limit if prefix else limit + 1
        if self.windows:
            import ctypes
            from ctypes import wintypes

            kernel, handle = self.windows
            kernel.ReadFile.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
            ]
            kernel.ReadFile.restype = wintypes.BOOL
            buffer, count = ctypes.create_string_buffer(requested), wintypes.DWORD()
            self.check_budget()
            if not kernel.ReadFile(handle, buffer, requested, ctypes.byref(count), None):
                native: Any = ctypes
                raise native.WinError(native.get_last_error())
            if count.value > limit:
                raise ValueError("cache metadata exceeds its byte budget")
            return buffer.raw[:count.value]
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        descriptor = os.open(
            self.path.name, flags, dir_fd=self.parent.fd,
        )
        with os.fdopen(descriptor, "rb") as stream:
            self.check_budget()
            if identity(os.fstat(stream.fileno())) != identity(self.info):
                raise ValueError("cache metadata changed")
            self.check_budget()
            data = stream.read(requested)
        if len(data) > limit:
            raise ValueError("cache metadata exceeds its byte budget")
        return data

    def remove(self) -> None:
        current = self.verify()
        if stat.S_ISREG(current.st_mode) and current.st_nlink != 1:
            raise ValueError("cache entry acquired another hard link")
        self.check_budget()
        if self.windows:
            import ctypes
            from ctypes import wintypes

            kernel, handle = self.windows
            disposition = wintypes.BOOL(True)
            self.check_budget()
            if not kernel.SetFileInformationByHandle(
                handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition),
            ):
                native: Any = ctypes
                raise native.WinError(native.get_last_error())
        elif stat.S_ISDIR(self.info.st_mode):
            os.rmdir(self.path.name, dir_fd=self.parent.fd)
        else:
            os.unlink(self.path.name, dir_fd=self.parent.fd)


@contextlib.contextmanager
def child(
    parent: Entry, name: str, *, expected: tuple[int, int] | None = None,
    delete: bool = False, read: bool = False,
) -> Iterator[Entry]:
    parent.check_budget()
    if not name or name in (".", "..") or Path(name).name != name or ":" in name:
        raise ValueError("cache entry name is not ordinary")
    path = parent.path / name
    descriptor, windows = None, None
    try:
        if sys.platform == "win32":
            windows = _windows_open(path, delete=delete, read=read)
            parent.check_budget()
            info = path.lstat()
        else:
            # O_NONBLOCK prevents a substituted FIFO from blocking admission.
            descriptor = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent.fd,
            )
            parent.check_budget()
            info = os.fstat(descriptor)
        if not ordinary(info) or expected is not None and identity(info) != tuple(expected):
            raise ValueError("cache entry is redirected or replaced")
        entry = Entry(
            path, info, fd=descriptor, parent=parent, windows=windows,
            check_budget=parent.check_budget,
        )
        entry.verify()
        yield entry
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if windows is not None:
            windows[0].CloseHandle(windows[1])


@contextlib.contextmanager
def installation(
    path: Path, *, check_budget: Callable[[], None] | None = None, private: bool = True,
) -> Iterator[Entry]:
    """Keep ancestors anchored for the entire catalog transaction and pass."""
    check_budget = check_budget or (lambda: None)
    check_budget()
    parts = path.parts
    if not path.is_absolute() or len(parts) > 128:
        raise ValueError("cache root is not an ordinary bounded absolute path")
    with contextlib.ExitStack() as stack:
        root = Path(path.anchor)
        if sys.platform == "win32":
            windows = _windows_open(root, delete=False)
            stack.callback(windows[0].CloseHandle, windows[1])
            check_budget()
            current = Entry(root, root.lstat(), windows=windows, check_budget=check_budget)
        else:
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, descriptor)
            check_budget()
            current = Entry(root, os.fstat(descriptor), fd=descriptor, check_budget=check_budget)
        check_budget()
        permissions.check(root, ancestor=True)
        for part in parts[1:]:
            check_budget()
            current = stack.enter_context(child(current, part))
            check_budget()
            permissions.check(current.path, ancestor=True)
        check_budget()
        permissions.check(path, private=private)
        check_budget()
        yield current
