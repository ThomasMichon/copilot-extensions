"""Unwired, unloaded-only scheduler observations; never a retirement lease."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys

from . import scheduler_retirement as retirement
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
class UnloadedLinuxDefinition:
    """A point-in-time file/manager binding, not permission to change a scheduler."""

    directory: Path
    definition_present: bool
    service_body: str
    files: retirement.LinuxUnitProof
    shadow_paths: tuple[Path, ...]
    manager: ManagerObservation

    def verify_files(self) -> None:
        """Check only captured files and other search-path names, not manager state."""
        try:
            _require_absent(self.shadow_paths)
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
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler preflight requires Linux")
    if not isinstance(home, Path) or not home.is_absolute() or ".." in home.parts:
        raise retirement.RetirementRefused("Linux scheduler home must be absolute")
    tasks = retirement._retirement_tasks(kind)
    if tier not in tasks.TIER_SPECS:
        raise retirement.RetirementRefused(f"unsupported scheduler tier: {tier}")
    retirement._require_idle_tier_lock(kind, tier, home)
    directory = retirement._single_linux_unit_directory(tasks, home)
    unit = tasks.TIER_SPECS[tier].task_name
    names = (f"{unit}.service", f"{unit}.timer")
    try:
        proof = retirement.LinuxUnitProof.capture(tuple(directory / name for name in names))
        present, _, body = retirement._inspect_linux_definition_proof(
            kind, tasks, tier, proof, directory=directory, home=home, machine=machine,
        )
        observation = await read_manager_units(
            names, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
        )
        if any(isinstance(item, LoadedUnit) for item in observation.units):
            raise retirement.RetirementRefused(
                "loaded unit definition is not proved; preserve the registration",
            )
        if observation.units != tuple(UnloadedUnit(name) for name in names):
            raise retirement.RetirementRefused("manager did not address the exact unit pair")
        if str(directory) not in observation.unit_path:
            raise retirement.RetirementRefused("legacy directory is outside the manager search path")
        shadows = tuple(
            Path(path) / name
            for path in dict.fromkeys(observation.unit_path)
            if Path(path) != directory
            for name in names
        )
        result = UnloadedLinuxDefinition(
            directory, present, body, proof, shadows, observation,
        )
        result.verify_files()
        if retirement._single_linux_unit_directory(tasks, home) != directory:
            raise retirement.RetirementRefused("legacy unit directory changed during preflight")
        retirement._require_idle_tier_lock(kind, tier, home)
        return result
    except OSError as exc:
        raise retirement.RetirementRefused(f"Linux scheduler files are unavailable: {exc}") from exc
