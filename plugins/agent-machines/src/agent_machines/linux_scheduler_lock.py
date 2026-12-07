"""Retain the updater's existing flock without impersonating a running update."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
import sys
from collections.abc import Iterator

from . import scheduler_retirement as retirement


@dataclass(frozen=True)
class LinuxSchedulerLock:
    """A held cooperative tier lock and the named inode/ancestor checks it needs."""

    path: Path
    descriptor: int
    identity: tuple[int, ...]
    ancestors: tuple[tuple[Path, tuple[int, ...]], ...]

    def verify(self) -> None:
        """Refuse replaced paths, links or another named lock inode."""
        if sys.platform != "linux":
            raise retirement.RetirementRefused("Linux scheduler lock is Linux-only")
        for path, expected in self.ancestors:
            info = path.lstat()
            actual = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
            if not stat.S_ISDIR(info.st_mode) or actual != expected:
                raise retirement.RetirementRefused(f"scheduler lock ancestor changed: {path}")
        named = self.path.lstat()
        opened = os.fstat(self.descriptor)
        if (
            not stat.S_ISREG(named.st_mode) or named.st_nlink != 1
            or named.st_uid != os.geteuid()
            or stat.S_IMODE(named.st_mode) & 0o022
            or retirement._unit_identity(named) != self.identity
            or retirement._unit_identity(opened) != self.identity
        ):
            raise retirement.RetirementRefused("scheduler tier lock identity changed")


@contextmanager
def hold_linux_scheduler_lock(kind: str, tier: str, home: Path) -> Iterator[LinuxSchedulerLock]:
    """Hold the same flock as scheduled updates; never write a JSON PID record."""
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler lock is Linux-only")
    import fcntl
    from . import fleet_update_lock, self_update_lock

    if kind not in {"self", "fleet"}:
        raise retirement.RetirementRefused("unsupported scheduler lock kind")
    module = self_update_lock if kind == "self" else fleet_update_lock
    if tier not in module.TIER_SPECS:
        raise retirement.RetirementRefused("unsupported scheduler lock tier")
    path = module._posix_lock_file_path(tier, home)
    if not home.is_absolute() or ".." in home.parts or not path.is_relative_to(home):
        raise retirement.RetirementRefused("invalid scheduler lock home")
    descriptors: list[int] = []
    ancestors: list[tuple[Path, tuple[int, ...]]] = []
    descriptor: int | None = None
    try:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(path.anchor, directory_flags)
        descriptors.append(parent)
        current = Path(path.anchor)
        for part in path.parent.parts[1:]:
            current /= part
            try:
                child = os.open(part, directory_flags, dir_fd=parent)
            except FileNotFoundError:
                if current == home or not current.is_relative_to(home):
                    raise
                os.mkdir(part, mode=0o700, dir_fd=parent)
                child = os.open(part, directory_flags, dir_fd=parent)
            descriptors.append(child)
            info = os.fstat(child)
            if current.is_relative_to(home) and (
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022
            ):
                raise retirement.RetirementRefused("scheduler lock directory is not account-controlled")
            ancestors.append((
                current, (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid),
            ))
            parent = child
        descriptor = os.open(
            path.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600, dir_fd=parent,
        )
        lock = LinuxSchedulerLock(
            path, descriptor, retirement._unit_identity(os.fstat(descriptor)), tuple(ancestors),
        )
        lock.verify()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise
            raise retirement.RetirementBusy("another update holds the scheduler tier lock") from exc
        lock.verify()
        retirement._require_idle_tier_lock(kind, tier, home)
        yield lock
    finally:
        if descriptor is not None:
            os.close(descriptor)
        for opened in reversed(descriptors):
            os.close(opened)
