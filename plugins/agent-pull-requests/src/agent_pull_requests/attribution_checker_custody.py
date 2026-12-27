"""Retain the exact native process and sandbox scratch while settlement is unknown."""

from __future__ import annotations

import json
import os
import re
import socket
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from agent_procutil.owned_process import OwnedCleanupError
from agent_procutil._daemon_instance_owner import mkdir_private, mkdtemp_private
from update_driver.boot import kernel_boot_identity, valid_boot_identity

from .attribution_recovery_proof import RecoveryRefusal
from .dynamic_subscriptions import _interprocess_lock
from .watch_private import _sync_directory, windows_move_no_replace, write_private

_PENDING: list[tuple[OwnedCleanupError, Path, str]] = []
_SCHEMA = "agent-pull-requests.attribution-checker-custody.v1"
_Result = TypeVar("_Result")


class CheckerCleanupPending(RecoveryRefusal):
    """The exact native process has not settled; no further checker call may follow."""


def require_clear() -> None:
    if _PENDING:
        raise CheckerCleanupPending("A previous checker process has unconfirmed cleanup; no checker launched")


def _publish_directory(source: Path, destination: Path) -> None:
    if sys.platform == "win32":
        windows_move_no_replace(source, destination)
    else:
        source.rename(destination)
        _sync_directory(destination.parent)


def _prepare_state_root(root: Path) -> None:
    if root.is_dir():
        _sync_directory(root.parent)
        return
    if root.parent == root:
        raise OSError("Checker state root is unavailable")
    _prepare_state_root(root.parent)
    if sys.platform != "win32":
        mkdir_private(root, exist_ok=True)
        _sync_directory(root.parent)
        return
    stage = mkdtemp_private(root.parent, prefix=".checker-state-")
    try:
        _publish_directory(stage, root)
    except FileExistsError:
        if not root.is_dir():
            raise
    finally:
        if stage.is_dir():
            stage.rmdir()


@dataclass
class CheckerLease:
    directory: Path
    owner: str
    boot: str
    container_pending: bool = field(default=False, init=False)
    native_pending: bool = field(default=False, init=False)

    @property
    def scratch(self) -> Path:
        return self.directory / "scratch"

    @property
    def container_name(self) -> str:
        return f"pr-checker-{self.owner}"

    def record(self, *, phase: str, container: str = "") -> None:
        if phase in ("creating", "starting"):
            self.container_pending = True
        data = {
            "schema": _SCHEMA, "owner": self.owner, "owner_pid": os.getpid(),
            "phase": phase, "container_name": self.container_name, "container_id": container or None,
            "boot": self.boot,
            "host": socket.gethostname(),
        }
        try:
            write_private(self.directory / "receipt.json", data, create_parent=False)
        except OSError as error:
            raise CheckerCleanupPending("Checker receipt publication durability is unconfirmed; ownership retained") from error
        if phase == "settled":
            self.container_pending = False

    def retire(self) -> None:
        if self.container_pending or self.native_pending:
            raise CheckerCleanupPending("Checker settlement was not recorded; ownership retained")
        self.record(phase="settled")
        if self.scratch.exists():
            shutil.rmtree(self.scratch)
        retired = self.directory.with_name(f"attribution-checker-retired-{self.owner}")
        _publish_directory(self.directory, retired)
        shutil.rmtree(retired)

    def native_settled(self) -> None:
        self.native_pending = False

    def run_native(self, call: Callable[[Callable[[], None]], _Result]) -> _Result:
        if self.native_pending:
            raise CheckerCleanupPending("Previous checker native cleanup is unconfirmed; ownership retained")
        self.native_pending = True
        result = call(self.native_settled)
        self.native_settled()
        return result


@contextmanager
def _owner_lock(state_root: Path) -> Iterator[None]:
    try:
        with _interprocess_lock(state_root / "attribution-checker-reclaim.lock", timeout=0.25):
            yield
    except TimeoutError as exc:
        if not str(exc).startswith("dynamic subscription ledger lock timed out"):
            raise
        raise CheckerCleanupPending("Another checker owns the custody lock") from None


