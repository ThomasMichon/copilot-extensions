"""Existing Linux unregister operations with retained lock, bus and mutation guards."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

from . import linux_scheduler_activity as activity
from . import linux_scheduler_binding as binding
from . import scheduler_retirement as retirement
from . import systemd_manager_reader as reader
from . import systemd_referenced_reader as referenced
from . import systemd_reload_reader as reload_reader
from .linux_scheduler_effective import require_effective_linux_pair
from .linux_scheduler_links import LinuxActivationLinks
from .linux_scheduler_lock import LinuxSchedulerLock, hold_linux_scheduler_lock
from .self_update_types import CommandResult
from .systemd_manager_defaults import read_manager_defaults

if TYPE_CHECKING:
    from dbus_fast.aio import MessageBus


@dataclass
class LinuxRetirementResult(CommandResult):
    """No subprocess argv: effects used the explicitly addressed manager connection."""

    changed: bool = False


@dataclass
class _Progress:
    changed: bool = False


class LinuxRetirementCancelled(asyncio.CancelledError):
    """Cancellation preserves uncertainty about already submitted effects."""

    def __init__(self, *, changed: bool) -> None:
        super().__init__("Linux scheduler retirement cancelled")
        self.changed = changed


async def _retire_on_bus(
    bus: MessageBus, path: Path, uid: int, names: tuple[str, ...], deadline: float,
    *, kind: str, tier: str, home: Path, machine: str | None,
    allow_unscoped: bool = False,
    lock: LinuxSchedulerLock, progress: _Progress,
) -> LinuxRetirementResult:
    tasks = retirement._retirement_tasks(kind)
    directory = retirement._single_linux_unit_directory(tasks, home)
    before = await reader._observe(bus, path, uid, names)
    scope = binding._SearchScope.capture(before.unit_path, directory, names)
    files = retirement.LinuxUnitProof.capture(tuple(directory / name for name in names))
    retirement._inspect_linux_definition_proof(
        kind, tasks, tier, files, directory=directory, home=home, machine=machine,
        allow_unscoped=allow_unscoped,
    )
    links = LinuxActivationLinks.capture(
        before.unit_path, directory, (names[0], names[1]),
    )
    rebuilt: reload_reader.ReloadedManagerObservation | None = None
    reloads = reload_reader._ReloadSignals(before.manager_owner)
    bus.add_message_handler(reloads.observe)
    completed = 0
    stopped = False
    removed = False

    def check_files() -> None:
        lock.verify()
        retirement._require_idle_tier_lock(kind, tier, home)
        scope.verify()
        files.verify()
        links.verify()
        if retirement._single_linux_unit_directory(tasks, home) != directory:
            raise retirement.RetirementRefused("canonical scheduler directory changed")
        reader._require_operation_time(deadline)

    def require_manager(observed: reader.ManagerObservation) -> None:
        if replace(observed, units=before.units) != before:
            raise reader.ManagerReadError("manager-changed")
        if reloads.invalid or reloads.active or reloads.completed != completed:
            raise reader.ManagerReadError("concurrent-manager-reload")

    async def fresh() -> tuple[referenced.ReferencedUnit, ...]:
        check_files()
        observed = await reader._observe(bus, path, uid, names)
        require_manager(observed)
        if rebuilt is not None:
            if observed.units != tuple(unit.unit for unit in rebuilt.definitions.units):
                raise reader.ManagerReadError("bound-unit-changed")
            if await read_manager_defaults(bus, observed) != rebuilt.defaults:
                raise reader.ManagerReadError("manager-defaults-changed")
        elif observed.units != before.units:
            raise reader.ManagerReadError("unbound-unit-changed")
        units = await activity.read_loaded_units(bus, observed)
        activity.require_idle(
            units, stopped=stopped, removed=removed, before_rebuild=rebuilt is None,
        )
        for unit in units:
            binding._require_fragment(unit, directory)
        if rebuilt is not None:
            assert rebuilt.defaults is not None
            assert guard.pairs is not None
            require_effective_linux_pair(
                kind, tasks, tier, home=home, directory=directory,
                service_body=service_body, timer_body=timer_body,
                service=units[0], timer=units[1], defaults=rebuilt.defaults,
            )
            if await read_manager_defaults(bus, observed) != rebuilt.defaults:
                raise reader.ManagerReadError("manager-defaults-changed")
        final = await reader._observe(bus, path, uid, names)
        require_manager(final)
        if final.units != observed.units:
            raise reader.ManagerReadError("unit-changed-during-activity-read")
        check_files()
        return units

    loaded = any(isinstance(unit, reader.LoadedUnit) for unit in before.units)
    present = any(snapshot.contents is not None for snapshot in files.files.values())
    if not loaded and not present and links.link is None:
        await fresh()
        return LinuxRetirementResult([], 0, changed=False)

    guard = binding._BindingGuard(
        kind, (tier,), home, machine, tasks, directory, names, allow_unscoped=allow_unscoped,
    )
    service_body = timer_body = ""
    if loaded:
        if any(snapshot.contents is None for snapshot in files.files.values()):
            raise retirement.RetirementRefused("loaded retirement requires the complete canonical pair")

        async def before_rebuild() -> None:
            await fresh()
            progress.changed = True

        reload_progress = reload_reader._ReloadProgress()
        try:
            rebuilt = await reload_reader._reload_and_read_on_bus(
                bus, path, uid, names, deadline, reload_progress, guard=guard,
                include_defaults=True, retain_references=True, before_effect=before_rebuild,
            )
        finally:
            progress.changed |= reload_progress.submitted
        assert guard.scope is not None and guard.pairs is not None
        scope = guard.scope
        links.after_reload(scope.regenerable)
        files = guard.pairs[0].files
        service_body = guard.pairs[0].service_body
        timer_contents = files.files[directory / names[1]].contents
        assert timer_contents is not None
        timer_body = timer_contents.decode("utf-8")
        completed = reloads.completed
        units = await fresh()
        timer = next(unit for unit in units if unit.unit.name == names[1])
        if dict(timer.unit_properties)["ActiveState"].value == "active":
            signals = await activity.prepare_timer_job(bus, before.manager_owner, names[1])
            await fresh()
            progress.changed = True
            await activity.stop_timer(bus, signals, deadline)
        stopped = True
        await fresh()

    if links.link is not None:
        await fresh()
        progress.changed = True
        links.remove()
    for name in names:
        if files.files[directory / name].contents is not None:
            await fresh()
            progress.changed = True
            files.remove(directory / name)
            removed = True

    async def before_final_reload() -> None:
        await fresh()
        progress.changed = True

    # Do not reference/load the deleted names after this rebuild.
    final_progress = reload_reader._ReloadProgress()
    try:
        await reload_reader._reload_on_bus(
            bus, before, deadline, final_progress, before_effect=before_final_reload,
            subscribed=loaded,
        )
    finally:
        progress.changed |= final_progress.submitted
    completed = reloads.completed
    scope = scope.verify(after_reload=True)
    links.after_reload(scope.regenerable)
    check_files()
    final = await reader._observe(bus, path, uid, names)
    require_manager(final)
    activity.require_idle(
        await activity.read_loaded_units(bus, final), stopped=True, removed=True, final=True,
    )
    last = await reader._observe(bus, path, uid, names)
    require_manager(last)
    if last != final:
        raise reader.ManagerReadError("manager-changed")
    check_files()
    return LinuxRetirementResult([], 0, changed=progress.changed)


def retire_linux_scheduler(
    kind: str, tier: str, *, home: Path | None, machine: str | None = None,
    allow_unscoped: bool = False,
    timeout: float = 30.0,
) -> LinuxRetirementResult:
    """Retire an owned idle pair on the account's explicit bus; never stop a service.

    The operation retains the existing updater flock and a dedicated connection
    through file recognition, full loaded-definition rebuild binding, timer-stop
    job completion, narrowly scoped link/file removal and final manager rebuild.
    Each effect has fresh file/search/link, manager/default, activity and lock
    checks. No shell, ambient bus address, broad disable or mutation retry is used.
    Initial reload and unknown submitted outcomes count as possibly changed.
    """
    progress = _Progress()
    try:
        if sys.platform != "linux":
            raise retirement.RetirementRefused("Linux scheduler retirement is Linux-only")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise retirement.RetirementRefused("Linux scheduler retirement requires a synchronous caller")
        selected_home = Path.home() if home is None else home
        if (
            not isinstance(selected_home, Path) or not selected_home.is_absolute()
            or ".." in selected_home.parts or "\0" in str(selected_home)
        ):
            raise retirement.RetirementRefused("invalid scheduler home")
        tasks = retirement._retirement_tasks(kind)
        if tier not in tasks.TIER_SPECS:
            raise retirement.RetirementRefused("unsupported scheduler tier")
        stem = tasks.TIER_SPECS[tier].task_name
        names = (stem + ".service", stem + ".timer")
        with hold_linux_scheduler_lock(kind, tier, selected_home) as lock:
            async def operation(
                bus: MessageBus, path: Path, uid: int, addressed: tuple[str, ...], deadline: float,
            ) -> LinuxRetirementResult:
                return await _retire_on_bus(
                    bus, path, uid, addressed, deadline, kind=kind, tier=tier, home=selected_home,
                    machine=machine, allow_unscoped=allow_unscoped, lock=lock, progress=progress,
                )

            return asyncio.run(reader._read_manager_bus(
                names, operation, bus_path=Path("/run/user") / str(os.getuid()) / "bus",
                account_uid=os.getuid(), timeout=timeout,
                operation_errors=(retirement.RetirementRefused,),
            ))
    except asyncio.CancelledError as exc:
        raise LinuxRetirementCancelled(changed=progress.changed) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        if progress.changed:
            raise retirement.RetirementPartialMutation(
                f"Linux scheduler retirement incomplete; effects may already have occurred: {exc}",
            ) from exc
        if isinstance(exc, reader.ManagerReadError) and exc.reason == "connection-unavailable":
            from .linux_scheduler_registration import LinuxSchedulerUnavailable

            raise LinuxSchedulerUnavailable(
                "no reachable systemd --user manager on the account bus",
            ) from exc
        if isinstance(exc, retirement.RetirementRefused):
            raise
        raise retirement.RetirementRefused(f"Linux scheduler retirement refused: {exc}") from exc
