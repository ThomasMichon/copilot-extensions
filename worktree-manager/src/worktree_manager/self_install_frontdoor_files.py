"""Creation of Manager frontdoor artifacts without inheriting an elevated default owner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat
from typing import Any
import uuid

from agent_procutil._daemon_instance_owner import mkdir_private, open_private

from ._windows_paths import strip_extended_prefix


def _native_windows_path(path: Path) -> Path:
    value = os.path.abspath(path)
    if not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)


def _long_windows_directory(path: Path) -> Path | None:
    import ctypes
    from ctypes import wintypes

    native: Any = ctypes
    expand = native.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    expand.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    expand.restype = wintypes.DWORD
    name = str(_native_windows_path(path))
    size = int(expand(name, None, 0))
    if not size:
        error = native.get_last_error()
        if error in (2, 3):
            return None
        raise native.WinError(error)
    data = ctypes.create_unicode_buffer(size)
    written = int(expand(name, data, size))
    if not written:
        raise native.WinError(native.get_last_error())
    if written >= size:
        raise OSError(f"Windows directory spelling changed during lookup: {path}")
    return strip_extended_prefix(Path(data.value))


def _windows_profile_target(path: Path) -> tuple[Path, int] | None:
    if os.name == "nt":
        target = Path(os.path.abspath(path))
        comparable = strip_extended_prefix(target)
        home = strip_extended_prefix(Path.home())
        if comparable.is_relative_to(home):
            return target, len(comparable.relative_to(home).parts)
        depth = len(comparable.parts) - len(home.parts)
        if depth >= 0 and comparable.anchor.casefold() == home.anchor.casefold():
            # Compare only the profile prefix; the output itself may not exist.
            prefix = target.parents[depth - 1] if depth else target
            long_home = _long_windows_directory(home)
            if long_home is not None and _long_windows_directory(prefix) == long_home:
                return target, depth
    return None


def is_windows_profile_output(path: Path) -> bool:
    return _windows_profile_target(path) is not None


def ensure_output_directory(path: Path) -> None:
    profile_target = _windows_profile_target(path)
    if profile_target is None:
        path.mkdir(parents=True, exist_ok=True)
        return
    target, depth = profile_target
    for index, directory in enumerate(reversed((target, *target.parents[:depth]))):
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            if not index:
                raise
            mkdir_private(directory, exist_ok=True)
            metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise PermissionError(f"Manager output directory is not an ordinary directory: {directory}")


@contextmanager
def staged_output(
    target: Path, data: bytes, *, mode: int | None = None, suffix: str = ".tmp",
) -> Iterator[Path]:
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}{suffix}")
    if is_windows_profile_output(target):
        temporary = _native_windows_path(temporary)
        stream = os.fdopen(open_private(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "wb")
    else:
        stream = temporary.open("xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)
