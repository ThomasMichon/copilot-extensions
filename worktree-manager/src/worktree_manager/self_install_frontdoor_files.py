"""Creation of Manager frontdoor artifacts without inheriting an elevated default owner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import uuid

from agent_procutil._daemon_instance_owner import mkdir_private, open_private

from ._windows_paths import strip_extended_prefix


def _windows_profile_target(path: Path) -> tuple[Path, int] | None:
    if os.name == "nt":
        target = Path(os.path.abspath(path))
        comparable = strip_extended_prefix(target)
        home = strip_extended_prefix(Path.home())
        if comparable.is_relative_to(home):
            return target, len(comparable.relative_to(home).parts)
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
