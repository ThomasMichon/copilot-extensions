"""Serialize passive claim and terminalization on one retained directory."""

from __future__ import annotations

import hashlib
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


def _lock(fd: int, deadline: Deadline) -> None:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    import fcntl

    while True:
        deadline.remaining()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(deadline.wait_slice())


@contextmanager
def _locked_publication(root: Path, key: str, deadline: Deadline) -> Iterator[None]:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    directory = root / ".publication-leases"
    directory.mkdir(mode=0o700, exist_ok=True)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(parent)
        if opened.st_uid != linux_uid() or opened.st_mode & 0o077:
            raise NativePreparationError("native launcher publication directory is unverified")
        name = hashlib.sha256(key.encode()).hexdigest() + ".lock"
        fd = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        try:
            _lock(fd, deadline)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != linux_uid()
                or info.st_mode & 0o077 or info.st_nlink != 1
                or not os.path.samestat(opened, directory.lstat())
                or not os.path.samestat(info, (directory / name).lstat())
            ):
                raise NativePreparationError("native launcher publication lock is unverified")
            yield
        finally:
            os.close(fd)
    finally:
        os.close(parent)


@contextmanager
def locked_launcher_publication(root: Path, launcher: Path, deadline: Deadline) -> Iterator[None]:
    """Borrow the installer's selector and cross-root artifact publication exclusions."""
    group = "artifact." + hashlib.sha256(str(launcher).lower().encode()).hexdigest()
    with _locked_publication(root, "selectors", deadline), _locked_publication(launcher.parent, group, deadline):
        yield


@contextmanager
def locked_stage(path: Path, deadline: Deadline) -> Iterator[os.stat_result]:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != linux_uid() or info.st_mode & 0o077:
            raise NativePreparationError("native preparation directory ownership is unavailable")
        _lock(fd, deadline)
        if not os.path.samestat(info, path.lstat()):
            raise NativePreparationError("native preparation directory changed")
        yield info
    finally:
        os.close(fd)
