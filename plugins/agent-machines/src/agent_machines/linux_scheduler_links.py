"""Bound retirement to the one canonical timers.target activation link."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from . import scheduler_retirement as retirement
from .linux_scheduler_binding import _directory_identity


@dataclass(frozen=True)
class _Link:
    identity: tuple[int, ...]
    target: str


@dataclass
class LinuxActivationLinks:
    """Re-scan relevant aliases/activation links; never use broad DisableUnitFiles."""

    roots: tuple[str, ...]
    directory: Path
    names: tuple[str, str]
    parents: tuple[tuple[Path, tuple[int, ...] | None], ...]
    link: _Link | None
    mutated: bool = False

    @property
    def path(self) -> Path:
        return self.directory / "timers.target.wants" / self.names[1]

    @classmethod
    def capture(
        cls, roots: tuple[str, ...], directory: Path, names: tuple[str, str],
    ) -> LinuxActivationLinks:
        scope = cls(roots, directory, names, (), None)
        scope.parents, scope.link = scope._read()
        return scope

    def _read(self) -> tuple[tuple[tuple[Path, tuple[int, ...] | None], ...], _Link | None]:
        parents: list[tuple[Path, tuple[int, ...] | None]] = []
        found = None
        for root in dict.fromkeys(Path(path) for path in self.roots):
            identity = _directory_identity(root)
            if identity is None:
                continue
            for entry in root.iterdir():
                info = entry.lstat()
                if stat.S_ISLNK(info.st_mode):
                    if entry.name.endswith((".wants", ".requires", ".upholds")):
                        raise retirement.RetirementRefused("activation directory is a symbolic link")
                    self._require_unrelated(entry)
                elif entry.name.endswith((".wants", ".requires", ".upholds")):
                    dependency_identity = _directory_identity(entry)
                    parents.append((entry, dependency_identity))
                    for child in entry.iterdir():
                        child_info = child.lstat()
                        if child == self.path:
                            if not stat.S_ISLNK(child_info.st_mode):
                                raise retirement.RetirementRefused("canonical activation entry is not a link")
                            target = os.readlink(child)
                            if target not in (
                                "../" + self.names[1], str(self.directory / self.names[1]),
                            ):
                                raise retirement.RetirementRefused("canonical activation link has a foreign target")
                            found = _Link(retirement._unit_identity(child_info), target)
                            if (
                                retirement._unit_identity(child.lstat()) != found.identity
                                or os.readlink(child) != target
                            ):
                                raise retirement.RetirementRefused("activation link changed during inspection")
                        elif child.name in self.names or stat.S_ISLNK(child_info.st_mode):
                            self._require_unrelated(child, named=child.name in self.names)
            if _directory_identity(root) != identity:
                raise retirement.RetirementRefused("activation search directory changed")
        canonical_parent = self.path.parent
        if canonical_parent not in {path for path, _ in parents}:
            parents.append((canonical_parent, _directory_identity(canonical_parent)))
        return tuple(sorted(parents)), found

    def _require_unrelated(self, path: Path, *, named: bool = False) -> None:
        if named or path.name in self.names:
            raise retirement.RetirementRefused(f"unsupported scheduler activation entry: {path}")
        if path.resolve().name in self.names:
            raise retirement.RetirementRefused(f"foreign link targets the scheduler: {path}")

    def verify(self) -> None:
        """Refuse any relevant link or dependency-directory identity change."""
        if self._read() != (self.parents, self.link):
            raise retirement.RetirementRefused("scheduler activation links changed")

    def after_reload(self, regenerable: frozenset[Path]) -> None:
        """Refresh only admitted generator dependency parents after our rebuild."""
        parents, link = self._read()
        if link != self.link:
            raise retirement.RetirementRefused("scheduler activation link changed during rebuild")
        previous, current = dict(self.parents), dict(parents)
        for path in previous.keys() | current.keys():
            if previous.get(path) != current.get(path) and (
                path == self.path.parent or path.parent not in regenerable
            ):
                raise retirement.RetirementRefused("scheduler activation directory changed during rebuild")
        self.parents = parents

    def remove(self) -> None:
        """Remove only the captured canonical link, leaving all directories intact."""
        self.verify()
        if self.link is not None:
            self.path.unlink()
            self.mutated = True
            self.link = None
        self.verify()

    def enable(self) -> None:
        """Create only the canonical link; never replace an existing entry."""
        self.verify()
        if self.link is None:
            target = "../" + self.names[1]
            self.path.symlink_to(target)
            self.mutated = True
            self.link = _Link(retirement._unit_identity(self.path.lstat()), target)
        self.verify()
