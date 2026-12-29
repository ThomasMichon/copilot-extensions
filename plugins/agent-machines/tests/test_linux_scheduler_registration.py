"""Private managers and fixture files, not native scheduler qualification."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from agent_machines import fleet_update, fleet_update_tasks, self_update, self_update_tasks
from agent_machines import linux_scheduler_registration as registration
from agent_machines import scheduler_retirement as retirement
from agent_machines import systemd_manager_reader as reader
from agent_machines import systemd_manager_defaults as defaults

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, Variant

from .test_linux_scheduler_retirement import RetirementBus, no_runner
from .test_systemd_manager_defaults import PROCESS
from .test_systemd_manager_reader import OWNER
from ._helpers import base_package, write_package
from agent_machines.manifest import load_package
from agent_machines.resources import ResourceContext, RunOutcome, apply_resources


class RegistrationBus(RetirementBus):
    def __init__(
        self, home: Path, kind: str, *, present: bool, old: bool = False,
        tier: str = "sweep", seed_files: bool = True,
    ) -> None:
        super().__init__(home, kind, existing_files=True, tier=tier)
        tasks = self_update_tasks if kind == "self" else fleet_update_tasks
        if present and seed_files:
            self.directory.mkdir(parents=True)
            for parent in (home / ".config", home / ".config/systemd", self.directory):
                parent.chmod(0o700)
            service = tasks.render_linux_service_unit(tier, home=home)
            if old:
                service = next(
                    body for body in sorted(retirement.owned_linux_service_bodies(
                        kind, tasks, tier, home=home,
                    )) if body != service
                )
            (self.directory / self.names[0]).write_bytes(service.encode())
            (self.directory / self.names[1]).write_bytes(
                tasks.render_linux_timer_unit(tier).encode(),
            )
            for name in self.names:
                (self.directory / name).chmod(0o600)
        self.bodies = {
            name: (self.directory / name).read_text()
            for name in self.names if (self.directory / name).exists()
        }
        self.loaded = set(self.names) if present else set()
        self.timer_active = present
        self.start_count = 0
        self.start_result = "done"
        self.start_events = True
        self.cancel_start = False

    def _definition(self, name: str, interface: str) -> dict[str, Variant]:
        values = super()._definition(name, interface)
        if interface == reader._MANAGER + ".Unit":
            current = self.directory / name
            values["NeedDaemonReload"] = Variant("b", (
                values["LoadState"].value != "not-found"
                and (not current.exists() or current.read_text() != self.bodies[name])
            ))
        return values

    async def call(self, request: Message) -> Message:
        if request.member == "RefUnit":
            assert request.body[0] not in self.references
        if request.member == "StartUnit":
            self.require_lock()
            assert not self.disconnected and request.body == [self.names[1], "fail"]
            request.serial = len(self.calls) + 1
            self.calls.append(request)
            self.start_count += 1
            if self.cancel_start:
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
            if self.start_events:
                self.timer_active = True
                signal = Message.new_signal(
                    reader._MANAGER_PATH, reader._MANAGER_INTERFACE, "JobRemoved", "uoss",
                    [43, "/org/freedesktop/systemd1/job/43", self.names[1], self.start_result],
                )
                signal.sender = OWNER
                for handler in self.handlers:
                    handler(signal)
            reply = Message.new_method_return(request, "o", ["/org/freedesktop/systemd1/job/43"])
            reply.sender = OWNER
            return self.change(request, reply)
        reply = await super().call(request)
        if request.member == "Reload":
            self.bodies.update({
                name: (self.directory / name).read_text()
                for name in self.names if (self.directory / name).exists()
            })
        return reply


@pytest.fixture
def bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> RegistrationBus:
    kind, present, old = getattr(request, "param", ("self", True, False))
    instance = RegistrationBus(tmp_path, kind, present=present, old=old)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    return instance


def install(bus: RegistrationBus) -> Any:
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    return tasks.register_systemd_timer(
        "sweep", home=bus.home, runner=no_runner, resolve_binary=lambda name: None,
    )


@pytest.mark.parametrize("old_directory", ["legacy", "foreign"])
def test_sweep_registration_adopts_only_the_owned_legacy_working_directory(
    bus: RegistrationBus, monkeypatch: pytest.MonkeyPatch, old_directory: str,
) -> None:
    service = bus.directory / bus.names[0]
    timer = bus.directory / bus.names[1]
    old_timer = timer.read_bytes()
    legacy = bus.home / ".agent-machines"
    application = bus.home / "Runtime % Services" / "apps" / "agent-machines"
    prefix = application / "versions" / "release" / ".venv"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(
        self_update_tasks, "__file__", str(prefix / "site-packages/agent_machines/tasks.py"),
    )

    if old_directory == "foreign":
        service.write_text(service.read_text().replace(str(legacy), str(bus.home / "foreign")))
        with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
            install(bus)
        assert not any(call.member in {"Reload", "StopUnit", "StartUnit"} for call in bus.calls)
        return

    assert f"WorkingDirectory={legacy}" in service.read_text().splitlines()
    result = install(bus)
    assert result.returncode == 0 and result.changed
    upgraded = service.read_text().splitlines()
    assert "WorkingDirectory=" + str(application).replace("%", "%%") in upgraded
    binstub = bus.home / ".local/bin/agent-machines"
    assert f"ExecStart={binstub} self-update run --tier sweep" in upgraded
    assert timer.read_bytes() == old_timer
    assert bus.stop_count == bus.start_count == 1


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("present", [False, True])
def test_registration_loads_the_activation_link_in_its_final_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, present: bool,
) -> None:
    instance = RegistrationBus(tmp_path, kind, present=present)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    loaded_links: list[bool] = []
    link = instance.directory / "timers.target.wants" / instance.names[1]

    def observe(request: Message, reply: Message) -> Message:
        if request.member == "Reload":
            loaded_links.append(link.is_symlink())
        return reply

    instance.change = observe
    result = install(instance)
    assert result.returncode == 0 and result.changed
    assert len(loaded_links) == (2 if present else 1)
    assert loaded_links[-1] is True and instance.start_count == 1


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("operation", ["register", "retire"])
@pytest.mark.parametrize("after_rebuild", [False, True])
def test_lifecycle_rebuilds_an_idle_pair_but_requires_the_reload_hint_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    kind: str, operation: str, after_rebuild: bool,
) -> None:
    instance = RegistrationBus(tmp_path, kind, present=True)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)

    def hint(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.body[0].endswith(".Unit"):
            reloaded = any(call.member == "Reload" for call in instance.calls)
            reply.body[0]["NeedDaemonReload"] = Variant("b", after_rebuild or not reloaded)
        return reply

    instance.change = hint
    tasks: Any = self_update_tasks if kind == "self" else fleet_update_tasks
    method = tasks.register_systemd_timer if operation == "register" else tasks.unregister_systemd_timer
    if after_rebuild:
        with pytest.raises(retirement.RetirementPartialMutation) as raised:
            method("sweep", home=tmp_path, runner=no_runner, resolve_binary=lambda name: None)
        assert raised.value.changed
        assert instance.stop_count == instance.start_count == 0
    else:
        result = method("sweep", home=tmp_path, runner=no_runner, resolve_binary=lambda name: None)
        assert result.returncode == 0 and result.changed
    assert any(call.member == "Reload" for call in instance.calls)
    assert instance.disconnected and not instance.references


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_absent_resource_preview_keeps_leftover_activation_link_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_scheduler_manager: Any, kind: str,
) -> None:
    connections = private_scheduler_manager(tmp_path, kind)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    tasks: Any = self_update_tasks if kind == "self" else fleet_update_tasks
    parent = tmp_path / ".config/systemd/user/timers.target.wants"
    parent.mkdir(parents=True)
    link = parent / (tasks.TIER_SPECS["sweep"].task_name + ".timer")
    link.symlink_to("../" + link.name)
    data = base_package(
        name="example/scheduler", gate=["fixture"],
        resources=[{"type": kind + "-update", "tier": "sweep", "state": "absent"}],
    )
    package = load_package(write_package(tmp_path / "package", "pkg.yaml", data))
    result, = apply_resources(
        [package], "fixture", "linux",
        ResourceContext(tmp_path, {}, "linux", no_runner), dry_run=True,
    )
    assert result.changed and result.action == "uninstall"
    assert "unverified" in result.detail and link.is_symlink()
    assert connections and not any(
        call.member in {"RefUnit", "GetAll", "Reload", "StopUnit", "StartUnit"}
        for connection in connections for call in connection.calls
    )


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("desired", ["present", "absent"])
@pytest.mark.parametrize("unavailable", [False, True])
def test_resource_preview_distinguishes_unverified_definition_from_failed_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_scheduler_manager: Any,
    kind: str, desired: str, unavailable: bool,
) -> None:
    buses = private_scheduler_manager(tmp_path, kind, present=True, unavailable=unavailable)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    data = base_package(
        name="example/scheduler", gate=["fixture"],
        resources=[{"type": kind + "-update", "tier": "sweep", "state": desired}],
    )
    package = load_package(write_package(tmp_path / "package", "pkg.yaml", data))
    commands: list[list[str]] = []

    def refuse(argv: list[str]) -> RunOutcome:
        commands.append(argv)
        pytest.fail("preview must not invoke an ambient command")

    result, = apply_resources(
        [package], "fixture", "linux",
        ResourceContext(tmp_path, {}, "linux", refuse), dry_run=True,
    )
    if unavailable:
        assert not result.changed and result.action == "none"
        assert "inspection" in (result.skipped_reason or "")
    else:
        assert result.changed and result.action == ("install" if desired == "present" else "uninstall")
        assert "unverified" in result.detail and "if" in result.detail
        assert result.skipped_reason is None
    assert buses and not commands
    assert not any(
        call.member in {"RefUnit", "GetAll", "Reload", "StopUnit", "StartUnit"}
        for instance in buses for call in instance.calls
    )


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("operation", ["register", "retire"])
@pytest.mark.parametrize("change", ["replace", "remove-add"])
def test_owned_reload_can_regenerate_unrelated_activation_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, operation: str, change: str,
) -> None:
    instance = RegistrationBus(tmp_path, kind, present=True)
    for path in instance.paths:
        path.mkdir(parents=True, exist_ok=True)
    generated = instance.paths[0] / "unrelated.target.wants"
    generated.mkdir()
    regenerations = 0

    def regenerate(request: Message, reply: Message) -> Message:
        nonlocal regenerations
        if request.member == "Reload":
            if generated.exists():
                generated.rename(instance.home / f"retained-dependency-{regenerations}")
                if change == "replace":
                    generated.mkdir()
            else:
                generated.mkdir()
            regenerations += 1
        return reply

    instance.change = regenerate
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    tasks: Any = self_update_tasks if kind == "self" else fleet_update_tasks
    method = tasks.register_systemd_timer if operation == "register" else tasks.unregister_systemd_timer
    result = method("sweep", home=tmp_path, runner=no_runner, resolve_binary=lambda name: None)
    assert result.returncode == 0 and result.changed
    assert regenerations == 2 and generated.is_dir()
    assert instance.disconnected and not instance.references
    assert instance.timer_active is (operation == "register")


@pytest.mark.parametrize("fixture_name", ["private_scheduler_manager", "private_retirement_manager"])
def test_private_manager_fixture_skips_before_platform_mocked_caller_imports(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, fixture_name: str,
) -> None:
    from . import conftest

    monkeypatch.setattr(conftest, "_NATIVE_PLATFORM", "win32", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(pytest.skip.Exception):
        request.getfixturevalue(fixture_name)


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("binary_present", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
def test_status_uses_account_bus_without_ambient_availability_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    private_scheduler_manager: Any, kind: str, binary_present: bool, unavailable: bool,
) -> None:
    module: Any = self_update if kind == "self" else fleet_update
    buses = private_scheduler_manager(
        tmp_path, kind, present=True, unavailable=unavailable,
    )
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        module, "shutil_which", lambda name: "/fixture/systemctl" if binary_present else None,
    )
    commands: list[list[str]] = []

    def refuse(argv: list[str], **kwargs: Any) -> Any:
        commands.append(argv)
        raise AssertionError("status must not invoke an ambient command")

    status = module.scheduled_task_status(
        "sweep", opted_in=True, runner=refuse, home=tmp_path,
    )
    assert status.registered is True
    assert status.matching is False
    assert status.enabled is None and status.state is None
    assert status.detail == "systemd --user timer definition/activity could not be verified"
    assert buses and not commands
    assert not any(
        call.member in {"RefUnit", "GetAll", "Reload", "StartUnit"}
        for bus in buses for call in bus.calls
    )


@pytest.mark.parametrize("bus", [
    (kind, present, old) for kind in ("self", "fleet")
    for present, old in ((False, False), (True, False), (True, True))
], indirect=True)
def test_existing_registration_retains_lock_connection_and_references_to_verified_activation(
    bus: RegistrationBus,
) -> None:
    result = install(bus)
    assert result.returncode == 0 and result.changed
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    assert (bus.directory / bus.names[0]).read_text() == tasks.render_linux_service_unit(
        "sweep", home=bus.home,
    )
    link = bus.directory / "timers.target.wants" / bus.names[1]
    assert link.is_symlink() and link.readlink() == Path("../" + bus.names[1])
    assert bus.start_count == 1
    assert sum(call.member == "RefUnit" for call in bus.calls) == 2
    assert sum(call.member == "Subscribe" for call in bus.calls) == 1
    assert not any(call.member in {"EnableUnitFiles", "DisableUnitFiles"} for call in bus.calls)
    assert bus.disconnected and bus.settled and not bus.references


@pytest.mark.parametrize("change", ["active", "queued", "foreign", "drop-in", "alias", "hardlink"])
def test_unproved_outgoing_scheduler_is_not_overwritten_or_activated(
    bus: RegistrationBus, change: str,
) -> None:
    service = bus.directory / bus.names[0]
    if change == "active":
        bus.active_service = True
    elif change == "foreign":
        service.write_bytes(b"foreign body")
    elif change == "alias":
        (bus.directory / "alias.timer").symlink_to(bus.names[1])
    elif change == "hardlink":
        (bus.home / "other-link").hardlink_to(service)
    else:
        def intercept(request: Message, reply: Message) -> Message:
            if request.member == "GetAll" and request.body[0].endswith(".Unit"):
                key, value = (
                    ("Job", [99, "/org/freedesktop/systemd1/job/99"])
                    if change == "queued" else ("DropInPaths", ["/foreign/override.conf"])
                )
                reply.body[0][key].value = value
            return reply
        bus.change = intercept
    original = service.read_bytes()
    with pytest.raises(retirement.RetirementRefused) as raised:
        install(bus)
    assert not getattr(raised.value, "changed", False)
    assert service.read_bytes() == original and bus.start_count == 0
    assert not any(call.member in {"Reload", "StopUnit", "RefUnit"} for call in bus.calls)


@pytest.mark.parametrize("change", ["file", "manager", "process", "link"])
def test_changed_proof_after_stop_preserves_files_and_never_activates(
    bus: RegistrationBus, change: str,
) -> None:
    service = bus.directory / bus.names[0]
    original = service.read_bytes()

    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "StopUnit":
            if change == "file":
                service.write_bytes(b"foreign replacement")
            elif change == "process":
                bus.active_service = True
            elif change == "link":
                parent = bus.directory / "timers.target.wants"
                parent.mkdir()
                (parent / bus.names[1]).symlink_to("/foreign.timer")
        if change == "manager" and bus.stop_count and request.member == "GetId":
            reply.body = ["b" * 32]
        return reply

    bus.change = intercept
    with pytest.raises(retirement.RetirementPartialMutation):
        install(bus)
    assert service.read_bytes() == (b"foreign replacement" if change == "file" else original)
    assert bus.stop_count == 1 and bus.start_count == 0
    assert bus.disconnected and bus.settled


def test_changed_timer_between_file_writes_is_preserved_without_activation(
    bus: RegistrationBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = retirement.LinuxUnitProof.write
    service = bus.directory / bus.names[0]
    timer = bus.directory / bus.names[1]
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    old = next(
        body for body in sorted(retirement.owned_linux_service_bodies(
            bus.kind, tasks, "sweep", home=bus.home,
        )) if body != service.read_text()
    )
    service.write_bytes(old.encode())
    bus.bodies[bus.names[0]] = old

    def write(proof: retirement.LinuxUnitProof, path: Path, text: str) -> None:
        original(proof, path, text)
        if path == service:
            timer.write_bytes(b"foreign replacement between file effects")

    monkeypatch.setattr(retirement.LinuxUnitProof, "write", write)
    with pytest.raises(retirement.RetirementPartialMutation):
        install(bus)
    assert timer.read_bytes() == b"foreign replacement between file effects"
    assert bus.stop_count == 1 and bus.start_count == 0
    assert sum(call.member == "Reload" for call in bus.calls) == 1


@pytest.mark.parametrize("bus", [("fleet", True, False)], indirect=True)
def test_new_manager_ownership_after_stop_prevents_legacy_reactivation(bus: RegistrationBus) -> None:
    from agent_machines.automatic_update_ownership import ownership_policy_path

    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "StopUnit":
            policy = ownership_policy_path(bus.home)
            policy.parent.mkdir(parents=True, exist_ok=True)
            policy.write_text(json.dumps({
                "schema": "copilot-extensions.automatic-updates", "version": 1,
                "owner": "manager", "provenance": "explicit-user", "user_disabled": False,
                "interval_seconds": 3600, "project": "example", "external_controller": None,
            }), encoding="utf-8")
        return reply

    bus.change = intercept
    with pytest.raises(retirement.RetirementPartialMutation, match="no legacy fleet registration"):
        install(bus)
    assert bus.stop_count == 1 and bus.start_count == 0
    assert all((bus.directory / name).is_file() for name in bus.names)


@pytest.mark.parametrize("change", ["default", "version", "directory"])
def test_unsupported_incoming_environment_does_not_create_unit_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    bus = RegistrationBus(tmp_path, "self", present=False)
    monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if change == "directory":
        (tmp_path / ".config").symlink_to(tmp_path / "elsewhere")
    else:
        def intercept(request: Message, reply: Message) -> Message:
            if request.member == "GetAll" and request.path == reader._MANAGER_PATH:
                values = reply.body[0]
                if change == "version":
                    values["Version"].value = "999"
                else:
                    values.pop("DefaultTimerAccuracyUSec")
            return reply
        bus.change = intercept
    with pytest.raises(retirement.RetirementRefused) as raised:
        install(bus)
    assert not getattr(raised.value, "changed", False)
    assert not any(call.member in {"Reload", "StopUnit", "StartUnit", "RefUnit"} for call in bus.calls)
    assert not bus.directory.exists()


@pytest.mark.parametrize("failure", ["failed", "no-event", "cancel"])
def test_start_submission_is_not_success_without_observed_completion(
    bus: RegistrationBus, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    if failure == "failed":
        bus.start_result = "failed"
    elif failure == "no-event":
        bus.start_events = False
        original = registration.register_linux_scheduler
        monkeypatch.setattr(
            registration, "register_linux_scheduler",
            lambda kind, tier, **kwargs: original(kind, tier, timeout=1.0, **kwargs),
        )
    else:
        bus.cancel_start = True
    expected = (
        registration.LinuxRegistrationCancelled if failure == "cancel"
        else retirement.RetirementPartialMutation
    )
    with pytest.raises(expected) as raised:
        install(bus)
    assert isinstance(raised.value, (
        registration.LinuxRegistrationCancelled, retirement.RetirementPartialMutation,
    ))
    assert raised.value.changed and bus.start_count == 1
    assert bus.disconnected and bus.settled and not bus.references


@pytest.mark.parametrize("bus", [("self", True, False), ("fleet", True, False)], indirect=True)
def test_immediate_service_activation_after_timer_start_is_success(bus: RegistrationBus) -> None:
    def activate(request: Message, reply: Message) -> Message:
        if request.member == "StartUnit":
            bus.active_service = True
        if (
            bus.active_service and request.member == "GetAll"
            and request.path == bus.objects[0] and request.body[0].endswith(".Unit")
        ):
            reply.body[0]["ActiveState"] = Variant("s", "active")
            reply.body[0]["SubState"] = Variant("s", "running")
        if (
            bus.active_service and request.member == "GetAll"
            and request.path == bus.objects[0] and request.body[0].endswith(".Service")
        ):
            reply.body[0]["ControlGroup"] = Variant("s", "/fixture/active-service")
        return reply

    bus.change = activate
    result = install(bus)
    assert result.returncode == 0 and result.changed
    assert bus.active_service and bus.start_count == 1
    assert not any(
        call.member == "StopUnit" and call.body[0] == bus.names[0] for call in bus.calls
    )
    assert bus.disconnected and not bus.references


@pytest.mark.parametrize("bus", [("self", True, False), ("fleet", True, False)], indirect=True)
@pytest.mark.parametrize("error,status", [
    (FileNotFoundError("absent bus"), "skipped"),
    (ConnectionRefusedError("no listener"), "skipped"),
    (PermissionError("access denied"), "error"),
    (ConnectionError("transport lost"), "error"),
])
@pytest.mark.parametrize("desired_present", [False, True])
def test_only_absent_or_refused_account_connection_is_unavailable_not_success(
    bus: RegistrationBus, error: Exception, status: str, desired_present: bool,
) -> None:
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    bus.connect_error = error
    result = tasks._reconcile_linux_timer(
        "sweep", desired_present=desired_present, home=bus.home, runner=no_runner,
        resolve_binary=lambda name: None,
        record_task_config=lambda *args, **kwargs: pytest.fail("unavailable manager must not record success"),
    )
    assert result.status == status and not result.changed
    assert bus.calls == [] and bus.start_count == 0


@pytest.mark.parametrize("bus", [("self", True, False), ("fleet", True, False)], indirect=True)
@pytest.mark.parametrize("failure", [None, "record", "start"])
def test_reconciler_uses_verified_operation_not_unknown_status_and_retains_record_failure(
    bus: RegistrationBus, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    tasks: Any = self_update_tasks if bus.kind == "self" else fleet_update_tasks
    monkeypatch.setattr(
        tasks, "query_systemd_timer",
        lambda *args, **kwargs: tasks.ScheduledTaskSnapshot(
            task_name=bus.names[1], present=True, unavailable=True,
        ),
    )
    records: list[dict[str, Any]] = []
    if failure == "start":
        bus.start_result = "failed"

    def record(*args: Any, **kwargs: Any) -> None:
        records.append(kwargs)
        if failure == "record":
            raise RuntimeError("metadata unavailable")

    result = tasks._reconcile_linux_timer(
        "sweep", desired_present=True, home=bus.home, runner=no_runner,
        resolve_binary=lambda name: None, record_task_config=record,
    )
    assert result.changed and result.ok is (failure is None)
    assert result.status == ("error" if failure else "changed")
    assert records == (
        [] if failure == "start"
        else [{"installed": True, "opted_in": True, "attempted_elevation": False}]
    )
