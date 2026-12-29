"""Fixture-only canonical rebuild binding; no host manager or native acceptance."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import os
from pathlib import Path
import shlex
import sys
import time
from typing import Any

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import linux_scheduler_binding as binding
from agent_machines import scheduler_retirement as retirement
from agent_machines import systemd_manager_reader as reader
from agent_machines import systemd_reload_reader as reload_reader
from agent_machines import systemd_manager_defaults as defaults
from agent_machines.systemd_referenced_reader import FrozenValue, FrozenVariant
from agent_machines.self_update_state import TIER_SPECS

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, Variant

from .test_systemd_manager_reader import BUS_PATH
from .test_systemd_reload_reader import ReloadBus
from .test_systemd_manager_defaults import PROCESS, fixture_defaults, properties as manager_properties
from .test_systemd_unit_definition import properties as unit_properties
from .test_systemd_execution_context import properties as execution_properties
from .test_systemd_service_controls import properties as service_properties
from .test_systemd_cgroup_definition import properties as cgroup_properties
from .test_systemd_timer_definition import properties as timer_properties


def _thaw(value: FrozenValue) -> Any:
    return [_thaw(item) for item in value] if isinstance(value, tuple) else value


@pytest.fixture(autouse=True)
def addressed_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)


class BindingBus(ReloadBus):
    def __init__(
        self, home: Path, kind: str = "self", *,
        create_files: bool = True, tiers: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__()
        self.home = home
        self.kind = kind
        tasks = self_update_tasks if kind == "self" else fleet_update_tasks
        self.tiers = tuple(tasks.TIER_SPECS)[:2] if tiers is None else tiers
        self.directory = home / ".config" / "systemd" / "user"
        if create_files:
            self.directory.mkdir(parents=True)
        generated = home / "runtime" / "systemd"
        self.paths: tuple[Path, ...] = (
            generated / "generator.early", self.directory,
            generated / "generator", generated / "generator.late",
        )
        for path in self.paths:
            if create_files and path != self.directory:
                path.mkdir(parents=True)
        self.names = tuple(
            tasks.TIER_SPECS[tier].task_name + suffix
            for tier in self.tiers for suffix in (".service", ".timer")
        )
        self.objects = tuple(f"/org/freedesktop/systemd1/unit/unit{i}" for i in range(len(self.names)))
        self.loaded = set(self.names)
        self.change: Callable[[Message, Message], Message] = lambda request, reply: reply
        self.intercept = self._binding_reply
        for tier in self.tiers if create_files else ():
            stem = tasks.TIER_SPECS[tier].task_name
            (self.directory / f"{stem}.service").write_bytes(
                tasks.render_linux_service_unit(tier, home=home).encode("utf-8"),
            )
            (self.directory / f"{stem}.timer").write_bytes(
                tasks.render_linux_timer_unit(tier).encode("utf-8"),
            )
        self.bodies = {
            name: (self.directory / name).read_text()
            for name in self.names if (self.directory / name).is_file()
        }

    async def call(self, request: Message) -> Message:
        if request.member == "GetAll" and request.path == reader._MANAGER_PATH:
            request.serial = len(self.calls) + 1
            self.calls.append(request)
            values = manager_properties()
            reply = Message.new_method_return(
                request, "a{sv}",
                [{key: Variant(value.signature, _thaw(value.value)) for key, value in values.items()}],
            )
            assert request.destination is not None
            reply.sender = request.destination
            return self.change(request, reply)
        return await super().call(request)

    def _definition(self, name: str, interface: str) -> dict[str, Variant]:
        inherited = fixture_defaults()
        body = self.bodies[name] if name in self.bodies else (self.directory / name).read_text()
        fields = dict(line.split("=", 1) for line in body.splitlines() if "=" in line)
        working_directory = fields.get("WorkingDirectory", "").replace("%%", "%")
        stem = name.rsplit(".", 1)[0]
        if interface == reader._MANAGER + ".Unit":
            values = unit_properties(
                name=name, description=fields["Description"],
                directory=working_directory,
            )
            values["FragmentPath"] = FrozenVariant("s", str(self.directory / name))
        elif name.endswith(".service"):
            argv = tuple(shlex.split(fields["ExecStart"]))
            environment = tuple(shlex.split(fields.get("Environment", "")))
            values = {
                **service_properties(argv, inherited.service),
                **execution_properties(inherited.execution, working_directory, environment),
                **cgroup_properties(inherited.cgroup),
            }
        else:
            values = timer_properties(service=stem + ".service", calendar=fields.get("OnCalendar"))
        return {key: Variant(value.signature, _thaw(value.value)) for key, value in values.items()}

    def _binding_reply(self, request: Message, reply: Message) -> Message:
        if request.member == "Get":
            reply.body = [Variant("as", [str(path) for path in self.paths])]
        elif request.member == "GetAll":
            name = self.names[self.objects.index(request.path)]
            reply.body = [self._definition(name, request.body[0])]
        return self.change(request, reply)


@pytest.fixture
def bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BindingBus:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    instance = BindingBus(tmp_path)
    monkeypatch.setattr(reader, "_new_bus", lambda address: instance)
    return instance


def query(bus: BindingBus) -> binding.RebuiltLinuxDefinitions:
    return asyncio.run(binding.reload_and_bind_linux_definitions(
        bus.kind, bus.tiers, home=bus.home, bus_path=BUS_PATH,
        account_uid=os.getuid(), timeout=1.0,
    ))


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_complete_batch_binds_one_reload_without_changing_canonical_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    bus = BindingBus(tmp_path, kind)
    monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
    original = {bus.directory / name: (bus.directory / name).read_bytes() for name in bus.names}
    result = query(bus)
    assert tuple(pair.tier for pair in result.pairs) == bus.tiers
    assert len(result.manager.definitions.units) == len(bus.names) == 2 * len(bus.tiers)
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert {path: path.read_bytes() for path in original} == original
    assert all(not pair.files.mutated for pair in result.pairs)
    calls = len(bus.calls)
    result.verify_files()
    assert len(bus.calls) == calls
    assert bus.disconnected and bus.settled and not bus.references and not bus.subscribed


def test_nondefault_user_umask_binds_to_pinned_process(
    bus: BindingBus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        defaults, "read_process_defaults", lambda manager: replace(PROCESS, umask=0o077),
    )

    def configured_mask(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.body == [reader._MANAGER + ".Service"]:
            reply.body[0]["UMask"] = Variant("u", 0o077)
        return reply

    bus.change = configured_mask
    result = query(bus)
    assert result.manager.defaults is not None
    assert result.manager.defaults.execution.umask == 0o077
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled


def timer_slack_getters(
    bus: BindingBus, *, raw: int, service: int, after_reload: int | None = None,
) -> None:
    def getters(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.path == reader._MANAGER_PATH:
            changed = after_reload is not None and any(
                call.member == "Reload" for call in bus.calls
            )
            reply.body[0]["TimerSlackNSec"] = Variant(
                "t", after_reload if changed else raw,
            )
        elif request.member == "GetAll" and request.body == [reader._MANAGER + ".Service"]:
            reply.body[0]["TimerSlackNSec"] = Variant("t", service)
        return reply

    bus.change = getters


def test_service_timer_slack_uses_v255_signed_getter(bus: BindingBus) -> None:
    raw = 2**64 + 3_000_000_000 - 2**32
    timer_slack_getters(bus, raw=raw, service=0)
    result = query(bus)
    assert result.manager.defaults is not None
    assert result.manager.defaults.execution.timer_slack_nsec == 0
    assert result.manager.defaults.raw_timer_slack_nsec == raw
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled


def test_changed_raw_timer_slack_is_not_hidden_by_service_clamping(bus: BindingBus) -> None:
    timer_slack_getters(bus, raw=2**64 - 1, service=0, after_reload=2**64 - 2)
    with pytest.raises(reload_reader.ManagerReloadError, match="manager-defaults-changed") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled


def test_unsupported_timer_slack_encoding_refuses_before_reload(bus: BindingBus) -> None:
    timer_slack_getters(bus, raw=2**31, service=0)
    with pytest.raises(reload_reader.ManagerReloadError, match="TimerSlackNSec") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member == "Reload" for call in bus.calls)
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_current_and_historical_owned_bodies_reach_complete_effective_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    variants = retirement.owned_linux_service_bodies(
        kind, tasks, "sweep", home=tmp_path / "home with spaces",
    )
    for index in range(len(variants)):
        bus = BindingBus(tmp_path / f"case {index} with spaces", kind)
        bus_body = sorted(retirement.owned_linux_service_bodies(
            kind, tasks, "sweep", home=bus.home,
        ))[index]
        stem = tasks.TIER_SPECS["sweep"].task_name
        bus.tiers = ("sweep",)
        bus.names = (stem + ".service", stem + ".timer")
        bus.objects = tuple(f"/org/freedesktop/systemd1/unit/unit{i}" for i in range(2))
        bus.loaded = set(bus.names)
        bus.bodies = {
            bus.names[0]: bus_body,
            bus.names[1]: tasks.render_linux_timer_unit("sweep"),
        }
        for name, contents in bus.bodies.items():
            (bus.directory / name).write_bytes(contents.encode())
        monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
        result = query(bus)
        assert result.pairs[0].service_body == bus_body and result.manager.defaults is not None
        assert sum(call.member == "Reload" for call in bus.calls) == 1
        assert bus.disconnected and bus.settled


@pytest.mark.parametrize("change", ["missing-service", "missing-timer", "foreign", "symlink"])
def test_unsupported_stored_pair_never_submits_reload(bus: BindingBus, change: str) -> None:
    path = bus.directory / bus.names[int(change == "missing-timer")]
    if change.startswith("missing"):
        path.unlink()
    elif change == "foreign":
        path.write_bytes(b"[Service]\nExecStart=/foreign\n")
    else:
        path.unlink()
        path.symlink_to(bus.home / "missing")
    with pytest.raises(reload_reader.ManagerReloadError, match="file-binding-refused") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member in {"Reload", "RefUnit"} for call in bus.calls)
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("name", [
    "agent-machines-self-update-sweep.service",
    "agent-machines-self-update-sweep.service.d",
    "agent-machines-self-.service.d",
    "service.d",
    "agent-machines-self-update-sweep.service.wants",
    "agent-machines-self-update-sweep.timer.requires",
    "agent-machines-self-update-sweep.service.upholds",
])
@pytest.mark.parametrize("slot", [0, 2])
def test_foreign_search_entries_even_below_canonical_priority_refuse_before_effect(
    bus: BindingBus, name: str, slot: int,
) -> None:
    # Select a known tier while retaining the other fixture's canonical files.
    bus.tiers = ("sweep",)
    tasks = self_update_tasks
    bus.names = tuple(TIER_SPECS["sweep"].task_name + s for s in (".service", ".timer"))
    bus.objects = tuple(f"/org/freedesktop/systemd1/unit/unit{i}" for i in range(2))
    for suffix in (".service", ".timer"):
        path = bus.directory / (TIER_SPECS["sweep"].task_name + suffix)
        body = (
            tasks.render_linux_service_unit("sweep", home=bus.home)
            if suffix == ".service" else tasks.render_linux_timer_unit("sweep")
        )
        path.write_bytes(body.encode("utf-8"))
    bus.loaded = set(bus.names)
    path = bus.paths[slot] / name
    path.symlink_to(bus.home / "nonexistent-shadow")
    with pytest.raises(reload_reader.ManagerReloadError, match="unsupported unit search entry") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member == "Reload" for call in bus.calls)
    assert path.is_symlink()


@pytest.mark.parametrize("member,submitted", [("Subscribe", False), ("Reload", True), ("GetAll", True)])
@pytest.mark.parametrize("change", ["file", "shadow", "dropin", "ancestor", "lock", "xdg"])
def test_mid_interval_changes_discard_binding_without_replay_or_registration_mutation(
    bus: BindingBus, monkeypatch: pytest.MonkeyPatch,
    member: str, submitted: bool, change: str,
) -> None:
    changed = False

    def mutate(request: Message, reply: Message) -> Message:
        nonlocal changed
        if (
            request.member != member or changed
            or request.member == "GetAll" and request.path == reader._MANAGER_PATH
        ):
            return reply
        changed = True
        if change == "file":
            (bus.directory / bus.names[0]).write_bytes(b"later foreign body")
        elif change in {"shadow", "dropin"}:
            name = bus.names[0] if change == "shadow" else "service.d"
            (bus.paths[0] / name).mkdir()
        elif change == "ancestor":
            parent = bus.paths[0].parent
            parent.rename(bus.home / "retained-parent")
            bus.paths[0].mkdir(parents=True)
        elif change == "lock":
            monkeypatch.setattr(retirement, "live_tier_lock_owner", lambda *args: 12345)
        else:
            monkeypatch.setenv("XDG_CONFIG_HOME", str(bus.home / "changed"))
        return reply

    bus.change = mutate
    with pytest.raises(reload_reader.ManagerReloadError, match="file-binding-refused") as raised:
        query(bus)
    assert raised.value.reload_submitted is submitted
    assert sum(call.member == "Reload" for call in bus.calls) == int(submitted)
    assert all((bus.directory / name).is_file() for name in bus.names)
    assert bus.disconnected and bus.settled and not bus.references and not bus.subscribed


@pytest.mark.parametrize("name,value", [
    ("FragmentPath", Variant("s", "/foreign.service")),
    ("DropInPaths", Variant("as", ["/foreign.conf"])),
    ("Following", Variant("s", "foreign.service")),
    ("SourcePath", Variant("s", "/foreign.source")),
    ("Names", Variant("as", ["foreign.service"])),
    ("Transient", Variant("b", True)),
])
def test_rebuilt_fragment_identity_must_match_the_captured_scope(
    bus: BindingBus, name: str, value: Variant,
) -> None:
    def change(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.body == [reader._MANAGER + ".Unit"]:
            reply.body[0][name] = value
        return reply

    bus.change = change
    with pytest.raises(reload_reader.ManagerReloadError, match="rebuilt unit fragment") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled and not bus.references


@pytest.mark.parametrize("interface,name,value", [
    ("Unit", "DefaultDependencies", Variant("b", False)),
    ("Service", "Nice", Variant("i", 5)),
    ("Service", "Environment", Variant("as", ["FOREIGN=value"])),
    ("Service", "CPUAccounting", Variant("b", False)),
    ("Service", "ExecStop", Variant("a(sasbttttuii)", [
        ["/foreign", ["/foreign"], False, 0, 0, 0, 0, 0, 0, 0],
    ])),
    ("Timer", "RandomizedDelayUSec", Variant("t", 1)),
    ("Service", "UnknownConfiguration", Variant("s", "foreign")),
])
def test_full_loaded_definitions_cannot_qualify_from_fragment_identity_alone(
    bus: BindingBus, interface: str, name: str, value: Variant,
) -> None:
    def change(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.body == [reader._MANAGER + "." + interface]:
            reply.body[0][name] = value
        return reply

    bus.change = change
    with pytest.raises(reload_reader.ManagerReloadError, match="effective") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled and not bus.references


@pytest.mark.parametrize("name", ["DefaultRestartUSec", "TimerSlackNSec", "DefaultLimitCPUSoft"])
def test_changed_defaults_discard_rebuilt_binding_without_replaying_reload(
    bus: BindingBus, name: str,
) -> None:
    reads = 0

    def change(request: Message, reply: Message) -> Message:
        nonlocal reads
        if request.member == "GetAll" and request.path == reader._MANAGER_PATH:
            reads += 1
            if reads == 2:
                reply.body[0][name] = Variant("t", reply.body[0][name].value + 1)
        return reply

    bus.change = change
    with pytest.raises(reload_reader.ManagerReloadError, match="manager-defaults-changed") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert reads == 2 and sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled and not bus.references


def test_unsupported_profile_refuses_before_submitting_global_effect(bus: BindingBus) -> None:
    def change(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and request.path == reader._MANAGER_PATH:
            reply.body[0]["Version"] = Variant("s", "256")
        return reply

    bus.change = change
    with pytest.raises(reload_reader.ManagerReloadError, match="unsupported-manager-version") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member in {"Reload", "RefUnit"} for call in bus.calls)
    assert bus.disconnected and bus.settled


def test_unrelated_generator_output_does_not_invalidate_the_selected_names(bus: BindingBus) -> None:
    def change(request: Message, reply: Message) -> Message:
        if request.member == "Reload":
            (bus.paths[0] / "unrelated.service").write_bytes(b"unrelated generator output")
        return reply

    bus.change = change
    assert len(query(bus).pairs) == 2


@pytest.mark.parametrize("change", ["replace", "remove", "create"])
def test_generator_root_regeneration_during_reload_preserves_binding(
    bus: BindingBus, change: str,
) -> None:
    roots = (bus.paths[0], bus.paths[2], bus.paths[3])
    if change == "create":
        for path in roots:
            path.rmdir()

    def regenerate(request: Message, reply: Message) -> Message:
        if request.member == "Reload":
            for index, path in enumerate(roots):
                if change == "replace":
                    path.rename(bus.home / f"retained-generator-{index}")
                    path.mkdir()
                elif change == "remove":
                    path.rmdir()
                else:
                    path.mkdir()
        return reply

    bus.change = regenerate
    result = query(bus)
    assert len(result.pairs) == 2
    result.verify_files()
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled and not bus.references


@pytest.mark.parametrize("change", ["symlink", "shadow", "dropin"])
def test_regenerated_root_cannot_hide_a_link_or_relevant_generated_entry(
    bus: BindingBus, change: str,
) -> None:
    def regenerate(request: Message, reply: Message) -> Message:
        if request.member == "Reload":
            root = bus.paths[0]
            root.rename(bus.home / "retained-generator")
            if change == "symlink":
                root.symlink_to(bus.home / "retained-generator", target_is_directory=True)
            else:
                root.mkdir()
                (root / (bus.names[0] if change == "shadow" else "service.d")).mkdir()
        return reply

    bus.change = regenerate
    with pytest.raises(reload_reader.ManagerReloadError, match="file-binding-refused") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert bus.disconnected and bus.settled and not bus.references


def test_generator_replacement_before_submission_is_not_an_owned_reload_effect(bus: BindingBus) -> None:
    def change(request: Message, reply: Message) -> Message:
        if request.member == "Subscribe":
            bus.paths[0].rename(bus.home / "retained-generator")
            bus.paths[0].mkdir()
        return reply

    bus.change = change
    with pytest.raises(reload_reader.ManagerReloadError, match="unit search ancestor changed") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member == "Reload" for call in bus.calls)


def test_incomplete_generator_layout_keeps_directory_identity_pinned(bus: BindingBus) -> None:
    bus.paths = (bus.paths[0], bus.directory)

    def regenerate(request: Message, reply: Message) -> Message:
        if request.member == "Reload":
            bus.paths[0].rename(bus.home / "retained-generator")
            bus.paths[0].mkdir()
        return reply

    bus.change = regenerate
    with pytest.raises(reload_reader.ManagerReloadError, match="unit search ancestor changed") as raised:
        query(bus)
    assert raised.value.reload_submitted
    assert bus.disconnected and bus.settled and not bus.references


def test_type_wide_dropin_in_canonical_root_also_refuses_before_reload(bus: BindingBus) -> None:
    (bus.directory / "service.d").mkdir()
    with pytest.raises(reload_reader.ManagerReloadError, match="unsupported unit search entry") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member == "Reload" for call in bus.calls)


@pytest.mark.parametrize("linked", [False, True])
def test_missing_canonical_search_root_or_linked_ancestor_never_submits_reload(
    bus: BindingBus, linked: bool,
) -> None:
    if linked:
        bus.paths[0].rename(bus.home / "retained-root")
        bus.paths[0].symlink_to(bus.home / "retained-root", target_is_directory=True)
    else:
        bus.paths = (bus.paths[0], bus.paths[2], bus.home / "other")
    with pytest.raises(reload_reader.ManagerReloadError, match="file-binding-refused") as raised:
        query(bus)
    assert not raised.value.reload_submitted
    assert not any(call.member == "Reload" for call in bus.calls)


@pytest.mark.parametrize("cancel", [False, True])
def test_binding_propagates_uncertain_global_effect_on_timeout_or_cancellation(
    bus: BindingBus, cancel: bool,
) -> None:
    async def exercise() -> None:
        bus.reload_gate = asyncio.Event()
        operation = asyncio.create_task(binding.reload_and_bind_linux_definitions(
            bus.kind, bus.tiers, home=bus.home, bus_path=BUS_PATH,
            account_uid=os.getuid(), timeout=0.3,
        ))
        await asyncio.wait_for(bus.reload_entered.wait(), timeout=1.0)
        if cancel:
            operation.cancel()
        error = reload_reader.ManagerReloadCancelled if cancel else reload_reader.ManagerReloadError
        with pytest.raises(error) as raised:
            await asyncio.wait_for(operation, timeout=1.0)
        assert isinstance(raised.value, (
            reload_reader.ManagerReloadError, reload_reader.ManagerReloadCancelled,
        ))
        assert raised.value.reload_submitted
        assert sum(call.member == "Reload" for call in bus.calls) == 1
        assert bus.disconnected and bus.settled and not bus.references

    asyncio.run(exercise())


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_synchronous_guard_expiry_cannot_submit_reload_or_return_success(
    bus: BindingBus, monkeypatch: pytest.MonkeyPatch, stage: int,
) -> None:
    original = binding._BindingGuard._verify_files
    calls = 0

    def slow_guard(guard: binding._BindingGuard, *, after_reload: bool = False) -> None:
        nonlocal calls
        original(guard, after_reload=after_reload)
        calls += 1
        if calls == stage:
            time.sleep(0.82)

    monkeypatch.setattr(binding._BindingGuard, "_verify_files", slow_guard)
    with pytest.raises(reload_reader.ManagerReloadError, match="deadline-exceeded") as raised:
        query(bus)
    assert raised.value.reload_submitted is (stage == 3)
    assert sum(call.member == "Reload" for call in bus.calls) == int(stage == 3)
    assert bus.disconnected and bus.settled and not bus.references and not bus.subscribed


@pytest.mark.parametrize("change", ["canonical", "dropin", "ancestor", "generator"])
def test_released_file_recheck_is_stale_input_detection_not_a_manager_lease(
    bus: BindingBus, change: str,
) -> None:
    result = query(bus)
    calls = len(bus.calls)
    if change == "canonical":
        (bus.directory / bus.names[0]).write_bytes(b"later")
    elif change == "dropin":
        (bus.directory / "service.d").mkdir()
    elif change == "generator":
        bus.paths[0].rename(bus.home / "retained-root")
        bus.paths[0].mkdir()
    else:
        parent = bus.paths[0].parent
        parent.rename(bus.home / "retained-parent")
        bus.paths[0].mkdir(parents=True)
    with pytest.raises(retirement.RetirementRefused):
        result.verify_files()
    assert len(bus.calls) == calls
