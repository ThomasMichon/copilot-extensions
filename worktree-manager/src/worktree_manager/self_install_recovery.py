"""Explicit slot and front-door recovery for Manager self-installation."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any
import uuid

log = logging.getLogger(__name__)


class FrontdoorTransaction:
    """Keep the original file identities until selection settles under target leases."""

    def __init__(self, publication: ModuleType) -> None:
        self.publication = publication
        self.created: dict[Path, Any] = {}
        self.originals: dict[Path, tuple[Path, Any] | None] = {}

    def retain(self, path: Path) -> None:
        if path in self.created:
            if self.publication.state_path(path) != self.created[path]:
                raise RuntimeError(f"Manager frontdoor changed before publication retry: {path}")
            return
        if path in self.originals:
            return
        original = self.publication.state_path(path)
        if original is None:
            self.originals[path] = None
            return
        backup = path.with_name(f".{path.name}.{uuid.uuid4().hex}.rollback")
        os.link(path, backup, follow_symlinks=False)
        self.originals[path] = (backup, original)
        for name in (path, backup):
            info = name.lstat()
            # Windows name-based stats synthesize execute bits from extensions.
            if (
                not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink) != (
                    original.device, original.inode, original.size, original.modified, 2,
                )
            ):
                raise RuntimeError(f"Manager original frontdoor changed before publication: {path}")

    def recover(self) -> None:
        for path, created in self.created.items():
            saved = self.originals[path]
            if self.publication.state_path(path) != created or (
                saved is not None and self.publication.state_path(saved[0]) != saved[1]
            ):
                raise RuntimeError(f"Manager publication changed during recovery: {path}")
        for path in self.created:
            saved = self.originals[path]
            if saved is None:
                path.unlink()
            else:
                self.publication.replace_selector(saved[0], path)
                if self.publication.state_path(path) != saved[1]:
                    raise RuntimeError(f"Manager restored frontdoor changed: {path}")

    def discard(self) -> None:
        for saved in self.originals.values():
            if saved is None:
                continue
            backup, original = saved
            try:
                info = backup.lstat()
                if (info.st_dev, info.st_ino) != (original.device, original.inode):
                    raise OSError("retained frontdoor was replaced")
                backup.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                log.warning("Could not release Manager frontdoor rollback file %s: %s", backup, error)


def settle_frontdoors(
    frontdoors: FrontdoorTransaction, activate: Callable[[], None],
    finish: Callable[[], None], *, selected: Callable[[], bool], started: Callable[[], bool],
    after_activation: Callable[[Path], object] | None, slot: Path,
) -> None:
    committed = False
    try:
        try:
            activate()
        except BaseException:
            if selected():
                committed = True
                finish()
            raise
        if after_activation is not None and not selected():
            after_activation(slot)
        committed = True
        finish()
    finally:
        if not (committed or started()):
            frontdoors.recover()
        frontdoors.discard()


def reap_stranded_cutover_passive(root: Path, slot: Path, mux_daemon_cutover: ModuleType) -> str | None:
    """Run under the caller's install lease; leave the recovery record intact."""
    try:
        try:
            slot.lstat()
        except FileNotFoundError:
            return None
        from zdd import breadcrumb

        record = breadcrumb.read_breadcrumb(mux_daemon_cutover.routing_dir(root))
        result = mux_daemon_cutover._reap_abandoned_passive(root, record)
        if not isinstance(result, dict) or result.get("refused"):
            reason = "native passive custody refused; version slot retained"
        else:
            candidate = (record or {}).get("new_pid")
            if type(candidate) is not int or candidate <= 0:
                return None
            if candidate not in mux_daemon_cutover._iter_mux_daemon_pids():
                return None
            reason = "passive daemon exit unconfirmed; version slot retained"
    except Exception as exc:
        reason = f"native passive recovery unavailable ({type(exc).__name__}); version slot retained"
    log.error(reason)
    return reason
