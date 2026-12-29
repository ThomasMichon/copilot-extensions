"""Atomic publication of the existing private Session Host authority record."""

import contextlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from collections.abc import Iterator
from typing import Any

from agent_procutil._daemon_instance_owner import mkdir_private

_LOCK_WAIT_S = .15
_LOCK_RETRY_S = .01


@contextlib.contextmanager
def _publication_directory(path: Path) -> Iterator[int | None]:
    if sys.platform != "linux":
        yield None
        return
    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        deadline = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                now = time.monotonic()
                if deadline is None:
                    deadline = now + _LOCK_WAIT_S
                remaining = deadline - now
                if remaining <= 0:
                    raise
                time.sleep(min(_LOCK_RETRY_S, remaining))
        yield fd
    finally:
        os.close(fd)


def write_host_state(path: Path, payload: dict[str, Any]) -> bool:
    mkdir_private(path.parent, parents=True, exist_ok=True)
    if os.name != "nt":
        path.parent.chmod(0o700)
        stat = path.parent.stat()
        geteuid = getattr(os, "geteuid", None)
        if not callable(geteuid) or stat.st_uid != geteuid() or stat.st_mode & 0o777 != 0o700:
            raise PermissionError(
                f"unsafe Session Host catalogue directory: {path.parent}"
            )
    with _publication_directory(path.parent) as directory:
        return _publish(path, payload, directory)


def _publish(path: Path, payload: dict[str, Any], directory: int | None) -> bool:
    if directory is not None:
        return _publish_at(path, payload, directory)
    fd, temp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        for attempt in range(20):
            try:
                os.replace(temp, path)
                break
            except OSError as error:
                if (
                    sys.platform != "win32" or getattr(error, "winerror", None) not in (5, 32, 33)
                    or attempt == 19
                ):
                    raise
                time.sleep(.01)
        return True
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _publish_at(path: Path, payload: dict[str, Any], directory: int) -> bool:
    def verify_directory() -> None:
        held, named = os.fstat(directory), path.parent.lstat()
        if (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino):
            raise OSError("Session Host authority directory changed during publication")

    verify_directory()
    entry = f".host-state-{secrets.token_hex(16)}.tmp"
    fd = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        verify_directory()
        os.replace(entry, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        verify_directory()
        return True
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(entry, dir_fd=directory)
