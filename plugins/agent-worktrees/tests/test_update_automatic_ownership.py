"""A selected engine admits automation even when an older worker drains its request."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import update_driver as driver
from update_driver import automatic_updates, core
from update_driver.authority import UpdateAuthority

from agent_worktrees import config, installation_updates, project_update_controller
from agent_worktrees import reconcile, update_cli, update_runtime
from agent_worktrees import update_driver_cli as boundary


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("owner", ["absent", "manager", "external", "disabled", "invalid"])
def test_real_borrowed_engine_rechecks_policy_without_worker_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automatic: bool, owner: str,
) -> None:
    home, source, root = (tmp_path / name for name in ("home", "engine", "manager"))
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    queue = home / ".copilot-extensions" / "update-driver"
    source.mkdir()
    root.mkdir()
    if owner != "absent":
        policy = automatic_updates.Policy(
            owner="external" if owner == "external" else "manager" if owner == "manager" else "disabled",
            provenance="user",
            project="example" if owner == "manager" else None,
            external_controller="example" if owner == "external" else None,
        )
        (root / automatic_updates.POLICY_NAME).write_text(
            "{" if owner == "invalid" else json.dumps(asdict(policy)), encoding="utf-8",
        )
    request = driver.enqueue(
        driver.RequestSpec(
            "engine", argv=("--auto",) if automatic else (),
            source=str(source), context=(("WORKTREE_MANAGER_ROOT", str(root)),),
            repair=not automatic,
        ),
        runner=driver.TrustedRunner((sys.executable, "-c", "pass"), str(tmp_path)),
        root=queue,
    )
    monkeypatch.setattr(core, "automatic_update_refusal", lambda _spec: None)
    monkeypatch.setattr(config, "install_dir", lambda: source)
    monkeypatch.setattr(driver, "current_authority", lambda **_kwargs: UpdateAuthority())
    launched: list[bool] = []

    def product(_args: argparse.Namespace) -> int:
        launched.append(True)
        return 37

    monkeypatch.setattr(update_cli, "cmd_update", product)

    def execute(transaction: driver.Transaction) -> int:
        with monkeypatch.context() as environment:
            for key, value in transaction.participant_env().items():
                environment.setenv(key, value)
            return boundary.cmd_update_request(argparse.Namespace(auto=automatic))

    assert driver.drain(root=queue, executor=execute) == 0
    result = driver.status(request.id, root=queue)
    refused = automatic and owner != "absent"
    assert result.state == "completed" and result.exit_code == (3 if refused else 37)
    assert launched == ([] if refused else [True])
    assert len(driver.status(root=queue)) == 1


@pytest.mark.parametrize("foreign", ["none", "adapter", "policy", "driver"])
@pytest.mark.parametrize("capable", [False, True])
def test_inventory_capability_requires_the_executing_installed_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign: str, capable: bool,
) -> None:
    prefix = tmp_path / "engine" / "versions" / "1.0"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(config, "install_dir", lambda: tmp_path / "engine")
    for name, module in (
        ("adapter", boundary), ("policy", automatic_updates), ("driver", driver),
        ("controller", project_update_controller),
    ):
        selected = tmp_path / "foreign" if name == foreign else prefix
        monkeypatch.setattr(module, "__file__", str(selected / "site" / f"{name}.py"))
    if not capable:
        monkeypatch.delattr(driver, "QUEUED_AUTOMATIC_OWNERSHIP_CAPABILITY")
    assert boundary.automatic_update_capabilities() == (
        [
            "queued-automatic-ownership/v1",
            "borrowed-engine-automatic-ownership/v1",
        ] if capable and foreign == "none" else []
    )


def test_existing_inventory_projects_the_actual_adapter_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", dict)
    monkeypatch.setattr(reconcile, "discover_core_payload_dirs", list)
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _name: None)
    selected = ["borrowed-engine-automatic-ownership/v1"]
    monkeypatch.setattr(boundary, "automatic_update_capabilities", lambda: selected)
    assert installation_updates.inventory()["automatic_update_capabilities"] == selected
