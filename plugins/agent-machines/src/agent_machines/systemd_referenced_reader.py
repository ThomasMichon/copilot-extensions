"""Explicitly loading, connection-referenced systemd property snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias, Union

from . import systemd_manager_reader as reader

if TYPE_CHECKING:
    from dbus_fast.aio import MessageBus

_UNIT = reader._MANAGER + ".Unit"
_PROPERTIES = "org.freedesktop.DBus.Properties"
FrozenValue: TypeAlias = Union[
    str, int, float, bool, bytes, tuple["FrozenValue", ...], "FrozenVariant",
]


@dataclass(frozen=True)
class FrozenVariant:
    """A received D-Bus type and recursively immutable value."""

    signature: str
    value: FrozenValue


@dataclass(frozen=True)
class ReferencedUnit:
    """Properties read while referenced, not definition ownership or inactivity."""

    unit: reader.LoadedUnit
    unit_properties: tuple[tuple[str, FrozenVariant], ...]
    type_properties: tuple[tuple[str, FrozenVariant], ...]


@dataclass(frozen=True)
class ReferencedManagerObservation:
    """A completed, released observation, never a retained reference or lease."""

    before: reader.ManagerObservation
    units: tuple[ReferencedUnit, ...]


def _freeze(value: object) -> FrozenValue:
    from dbus_fast import Variant

    if isinstance(value, Variant):
        return FrozenVariant(value.signature, _freeze(value.value))
    if isinstance(value, (str, int, float, bool, bytes)):
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, dict):
        return tuple((_freeze(key), _freeze(item)) for key, item in value.items())
    raise reader.ManagerReadError("invalid-property-value")


async def _properties(
    bus: MessageBus, owner: str, unit: reader.LoadedUnit, interface: str,
) -> tuple[tuple[str, FrozenVariant], ...]:
    return await _path_properties(bus, owner, unit.object_path, interface)


async def _path_properties(
    bus: MessageBus, owner: str, path: str, interface: str,
) -> tuple[tuple[str, FrozenVariant], ...]:
    from dbus_fast import Variant

    values = reader._value(await reader._call(
        bus, owner, path, _PROPERTIES, "GetAll", "s", [interface],
    ), "a{sv}")
    if not isinstance(values, dict) or not values:
        raise reader.ManagerReadError("invalid-unit-properties")
    result: list[tuple[str, FrozenVariant]] = []
    for key, value in values.items():
        if not isinstance(key, str) or not key or not isinstance(value, Variant):
            raise reader.ManagerReadError("invalid-unit-properties")
        result.append((key, FrozenVariant(value.signature, _freeze(value.value))))
    return tuple(sorted(result))


async def _reference(bus: MessageBus, owner: str, member: str, name: str) -> None:
    reply = await reader._call(
        bus, owner, reader._MANAGER_PATH, reader._MANAGER_INTERFACE, member, "s", [name],
    )
    from dbus_fast import MessageType

    if reply.message_type == MessageType.ERROR:
        raise reader.ManagerReadError("method-error", error_name=reply.error_name)
    if reply.signature or reply.body:
        raise reader.ManagerReadError("invalid-reference-response")


async def _observe(
    bus: MessageBus, bus_path: Path, uid: int, names: tuple[str, ...],
    _operation_deadline: float,
) -> ReferencedManagerObservation:
    before = await reader._observe(bus, bus_path, uid, names)
    return await _observe_units(bus, before, names)


async def _observe_units(
    bus: MessageBus, before: reader.ManagerObservation, names: tuple[str, ...],
    *, retain_references: bool = False,
    retained_units: tuple[reader.LoadedUnit, ...] = (),
) -> ReferencedManagerObservation:
    owner = before.manager_owner
    held = {unit.name: unit for unit in retained_units}
    if retained_units and (
        not retain_references or len(held) != len(retained_units)
        or any(unit not in before.units or unit.name not in names for unit in retained_units)
    ):
        raise reader.ManagerReadError("invalid-retained-references")
    # RefUnit may load a disappeared unit; this API deliberately owns that effect.
    for name in names:
        if name not in held:
            await _reference(bus, owner, "RefUnit", name)
    units: list[ReferencedUnit] = []
    for name in names:
        unit = await reader._lookup(bus, owner, name)
        if not isinstance(unit, reader.LoadedUnit):
            raise reader.ManagerReadError("unit-missing-after-reference")
        if name in held and unit != held[name]:
            raise reader.ManagerReadError("retained-unit-changed")
        common = await _properties(bus, owner, unit, _UNIT)
        values = dict(common)
        if (
            values.get("Id") != FrozenVariant("s", name)
            or values.get("LoadState") != FrozenVariant("s", "loaded")
        ):
            raise reader.ManagerReadError("unit-identity-mismatch")
        interface = reader._MANAGER + ("." + name.rsplit(".", 1)[1].capitalize())
        typed = await _properties(bus, owner, unit, interface)
        units.append(ReferencedUnit(unit, common, typed))
    if (
        await reader._unit_path(bus, owner) != before.unit_path
        or await reader._owner(bus) != owner
    ):
        raise reader.ManagerReadError("manager-changed")
    if not retain_references:
        for name in reversed(names):
            await _reference(bus, owner, "UnrefUnit", name)
    return ReferencedManagerObservation(before, tuple(units))


async def read_referenced_manager_definitions(
    names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float = 5.0,
) -> ReferencedManagerObservation:
    """Explicitly reference/load units, read properties, release and disconnect.

    This is not a non-loading read: RefUnit may load even initially absent units.
    References prevent garbage collection, not concurrent reload or mutation.
    Success requires every explicit UnrefUnit; errors/cancellation disconnect the
    dedicated connection so its manager-owned references cannot outlive it.
    The shared deadline includes all requests and disconnect settlement.

    No existing entrypoint calls this function. The caller owns effect authority,
    endpoint policy, lifecycle serialization, complete definition recognition,
    file/activity/lock admission and fresh mutation-time checks. Returned raw
    properties alone neither prove ownership nor gate incoming installation.
    """
    return await reader._read_manager_bus(
        names, _observe, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
    )
