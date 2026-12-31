"""Register the canonical timer through retained account-bus and updater custody."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import os
from pathlib import Path
import stat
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
class LinuxRegistrationResult(CommandResult):
    changed: bool = False


@dataclass
class _Progress:
    changed: bool = False


class LinuxRegistrationCancelled(asyncio.CancelledError):
    def __init__(self, *, changed: bool) -> None:
        super().__init__("Linux scheduler registration cancelled")
        self.changed = changed


class LinuxSchedulerUnavailable(retirement.RetirementRefused):
    """The explicitly addressed account bus is absent or not accepting connections."""


def _controlled_path(path: Path, *, directory: bool) -> None:
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler paths require Linux")
    info = path.lstat()
    if (
        not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022
        or (not directory and info.st_nlink != 1)
    ):
        raise retirement.RetirementRefused(f"scheduler path is not account-controlled: {path}")


async def _register_on_bus(
    bus: MessageBus, path: Path, uid: int, names: tuple[str, ...], deadline: float,
    *, kind: str, tier: str, home: Path, machine: str | None,
    lock: LinuxSchedulerLock, progress: _Progress,
) -> LinuxRegistrationResult:
    if sys.platform != "linux":
        raise retirement.RetirementRefused("Linux scheduler registration requires Linux")
    tasks = retirement._retirement_tasks(kind)
    directory = retirement._single_linux_unit_directory(tasks, home)
    before = await reader._observe(bus, path, uid, names)
    scope = binding._SearchScope.capture(before.unit_path, directory, names)
    files = retirement.LinuxUnitProof.capture(tuple(directory / name for name in names))
    retirement._inspect_linux_definition_proof(
        kind, tasks, tier, files, directory=directory, home=home, machine=None,
    )
    links = LinuxActivationLinks.capture(before.unit_path, directory, (names[0], names[1]))
    inherited = await read_manager_defaults(bus, before)
    rebuilt: reload_reader.ReloadedManagerObservation | None = None
    reloads = reload_reader._ReloadSignals(before.manager_owner)
    bus.add_message_handler(reloads.observe)
    completed = 0
    stopped = dirty = False
    service_body = timer_body = ""

    def check_files() -> None:
        lock.verify()
        retirement._require_idle_tier_lock(kind, tier, home)
        retirement.require_registration_policy(kind, home)
        scope.verify()
        files.verify()
        links.verify()
        for parent in (home / ".config", home / ".config/systemd", directory, links.path.parent):
            if binding._directory_identity(parent) is not None:
                _controlled_path(parent, directory=True)
        for item, snapshot in files.files.items():
            if snapshot.contents is not None:
                _controlled_path(item, directory=False)
        if retirement._single_linux_unit_directory(tasks, home) != directory:
            raise retirement.RetirementRefused("canonical scheduler directory changed")
        reader._require_operation_time(deadline)

    def require_manager(observed: reader.ManagerObservation) -> None:
        if replace(observed, units=before.units) != before:
            raise reader.ManagerReadError("manager-changed")
        if reloads.invalid or reloads.active or reloads.completed != completed:
            raise reader.ManagerReadError("concurrent-manager-reload")

    async def fresh(*, activated: bool = False) -> tuple[referenced.ReferencedUnit, ...]:
        check_files()
        observed = await reader._observe(bus, path, uid, names)
        require_manager(observed)
        expected = (
            tuple(unit.unit for unit in rebuilt.definitions.units)
            if rebuilt is not None else before.units
        )
        if observed.units != expected:
            raise reader.ManagerReadError("bound-unit-changed")
        if await read_manager_defaults(bus, observed) != inherited:
            raise reader.ManagerReadError("manager-defaults-changed")
        units = await activity.read_loaded_units(bus, observed)
        if not activated:
            activity.require_idle(
                units, stopped=stopped, removed=dirty, before_rebuild=rebuilt is None,
            )
        for unit in units:
            binding._require_fragment(unit, directory)
        if rebuilt is not None:
            require_effective_linux_pair(
                kind, tasks, tier, home=home, directory=directory,
                service_body=service_body, timer_body=timer_body,
                service=units[0], timer=units[1], defaults=inherited,
            )
        if await read_manager_defaults(bus, observed) != inherited:
            raise reader.ManagerReadError("manager-defaults-changed")
        final = await reader._observe(bus, path, uid, names)
        require_manager(final)
        if final != observed:
            raise reader.ManagerReadError("unit-changed-during-definition-read")
        check_files()
        return units

    async def before_effect() -> None:
        await fresh()
        progress.changed = True

    async def rebuild(*, incoming: bool) -> None:
        nonlocal rebuilt, completed, scope, files, service_body, timer_body, dirty
        guard = binding._BindingGuard(
            kind, (tier,), home, machine if incoming else None, tasks, directory, names,
        )
        submitted = reload_reader._ReloadProgress()
        try:
            result = await reload_reader._reload_and_read_on_bus(
                bus, path, uid, names, deadline, submitted, guard=guard,
                include_defaults=True, retain_references=True, before_effect=before_effect,
                subscribed=rebuilt is not None,
                retained_units=(
                    tuple(unit.unit for unit in rebuilt.definitions.units)
                    if rebuilt is not None else ()
                ),
            )
        finally:
            progress.changed |= submitted.submitted
        if result.defaults != inherited:
            raise reader.ManagerReadError("manager-defaults-changed")
        assert guard.scope is not None and guard.pairs is not None
        scope, files = guard.scope, guard.pairs[0].files
        links.after_reload(scope.regenerable)
        service_body = guard.pairs[0].service_body
        contents = files.files[directory / names[1]].contents
        assert contents is not None
        timer_body = contents.decode("utf-8")
        rebuilt = result
        completed = reloads.completed
        dirty = False
        await fresh()

    loaded = any(isinstance(unit, reader.LoadedUnit) for unit in before.units)
    if loaded:
        if any(snapshot.contents is None for snapshot in files.files.values()):
            raise retirement.RetirementRefused("loaded registration requires the complete canonical pair")
        await rebuild(incoming=False)
        units = await fresh()
        if dict(units[1].unit_properties)["ActiveState"].value == "active":
            signals = await activity.prepare_timer_job(bus, before.manager_owner, names[1])
            await before_effect()
            await activity.stop_timer(bus, signals, deadline)
        stopped = True
        await fresh()

    for parent in (home / ".config", home / ".config/systemd", directory, links.path.parent):
        if binding._directory_identity(parent) is None:
            await before_effect()
            descriptor = os.open(parent.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                expected_parent = binding._directory_identity(parent.parent)
                opened = os.fstat(descriptor)
                if expected_parent != (
                    opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid, opened.st_gid,
                ):
                    raise retirement.RetirementRefused("scheduler directory parent changed")
                os.mkdir(parent.name, mode=0o700, dir_fd=descriptor)
            finally:
                os.close(descriptor)
            identity = binding._directory_identity(parent)
            scope = replace(scope, ancestors=tuple(
                (item, identity if item == parent else expected)
                for item, expected in scope.ancestors
            ))
            links.parents = tuple(
                (item, identity if item == parent else expected)
                for item, expected in links.parents
            )
            check_files()

    incoming_service = (
        tasks.render_linux_service_unit(tier, home=home, machine=machine)
        if kind == "self" else tasks.render_linux_service_unit(tier, home=home)
    )
    incoming_timer = tasks.render_linux_timer_unit(tier)
    for name, body in zip(names, (incoming_service, incoming_timer)):
        if files.files[directory / name].contents != body.encode("utf-8"):
            await before_effect()
            files.write(directory / name, body)
            dirty = True
    if links.link is None:
        await before_effect()
        links.enable()
    await rebuild(incoming=True)
    signals = await activity.prepare_timer_job(bus, before.manager_owner, names[1])
    await before_effect()
    await activity.start_timer(bus, signals, deadline)
    stopped = False
    units = await fresh(activated=True)
    timer = dict(units[1].unit_properties)
    expected_timer = {
        "ActiveState": referenced.FrozenVariant("s", "active"),
        "Job": referenced.FrozenVariant("(uo)", (0, "/")),
        "NeedDaemonReload": referenced.FrozenVariant("b", False),
    }
    if (
        any(timer.get(name) != expected for name, expected in expected_timer.items())
        or timer.get("SubState") not in (
            referenced.FrozenVariant("s", "waiting"), referenced.FrozenVariant("s", "elapsed"),
        )
        or links.link is None
    ):
        raise reader.ManagerReadError("timer-activation-unverified")
    return LinuxRegistrationResult([], 0, changed=progress.changed)


def register_linux_scheduler(
    kind: str, tier: str, *, home: Path | None, machine: str | None = None,
    timeout: float = 30.0,
) -> LinuxRegistrationResult:
    """Replace only admitted scheduler files and activate the rebuilt owned timer.

    This scheduler-specific operation does not authorize or gate incoming runtime
    readiness. It preserves unrelated files, active installers and foreign slots.
    """
    progress = _Progress()
    try:
        if sys.platform != "linux":
            raise retirement.RetirementRefused("Linux scheduler registration is Linux-only")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise retirement.RetirementRefused("Linux scheduler registration requires a synchronous caller")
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
            ) -> LinuxRegistrationResult:
                return await _register_on_bus(
                    bus, path, uid, addressed, deadline, kind=kind, tier=tier, home=selected_home,
                    machine=machine, lock=lock, progress=progress,
                )

            return asyncio.run(reader._read_manager_bus(
                names, operation, bus_path=Path("/run/user") / str(os.getuid()) / "bus",
                account_uid=os.getuid(), timeout=timeout,
                operation_errors=(retirement.RetirementRefused,),
            ))
    except asyncio.CancelledError as exc:
        raise LinuxRegistrationCancelled(changed=progress.changed) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        if progress.changed:
            raise retirement.RetirementPartialMutation(
                f"Linux scheduler registration incomplete; effects may already have occurred: {exc}",
            ) from exc
        if isinstance(exc, reader.ManagerReadError) and exc.reason == "connection-unavailable":
            raise LinuxSchedulerUnavailable(
                "no reachable systemd --user manager on the account bus",
            ) from exc
        if isinstance(exc, retirement.RetirementRefused):
            raise
        raise retirement.RetirementRefused(f"Linux scheduler registration refused: {exc}") from exc
