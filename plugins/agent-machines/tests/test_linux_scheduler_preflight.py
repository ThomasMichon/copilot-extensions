"""Inert manager observations and fixture-owned files, not native qualification."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from collections.abc import Callable

import pytest

from agent_machines import fleet_update_tasks, self_update_tasks
from agent_machines import linux_scheduler_preflight as preflight
from agent_machines import scheduler_retirement as retirement
from agent_machines.systemd_manager_reader import (
    LoadedUnit,
    ManagerObservation,
    ManagerReadError,
    UnloadedUnit,
)


@pytest.fixture
def observation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ManagerObservation:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(preflight, "sys", SimpleNamespace(platform="linux"))
    directory = tmp_path / ".config" / "systemd" / "user"
    return ManagerObservation(
        tmp_path / "bus", 1234, "a" * 32, ":1.42", 4567,
        (str(tmp_path / "before"), str(directory), str(tmp_path / "after")),
        tuple(UnloadedUnit(f"agent-machines-self-update-sweep.{suffix}") for suffix in (
            "service", "timer",
        )),
    )


def inspect(
    home: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
    **options: Any,
) -> preflight.UnloadedLinuxDefinition:
    reader = AsyncMock(return_value=observation)
    monkeypatch.setattr(preflight, "read_manager_units", reader)
    result = asyncio.run(preflight.inspect_unloaded_linux_definition(
        options.pop("kind", "self"), "sweep", home=home,
        bus_path=observation.bus_path, account_uid=observation.account_uid, **options,
    ))
    reader.assert_awaited_once_with(
        tuple(unit.name for unit in observation.units),
        bus_path=observation.bus_path, account_uid=1234, timeout=5.0,
    )
    return result


def put_units(home: Path, kind: str = "self") -> tuple[Path, Path]:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    directory = home / ".config" / "systemd" / "user"
    directory.mkdir(parents=True)
    for parent in (home / ".config", home / ".config/systemd", directory):
        parent.chmod(0o700)
    stem = f"agent-machines-{kind}-update-sweep"
    service, timer = directory / f"{stem}.service", directory / f"{stem}.timer"
    service.write_bytes(tasks.render_linux_service_unit("sweep", home=home).encode("utf-8"))
    timer.write_bytes(tasks.render_linux_timer_unit("sweep").encode("utf-8"))
    service.chmod(0o600)
    timer.chmod(0o600)
    return service, timer


def test_absent_pair_does_not_create_any_scheduler_path(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = inspect(tmp_path, observation, monkeypatch)
    assert not result.definition_present and result.service_body == ""
    assert result.manager is observation and not result.files.mutated
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("change", ["remove", "replace"])
def test_presence_revalidates_leftover_activation_links_without_loading_names(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
    kind: str, change: str,
) -> None:
    tasks: Any = self_update_tasks if kind == "self" else fleet_update_tasks
    stem = tasks.TIER_SPECS["sweep"].task_name
    observation = replace(
        observation, units=tuple(UnloadedUnit(stem + suffix) for suffix in (".service", ".timer")),
    )
    parent = tmp_path / ".config/systemd/user/timers.target.wants"
    parent.mkdir(parents=True)
    link = parent / (stem + ".timer")
    link.symlink_to("../" + link.name)
    monkeypatch.setattr(preflight, "read_manager_units", AsyncMock(return_value=observation))
    result = asyncio.run(preflight.inspect_linux_scheduler_presence(
        kind, "sweep", home=tmp_path,
        bus_path=observation.bus_path, account_uid=observation.account_uid,
    ))
    link.rename(tmp_path / "retained-link")
    if change == "replace":
        link.symlink_to("../" + link.name)
    with pytest.raises(retirement.RetirementRefused, match="activation"):
        result.verify_files()


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_owned_files_bind_the_actual_pair_and_preserve_bytes(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    paths = put_units(tmp_path, kind)
    original = {path: path.read_bytes() for path in paths}
    names = tuple(path.name for path in paths)
    observation = replace(observation, units=tuple(UnloadedUnit(name) for name in names))
    result = inspect(tmp_path, observation, monkeypatch, kind=kind)
    assert result.definition_present and result.service_body.encode() == original[paths[0]]
    assert {path: path.read_bytes() for path in paths} == original
    assert set(result.files.files) == set(paths) and not result.files.mutated


def test_owned_fixture_reaches_preflight_under_windows_text_translation(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = Path.write_text

    def windows_text(path: Path, text: str, **kwargs: Any) -> int:
        return original(path, text.replace("\n", "\r\n"), newline="", **kwargs)

    monkeypatch.setattr(Path, "write_text", windows_text)
    put_units(tmp_path)
    assert inspect(tmp_path, observation, monkeypatch).definition_present


@pytest.mark.parametrize("index", [0, 1])
def test_loaded_unit_never_uses_file_identity_as_cached_definition_proof(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch, index: int,
) -> None:
    paths = put_units(tmp_path)
    units = list(observation.units)
    units[index] = LoadedUnit(units[index].name, "/org/freedesktop/systemd1/unit/example")
    with pytest.raises(retirement.RetirementRefused, match="loaded unit definition"):
        inspect(tmp_path, replace(observation, units=tuple(units)), monkeypatch)
    assert all(path.is_file() for path in paths)


@pytest.mark.parametrize("slot", [0, 2])
@pytest.mark.parametrize("shape", ["file", "directory", "symlink"])
def test_same_name_in_any_other_search_root_refuses_without_reading_it(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
    slot: int, shape: str,
) -> None:
    shadow = Path(observation.unit_path[slot]) / observation.units[0].name
    shadow.parent.mkdir()
    if shape == "file":
        shadow.write_bytes(b"foreign")
    elif shape == "directory":
        shadow.mkdir()
    else:
        shadow.symlink_to(tmp_path / "nonexistent-target")
    with pytest.raises(retirement.RetirementRefused, match="another unit search path"):
        inspect(tmp_path, observation, monkeypatch)
    assert shadow.lstat()


def test_manager_transport_error_is_not_absence(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = AsyncMock(side_effect=ManagerReadError("method-error", error_name="AccessDenied"))
    monkeypatch.setattr(preflight, "read_manager_units", reader)
    with pytest.raises(ManagerReadError, match="method-error"):
        asyncio.run(preflight.inspect_unloaded_linux_definition(
            "self", "sweep", home=tmp_path, bus_path=observation.bus_path, account_uid=1234,
        ))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("change", ["wrong-pair", "missing-pair", "scope"])
def test_incomplete_or_different_manager_scope_refuses(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    if change == "scope":
        observation = replace(observation, unit_path=(str(tmp_path / "other"),))
    elif change == "missing-pair":
        observation = replace(observation, units=observation.units[:1])
    else:
        observation = replace(observation, units=(UnloadedUnit("foreign.service"),))
    with pytest.raises(retirement.RetirementRefused):
        inspect(tmp_path, observation, monkeypatch)


@pytest.mark.parametrize("change", ["file", "xdg", "busy"])
def test_changes_during_manager_read_refuse(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    service, _ = put_units(tmp_path)

    async def read(*args: object, **kwargs: object) -> ManagerObservation:
        if change == "file":
            service.write_bytes(b"later foreign body")
        elif change == "xdg":
            monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "different"))
        else:
            monkeypatch.setattr(retirement, "live_tier_lock_owner", lambda *args: 9876)
        return observation

    monkeypatch.setattr(preflight, "read_manager_units", read)
    with pytest.raises(retirement.RetirementRefused):
        asyncio.run(preflight.inspect_unloaded_linux_definition(
            "self", "sweep", home=tmp_path, bus_path=observation.bus_path, account_uid=1234,
        ))
    assert service.is_file()


@pytest.mark.parametrize("change", ["captured", "shadow"])
def test_returned_file_check_detects_changes_but_is_not_a_manager_lease(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    paths = put_units(tmp_path)
    result = inspect(tmp_path, observation, monkeypatch)
    path = paths[0] if change == "captured" else result.shadow_paths[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"later registration")
    with pytest.raises(retirement.RetirementRefused):
        result.verify_files()
    assert path.read_bytes() == b"later registration"


def test_unknown_lock_state_propagates_before_manager_observation(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(*args: object) -> None:
        raise retirement.RetirementRefused("unknown lock")

    reader = AsyncMock()
    monkeypatch.setattr(preflight, "read_manager_units", reader)
    monkeypatch.setattr(retirement, "_require_idle_tier_lock", denied)
    with pytest.raises(retirement.RetirementRefused, match="unknown lock"):
        asyncio.run(preflight.inspect_unloaded_linux_definition(
            "self", "sweep", home=tmp_path, bus_path=observation.bus_path, account_uid=1234,
        ))
    reader.assert_not_awaited()


def test_unreadable_shadow_is_not_reported_absent(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = Path(observation.unit_path[0]) / observation.units[0].name
    original = Path.lstat

    def lstat(path: Path) -> Any:
        if path == denied:
            raise PermissionError("fixture denial")
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(retirement.RetirementRefused, match="fixture denial"):
        inspect(tmp_path, observation, monkeypatch)


def test_file_verification_preserves_an_already_started_mutation(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = put_units(tmp_path)
    result = inspect(tmp_path, observation, monkeypatch)
    result.files.write(service, "explicit fixture replacement")
    shadow = result.shadow_paths[0]
    shadow.parent.mkdir()
    shadow.write_bytes(b"later foreign entry")
    with pytest.raises(retirement.RetirementPartialMutation) as caught:
        result.verify_files()
    assert caught.value.changed
    assert service.read_text() == "explicit fixture replacement"


@pytest.fixture
def adapter_reader(
    observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> AsyncMock:
    async def read(
        names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float,
    ) -> ManagerObservation:
        return replace(
            observation, bus_path=bus_path, account_uid=account_uid,
            units=tuple(UnloadedUnit(name) for name in names),
        )

    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr(preflight, "read_manager_units", reader)
    monkeypatch.setattr(preflight, "os", SimpleNamespace(getuid=lambda: 1234))
    for tasks in (fleet_update_tasks, self_update_tasks):
        monkeypatch.setattr(tasks, "sys", SimpleNamespace(platform="linux"))
    return reader


def no_scheduler_command(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("an observation must not invoke a loading scheduler command")


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("shape", ["absent", "service-only", "pair", "loaded"])
def test_real_status_adapters_never_load_or_infer_cached_ownership(
    tmp_path: Path, observation: ManagerObservation, adapter_reader: AsyncMock,
    monkeypatch: pytest.MonkeyPatch, kind: str, shape: str,
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    if shape in {"pair", "service-only"}:
        _, timer = put_units(tmp_path, kind)
        if shape == "service-only":
            timer.unlink()
    if shape == "loaded":
        name = tasks.TIER_SPECS["sweep"].task_name
        adapter_reader.side_effect = None
        adapter_reader.return_value = replace(
            observation, bus_path=Path("/run/user/1234/bus"), account_uid=1234,
            units=(
                LoadedUnit(name + ".service", "/org/freedesktop/systemd1/unit/example"),
                UnloadedUnit(name + ".timer"),
            ),
        )
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/unrelated/bus")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/unrelated/runtime")
    snapshot = tasks.query_systemd_timer(
        "sweep", runner=no_scheduler_command, resolve_binary=lambda name: name, home=tmp_path,
    )
    assert snapshot.present is (shape != "absent")
    assert not snapshot.unavailable
    assert snapshot.definition_verified is (shape == "absent")
    assert not snapshot.matching
    assert snapshot.enabled is (False if shape == "absent" else None)
    assert snapshot.execute is None and snapshot.arguments is None
    assert adapter_reader.await_args is not None
    assert adapter_reader.await_args.kwargs == {
        "bus_path": Path("/run/user/1234/bus"), "account_uid": 1234, "timeout": 5.0,
    }


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_status_adapter_does_not_convert_transport_failure_to_absence(
    tmp_path: Path, adapter_reader: AsyncMock, kind: str,
) -> None:
    adapter_reader.side_effect = ManagerReadError("transport-error")
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    snapshot = tasks.query_systemd_timer(
        "sweep", runner=no_scheduler_command, resolve_binary=lambda name: name, home=tmp_path,
    )
    assert snapshot.present and snapshot.unavailable and not snapshot.matching


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_real_retirement_adapter_refuses_loaded_names_before_any_command(
    tmp_path: Path, observation: ManagerObservation, adapter_reader: AsyncMock,
    kind: str, private_retirement_manager: Callable[..., list[Any]],
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    paths = put_units(tmp_path, kind)
    original = {path: path.read_bytes() for path in paths}
    name = tasks.TIER_SPECS["sweep"].task_name
    adapter_reader.side_effect = None
    adapter_reader.return_value = replace(
        observation, bus_path=Path("/run/user/1234/bus"), account_uid=1234,
        units=(
            UnloadedUnit(name + ".service"),
            LoadedUnit(name + ".timer", "/org/freedesktop/systemd1/unit/example"),
        ),
    )
    def unproved(request: Any, reply: Any) -> Any:
        if request.member == "GetAll" and request.path != "/org/freedesktop/systemd1":
            reply.body = [{}]
        return reply

    buses = private_retirement_manager(tmp_path, kind, change=unproved)
    with pytest.raises(retirement.RetirementRefused, match="invalid-unit-properties"):
        tasks.unregister_systemd_timer(
            "sweep", runner=no_scheduler_command, resolve_binary=lambda name: name, home=tmp_path,
        )
    assert {path: path.read_bytes() for path in paths} == original
    assert buses and not any(
        call.member in {"Reload", "StopUnit", "RefUnit"} for bus in buses for call in bus.calls
    )


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_real_retirement_adapter_accepts_only_recognized_unloaded_files(
    tmp_path: Path, adapter_reader: AsyncMock, kind: str,
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    service, _ = put_units(tmp_path, kind)
    retirement.require_linux_retirement(
        kind, tasks, "sweep", runner=no_scheduler_command, home=tmp_path,
    )
    service.write_bytes(b"foreign body")
    with pytest.raises(retirement.RetirementRefused, match="exact owned body"):
        retirement.require_linux_retirement(
            kind, tasks, "sweep", runner=no_scheduler_command, home=tmp_path,
        )


@pytest.mark.parametrize("loaded", [False, True])
def test_real_legacy_inventory_does_not_load_scheduler_units(
    tmp_path: Path, observation: ManagerObservation, adapter_reader: AsyncMock,
    monkeypatch: pytest.MonkeyPatch, loaded: bool,
) -> None:
    from agent_machines import legacy_update_inventory as inventory

    monkeypatch.setattr(inventory, "sys", SimpleNamespace(platform="linux"))
    put_units(tmp_path, "fleet")
    if loaded:
        async def read(
            names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float,
        ) -> ManagerObservation:
            return replace(
                observation, bus_path=bus_path, account_uid=account_uid,
                units=(
                    LoadedUnit(names[0], "/org/freedesktop/systemd1/unit/example"),
                    UnloadedUnit(names[1]),
                ),
            )
        adapter_reader.side_effect = read
    artifacts = inventory.inventory_legacy_updates(home=tmp_path, runner=no_scheduler_command)
    fleet, own = artifacts
    assert fleet.present and fleet.retirement_required and fleet.blocks_adoption
    assert fleet.enabled is None and own.present is loaded
    assert fleet.inspection_complete is (not loaded)
    assert own.inspection_complete is (not loaded)
    assert fleet.in_flight is (None if loaded else False)
    assert adapter_reader.await_count == 2


@pytest.mark.parametrize("kind", ["self", "fleet"])
def test_legacy_inventory_does_not_hide_activation_without_unit_files(
    tmp_path: Path, adapter_reader: AsyncMock,
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from agent_machines import legacy_update_inventory as inventory

    monkeypatch.setattr(inventory, "sys", SimpleNamespace(platform="linux"))
    tasks: Any = self_update_tasks if kind == "self" else fleet_update_tasks
    parent = tmp_path / ".config/systemd/user/timers.target.wants"
    parent.mkdir(parents=True)
    link = parent / (tasks.TIER_SPECS["sweep"].task_name + ".timer")
    link.symlink_to("../" + link.name)
    artifacts = inventory.inventory_legacy_updates(home=tmp_path, runner=no_scheduler_command)
    selected = next(artifact for artifact in artifacts if artifact.kind == kind)
    assert selected.present and not selected.inspection_complete
    assert "activation link" in selected.detail
    assert selected.enabled is None and selected.in_flight is None
    assert selected.blocks_adoption and link.is_symlink()
    assert adapter_reader.await_count == 2


def test_sync_cli_adapter_refuses_nested_event_loop_without_leaking_a_coroutine(
    tmp_path: Path, adapter_reader: AsyncMock,
) -> None:
    async def call() -> None:
        with pytest.raises(retirement.RetirementRefused, match="CLI context"):
            preflight.read_linux_scheduler_presence("self", "sweep", home=tmp_path)

    asyncio.run(call())
    adapter_reader.assert_not_awaited()


@pytest.mark.parametrize("kind", ["self", "fleet"])
@pytest.mark.parametrize("desired_present", [False, True])
def test_real_reconciler_preserves_loaded_pair_without_recording_success(
    tmp_path: Path, observation: ManagerObservation, adapter_reader: AsyncMock,
    monkeypatch: pytest.MonkeyPatch, kind: str, desired_present: bool,
    private_retirement_manager: Callable[..., list[Any]],
) -> None:
    tasks = self_update_tasks if kind == "self" else fleet_update_tasks
    paths = put_units(tmp_path, kind)
    original = {path: path.read_bytes() for path in paths}
    name = tasks.TIER_SPECS["sweep"].task_name
    adapter_reader.side_effect = None
    adapter_reader.return_value = replace(
        observation, bus_path=Path("/run/user/1234/bus"), account_uid=1234,
        units=(
            LoadedUnit(name + ".service", "/org/freedesktop/systemd1/unit/example"),
            UnloadedUnit(name + ".timer"),
        ),
    )
    monkeypatch.setattr(tasks, "linux_systemd_user_available", lambda **kwargs: True)
    def unproved(request: Any, reply: Any) -> Any:
        if request.member == "GetAll" and request.path != "/org/freedesktop/systemd1":
            reply.body = [{}]
        return reply

    buses = private_retirement_manager(tmp_path, kind, change=unproved)
    result = tasks.reconcile_scheduled_task(
        "sweep", desired_present=desired_present, home=tmp_path,
        runner=no_scheduler_command, resolve_binary=lambda name: name,
        record_task_config=no_scheduler_command,
    )
    assert not result.changed and not result.ok
    assert result.status == "error" and "invalid-unit-properties" in result.detail
    assert buses
    assert not any(
        call.member in {"Reload", "StopUnit", "RefUnit"} for bus in buses for call in bus.calls
    )
    assert {path: path.read_bytes() for path in paths} == original


@pytest.mark.parametrize("root", [0, 1, 2])
@pytest.mark.parametrize("auxiliary", ["service.d", "agent-.service.d", "timer.wants"])
def test_unloaded_preflight_rejects_auxiliary_definitions_in_every_search_root(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
    root: int, auxiliary: str,
) -> None:
    put_units(tmp_path)
    path = Path(observation.unit_path[root]) / auxiliary
    path.mkdir(parents=True)
    with pytest.raises(retirement.RetirementRefused, match="unsupported unit search entry"):
        inspect(tmp_path, observation, monkeypatch)


def test_presence_file_verification_rejects_replaced_search_ancestor(
    tmp_path: Path, adapter_reader: AsyncMock,
) -> None:
    observed = preflight.read_linux_scheduler_presence("self", "sweep", home=tmp_path)
    directory = Path(observed.manager.unit_path[0])
    directory.mkdir()
    with pytest.raises(retirement.RetirementRefused, match="ancestor changed"):
        observed.verify_files()
