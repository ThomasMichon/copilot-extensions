"""Non-loading scheduler observations; never a retirement lease."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import sys

from . import scheduler_retirement as retirement
from .linux_scheduler_binding import _SearchScope
from .linux_scheduler_links import LinuxActivationLinks
from .linux_scheduler_os_paths import inventory_search_paths, require_trusted_os_unit_path
from .systemd_manager_reader import (
    LoadedUnit,
    ManagerObservation,
    UnloadedUnit,
    read_manager_units,
)


def _require_absent(paths: tuple[Path, ...]) -> None:
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise retirement.RetirementRefused(f"another unit search path contains {path}")


@dataclass(frozen=True)
class LinuxSchedulerPresence:
    """Files and loaded-name presence, without claiming cached-definition ownership."""

    directory: Path
    files: retirement.LinuxUnitProof
    shadow_paths: tuple[Path, ...]
    manager: ManagerObservation
    _scope: _SearchScope
    _links: LinuxActivationLinks | None = None
    _excluded_os_paths: tuple[Path, ...] = ()

    @property
    def definition_present(self) -> bool:
        return any(item.contents is not None for item in self.files.files.values())

    @property
    def loaded(self) -> bool:
        return any(isinstance(item, LoadedUnit) for item in self.manager.units)

    @property
    def activation_present(self) -> bool:
        return self._links is not None and self._links.link is not None

    def verify_files(self) -> None:
        try:
            for path in self._excluded_os_paths:
                require_trusted_os_unit_path(path)
            _require_absent(self.shadow_paths)
            self._scope.verify()
            self.files.verify()
            if self._links is not None:
                self._links.verify()
        except (OSError, retirement.RetirementRefused) as exc:
            self.files._refuse(f"unit search path cannot be verified: {exc}")


async def inspect_linux_scheduler_presence(
    kind: str,
    tier: str,
    *,
    home: Path,
    bus_path: Path,
    account_uid: int,
    timeout: float = 5.0,
    legacy_inventory: bool = False,
) -> LinuxSchedulerPresence:
    """Observe files and GetUnit on the selected manager without loading a unit."""
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler preflight requires Linux")
    if not isinstance(home, Path) or not home.is_absolute() or ".." in home.parts:
        raise retirement.RetirementRefused("Linux scheduler home must be absolute")
    tasks = retirement._retirement_tasks(kind)
    if tier not in tasks.TIER_SPECS:
        raise retirement.RetirementRefused(f"unsupported scheduler tier: {tier}")
    directory = retirement._single_linux_unit_directory(tasks, home)
    unit = tasks.TIER_SPECS[tier].task_name
    names = (f"{unit}.service", f"{unit}.timer")
    try:
        files = retirement.LinuxUnitProof.capture(tuple(directory / name for name in names))
        manager = await read_manager_units(
            names, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
        )
        if (
            tuple(item.name for item in manager.units) != names
            or manager.bus_path != bus_path or manager.account_uid != account_uid
        ):
            raise retirement.RetirementRefused("manager did not address the exact unit pair")
        if str(directory) not in manager.unit_path:
            raise retirement.RetirementRefused("legacy directory is outside the manager search path")
        roots, excluded = (
            inventory_search_paths(manager.unit_path, directory)
            if legacy_inventory else (manager.unit_path, ())
        )
        shadows = tuple(
            Path(path) / name
            for path in dict.fromkeys(roots)
            if Path(path) != directory
            for name in names
        )
        _require_absent(shadows)
        scope = _SearchScope.capture(roots, directory, names)
        links = LinuxActivationLinks.capture(roots, directory, names)
        result = LinuxSchedulerPresence(directory, files, shadows, manager, scope, links, excluded)
        result.verify_files()
        if retirement._single_linux_unit_directory(tasks, home) != directory:
            raise retirement.RetirementRefused("legacy unit directory changed during preflight")
        return result
    except OSError as exc:
        raise retirement.RetirementRefused(f"Linux scheduler files are unavailable: {exc}") from exc


def read_linux_scheduler_presence(
    kind: str, tier: str, *, home: Path | None, legacy_inventory: bool = False,
) -> LinuxSchedulerPresence:
    """Synchronous CLI boundary; select this account's manager, not ambient bus routing."""
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler preflight requires Linux")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise retirement.RetirementRefused("synchronous scheduler inspection needs a CLI context")
    uid = os.getuid()
    return asyncio.run(inspect_linux_scheduler_presence(
        kind, tier, home=home if home is not None else Path.home(),
        bus_path=Path("/run/user") / str(uid) / "bus", account_uid=uid,
        legacy_inventory=legacy_inventory,
    ))


@dataclass(frozen=True)
class UnloadedLinuxDefinition:
    """A point-in-time file/manager binding, not permission to change a scheduler."""

    directory: Path
    definition_present: bool
    service_body: str
    files: retirement.LinuxUnitProof
    shadow_paths: tuple[Path, ...]
    manager: ManagerObservation
    _scope: _SearchScope

    def verify_files(self) -> None:
        """Check only captured files and other search-path names, not manager state."""
        try:
            _require_absent(self.shadow_paths)
            self._scope.verify()
            self.files.verify()
        except (OSError, retirement.RetirementRefused) as exc:
            self.files._refuse(f"unit search path cannot be verified: {exc}")


async def inspect_unloaded_linux_definition(
    kind: str,
    tier: str,
    *,
    home: Path,
    bus_path: Path,
    account_uid: int,
    machine: str | None = None,
    timeout: float = 5.0,
) -> UnloadedLinuxDefinition:
    """Bind exact owned files to an explicit manager's unloaded service/timer pair.

    Loaded units refuse: neither file metadata nor a reload hint proves their
    cached definitions. The caller owns endpoint policy, lifecycle serialization
    and fresh mutation-time manager/lock checks. No existing entrypoint calls
    this function; its result must never gate incoming installation readiness.
    """
    retirement._require_idle_tier_lock(kind, tier, home)
    observation = await inspect_linux_scheduler_presence(
        kind, tier, home=home, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
    )
    if observation.loaded:
        raise retirement.RetirementRefused(
            "loaded unit definition is not proved; preserve the registration",
        )
    if not all(isinstance(item, UnloadedUnit) for item in observation.manager.units):
        raise retirement.RetirementRefused("manager did not address the exact unloaded unit pair")
    present, _, body = retirement._inspect_linux_definition_proof(
        kind, retirement._retirement_tasks(kind), tier, observation.files,
        directory=observation.directory, home=home, machine=machine,
    )
    result = UnloadedLinuxDefinition(
        observation.directory, present, body, observation.files,
        observation.shadow_paths, observation.manager, observation._scope,
    )
    result.verify_files()
    retirement._require_idle_tier_lock(kind, tier, home)
    return result
