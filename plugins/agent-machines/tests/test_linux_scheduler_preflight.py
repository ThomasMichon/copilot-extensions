"""Inert manager observations and fixture-owned files, not native qualification."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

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
    stem = f"agent-machines-{kind}-update-sweep"
    service, timer = directory / f"{stem}.service", directory / f"{stem}.timer"
    service.write_bytes(tasks.render_linux_service_unit("sweep", home=home).encode("utf-8"))
    timer.write_bytes(tasks.render_linux_timer_unit("sweep").encode("utf-8"))
    return service, timer


def test_absent_pair_does_not_create_any_scheduler_path(
    tmp_path: Path, observation: ManagerObservation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = inspect(tmp_path, observation, monkeypatch)
    assert not result.definition_present and result.service_body == ""
    assert result.manager is observation and not result.files.mutated
    assert list(tmp_path.iterdir()) == []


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
