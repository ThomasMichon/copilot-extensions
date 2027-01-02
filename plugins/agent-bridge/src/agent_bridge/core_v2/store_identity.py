"""Freeze which regular SQLite file a Core V2 owner opened."""

from __future__ import annotations

import os
import stat
from pathlib import Path

StoreIdentity = tuple[Path, tuple[int, int]]


def observe_store(path: Path) -> StoreIdentity | None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    return path.resolve(strict=True), (info.st_dev, info.st_ino)


def ensure_store_identity(path: Path) -> StoreIdentity | None:
    """Create the owner-only empty file when SQLite would otherwise create it."""
    if str(path) == ":memory:":
        return None
    try:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            return observe_store(path)
        try:
            info = os.fstat(fd)
            return path.resolve(strict=True), (info.st_dev, info.st_ino)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def verify_open_store(before: StoreIdentity | None, path: Path) -> StoreIdentity | None:
    try:
        return before if before is not None and observe_store(path) == before else None
    except (OSError, ValueError):
        return None
