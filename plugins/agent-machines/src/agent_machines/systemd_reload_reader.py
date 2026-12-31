"""Explicit global manager reload followed by referenced property observation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from . import systemd_manager_reader as reader
from . import systemd_referenced_reader as referenced

if TYPE_CHECKING:
    from dbus_fast import Message
    from dbus_fast.aio import MessageBus
    from .systemd_manager_defaults import ManagerDefaults


class ManagerReloadError(reader.ManagerReadError):
    """Observation failed; a submitted reload may already have changed the manager."""

    def __init__(self, cause: reader.ManagerReadError, *, reload_submitted: bool) -> None:
        super().__init__(cause.reason, error_name=cause.error_name)
        self.reload_submitted = reload_submitted


class ManagerReloadCancelled(asyncio.CancelledError):
    """Cancellation retains whether a reload may already have been submitted."""

    def __init__(self, *, reload_submitted: bool) -> None:
        super().__init__("manager-reload-cancelled")
        self.reload_submitted = reload_submitted


@dataclass(frozen=True)
class ReloadedManagerObservation:
    """A completed reload interval, not guarded-file binding or retirement admission."""

    before: reader.ManagerObservation
    definitions: referenced.ReferencedManagerObservation
    reload_cycles: int
    defaults: ManagerDefaults | None = None


class _ReloadGuard(Protocol):
    def before_reload(self, before: reader.ManagerObservation) -> None: ...

    def after_read(self, result: ReloadedManagerObservation) -> None: ...


@dataclass
class _ReloadSignals:
    owner: str
    active: bool = False
    completed: int = 0
    invalid: bool = False

    def observe(self, message: Message) -> None:
        from dbus_fast import MessageType

        if (
            message.message_type != MessageType.SIGNAL or message.sender != self.owner
            or message.path != reader._MANAGER_PATH
            or message.interface != reader._MANAGER_INTERFACE or message.member != "Reloading"
        ):
            return
        if (
            message.signature != "b" or len(message.body) != 1
            or type(message.body[0]) is not bool or message.unix_fds
        ):
            self.invalid = True
        elif message.body[0]:
            if self.active:
                self.invalid = True
            self.active = True
        elif self.active:
            self.completed += 1
            self.active = False

    def require_complete(self) -> None:
        if self.invalid or self.active or not self.completed:
            raise reader.ManagerReadError("reload-cycle-unverified")


@dataclass
class _ReloadProgress:
    submitted: bool = False


async def _reload_on_bus(
    bus: MessageBus, before: reader.ManagerObservation, deadline: float,
    progress: _ReloadProgress, *, before_effect: Callable[[], Awaitable[None]] | None = None,
    subscribed: bool = False,
) -> _ReloadSignals:
    signals = _ReloadSignals(before.manager_owner)
    bus.add_message_handler(signals.observe)
    rule = (
        f"type='signal',sender='{before.manager_owner}',"
        f"path='{reader._MANAGER_PATH}',interface='{reader._MANAGER_INTERFACE}',"
        "member='Reloading'"
    )
    _require_void(await reader._call(
        bus, reader._BUS, reader._BUS_PATH, reader._BUS, "AddMatch", "s", [rule],
    ))
    if not subscribed:
        _require_void(await reader._call(
            bus, before.manager_owner, reader._MANAGER_PATH, reader._MANAGER_INTERFACE, "Subscribe",
        ))
    if before_effect is not None:
        await before_effect()
    reader._require_operation_time(deadline)
    progress.submitted = True
    _require_void(await reader._call(
        bus, before.manager_owner, reader._MANAGER_PATH, reader._MANAGER_INTERFACE, "Reload",
    ))
    signals.require_complete()
    return signals


async def _reload_and_read_on_bus(
    bus: MessageBus, path: Path, uid: int, units: tuple[str, ...], deadline: float,
    progress: _ReloadProgress, *, guard: _ReloadGuard | None = None,
    include_defaults: bool = False, retain_references: bool = False,
    before_effect: Callable[[], Awaitable[None]] | None = None,
    subscribed: bool = False, retained_units: tuple[reader.LoadedUnit, ...] = (),
) -> ReloadedManagerObservation:
    before = await reader._observe(bus, path, uid, units)
    defaults = None
    if include_defaults:
        from .systemd_manager_defaults import read_manager_defaults

        defaults = await read_manager_defaults(bus, before)
    if guard is not None:
        guard.before_reload(before)

    async def check() -> None:
        if before_effect is not None:
            await before_effect()
        if guard is not None:
            guard.before_reload(before)

    signals = await _reload_on_bus(
        bus, before, deadline, progress, before_effect=check, subscribed=subscribed,
    )
    after = await reader._observe(bus, path, uid, units)
    if replace(after, units=before.units) != before:
        raise reader.ManagerReadError("manager-changed")
    definitions = await referenced._observe_units(
        bus, after, units, retain_references=retain_references, retained_units=retained_units,
    )
    if include_defaults:
        if await read_manager_defaults(bus, after) != defaults:
            raise reader.ManagerReadError("manager-defaults-changed")
        final = await reader._observe(bus, path, uid, units)
        if replace(final, units=before.units) != before:
            raise reader.ManagerReadError("manager-changed")
    result = ReloadedManagerObservation(before, definitions, signals.completed, defaults)
    if guard is not None:
        guard.after_read(result)
    signals.require_complete()
    return result


def _require_void(reply: Message) -> None:
    from dbus_fast import MessageType

    if reply.message_type == MessageType.ERROR:
        raise reader.ManagerReadError("method-error", error_name=reply.error_name)
    if reply.signature or reply.body:
        raise reader.ManagerReadError("invalid-void-response")


async def reload_and_read_manager_definitions(
    names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float = 5.0,
) -> ReloadedManagerObservation:
    """Reload the entire selected manager, then explicitly load/reference named units.

    This global configuration effect runs generators and can affect other units.
    No production caller invokes it. The caller must own that effect, guarded
    canonical files/search paths, lifecycle serialization and activity/lock
    admission. It must not replace the non-loading reader or unloaded preflight.

    The dedicated connection subscribes to manager signals as well as installing
    the bus routing match; disconnect releases that manager-owned subscription.
    A Reload reply alone can conceal a failed rebuild in systemd 255. Success
    also requires a complete Reloading(true/false) cycle from the pinned manager
    during this observation. Signals have no transaction ID: another completed
    cycle within the same caller-guarded interval can satisfy that condition.
    All reads and cleanup share one deadline; nothing retries a reload. Errors
    and cancellation retain whether submission may already have occurred.

    Returned properties still have runtime-aware getters. Establishing their
    stored configuration requires the caller's file binding and native
    qualification; this result grants no ownership or retirement permission
    and must not veto an incoming installation.
    """
    return await _reload_and_read_manager_definitions(
        names, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
    )


async def _reload_and_read_manager_definitions(
    names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float,
    guard: _ReloadGuard | None = None,
    include_defaults: bool = False,
) -> ReloadedManagerObservation:
    progress = _ReloadProgress()

    async def operation(
        bus: MessageBus, path: Path, uid: int, units: tuple[str, ...],
        operation_deadline: float,
    ) -> ReloadedManagerObservation:
        return await _reload_and_read_on_bus(
            bus, path, uid, units, operation_deadline, progress, guard=guard,
            include_defaults=include_defaults,
        )

    try:
        return await reader._read_manager_bus(
            names, operation, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
        )
    except asyncio.CancelledError as exc:
        raise ManagerReloadCancelled(reload_submitted=progress.submitted) from exc
    except reader.ManagerReadError as exc:
        raise ManagerReloadError(exc, reload_submitted=progress.submitted) from exc
