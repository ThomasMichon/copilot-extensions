"""Fixture-only Linux action migration and rendered-command dispatch."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import sys

import pytest

from agent_machines import __main__ as cli
from agent_machines import cli_fleet_update, fleet_update, fleet_update_tasks
from agent_machines import systemd_manager_defaults as defaults
from agent_machines import systemd_manager_reader as reader
from agent_machines.identity import MachineIdentity
from agent_machines.manifest import load_package

if sys.platform != "linux":
    pytest.skip("Linux scheduler migration uses a private D-Bus fixture", allow_module_level=True)

from ._helpers import base_package, write_package
from ._manager_compatibility_helpers import ManagerProtocol, installed_manager
from .test_linux_scheduler_registration import RegistrationBus, install
from .test_linux_scheduler_retirement import no_runner
from .test_systemd_manager_defaults import PROCESS


def test_owned_direct_action_migrates_and_can_be_retired_before_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    old_command = f"{tmp_path}/.local/bin/worktree-manager update --auto"
    with monkeypatch.context() as old:
        old.setattr(fleet_update_tasks, "_linux_exec_start", lambda tier, *, home: old_command)
        bus = RegistrationBus(tmp_path, "fleet", present=True)
    service = bus.directory / bus.names[0]
    outgoing = service.read_bytes()
    unrelated = tmp_path / "unrelated-state"
    unrelated.write_bytes(b"preserved")
    monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
    monkeypatch.setattr(defaults, "read_process_defaults", lambda manager: PROCESS)

    result = install(bus)
    assert result.returncode == 0 and result.changed
    assert service.read_text() == fleet_update_tasks.render_linux_service_unit("sweep", home=tmp_path)
    assert "fleet-update run --tier sweep" in service.read_text()
    assert bus.stop_count == bus.start_count == 1
    assert bus.disconnected and not bus.references

    bus = RegistrationBus(tmp_path, "fleet", present=True, seed_files=False)
    retired = fleet_update_tasks.unregister_systemd_timer(
        "sweep", home=tmp_path, runner=no_runner, resolve_binary=lambda name: None,
    )
    assert retired.returncode == 0 and getattr(retired, "changed")
    assert not service.exists() and bus.disconnected and not bus.references

    bus = RegistrationBus(tmp_path, "fleet", present=False, seed_files=False)
    with monkeypatch.context() as old:
        old.setattr(fleet_update_tasks, "_linux_exec_start", lambda tier, *, home: old_command)
        restored = install(bus)
    assert restored.returncode == 0 and restored.changed
    assert service.read_bytes() == outgoing
    assert unrelated.read_bytes() == b"preserved"
    assert bus.start_count == 1 and bus.disconnected and not bus.references


@pytest.mark.parametrize("state", ["present", "absent"])
def test_rendered_linux_action_resolves_opt_in_and_dispatches_the_compatible_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=True)
    protocol = ManagerProtocol(installation, True, budgeted=True)
    package = load_package(write_package(
        tmp_path / "declaration", "fleet.yaml",
        base_package(resources=[{"type": "fleet-update", "tier": "sweep", "state": state}]),
    ))
    monkeypatch.setattr(
        cli_fleet_update, "_resolve_machine_identity",
        lambda args: MachineIdentity("box-1", "box-1", ("box-1",)),
    )
    monkeypatch.setattr(
        cli_fleet_update, "_collect_all_packages", lambda machine, accepted_machines: [package],
    )
    run_tier = fleet_update.run_tier

    def run(tier: str, *, opted_in: bool) -> fleet_update.RunResult:
        return run_tier(tier, opted_in=opted_in, home=installation.home, runner=protocol)

    monkeypatch.setattr(fleet_update, "run_tier", run)
    unit = fleet_update_tasks.render_linux_service_unit("sweep", home=installation.home)
    command, = (line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart="))
    argv = shlex.split(command)
    assert argv == [
        str(installation.home / ".local/bin/agent-machines"),
        "fleet-update", "run", "--tier", "sweep",
    ]
    assert cli.main([*argv[1:], "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == ("ok" if state == "present" else "noop")
    assert len(protocol.updates) == (1 if state == "present" else 0)
    assert len(protocol.calls) == (4 if state == "present" else 0)
    if protocol.updates:
        assert installation.arguments(protocol.updates[0]) == [
            "update", "--auto", "--automatic-trigger", "legacy-agent-machines",
        ]
