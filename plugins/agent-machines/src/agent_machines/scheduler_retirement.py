"""Explicit unit-file proofs; no scheduler entrypoint calls these helpers yet."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn


class RetirementRefused(RuntimeError):
    """Ownership or inactivity cannot be proved."""


class RetirementBusy(RetirementRefused):
    """An installer or queued invocation must be preserved."""


class RetirementPartialMutation(RetirementRefused):
    """A later refusal must not claim that earlier effects were absent."""

    changed = True


def _unit_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


@dataclass(frozen=True)
class UnitFileSnapshot:
    contents: bytes | None
    identity: tuple[int, ...] | None


def _unit_file_snapshot(path: Path) -> UnitFileSnapshot:
    try:
        named = path.lstat()
    except FileNotFoundError:
        return UnitFileSnapshot(None, None)
    if not stat.S_ISREG(named.st_mode):
        raise RetirementRefused(f"legacy unit is not an ordinary file: {path}")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        contents = stream.read()
        after = os.fstat(stream.fileno())
    if not (
        _unit_identity(named) == _unit_identity(opened)
        == _unit_identity(after) == _unit_identity(path.lstat())
    ):
        raise RetirementRefused(f"legacy unit changed while reading: {path}")
    return UnitFileSnapshot(contents, _unit_identity(after))


@dataclass
class LinuxUnitProof:
    """Track named files across an explicitly serialized lifecycle operation.

    These checks detect stale inputs, not scheduler ownership or inactivity.
    Callers still own serialization and scheduler-effect admission.
    """

    files: dict[Path, UnitFileSnapshot]
    mutated: bool = False

    @classmethod
    def capture(cls, paths: tuple[Path, ...]) -> LinuxUnitProof:
        """Snapshot regular files or their absence without creating anything."""
        return cls({path: _unit_file_snapshot(path) for path in paths})

    def verify(self) -> None:
        """Refuse any content, identity or availability change in the set."""
        for path, expected in self.files.items():
            try:
                matches = _unit_file_snapshot(path) == expected
            except (OSError, RetirementRefused) as exc:
                self._refuse(f"legacy unit changed or became unavailable: {path}: {exc}")
            if not matches:
                self._refuse(f"legacy unit changed during scheduler inspection: {path}")

    def _refuse(self, detail: str) -> NoReturn:
        if self.mutated:
            raise RetirementPartialMutation(detail + "; file mutation already started")
        raise RetirementRefused(detail)

    def write(self, path: Path, text: str) -> None:
        """Replace an admitted file through its checked descriptor, or create it."""
        self.verify()
        if path not in self.files:
            self._refuse(f"legacy unit path changed: {path}")
        expected = self.files[path]
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if expected.contents is None:
            flags |= os.O_CREAT | os.O_EXCL
        descriptor = os.open(path, flags, 0o666)
        contents = text.encode("utf-8")
        with os.fdopen(descriptor, "r+b") as stream:
            if expected.identity is not None and (
                _unit_identity(os.fstat(stream.fileno())) != expected.identity
                or stream.read() != expected.contents
                or _unit_identity(os.fstat(stream.fileno())) != expected.identity
            ):
                self._refuse(f"legacy unit changed before replacement: {path}")
            stream.seek(0)
            self.mutated = True
            stream.write(contents)
            stream.truncate()
            stream.flush()
            self.files[path] = UnitFileSnapshot(contents, _unit_identity(os.fstat(stream.fileno())))
        self.verify()

    def remove(self, path: Path) -> None:
        """Unlink an admitted file after checking the complete captured set."""
        self.verify()
        if path not in self.files:
            self._refuse(f"legacy unit path changed: {path}")
        if self.files[path].contents is not None:
            path.unlink()
            self.mutated = True
            self.files[path] = UnitFileSnapshot(None, None)
        self.verify()
