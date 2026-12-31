"""Serialize passive claim and terminalization on one retained directory."""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .native_passive_unit import NativePreparationError, linux_uid
from .private_protocol import Deadline


def sync_directory(path: Path) -> None:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked_stage(path: Path, deadline: Deadline) -> Iterator[os.stat_result]:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != linux_uid() or info.st_mode & 0o077:
            raise NativePreparationError("native preparation directory ownership is unavailable")
        while True:
            deadline.remaining()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(deadline.wait_slice())
        if not os.path.samestat(info, path.lstat()):
            raise NativePreparationError("native preparation directory changed")
        yield info
    finally:
        os.close(fd)
