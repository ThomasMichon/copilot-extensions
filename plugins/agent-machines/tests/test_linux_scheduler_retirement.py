"""Fixture-only existing-entrypoint retirement, not native scheduler qualification."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import linux_scheduler_retirement as lifecycle
from agent_machines.linux_scheduler_links import LinuxActivationLinks
from agent_machines import scheduler_retirement as retirement
from agent_machines import self_update_lock, fleet_update_lock
from agent_machines import systemd_manager_defaults as defaults
from agent_machines import systemd_manager_reader as reader

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, Variant
import fcntl

from .test_linux_scheduler_binding import BindingBus
from .test_systemd_manager_defaults import PROCESS
from .test_systemd_manager_reader import OWNER


class RetirementBus(BindingBus):
    def __init__(
        self, home: Path, kind: str, *, existing_files: bool = False, tier: str | None = None,
    ) -> None:
        super().__init__(
            home, kind, create_files=not existing_files,
            tiers=(tier,) if tier is not None else ("sweep",) if existing_files else None,
        )
        self.tiers = self.tiers[:1]
        self.names = self.names[:2]
        self.objects = self.objects[:2]
        self.loaded = set(self.names)
        self.timer_active = True
        self.stop_result = "done"
        self.stop_events = True
        self.stop_count = 0
        self.cancel_stop = False
        self.active_service = False
        self.getall_gate: asyncio.Event | None = None
        self.getall_entered: asyncio.Event | None = None

    def _definition(self, name: str, interface: str) -> dict[str, Variant]:
        values = super()._definition(name, interface)
        if interface == reader._MANAGER + ".Unit":
            missing = not (self.directory / name).exists()
            if self.timer_active and name.endswith(".timer"):
                values.update({"ActiveState": Variant("s", "active"), "SubState": Variant("s", "waiting")})
            if missing:
                values["NeedDaemonReload"] = Variant("b", True)
                if sum(call.member == "Reload" for call in self.calls) >= 2:
                    values.update({
                        "LoadState": Variant("s", "not-found"), "FragmentPath": Variant("s", ""),
                        "NeedDaemonReload": Variant("b", False),
                    })
        elif name.endswith(".service") and self.active_service:
            values["MainPID"] = Variant("u", 456)
        return values

    def require_lock(self) -> None:
        locks = self_update_lock if self.kind == "self" else fleet_update_lock
        with locks._posix_lock_file_path(self.tiers[0], self.home).open("r+b") as stream:
            with pytest.raises(BlockingIOError):
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    async def call(self, request: Message) -> Message:
        if request.member in {"Reload", "StopUnit", "RefUnit"}:
            self.require_lock()
            assert not self.disconnected
        if request.member == "StopUnit":
            request.serial = len(self.calls) + 1
            self.calls.append(request)
            self.stop_count += 1
            if self.cancel_stop:
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
            assert request.body == [self.names[1], "fail"]
            if self.stop_events:
                signal = Message.new_signal(
                    reader._MANAGER_PATH, reader._MANAGER_INTERFACE,
                    "JobRemoved", "uoss",
                    [42, "/org/freedesktop/systemd1/job/42", self.names[1], self.stop_result],
                )
                signal.sender = OWNER
                self.timer_active = False
                for handler in self.handlers:
                    handler(signal)
            reply = Message.new_method_return(request, "o", ["/org/freedesktop/systemd1/job/42"])
            reply.sender = OWNER
            return self.change(request, reply)
        if request.member == "GetAll" and request.path != reader._MANAGER_PATH:
            request.serial = len(self.calls) + 1
            self.calls.append(request)
            if self.getall_entered is not None:
                self.getall_entered.set()
            if self.getall_gate is not None:
                await self.getall_gate.wait()
            name = self.names[self.objects.index(request.path)]
            reply = Message.new_method_return(request, "a{sv}", [self._definition(name, request.body[0])])
            reply.sender = OWNER
            return self.change(request, reply)
        reply = await super().call(request)
        if request.member == "Reload":
            self.loaded.update(self.references)
        return reply


@pytest.fixture
def bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> RetirementBus:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    instance = RetirementBus(tmp_path, getattr(request, "param", "self"))
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    parent = instance.directory / "timers.target.wants"
    parent.mkdir()
    (parent / instance.names[1]).symlink_to("../" + instance.names[1])
    return instance


def no_runner(argv: list[str], *, timeout: int = 300) -> Any:
    pytest.fail(f"retirement must not invoke an ambient command: {argv}")


def test_unmocked_bus_is_rejected_before_connection() -> None:
    with pytest.raises(pytest.fail.Exception, match="private manager-bus fixture"):
        reader._new_bus("unix:path=/fixture-must-not-connect")


def test_activation_link_read_does_not_invalidate_its_own_access_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "units"
    directory.mkdir(mode=0o700)
    wants = directory / "timers.target.wants"
    wants.mkdir(mode=0o700)
    names = ("example.service", "example.timer")
    link = wants / names[1]
    link.symlink_to("../" + names[1])
    original = Path.lstat
    reads = 0

    def changing_access_time(path: Path) -> os.stat_result:
        nonlocal reads
        info = original(path)
        if path != link:
            return info
        reads += 1
        fields = list(info)
        fields[7] = int(info.st_atime) + reads
        return os.stat_result(fields, {
            "st_atime_ns": info.st_atime_ns + reads * 1_000_000_000,
            "st_mtime_ns": info.st_mtime_ns,
            "st_ctime_ns": info.st_ctime_ns,
        })

    monkeypatch.setattr(Path, "lstat", changing_access_time)
    proof = LinuxActivationLinks.capture((str(directory),), directory, names)
    proof.verify()
    assert reads >= 4
    assert link.readlink() == Path("../" + names[1])


def remove(bus: RetirementBus) -> retirement.CommandOutcome:
    if bus.kind == "self":
        return self_update_tasks.unregister_systemd_timer(
            bus.tiers[0], home=bus.home, runner=no_runner, resolve_binary=lambda name: None,
        )
    return fleet_update_tasks.unregister_systemd_timer(
        bus.tiers[0], home=bus.home, runner=no_runner, resolve_binary=lambda name: None,
    )


@pytest.mark.parametrize("canonical", [False, True])
def test_post_reload_refresh_keeps_canonical_and_stable_dependency_parents_pinned(
    tmp_path: Path, canonical: bool,
) -> None:
    directory = tmp_path / "units"
    directory.mkdir()
    parent = directory / ("timers.target.wants" if canonical else "unrelated.target.wants")
    parent.mkdir()
    proof = LinuxActivationLinks.capture(
        (str(directory),), directory, ("example.service", "example.timer"),
    )
    parent.rename(tmp_path / "retained-directory")
    parent.mkdir()
    with pytest.raises(retirement.RetirementRefused, match="activation directory changed"):
        proof.after_reload(frozenset({directory}) if canonical else frozenset())


@pytest.mark.parametrize("bus", ["self", "fleet"], indirect=True)
def test_existing_unregister_holds_lock_and_bus_through_stop_and_narrow_removal(bus: RetirementBus) -> None:
    result = remove(bus)
    assert result.returncode == 0 and getattr(result, "changed")
    assert bus.stop_count == 1
    assert sum(call.member == "Reload" for call in bus.calls) == 2
    assert sum(call.member == "Subscribe" for call in bus.calls) == 1
    assert not any(call.member in {"DisableUnitFiles", "StartUnit"} for call in bus.calls)
    assert all(not (bus.directory / name).exists() for name in bus.names)
    assert not (bus.directory / "timers.target.wants" / bus.names[1]).is_symlink()
    assert bus.disconnected and bus.settled and not bus.references
    locks = self_update_lock if bus.kind == "self" else fleet_update_lock
    with locks._posix_lock_file_path(bus.tiers[0], bus.home).open("r+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("change", ["service", "link", "lock", "manager", "process"])
def test_changed_proof_after_stop_preserves_files_and_reports_possible_effects(
    bus: RetirementBus, change: str,
) -> None:
    service = bus.directory / bus.names[0]
    original = service.read_bytes()

    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "StopUnit":
            if change == "service":
                service.write_bytes(b"foreign replacement")
            elif change == "link":
                link = bus.directory / "timers.target.wants" / bus.names[1]
                link.unlink()
                link.symlink_to("/foreign.timer")
            elif change == "lock":
                path = self_update_lock._posix_lock_file_path(bus.tiers[0], bus.home)
                path.rename(path.with_suffix(".old"))
                path.touch()
            elif change == "process":
                bus.active_service = True
        if change == "manager" and bus.stop_count and request.member == "GetId":
            reply.body = ["b" * 32]
        return reply

    bus.change = intercept
    with pytest.raises(retirement.RetirementPartialMutation) as raised:
        remove(bus)
    assert raised.value.changed and bus.stop_count == 1
    assert service.read_bytes() == (b"foreign replacement" if change == "service" else original)
    assert (bus.directory / bus.names[1]).exists()
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("change", [
    "active", "foreign", "alias", "dependency", "linked-directory", "flock",
    "flock-symlink", "flock-hardlink",
])
def test_pre_effect_refusals_never_stop_reload_or_delete(bus: RetirementBus, change: str) -> None:
    before = {name: (bus.directory / name).read_bytes() for name in bus.names}
    stream = None
    if change == "active":
        bus.active_service = True
    elif change == "foreign":
        (bus.directory / bus.names[0]).write_bytes(b"foreign")
    elif change == "alias":
        (bus.directory / "alias.timer").symlink_to(bus.names[1])
    elif change == "dependency":
        directory = bus.directory / "other.target.requires"
        directory.mkdir()
        (directory / bus.names[1]).symlink_to("../" + bus.names[1])
    elif change == "linked-directory":
        (bus.directory / "other.target.wants").symlink_to(bus.home)
    else:
        path = self_update_lock._posix_lock_file_path(bus.tiers[0], bus.home)
        path.parent.mkdir(parents=True)
        if change == "flock":
            stream = path.open("w+b")
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            target = bus.home / "foreign-flock"
            target.write_bytes(b"do not change")
            if change == "flock-symlink":
                path.symlink_to(target)
            else:
                path.hardlink_to(target)
    try:
        with pytest.raises(retirement.RetirementRefused) as raised:
            remove(bus)
        assert not getattr(raised.value, "changed", False)
        assert not any(call.member in {"Reload", "StopUnit", "RefUnit"} for call in bus.calls)
        assert all((bus.directory / name).exists() for name in before)
        if change.startswith("flock-"):
            assert (bus.home / "foreign-flock").read_bytes() == b"do not change"
    finally:
        if stream is not None:
            stream.close()


@pytest.mark.parametrize("result", ["failed", "canceled", "dependency"])
def test_timer_stop_requires_actual_successful_completion(bus: RetirementBus, result: str) -> None:
    bus.stop_result = result
    with pytest.raises(retirement.RetirementPartialMutation, match="timer-stop-unverified"):
        remove(bus)
    assert bus.stop_count == 1 and all((bus.directory / name).exists() for name in bus.names)


@pytest.mark.parametrize("bus", ["self", "fleet"], indirect=True)
def test_final_retirement_reload_must_clear_the_reload_hint(bus: RetirementBus) -> None:
    def hint(request: Message, reply: Message) -> Message:
        if (
            request.member == "GetAll" and request.body[0].endswith(".Unit")
            and sum(call.member == "Reload" for call in bus.calls) >= 2
        ):
            reply.body[0]["NeedDaemonReload"] = Variant("b", True)
        return reply

    bus.change = hint
    with pytest.raises(retirement.RetirementPartialMutation) as raised:
        remove(bus)
    assert raised.value.changed and bus.stop_count == 1
    assert all(not (bus.directory / name).exists() for name in bus.names)
    assert bus.disconnected and not bus.references


def test_successful_stop_method_reply_without_job_completion_is_not_success(
    bus: RetirementBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus.stop_events = False
    # Keep the actual operation and shared deadline; only shorten the entrypoint's budget.
    original = lifecycle.retire_linux_scheduler
    monkeypatch.setattr(
        lifecycle, "retire_linux_scheduler",
        lambda kind, tier, **kwargs: original(kind, tier, timeout=0.5, **kwargs),
    )
    with pytest.raises(retirement.RetirementPartialMutation):
        remove(bus)
    assert bus.stop_count == 1 and all((bus.directory / name).exists() for name in bus.names)
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("missing", ["both", "service", "timer"])
def test_unloaded_owned_partial_pairs_retire_without_loading_names(bus: RetirementBus, missing: str) -> None:
    bus.loaded.clear()
    bus.timer_active = False
    for index, name in enumerate(bus.names):
        if missing == "both" or (index == 0) == (missing == "service"):
            (bus.directory / name).unlink()
    result = remove(bus)
    assert result.returncode == 0
    assert not any(call.member in {"RefUnit", "StopUnit"} for call in bus.calls)
    assert all(not (bus.directory / name).exists() for name in bus.names)


def test_already_absent_is_non_loading_and_has_no_scheduler_effect(bus: RetirementBus) -> None:
    bus.loaded.clear()
    for name in bus.names:
        (bus.directory / name).unlink()
    (bus.directory / "timers.target.wants" / bus.names[1]).unlink()
    result = remove(bus)
    assert not getattr(result, "changed")
    assert not any(call.member in {"Reload", "RefUnit", "StopUnit"} for call in bus.calls)


def test_mutation_endpoint_ignores_ambient_bus_and_runtime_directory(
    bus: RetirementBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses: list[str] = []

    def connect(address: str) -> RetirementBus:
        addresses.append(address)
        return bus

    monkeypatch.setattr(reader, "_new_bus", connect)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/foreign/bus")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/foreign/runtime")
    assert remove(bus).returncode == 0
    assert addresses == [f"unix:path=/run/user/{os.getuid()}/bus"]

def test_cancellation_after_stop_submission_retains_uncertainty_and_releases_custody(
    bus: RetirementBus,
) -> None:
    bus.cancel_stop = True
    with pytest.raises(lifecycle.LinuxRetirementCancelled) as raised:
        remove(bus)
    assert raised.value.changed and bus.stop_count == 1
    assert all((bus.directory / name).exists() for name in bus.names)
    assert bus.disconnected and bus.settled and not bus.references


def test_change_between_file_removals_preserves_the_new_timer_and_reports_partial_mutation(
    bus: RetirementBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = retirement.LinuxUnitProof.remove
    timer = bus.directory / bus.names[1]

    def remove_first(proof: retirement.LinuxUnitProof, path: Path) -> None:
        original(proof, path)
        if path.name == bus.names[0]:
            timer.write_bytes(b"foreign replacement between file effects")

    monkeypatch.setattr(retirement.LinuxUnitProof, "remove", remove_first)
    with pytest.raises(retirement.RetirementPartialMutation):
        remove(bus)
    assert not (bus.directory / bus.names[0]).exists()
    assert timer.read_bytes() == b"foreign replacement between file effects"
    assert sum(call.member == "Reload" for call in bus.calls) == 1


@pytest.mark.parametrize("bus", ["self", "fleet"], indirect=True)
def test_reconcile_removal_does_not_confuse_unknown_status_with_retirement_proof(
    bus: RetirementBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    monkeypatch.setattr(
        tasks, "query_systemd_timer",
        lambda *args, **kwargs: tasks.ScheduledTaskSnapshot(
            task_name=bus.names[1], present=True, unavailable=True, definition_verified=False,
        ),
    )
    records: list[dict[str, Any]] = []
    result = tasks._reconcile_linux_timer(
        bus.tiers[0], desired_present=False, home=bus.home, runner=no_runner,
        resolve_binary=lambda name: None,
        record_task_config=lambda *args, **kwargs: records.append(kwargs),
    )
    assert result.status == "changed" and result.changed
    assert result.snapshot is not None
    assert not result.snapshot.present and result.snapshot.definition_verified
    assert records == [{"installed": False, "opted_in": False, "attempted_elevation": False}]


@pytest.mark.parametrize("bus", ["self", "fleet"], indirect=True)
@pytest.mark.parametrize("failure", ["stop", "record"])
def test_reconcile_does_not_report_no_effect_after_submission_or_metadata_failure(
    bus: RetirementBus, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    monkeypatch.setattr(
        tasks, "query_systemd_timer",
        lambda *args, **kwargs: tasks.ScheduledTaskSnapshot(
            task_name=bus.names[1], present=True, unavailable=True,
        ),
    )
    if failure == "stop":
        bus.stop_result = "failed"
    records: list[dict[str, Any]] = []

    def record(*args: Any, **kwargs: Any) -> None:
        records.append(kwargs)
        raise RuntimeError("metadata unavailable")

    result = tasks._reconcile_linux_timer(
        bus.tiers[0], desired_present=False, home=bus.home, runner=no_runner,
        resolve_binary=lambda name: None, record_task_config=record,
    )
    assert result.status == "error" and result.changed
    assert bool(records) is (failure == "record")


@pytest.mark.parametrize(
    "stored_machine,active_service,expected_remove",
    [
        ("box-1", False, True),
        (None, False, True),
        ("other-box", False, False),
        (None, True, False),
    ],
    ids=["matching", "legacy-unscoped", "other-machine", "legacy-active"],
)
def test_restore_absent_linux_self_update_machine_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_machine: str | None,
    active_service: bool,
    expected_remove: bool,
) -> None:
    from agent_machines.manifest import load_package
    from agent_machines.reconcile import restore, restore_result_to_dict
    from ._helpers import base_package, write_package

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    instance = RetirementBus(tmp_path, "self", tier="sweep")
    body = self_update_tasks.render_linux_service_unit("sweep", home=tmp_path, machine=stored_machine)
    (instance.directory / instance.names[0]).write_bytes(body.encode("utf-8"))
    instance.bodies[instance.names[0]] = body
    instance.active_service = active_service

    def open_bus(_address: str) -> RetirementBus:
        instance.disconnected = False
        return instance

    monkeypatch.setattr(reader, "_new_bus", open_bus)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    parent = instance.directory / "timers.target.wants"
    parent.mkdir()
    (parent / instance.names[1]).symlink_to("../" + instance.names[1])

    package = load_package(
        write_package(
            tmp_path / "repo", "scheduler.yaml",
            base_package(
                name="example/scheduler", schema_version=4, manage={},
                resources=[{"type": "self-update", "tier": "sweep", "state": "absent"}],
            ),
        ),
        source_repo="example",
    )
    payload = restore_result_to_dict(restore(
        [package], "box-1", dry_run=False, plat="linux", home=tmp_path,
        only=["self-update:sweep"],
    ))
    outcome, = payload["resources"]
    assert isinstance(outcome, dict)
    if expected_remove:
        assert outcome["changed"] is True
        assert outcome["action"] == "uninstall"
        assert outcome["status"] == "changed"
        assert all(not (instance.directory / name).exists() for name in instance.names)
        assert not (parent / instance.names[1]).is_symlink()
    else:
        assert outcome["changed"] is False
        assert outcome["status"] == ("deferred" if active_service else "error")
        assert all((instance.directory / name).exists() for name in instance.names)
        assert (parent / instance.names[1]).is_symlink()
        assert not any(call.member in {"Reload", "StopUnit"} for call in instance.calls)
