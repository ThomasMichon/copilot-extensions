"""Non-loading activity checks and observed timer-stop completion on a pinned bus."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING

from . import scheduler_retirement as retirement
from . import systemd_manager_reader as reader
from . import systemd_referenced_reader as referenced
from . import systemd_reload_reader as reload_reader
from .systemd_referenced_reader import FrozenVariant, ReferencedUnit
from .systemd_unit_definition import _same_value

if TYPE_CHECKING:
    from dbus_fast import Message
    from dbus_fast.aio import MessageBus


async def read_loaded_units(
    bus: MessageBus, observed: reader.ManagerObservation,
) -> tuple[ReferencedUnit, ...]:
    """GetAll only objects already returned by GetUnit; never reference/load a name."""
    units = []
    for unit in observed.units:
        if isinstance(unit, reader.UnloadedUnit):
            continue
        common = await referenced._properties(
            bus, observed.manager_owner, unit, reader._MANAGER + ".Unit",
        )
        interface = reader._MANAGER + "." + unit.name.rsplit(".", 1)[1].capitalize()
        typed = await referenced._properties(bus, observed.manager_owner, unit, interface)
        units.append(ReferencedUnit(unit, common, typed))
    return tuple(units)


def _matches(value: FrozenVariant | None, expected: FrozenVariant) -> bool:
    return (
        isinstance(value, FrozenVariant) and value.signature == expected.signature
        and _same_value(value.value, expected.value)
    )


def require_idle(
    units: tuple[ReferencedUnit, ...], *, stopped: bool = False,
    removed: bool = False, final: bool = False, before_rebuild: bool = False,
) -> None:
    """Admit an idle service and, before stop, a waiting or elapsed timer."""
    for unit in units:
        common = dict(unit.unit_properties)
        service = unit.unit.name.endswith(".service")
        allowed = {("inactive", "dead"), ("failed", "failed")}
        if not service and not stopped:
            allowed |= {("active", "waiting"), ("active", "elapsed")}
        if (
            len(common) != len(unit.unit_properties)
            or not _matches(common.get("Id"), FrozenVariant("s", unit.unit.name))
            or not _matches(common.get("Names"), FrozenVariant("as", (unit.unit.name,)))
            or not _matches(common.get("LoadState"), FrozenVariant("s", "not-found" if final else "loaded"))
            or not _matches(common.get("Job"), FrozenVariant("(uo)", (0, "/")))
            or (
                common.get("ActiveState"), common.get("SubState")
            ) not in {
                (FrozenVariant("s", state), FrozenVariant("s", substate))
                for state, substate in allowed
            }
            or not any(
                _matches(common.get("NeedDaemonReload"), FrozenVariant("b", value))
                for value in ((False, True) if not final and (removed or before_rebuild) else (False,))
            )
        ):
            raise retirement.RetirementBusy(f"scheduler unit is active, queued or unverified: {unit.unit.name}")
        if final and (
            common.get("FragmentPath") != FrozenVariant("s", "")
            or common.get("DropInPaths") != FrozenVariant("as", ())
        ):
            raise retirement.RetirementRefused("removed scheduler definition is still loaded")
        if service:
            values = dict(unit.type_properties)
            if len(values) != len(unit.type_properties) or any(not _matches(values.get(name), expected) for name, expected in (
                ("MainPID", FrozenVariant("u", 0)), ("ControlPID", FrozenVariant("u", 0)),
                ("ControlGroup", FrozenVariant("s", "")),
            )):
                raise retirement.RetirementBusy("scheduler service process or cgroup is still present")


@dataclass
class _StopSignals:
    owner: str
    name: str
    completed: dict[str, tuple[int, str]] = field(default_factory=dict)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    invalid: bool = False

    def observe(self, message: Message) -> None:
        from dbus_fast import MessageType

        if (
            message.message_type != MessageType.SIGNAL or message.sender != self.owner
            or message.path != reader._MANAGER_PATH
            or message.interface != reader._MANAGER_INTERFACE or message.member != "JobRemoved"
        ):
            return
        if (
            message.signature != "uoss" or len(message.body) != 4 or message.unix_fds
            or type(message.body[0]) is not int or message.body[0] <= 0
            or not isinstance(message.body[1], str)
            or message.body[1] != f"/org/freedesktop/systemd1/job/{message.body[0]}"
            or not isinstance(message.body[2], str) or not isinstance(message.body[3], str)
        ):
            self.invalid = True
        elif message.body[2] == self.name:
            if message.body[1] in self.completed or len(self.completed) >= 16:
                self.invalid = True
            self.completed[message.body[1]] = message.body[0], message.body[3]
        self.wake.set()


async def prepare_timer_job(bus: MessageBus, owner: str, name: str) -> _StopSignals:
    """Route completion before submission; the caller owns the manager subscription."""
    signals = _StopSignals(owner, name)
    bus.add_message_handler(signals.observe)
    rule = (
        f"type='signal',sender='{owner}',path='{reader._MANAGER_PATH}',"
        f"interface='{reader._MANAGER_INTERFACE}',member='JobRemoved',arg2='{name}'"
    )
    reload_reader._require_void(await reader._call(
        bus, reader._BUS, reader._BUS_PATH, reader._BUS, "AddMatch", "s", [rule],
    ))
    return signals


async def stop_timer(bus: MessageBus, signals: _StopSignals, deadline: float) -> None:
    """Stop only the timer, without replacing queued jobs; wait for its actual result."""
    await _timer_job(bus, signals, deadline, start=False)


async def start_timer(bus: MessageBus, signals: _StopSignals, deadline: float) -> None:
    """Start only the timer, without replacing queued jobs; observe its completion."""
    await _timer_job(bus, signals, deadline, start=True)


async def _timer_job(
    bus: MessageBus, signals: _StopSignals, deadline: float, *, start: bool,
) -> None:
    action = "start" if start else "stop"
    reply = reader._value(await reader._call(
        bus, signals.owner, reader._MANAGER_PATH, reader._MANAGER_INTERFACE,
        "StartUnit" if start else "StopUnit", "ss", [signals.name, "fail"],
    ), "o")
    if not isinstance(reply, str) or re.fullmatch(r"/org/freedesktop/systemd1/job/[1-9][0-9]*", reply) is None:
        raise reader.ManagerReadError(f"invalid-{action}-job")
    while reply not in signals.completed and not signals.invalid:
        reader._require_operation_time(deadline)
        await signals.wake.wait()
        signals.wake.clear()
    if signals.invalid or signals.completed[reply][1] != "done":
        raise reader.ManagerReadError(f"timer-{action}-unverified")
