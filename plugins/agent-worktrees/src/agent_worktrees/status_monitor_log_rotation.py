"""Bounded in-place log rotation for the resident status-monitor."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 10 * 1024 * 1024


def _same_open_file(fd: int, target: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), target.stat())
    except OSError:
        return False


def rotate_live_log(
    log_path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    streams: Iterable[Any] | None = None,
) -> bool:
    """Copy an oversized monitor log to ``.1`` and truncate the live file in place.

    The resident daemon inherits an append-only handle to ``status-monitor.log``
    from ``spawn_daemon``. On Windows an open handle cannot be renamed out from
    under the process, and on POSIX renaming alone keeps the inherited handle
    writing to the unlinked inode. Truncating the live descriptor after writing
    the backup bounds the file on both platforms without a restart.
    """
    active_streams = tuple(
        stream for stream in (streams if streams is not None else (sys.stdout, sys.stderr))
        if stream is not None
    )
    for stream in active_streams:
        try:
            stream.flush()
        except OSError:
            pass
    try:
        size = log_path.stat().st_size
        if size < max_bytes:
            return False
    except OSError:
        return False
    backup = log_path.with_name(f"{log_path.name}.1")
    staged = log_path.with_name(f".{log_path.name}.{os.getpid()}.1.tmp")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        staged_fd = os.open(staged, flags, 0o600)
        try:
            with os.fdopen(staged_fd, "wb") as dst, log_path.open("rb") as src:
                remaining = min(size, max_bytes)
                if size > remaining:
                    src.seek(size - remaining)
                while remaining > 0:
                    chunk = src.read(min(65536, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    remaining -= len(chunk)
        except BaseException:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if os.name != "nt":
            os.chmod(staged, 0o600)
        os.replace(staged, backup)
    except OSError:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    matched_fds: list[int] = []
    for stream in active_streams:
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        if not isinstance(fd, int) or fd < 0:
            continue
        if _same_open_file(fd, log_path):
            matched_fds.append(fd)
    truncated = False
    for fd in matched_fds:
        if not truncated:
            try:
                os.ftruncate(fd, 0)
                truncated = True
            except OSError:
                continue
        try:
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            pass
    if not truncated:
        try:
            with log_path.open("r+b") as handle:
                handle.truncate(0)
            truncated = True
        except OSError:
            return False
    return truncated
