"""Creation of Manager frontdoor artifacts without inheriting an elevated default owner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import uuid

from agent_procutil._daemon_instance_owner import mkdir_private, open_private


def _windows_profile_relative(path: Path) -> Path | None:
    if os.name == "nt":
        absolute_path = Path(os.path.abspath(path))
        home = Path.home()
        if absolute_path.is_relative_to(home):
            return absolute_path.relative_to(home)
    return None


def is_windows_profile_output(path: Path) -> bool:
    return _windows_profile_relative(path) is not None


def ensure_output_directory(path: Path) -> None:
    relative = _windows_profile_relative(path)
    if relative is None:
        path.mkdir(parents=True, exist_ok=True)
        return
    directory = Path.home()
    for part in ("", *relative.parts):
        directory /= part
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            if not part:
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
