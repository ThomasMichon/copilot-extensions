"""Bounded in-place log rotation for the resident status-monitor."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agent_procutil.log_rotation import (
    DEFAULT_BACKUP_COUNT,
    DEFAULT_MAX_BYTES,
)
from agent_procutil.log_rotation import (
    rotate_live_log as _rotate_live_log,
)

__all__ = ["DEFAULT_BACKUP_COUNT", "DEFAULT_MAX_BYTES", "rotate_live_log"]


def rotate_live_log(
    log_path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    streams: Iterable[Any] | None = None,
) -> bool:
    """Delegate live monitor log rotation to the shared ``agent_procutil`` owner."""
    return _rotate_live_log(
        log_path,
        max_bytes=max_bytes,
        backup_count=backup_count,
        streams=streams,
    )
