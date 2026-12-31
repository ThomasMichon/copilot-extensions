"""Explicit canonical-file binding across one global user-manager rebuild."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import stat
import sys
from typing import Any

from . import scheduler_retirement as retirement
from . import systemd_manager_reader as reader
from . import systemd_reload_reader as reload_reader
from .systemd_referenced_reader import FrozenVariant, ReferencedUnit

_GENERATORS = frozenset(("generator", "generator.early", "generator.late"))


def _directory_identity(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise retirement.RetirementRefused(f"unit search ancestor is not a directory: {path}")
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid


def _require_absent(paths: tuple[Path, ...]) -> None:
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise retirement.RetirementRefused(f"unsupported unit search entry: {path}")


def _auxiliary_names(name: str) -> set[str]:
    stem, suffix = name.rsplit(".", 1)
    prefixes = {name, suffix}
    prefixes.update(stem[:index + 1] + "." + suffix for index, char in enumerate(stem) if char == "-")
    return {
        prefix + extension
        for prefix in prefixes
        for extension in (".d", ".wants", ".requires", ".upholds")
    }


@dataclass(frozen=True)
class _SearchScope:
    ancestors: tuple[tuple[Path, tuple[int, ...] | None], ...]
    absent: tuple[Path, ...]
    regenerable: frozenset[Path]

    @classmethod
    def capture(cls, roots: tuple[str, ...], directory: Path, names: tuple[str, ...]) -> _SearchScope:
        if str(directory) not in roots:
            raise retirement.RetirementRefused("canonical directory is outside the manager search path")
        paths = tuple(dict.fromkeys(Path(root) for root in roots))
        if any(str(Path(root)) != root for root in roots):
            raise retirement.RetirementRefused("manager search paths are not canonical")
        ancestors = dict.fromkeys(parent for path in paths for parent in (*reversed(path.parents), path))
        identities = tuple((path, _directory_identity(path)) for path in ancestors)
        generator_roots = {
            parent / name
            for parent in {path.parent for path in paths if path.parent.name == "systemd"}
            if all(parent / name in paths for name in _GENERATORS)
            for name in _GENERATORS
        }
        protected = {*directory.parents, directory}
        regenerable = frozenset(
            path for path in ancestors
            if path not in protected and any(path.is_relative_to(root) for root in generator_roots)
        )
        auxiliaries = sorted(set().union(*(_auxiliary_names(name) for name in names)))
        absent = tuple(
            path / name for path in paths
            for name in (*(() if path == directory else names), *auxiliaries)
        )
        _require_absent(absent)
        return cls(identities, absent, regenerable)

    def verify(self, *, after_reload: bool = False) -> _SearchScope:
        current: list[tuple[Path, tuple[int, ...] | None]] = []
        for path, expected in self.ancestors:
            actual = _directory_identity(path)
            if actual != expected and not (after_reload and path in self.regenerable):
                raise retirement.RetirementRefused(f"unit search ancestor changed: {path}")
            current.append((path, actual))
        _require_absent(self.absent)
        return _SearchScope(tuple(current), self.absent, self.regenerable)


@dataclass(frozen=True)
class RebuiltLinuxPair:
    """Canonical complete pair captured before a rebuild, not an activity lease."""

    tier: str
    service_body: str
    files: retirement.LinuxUnitProof


@dataclass(frozen=True)
class RebuiltLinuxDefinitions:
    """Released file-to-rebuilt-configuration evidence, not retirement admission."""

    directory: Path
    pairs: tuple[RebuiltLinuxPair, ...]
    manager: reload_reader.ReloadedManagerObservation
    _scope: _SearchScope

    def verify_files(self) -> None:
        """Recheck only captured files/search entries; never reload or query a manager."""
        self._scope.verify()
        for pair in self.pairs:
            pair.files.verify()


def _require_fragment(unit: ReferencedUnit, directory: Path) -> None:
    expected = {
        "Id": FrozenVariant("s", unit.unit.name),
        "Names": FrozenVariant("as", (unit.unit.name,)),
        "LoadState": FrozenVariant("s", "loaded"),
        "FragmentPath": FrozenVariant("s", str(directory / unit.unit.name)),
        "SourcePath": FrozenVariant("s", ""),
        "Following": FrozenVariant("s", ""),
        "DropInPaths": FrozenVariant("as", ()),
        "Transient": FrozenVariant("b", False),
    }
    values = dict(unit.unit_properties)
    if len(values) != len(unit.unit_properties):
        raise retirement.RetirementRefused("duplicate common Unit properties")
    for name, wanted in expected.items():
        actual = values.get(name)
        if (
            not isinstance(actual, FrozenVariant)
            or actual.signature != wanted.signature
            or type(actual.value) is not type(wanted.value)
            or actual.value != wanted.value
        ):
            raise retirement.RetirementRefused(f"rebuilt unit fragment does not match: {unit.unit.name}: {name}")


@dataclass
class _BindingGuard:
    kind: str
    tiers: tuple[str, ...]
    home: Path
    machine: str | None
    tasks: Any
    directory: Path
    names: tuple[str, ...]
    allow_unscoped: bool = False
    pairs: tuple[RebuiltLinuxPair, ...] | None = None
    scope: _SearchScope | None = None

    def _verify_files(self, *, after_reload: bool = False) -> None:
        if self.pairs is None or self.scope is None:
            raise retirement.RetirementRefused("canonical file scope was not captured")
        scope = self.scope.verify(after_reload=after_reload)
        for pair in self.pairs:
            pair.files.verify()
        if retirement._single_linux_unit_directory(self.tasks, self.home) != self.directory:
            raise retirement.RetirementRefused("canonical directory changed during rebuild")
        for tier in self.tiers:
            retirement._require_idle_tier_lock(self.kind, tier, self.home)
        self.scope = scope

    def before_reload(self, before: reader.ManagerObservation) -> None:
        try:
            if self.pairs is None:
                self.scope = _SearchScope.capture(before.unit_path, self.directory, self.names)
                pairs: list[RebuiltLinuxPair] = []
                for index, tier in enumerate(self.tiers):
                    paths = tuple(self.directory / name for name in self.names[2 * index:2 * index + 2])
                    proof = retirement.LinuxUnitProof.capture(paths)
                    if any(snapshot.contents is None for snapshot in proof.files.values()):
                        raise retirement.RetirementRefused("rebuild binding requires a complete stored pair")
                    _, _, body = retirement._inspect_linux_definition_proof(
                        self.kind, self.tasks, tier, proof, directory=self.directory,
                        home=self.home, machine=self.machine, allow_unscoped=self.allow_unscoped,
                    )
                    pairs.append(RebuiltLinuxPair(tier, body, proof))
                self.pairs = tuple(pairs)
            self._verify_files()
        except (OSError, retirement.RetirementRefused) as exc:
            raise reader.ManagerReadError(f"file-binding-refused: {exc}") from exc

    def after_read(self, result: reload_reader.ReloadedManagerObservation) -> None:
        from .linux_scheduler_effective import require_effective_linux_pair

        try:
            self._verify_files(after_reload=True)
            if tuple(unit.unit.name for unit in result.definitions.units) != self.names:
                raise retirement.RetirementRefused("rebuilt observation did not address the captured units")
            for unit in result.definitions.units:
                _require_fragment(unit, self.directory)
            if result.defaults is None or self.pairs is None:
                raise retirement.RetirementRefused("independent manager defaults are unavailable")
            for index, pair in enumerate(self.pairs):
                service, timer = result.definitions.units[2 * index:2 * index + 2]
                contents = pair.files.files[self.directory / timer.unit.name].contents
                if contents is None:
                    raise retirement.RetirementRefused("canonical timer was not captured")
                require_effective_linux_pair(
                    self.kind, self.tasks, pair.tier, home=self.home, directory=self.directory,
                    service_body=pair.service_body, timer_body=contents.decode("utf-8"),
                    service=service, timer=timer, defaults=result.defaults,
                )
        except (OSError, retirement.RetirementRefused) as exc:
            raise reader.ManagerReadError(f"file-binding-refused: {exc}") from exc


async def reload_and_bind_linux_definitions(
    kind: str,
    tiers: tuple[str, ...],
    *,
    home: Path,
    bus_path: Path,
    account_uid: int,
    machine: str | None = None,
    timeout: float = 5.0,
) -> RebuiltLinuxDefinitions:
    """Bind complete canonical scheduler pairs across one explicit global reload.

    The caller must own the global generator/configuration effect and serialize
    lifecycle/file changes throughout this call. This is not a read-only API,
    a lock acquisition or protection against a non-cooperating writer's ABA.
    No production entrypoint calls it. Unloaded-only inspection remains separate.

    All pairs must exist and match supported complete renderer bodies before
    submitting Reload. Other exact fragments, type/name/dash-prefix drop-ins
    and dependency directories refuse, as do links or replaced stable ancestors.
    The complete generator/generator.early/generator.late sibling layout under
    a systemd parent in UnitPath may be regenerated only across the completed
    reload, never by relaxing canonical-file ancestry or relevant-name checks.
    The returned scope pins the post-reload directory identities again.
    File identities/content and search scope are rechecked before submission
    and after reading the rebuilt, unaliased, non-transient canonical fragments.
    One shared bus deadline covers all tiers, the reload and connection cleanup.
    Errors/cancellation retain reload-submission uncertainty; nothing retries.

    This binds newly read stored configuration, not the old cached definition.
    All exposed Unit/Service/Timer properties must also match the admitted
    renderings and independent defaults from the addressed manager/process.
    Defaults are read around the rebuild interval on the same connection;
    unknown versions, unsupported process ABIs or changed defaults refuse.
    Runtime-aware getters do not replace the complete stored-file binding.
    Native qualification, activity admission and fresh mutation-time protection
    remain necessary.
    A refusal preserves outgoing registrations and must not veto an incoming
    installation. This helper directly edits no canonical scheduler file;
    the explicit manager reload still regenerates its own output files.
    """
    try:
        if (
            sys.platform != "linux" or not isinstance(home, Path) or not home.is_absolute()
            or ".." in home.parts or "\0" in str(home)
            or not isinstance(tiers, tuple) or not 1 <= len(tiers) <= 8
            or any(not isinstance(tier, str) for tier in tiers)
            or len(set(tiers)) != len(tiers)
        ):
            raise retirement.RetirementRefused("invalid Linux scheduler binding request")
        tasks = retirement._retirement_tasks(kind)
        if any(tier not in tasks.TIER_SPECS for tier in tiers):
            raise retirement.RetirementRefused("unsupported scheduler tier")
        directory = retirement._single_linux_unit_directory(tasks, home)
    except (OSError, retirement.RetirementRefused) as exc:
        raise reload_reader.ManagerReloadError(
            reader.ManagerReadError(f"file-binding-refused: {exc}"), reload_submitted=False,
        ) from exc
    names = tuple(
        tasks.TIER_SPECS[tier].task_name + suffix
        for tier in tiers for suffix in (".service", ".timer")
    )
    guard = _BindingGuard(kind, tiers, home, machine, tasks, directory, names)
    result = await reload_reader._reload_and_read_manager_definitions(
        names, bus_path=bus_path, account_uid=account_uid, timeout=timeout, guard=guard,
        include_defaults=True,
    )
    assert guard.pairs is not None and guard.scope is not None
    return RebuiltLinuxDefinitions(directory, guard.pairs, result, guard.scope)
