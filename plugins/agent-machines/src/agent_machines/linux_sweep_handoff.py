"""Verify that a loaded daily timer only addresses the guarded self-sweep."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from . import self_update_tasks, systemd_manager_reader as reader
from .linux_scheduler_activity import read_loaded_units, require_idle
from .linux_scheduler_binding import _require_fragment
from .linux_scheduler_effective import _execution
from .scheduler_retirement import RetirementRefused, _inspect_linux_definition_proof
from .self_update_state import TIER_SPECS
from .systemd_referenced_reader import FrozenVariant, ReferencedUnit
from .systemd_service_controls import _COMMAND_PHASES, _command_matches

if TYPE_CHECKING:
    from dbus_fast.aio import MessageBus

    from .linux_scheduler_preflight import LinuxSchedulerPresence


def _read_loaded(expected: reader.ManagerObservation) -> tuple[ReferencedUnit, ...]:
    async def observe(
        bus: MessageBus, path: Path, uid: int, names: tuple[str, ...], deadline: float,
    ) -> tuple[ReferencedUnit, ...]:
        current = await reader._observe(bus, path, uid, names, deadline)
        if current != expected:
            raise reader.ManagerReadError("self-sweep manager or loaded units changed")
        units = await read_loaded_units(bus, current)
        if await reader._observe(bus, path, uid, names, deadline) != current:
            raise reader.ManagerReadError("self-sweep manager or loaded units changed")
        return units

    return asyncio.run(reader._read_manager_bus(
        tuple(unit.name for unit in expected.units), observe,
        bus_path=expected.bus_path, account_uid=expected.account_uid, timeout=5.0,
    ))


def loaded_self_sweep_body(observed: LinuxSchedulerPresence, home: Path) -> str:
    """Prove the update-relevant projection without loading, reloading or stopping units."""
    directory = observed.directory
    _, _, body = _inspect_linux_definition_proof(
        "self", self_update_tasks, "sweep", observed.files, directory=directory, home=home,
    )
    if not body:
        raise RetirementRefused("loaded self-sweep lacks an owned stored definition")
    units = _read_loaded(observed.manager)
    if tuple(item.unit for item in units) != tuple(
        unit for unit in observed.manager.units if isinstance(unit, reader.LoadedUnit)
    ):
        raise RetirementRefused("loaded self-sweep evidence is incomplete")
    require_idle(units)
    argv, working_directory, environment = _execution(
        "self", self_update_tasks, "sweep", home, body,
    )
    service_name = TIER_SPECS["sweep"].task_name + ".service"
    for item in units:
        _require_fragment(item, directory)
        common = dict(item.unit_properties)
        values = dict(item.type_properties)
        if any(common.get(name) != FrozenVariant("as", ()) for name in ("OnSuccess", "OnFailure")):
            raise RetirementRefused("loaded self-sweep has unverified completion triggers")
        if item.unit.name != service_name:
            if values.get("Unit") != FrozenVariant("s", service_name):
                raise RetirementRefused("loaded self-sweep timer targets another service")
            continue
        expected = {
            "WorkingDirectory": FrozenVariant("s", working_directory),
            "Environment": FrozenVariant("as", environment),
            "EnvironmentFiles": FrozenVariant("a(sb)", ()),
            "UnsetEnvironment": FrozenVariant("as", ()),
            "RootDirectory": FrozenVariant("s", ""),
            "RootImage": FrozenVariant("s", ""),
        }
        if any(values.get(name) != value for name, value in expected.items()):
            raise RetirementRefused("loaded self-sweep execution environment is not canonical")
        for phase in _COMMAND_PHASES:
            for extended, suffix in ((False, ""), (True, "Ex")):
                actual = values.get(phase + suffix)
                if phase == "ExecStart":
                    matches = actual is not None and _command_matches(actual, argv, extended=extended)
                else:
                    signature = "a(sasasttttuii)" if extended else "a(sasbttttuii)"
                    matches = actual == FrozenVariant(signature, ())
                if not matches:
                    raise RetirementRefused("loaded self-sweep command is not canonical")
    observed.verify_files()
    return body
