"""Provider-first inventory over inert manager observations and owned files."""

from __future__ import annotations

import argparse
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_machines import automatic_update_ownership as ownership
from agent_machines import cli_fleet_update, fleet_update_state, fleet_update_tasks
from agent_machines import legacy_update_inventory as inventory
from agent_machines import linux_scheduler_os_paths as os_paths
from agent_machines import linux_scheduler_preflight as preflight
from agent_machines import linux_sweep_handoff as handoff
from agent_machines import scheduler_retirement as retirement
from agent_machines import self_update_tasks
from agent_machines.legacy_fleet_definitions import historical_linux_bodies
from agent_machines.linux_scheduler_effective import _execution
from agent_machines.systemd_manager_reader import (
    LoadedUnit, ManagerObservation, ManagerReadError, UnloadedUnit,
)
from agent_machines.systemd_referenced_reader import FrozenVariant, ReferencedUnit
from agent_machines.systemd_service_controls import _COMMAND_PHASES


@pytest.fixture
def reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    for module in (inventory, preflight, fleet_update_tasks, self_update_tasks):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(preflight, "os", SimpleNamespace(getuid=lambda: 1234))

    async def read(
        names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float,
    ) -> ManagerObservation:
        return ManagerObservation(
            bus_path, account_uid, "a" * 32, ":1.42", 4567,
            (str(tmp_path / ".config/systemd/user"),),
            tuple(UnloadedUnit(name) for name in names),
        )

    result = AsyncMock(side_effect=read)
    monkeypatch.setattr(preflight, "read_manager_units", result)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("inventory must not resolve packages or run scheduler commands")

    monkeypatch.setattr(cli_fleet_update, "_resolve_fleet_update_resources", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(
        cli_fleet_update, "read_update_ownership",
        lambda: ownership.read_update_ownership(tmp_path),
    )
    monkeypatch.setattr(
        cli_fleet_update, "inventory_legacy_updates",
        lambda **kwargs: inventory.inventory_legacy_updates(home=tmp_path, **kwargs),
    )
    return result


def command(*argv: str) -> int:
    parser = argparse.ArgumentParser()
    cli_fleet_update.register_parser(parser.add_subparsers())
    args = parser.parse_args(["fleet-update", "inventory", *argv])
    return cast(Callable[[argparse.Namespace], int], args.func)(args)


def put_units(home: Path, kind: str, body: str | None = None) -> tuple[Path, Path]:
    tasks = fleet_update_tasks if kind == "fleet" else self_update_tasks
    directory = home / ".config/systemd/user"
    directory.mkdir(parents=True, exist_ok=True)
    stem = tasks.TIER_SPECS["sweep"].task_name
    service, timer = (directory / (stem + suffix) for suffix in (".service", ".timer"))
    service.write_bytes(
        (body if body is not None else tasks.render_linux_service_unit("sweep", home=home)).encode()
    )
    timer.write_bytes(tasks.render_linux_timer_unit("sweep").encode())
    return service, timer


def test_real_parser_serializes_absence_without_package_readiness_or_writes(
    tmp_path: Path, reader: AsyncMock, capsys: pytest.CaptureFixture[str],
) -> None:
    assert command("--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["adoption_ready"]
    assert result["schema"] == "copilot-extensions.legacy-update-inventory"
    assert result["version"] == 1
    assert {
        "self-sweep-automatic-ownership/v1",
        "runtime-repair-automatic-ownership/v1",
        "fleet-registration-automatic-ownership/v1",
    }.issubset(result["automatic_update_capabilities"])
    assert {item["kind"] for item in result["legacy_artifacts"]} == {"fleet", "self"}
    assert all(
        item["present"] is False and item["in_flight"] is False
        and item["inspection_complete"] and not item["blocks_adoption"]
        for item in result["legacy_artifacts"]
    )
    assert reader.await_count == 2 and list(tmp_path.iterdir()) == []
    assert reader.await_args is not None
    assert reader.await_args.kwargs["bus_path"] == Path("/run/user/1234/bus")


@pytest.mark.parametrize("kind,action", [
    ("self", "wrapper"), ("fleet", "wrapper"), ("fleet", "preflag"),
    ("fleet", "marked"), ("fleet", "auto"),
])
def test_owned_definitions_are_preserved_and_only_fleet_requires_retirement(
    tmp_path: Path, reader: AsyncMock, kind: str, action: str,
) -> None:
    body = None
    if action != "wrapper":
        needle = {
            "preflag": " update\n", "marked": " --automatic-trigger ", "auto": " --auto\n",
        }[action]
        body = next(
            text for text in historical_linux_bodies(fleet_update_tasks, home=tmp_path)
            if needle in text
        )
    paths = put_units(tmp_path, kind, body)
    before = {path: path.read_bytes() for path in paths}
    item = inventory.inventory_legacy_updates(home=tmp_path)[0 if kind == "fleet" else 1]
    assert item.inspection_complete and item.present and item.in_flight is False
    assert item.retirement_required is (kind == "fleet")
    assert item.blocks_adoption is (kind == "fleet")
    if kind == "fleet":
        assert item.trigger_kind == ("am-wrapper" if action == "wrapper" else "direct-manager-" + action)
        assert item.preflag_trigger is (action == "preflag")
    assert {path: path.read_bytes() for path in paths} == before


@pytest.mark.parametrize("shape", ["loaded", "orphan-link", "foreign", "unavailable"])
def test_unproved_scheduler_is_unknown_not_absent(
    tmp_path: Path, reader: AsyncMock, shape: str, capsys: pytest.CaptureFixture[str],
) -> None:
    if shape == "loaded":
        original = cast(Callable[..., Awaitable[ManagerObservation]], reader.side_effect)

        async def loaded(*args: Any, **kwargs: Any) -> ManagerObservation:
            result = await original(*args, **kwargs)
            return replace(result, units=(
                LoadedUnit(result.units[0].name, "/org/freedesktop/systemd1/unit/example"),
                result.units[1],
            ))

        reader.side_effect = loaded
    elif shape == "orphan-link":
        directory = tmp_path / ".config/systemd/user/timers.target.wants"
        directory.mkdir(parents=True)
        stem = fleet_update_state.TIER_SPECS["sweep"].task_name
        (directory / (stem + ".timer")).symlink_to("../" + stem + ".timer")
    elif shape == "foreign":
        paths = put_units(tmp_path, "fleet")
        paths[0].write_bytes(b"foreign definition")
    else:
        reader.side_effect = ManagerReadError("transport-error")
    assert command("--json") == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and not result["adoption_ready"]
    item = result["legacy_artifacts"][0]
    assert not item["inspection_complete"] and item["blocks_adoption"]
    assert item["present"] is not False and item["in_flight"] is None
    if shape == "foreign":
        assert paths[0].read_bytes() == b"foreign definition"


def test_complete_fleet_inventory_is_not_permission_to_adopt(
    tmp_path: Path, reader: AsyncMock, capsys: pytest.CaptureFixture[str],
) -> None:
    put_units(tmp_path, "fleet")
    assert command("--json") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and not result["adoption_ready"]
    item = result["legacy_artifacts"][0]
    assert item["inspection_complete"] and item["retirement_required"]


@pytest.mark.parametrize("unsafe", ["", "escape", "foreign-owner", "writable-parent", "interior-dotdot"])
def test_external_inventory_excludes_only_trusted_os_unit_paths(
    tmp_path: Path, reader: AsyncMock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], unsafe: str,
) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("CONFIG", "CACHE", "DATA", "STATE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / f".{name.lower()}"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    for name in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path / "temp"))
    os_tree = tmp_path / "os"
    alias, target, lib_alias, lib_target = (
        os_tree / path for path in (
            "etc/xdg/systemd/user", "etc/systemd/user", "lib/systemd/user", "usr/lib/systemd/user",
        )
    )
    monkeypatch.setattr(os_paths, "_OS_UNIT_PATHS", frozenset(
        os_tree.joinpath(*path.parts[1:]) for path in os_paths._OS_UNIT_PATHS
    ))
    links = {alias: Path("../../systemd/user"), os_tree / "lib": Path("usr/lib")}
    if unsafe == "escape":
        links[alias] = tmp_path / ".config/systemd/user"
    elif unsafe == "interior-dotdot":
        links[alias] = Path("../../systemd/other/../user")
    dirs = set(alias.parents) | {target, *target.parents, lib_target, *lib_target.parents}
    original_lstat = Path.lstat

    def fixture_lstat(path: Path) -> os.stat_result:
        if path in links:
            return os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        if path in dirs:
            uid = 1234 if unsafe == "foreign-owner" and path == target else 0
            mode = 0o775 if unsafe == "writable-parent" and path == target.parent else 0o755
            return os.stat_result(
                (stat.S_IFDIR | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0),
                {"st_file_attributes": 0},
            )
        assert not path.is_relative_to(os_tree), f"inventory probed an OS unit entry: {path}"
        return original_lstat(path)

    original_iterdir, original_readlink = Path.iterdir, Path.readlink

    def fixture_iterdir(path: Path) -> Iterator[Path]:
        assert not path.is_relative_to(os_tree), f"inventory scanned OS units: {path}"
        return original_iterdir(path)

    monkeypatch.setattr(Path, "lstat", fixture_lstat)
    monkeypatch.setattr(Path, "readlink", lambda path: links[path] if path in links
                        else original_readlink(path))
    monkeypatch.setattr(Path, "iterdir", fixture_iterdir)
    original = cast(Callable[..., Awaitable[ManagerObservation]], reader.side_effect)

    async def with_os_paths(*args: Any, **kwargs: Any) -> ManagerObservation:
        result = await original(*args, **kwargs)
        return replace(result, unit_path=(str(alias), *result.unit_path, str(lib_alias), str(target)))

    reader.side_effect = with_os_paths
    assert command("--external-handoff", "--json") == (2 if unsafe else 0)
    result = json.loads(capsys.readouterr().out)
    assert result["adoption_ready"] is (not unsafe)
    for item in result["legacy_artifacts"]:
        assert item["inspection_complete"] is (not unsafe)
        assert item["blocks_adoption"] is bool(unsafe)
        assert item["present"] is (None if unsafe else False)
        if unsafe:
            assert "OS unit path" in item["detail"]


@pytest.mark.parametrize("case", [
    "waiting", "foreign", "active", "bad-timer", "fleet", "wrong-root", "no-follow",
])
def test_external_handoff_verifies_loaded_units_without_changing_normal_admission(
    tmp_path: Path, reader: AsyncMock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    if os.name == "nt":
        def fixture_snapshot(path: Path) -> retirement.UnitFileSnapshot:
            try:
                return retirement.UnitFileSnapshot(path.read_bytes(), None)
            except FileNotFoundError:
                return retirement.UnitFileSnapshot(None, None)

        monkeypatch.setattr(retirement, "_unit_file_snapshot", fixture_snapshot)
    paths = put_units(tmp_path, "self")
    before = tuple(path.read_bytes() for path in paths)
    original = cast(Callable[..., Awaitable[ManagerObservation]], reader.side_effect)

    async def loaded(*args: Any, **kwargs: Any) -> ManagerObservation:
        result = await original(*args, **kwargs)
        if result.units[0].name == paths[0].name or case == "fleet":
            return replace(result, units=tuple(
                LoadedUnit(unit.name, f"/org/freedesktop/systemd1/unit/fixture_{index}")
                for index, unit in enumerate(result.units)
            ))
        return result

    def details(expected: ManagerObservation) -> tuple[tuple[ReferencedUnit, ...], dict[str, str]]:
        units: list[ReferencedUnit] = []
        argv, cwd, environment = _execution(
            "self", self_update_tasks, "sweep", tmp_path, before[0].decode(),
        )
        for unit in expected.units:
            assert isinstance(unit, LoadedUnit)
            service = unit.name.endswith(".service")
            active = "active" if not service or case == "active" else "failed"
            sub = "waiting" if not service else ("running" if case == "active" else "failed")
            common = {
                "Id": FrozenVariant("s", unit.name), "Names": FrozenVariant("as", (unit.name,)),
                "LoadState": FrozenVariant("s", "loaded"), "FragmentPath": FrozenVariant(
                    "s", str(paths[0].parent / unit.name),
                ),
                "SourcePath": FrozenVariant("s", ""), "Following": FrozenVariant("s", ""),
                "DropInPaths": FrozenVariant("as", ()), "Transient": FrozenVariant("b", False),
                "Job": FrozenVariant("(uo)", (0, "/")), "NeedDaemonReload": FrozenVariant("b", False),
                "ActiveState": FrozenVariant("s", active), "SubState": FrozenVariant("s", sub),
                "OnSuccess": FrozenVariant("as", ()), "OnFailure": FrozenVariant("as", ()),
            }
            values = {
                "Unit": FrozenVariant("s", "other.service" if case == "bad-timer" else paths[0].name),
            }
            if service:
                values = {
                    "MainPID": FrozenVariant("u", 0), "ControlPID": FrozenVariant("u", 0),
                    "ControlGroup": FrozenVariant("s", ""), "WorkingDirectory": FrozenVariant("s", cwd),
                    "Environment": FrozenVariant("as", environment),
                    "EnvironmentFiles": FrozenVariant("a(sb)", ()), "UnsetEnvironment": FrozenVariant("as", ()),
                    "RootDirectory": FrozenVariant("s", ""), "RootImage": FrozenVariant("s", ""),
                }
                for phase in _COMMAND_PHASES:
                    command = ("other",) if case == "foreign" else argv
                    for extension, signature, flags in (
                        ("", "a(sasbttttuii)", False), ("Ex", "a(sasasttttuii)", ()),
                    ):
                        values[phase + extension] = FrozenVariant(
                            signature, ((command[0], command, flags, 0, 0, 0, 0, 0, 0, 0),)
                            if phase == "ExecStart" else (),
                        )
            units.append(ReferencedUnit(unit, tuple(common.items()), tuple(values.items())))
        environment_binding = {
            "HOME": str(tmp_path),
            "WORKTREE_MANAGER_ROOT": str(tmp_path / ("legacy" if case == "wrong-root" else "manager")),
        }
        if case == "no-follow":
            environment_binding["AGENT_RT_FOLLOW"] = "0"
        return tuple(units), environment_binding

    reader.side_effect = loaded
    monkeypatch.setattr(handoff, "_read_loaded", details)
    assert command("--json") == 2
    assert not json.loads(capsys.readouterr().out)["adoption_ready"]
    assert command("--json", "--external-handoff") == (0 if case == "waiting" else 2)
    payload = json.loads(capsys.readouterr().out)
    assert payload["purpose"] == "external-handoff"
    assert payload["adoption_ready"] is (case == "waiting")
    if case == "wrong-root":
        assert "conflicting WORKTREE_MANAGER_ROOT" in payload["legacy_artifacts"][1]["detail"]
    if case == "no-follow":
        assert "runtime override: AGENT_RT_FOLLOW" in payload["legacy_artifacts"][1]["detail"]
    assert tuple(path.read_bytes() for path in paths) == before


@pytest.mark.parametrize("record", ['{"pid":123}', '{"pid":true}', '{"pid":123,"pid":456}'])
def test_lock_evidence_is_independent_of_missing_scheduler_files(
    tmp_path: Path, reader: AsyncMock, monkeypatch: pytest.MonkeyPatch, record: str,
) -> None:
    path = fleet_update_state.lock_path("sweep", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(record, encoding="utf-8")
    monkeypatch.setattr(retirement, "_recorded_pid_alive", lambda pid: pid == 123)
    item = inventory.inventory_legacy_updates(home=tmp_path)[0]
    assert item.blocks_adoption and path.read_text(encoding="utf-8") == record
    if record == '{"pid":123}':
        assert item.in_flight and item.lock_owner_pid == 123 and item.present is False
    else:
        assert not item.inspection_complete and item.in_flight is None


def test_invalid_policy_blocks_readiness_without_suppressing_scheduler_inventory(
    tmp_path: Path, reader: AsyncMock, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "manager/automatic-updates.json"
    path.parent.mkdir()
    path.write_bytes(b"{}")
    assert command("--json") == 2
    result = json.loads(capsys.readouterr().out)
    assert result["ownership"]["state"] == "refused" and not result["adoption_ready"]
    assert reader.await_count == 2 and path.read_bytes() == b"{}"


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_unqualified_platform_never_uses_ambient_scheduler_or_lock_probes(
    tmp_path: Path, reader: AsyncMock, monkeypatch: pytest.MonkeyPatch,
    platform: str, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(inventory, "sys", SimpleNamespace(platform=platform))
    assert command("--json") == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and not result["adoption_ready"]
    assert all(
        item["present"] is None and item["in_flight"] is None
        and not item["inspection_complete"] and item["blocks_adoption"]
        for item in result["legacy_artifacts"]
    )
    reader.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


def test_inventory_rejects_unknown_syntax(reader: AsyncMock) -> None:
    with pytest.raises(SystemExit) as caught:
        command("--inventroy")
    assert caught.value.code == 2
    reader.assert_not_awaited()
