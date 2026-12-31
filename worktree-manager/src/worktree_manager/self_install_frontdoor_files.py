"""Creation of Manager frontdoor artifacts without inheriting an elevated default owner."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat
from typing import BinaryIO
import uuid

from ._windows_paths import strip_extended_prefix


def _native_windows_path(path: Path) -> Path:
    value = os.path.abspath(path)
    if not value.startswith("\\\\?\\"):
        value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return Path(value)


def _same_windows_directory(home: Path, prefix: Path) -> bool:
    expected = _native_windows_path(home).stat()
    try:
        observed = _native_windows_path(prefix).stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    if not stat.S_ISDIR(observed.st_mode):
        return False
    if not expected.st_ino or not observed.st_ino:
        raise OSError(f"Could not establish Windows profile directory identity: {prefix}")
    return os.path.samestat(expected, observed)


def _windows_profile_target(path: Path) -> tuple[Path, int] | None:
    if os.name == "nt":
        target = Path(os.path.abspath(path))
        comparable = strip_extended_prefix(target)
        home = strip_extended_prefix(Path.home())
        if comparable.parts[:len(home.parts)] == home.parts:
            return target, len(comparable.relative_to(home).parts)
        depth = len(comparable.parts) - len(home.parts)
        if depth >= 0 and comparable.anchor.casefold() == home.anchor.casefold():
            # Compare directory identity without listing ancestors or resolving the output.
            prefix = target.parents[depth - 1] if depth else target
            if _same_windows_directory(home, prefix):
                return target, depth
    return None


def is_windows_profile_output(path: Path) -> bool:
    return _windows_profile_target(path) is not None


def ensure_output_directory(path: Path) -> None:
    profile_target = _windows_profile_target(path)
    if profile_target is None:
        path.mkdir(parents=True, exist_ok=True)
        return
    from agent_procutil._daemon_instance_owner import mkdir_private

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


def open_transaction_stage(
    target: Path, create_private: Callable[[Path], int], verify_parents: Callable[[Path], None],
) -> tuple[Path, BinaryIO]:
    stage = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    if os.name == "nt" and not is_windows_profile_output(target):
        verify_parents(target)
        stage = _native_windows_path(stage)
        return stage, stage.open("xb")
    return stage, os.fdopen(create_private(stage), "wb")


@contextmanager
def staged_output(
    target: Path, data: bytes, *, mode: int | None = None, suffix: str = ".tmp",
) -> Iterator[Path]:
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}{suffix}")
    if is_windows_profile_output(target):
        from agent_procutil._daemon_instance_owner import open_private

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
