"""Retain the exact native process and sandbox scratch while settlement is unknown."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from agent_procutil.owned_process import OwnedCleanupError

from .attribution_recovery_proof import RecoveryRefusal

_PENDING: list[tuple[OwnedCleanupError, Path, str]] = []


class CheckerCleanupPending(RecoveryRefusal):
    """The exact native process has not settled; no further checker call may follow."""


def require_clear() -> None:
    if _PENDING:
        raise CheckerCleanupPending("A previous checker process has unconfirmed cleanup; no checker launched")


def settle_native(error: OwnedCleanupError, scratch: Path, container: str = "") -> None:
    try:
        error.retry_cleanup(deadline=time.monotonic() + 3)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        _PENDING.append((error, scratch, container))
        raise CheckerCleanupPending(
            "Checker process cleanup remains unconfirmed; no further checker call or PR write attempted",
        ) from None
