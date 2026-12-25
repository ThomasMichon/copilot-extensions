"""Retain the exact native process and sandbox scratch while settlement is unknown."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_procutil.owned_process import OwnedCleanupError

from .attribution_recovery_proof import RecoveryRefusal

_PENDING: list[tuple[OwnedCleanupError, Path, str]] = []
_SCHEMA = "agent-pull-requests.attribution-checker-custody.v1"


class CheckerCleanupPending(RecoveryRefusal):
    """The exact native process has not settled; no further checker call may follow."""


def require_clear() -> None:
    if _PENDING:
        raise CheckerCleanupPending("A previous checker process has unconfirmed cleanup; no checker launched")


@dataclass(frozen=True)
class CheckerLease:
    directory: Path
    owner: str

    @property
    def scratch(self) -> Path:
        return self.directory / "scratch"

    @property
    def container_name(self) -> str:
        return f"pr-checker-{self.owner}"

    def record(self, *, phase: str, container: str = "") -> None:
        data = {
            "schema": _SCHEMA, "owner": self.owner, "owner_pid": os.getpid(),
            "phase": phase, "container_name": self.container_name, "container_id": container or None,
        }
        staging = self.directory / "receipt.next"
        with staging.open("w", encoding="utf-8") as output:
            json.dump(data, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(staging, self.directory / "receipt.json")


@contextmanager
def checker_lease(state_root: Path) -> Iterator[CheckerLease]:
    """Reserve durable cross-process custody before starting any checker subprocess."""
    require_clear()
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = state_root / "attribution-checker-inflight"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        raise CheckerCleanupPending(
            "An attribution checker still owns its state receipt; no checker or PR write attempted",
        ) from None
    lease = CheckerLease(directory, uuid.uuid4().hex)
    try:
        lease.record(phase="preparing")
        lease.scratch.mkdir(mode=0o700)
        yield lease
    except CheckerCleanupPending:
        # Leave both the exact receipt and the private spool for its cleanup owner.
        raise
    except BaseException:
        shutil.rmtree(directory)
        raise
    else:
        shutil.rmtree(directory)


def settle_native(error: OwnedCleanupError, scratch: Path, container: str = "") -> None:
    try:
        error.retry_cleanup(deadline=time.monotonic() + 3)
    except (KeyboardInterrupt, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        _PENDING.append((error, scratch, container))
        raise CheckerCleanupPending(
            "Checker process cleanup remains unconfirmed; no further checker call or PR write attempted",
        ) from None