@contextmanager
def checker_lease(state_root: Path) -> Iterator[CheckerLease]:
    """Durably publish the owner record before starting any checker subprocess."""
    require_clear()
    _prepare_state_root(state_root)
    directory = state_root / "attribution-checker-inflight"
    with _owner_lock(state_root):
        if directory.exists() or directory.is_symlink():
            raise CheckerCleanupPending(
                "An attribution checker still owns its state receipt; no checker or PR write attempted",
            )
        owner = uuid.uuid4().hex
        boot = kernel_boot_identity()
        staging = state_root / f"attribution-checker-reservation-{owner}"
        mkdir_private(staging)
        try:
            provisional = CheckerLease(staging, owner, boot)
            mkdir_private(provisional.scratch)
            provisional.record(phase="unstarted")
            _publish_directory(staging, directory)
        finally:
            if staging.is_dir():
                shutil.rmtree(staging)
        lease = CheckerLease(directory, owner, boot)
        try:
            yield lease
        except CheckerCleanupPending:
            # Leave both the exact receipt and the private spool for its cleanup owner.
            raise
        except BaseException:
            if not lease.container_pending and not lease.native_pending:
                lease.retire()
            raise
        else:
            lease.retire()


@contextmanager
def abandoned_checker(state_root: Path, owner: str) -> Iterator[tuple[CheckerLease, str, str]]:
    """Same-boot release is allowed before native launch or after confirmed settlement."""
    require_clear()
    directory = state_root / "attribution-checker-inflight"
    with _owner_lock(state_root):
        receipt = directory / "receipt.json"
        if directory.is_symlink() or receipt.is_symlink():
            raise CheckerCleanupPending("Checker receipt is not an owned local record")
        try:
            with receipt.open("rb") as stream:
                raw = stream.read(4097)
            data = json.loads(raw) if len(raw) <= 4096 else None
        except (OSError, ValueError):
            raise CheckerCleanupPending("Checker receipt is missing or unreadable; no cleanup attempted") from None
        if (
            not isinstance(data, dict) or data.get("schema") != _SCHEMA
            or not re.fullmatch(r"[a-f0-9]{32}", owner) or data.get("owner") != owner
            or data.get("container_name") != f"pr-checker-{owner}"
            or data.get("phase") not in ("unstarted", "preparing", "creating", "starting", "settled")
        ):
            raise CheckerCleanupPending("Checker receipt does not match the selected owner")
        boot, current_boot = data.get("boot"), kernel_boot_identity()
        if data.get("host") != socket.gethostname() or not isinstance(boot, str) or not valid_boot_identity(boot) or (
            boot.split(":", 1)[0] != current_boot.split(":", 1)[0]
            or (boot == current_boot and data["phase"] not in ("unstarted", "settled"))
        ):
            raise CheckerCleanupPending("Native checker cleanup is not proven settled on this boot")
        container = data.get("container_id")
        if container is not None and (not isinstance(container, str) or not re.fullmatch(r"[a-f0-9]{64}", container)):
            raise CheckerCleanupPending("Checker receipt contains an invalid container handle")
        if (data["phase"] == "starting") != (container is not None):
            raise CheckerCleanupPending("Checker receipt has contradictory container evidence")
        lease = CheckerLease(directory, owner, boot)
        yield lease, data["phase"], container or ""
        lease.retire()


def settle_native(error: OwnedCleanupError, scratch: Path, container: str = "") -> None:
    try:
        error.retry_cleanup(deadline=time.monotonic() + 3)
    except (KeyboardInterrupt, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        _PENDING.append((error, scratch, container))
        raise CheckerCleanupPending(
            "Checker process cleanup remains unconfirmed; no further checker call or PR write attempted",
        ) from None
