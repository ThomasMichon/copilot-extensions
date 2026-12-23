"""Public external declaration previews and uses the existing serialized policy writer."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from worktree_manager import __main__ as manager
from worktree_manager import agent_plugin_runtime, automatic_updates_autostart
from worktree_manager import automatic_updates_cli as private
from worktree_manager import automatic_updates_enrollment_cli as enrollment
from worktree_manager import automatic_updates_legacy as legacy_inventory
from worktree_manager import automatic_updates_observation_cli as observation
from worktree_manager import automatic_updates_policy as policy
from worktree_manager import automatic_updates_process as worker
from worktree_manager import automatic_updates_scheduled_peer as scheduled
from worktree_manager import footprint_convergence

from test_automatic_updates_legacy import _inventory


def forbidden(*args: object, **kwargs: object) -> NoReturn:
    pytest.fail("unexpected worker, scheduler or subprocess effect")


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in ("AGENT_HOME", "COPILOT_EXTENSIONS_CONTEXT", "WORKTREE_MANAGER_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(private, "_os_account_home", lambda: tmp_path)
    monkeypatch.setattr(enrollment, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(observation, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(automatic_updates_autostart, "register_autostart", forbidden)
    monkeypatch.setattr(worker, "ensure_worker", forbidden)
    monkeypatch.setattr(worker, "probe", forbidden)
    return tmp_path


def arguments(root: Path) -> list[str]:
    return [
        "automatic-updates", "external", "--controller", "example-controller",
        "--provenance", "operator declaration", "--root", str(root), "--json",
    ]


def test_preview_is_read_only_and_names_the_declared_controller(
    account: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = account / ".worktree-manager"
    monkeypatch.setattr(worker, "worker_status", forbidden)
    monkeypatch.setattr(agent_plugin_runtime, "resolve_installed_plugin_command", forbidden)
    assert manager.main(arguments(root)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "planned" and result["policy"]["provenance"] == "default"
    assert result["requested"]["owner"] == "external"
    assert result["requested"]["external_controller"] == "example-controller"
    assert result["requested"]["provenance"] == "user:operator declaration"
    assert not list(account.iterdir())


@pytest.mark.parametrize(
    "case", [
        "legacy", "application", "incomplete-app", "stale-launcher", "stale-slot", "fleet", "downlevel",
        "hold", "legacy-hold",
    ],
)
def test_apply_preserves_admission_and_observes_committed_policy(
    account: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    legacy = account / ".worktree-manager"
    root = legacy
    if case in {"application", "incomplete-app", "stale-launcher", "stale-slot", "legacy-hold"}:
        suite = account / ".copilot-extensions"
        suite.mkdir()
        (suite / "install-footprint").write_text("new\n", encoding="utf-8")
        root = suite / "apps" / "worktree-manager"
    argv = arguments(root) + ["--apply"]
    monkeypatch.setattr(worker, "worker_status", lambda root: {"running": False})
    expected_python = "fixture-machines"
    if case in {"application", "incomplete-app", "stale-launcher", "stale-slot"}:
        app = root.with_name("agent-machines")
        slot = app / "versions" / "1.2.3"
        python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.touch()
        (app / "current-version").write_text(slot.name, encoding="utf-8")
        (slot / "application.json").write_text(json.dumps({
            "name": "agent-machines", "commands": ["agent-machines"],
            "root_environment": "AGENT_MACHINES_HOME", "default_directory": ".agent-machines",
        }), encoding="utf-8")
        if case != "incomplete-app":
            (slot / ".install-complete.json").write_text("{}", encoding="utf-8")
        launcher = account / ".local" / "bin" / "agent-machines"
        launcher.parent.mkdir(parents=True)
        renderers = runpy.run_path(str(
            Path(__file__).resolve().parents[2] / "libs/installer-engine/runtime_application_binstubs.py"
        ))
        monkeypatch.setattr(
            footprint_convergence, "_launcher_renderer", lambda name="global_binstubs": renderers[name],
        )
        launcher_root = account / ".agent-machines" if case == "stale-launcher" else app
        launcher.write_bytes(renderers["global_binstubs"](
            "agent-machines", "AGENT_MACHINES_HOME", ".agent-machines", root=launcher_root,
        )["agent-machines"].encode("utf-8"))
        launcher.chmod(0o700)
        slot_launcher = slot / "agent-machines.sh"
        slot_launcher.write_bytes(renderers["slot_binstubs"](
            "agent-machines", "other_module" if case == "stale-slot" else "agent_machines",
        )["agent-machines.sh"].encode("utf-8"))
        expected_python = str(launcher)
    else:
        monkeypatch.setattr(
            agent_plugin_runtime, "resolve_installed_plugin_command",
            lambda name, **kwargs: ["fixture-machines"],
        )
        monkeypatch.setattr(scheduled, "scheduled_inventory_command", lambda home, selected: selected)
    if case in {"hold", "legacy-hold"}:
        policy.configure(legacy, owner="disabled", provenance="user")
    reply = _inventory()
    reply["ownership"] = {"path": str(root / policy.POLICY_NAME)}
    if case != "downlevel":
        reply["purpose"] = "external-handoff"
    if case == "fleet":
        reply["legacy_artifacts"][0].update(present=True, detail="competing fleet trigger")
    else:
        reply["legacy_artifacts"][1].update(present=True)

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert case not in {"hold", "legacy-hold", "incomplete-app", "stale-launcher", "stale-slot"}
        assert command[0] == expected_python
        assert command[-4:] == ["fleet-update", "inventory", "--json", "--external-handoff"]
        assert not (root / policy.POLICY_NAME).exists()
        for locked in {legacy, root}:
            with pytest.raises(CutoverLockedError):
                with CutoverLock(policy.state_dir(locked) / "update-transaction"):
                    pytest.fail("handoff evidence escaped the shared update transaction")
        return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")

    monkeypatch.setattr(subprocess, "run", run)
    if case not in {"legacy", "application"}:
        assert manager.main(argv) == 1
        reason = json.loads(capsys.readouterr().out)["reason"]
        assert {"fleet": "competing fleet trigger", "downlevel": "did not verify",
                "incomplete-app": "inventory runtime is unavailable",
                "stale-launcher": "scheduled Agent Machines launcher", "stale-slot": "scheduled Agent Machines launcher",
                "hold": "explicit local disable", "legacy-hold": "legacy Manager root"}[case] in reason
        assert policy.load_policy(root).owner == "disabled"
        return
    assert manager.main(argv) == 0
    committed = json.loads(capsys.readouterr().out)["policy"]
    assert manager.main(["automatic-updates", "ownership", "--root", str(root), "--json"]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observation.EXTERNAL_CAPABILITY in observed["capabilities"]
    assert observed["policy"] == committed == {
        "schema": policy.SCHEMA, "version": 1, "owner": "external",
        "external_controller": "example-controller", "provenance": "user:operator declaration",
        "user_disabled": False, "interval_seconds": 3600, "project": None,
    }


def test_revoke_and_explicit_reassignment_preserve_a_disabled_period(
    account: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = account / ".worktree-manager"
    monkeypatch.setattr(worker, "worker_status", lambda root: {"running": False})
    monkeypatch.setattr(legacy_inventory, "require_legacy_retired", lambda *, external_root: None)
    original = arguments(root)
    replacement = [value if value != "example-controller" else "replacement" for value in original]
    disable = ["automatic-updates", "disable", "--root", str(root), "--json"]
    assert manager.main(original + ["--after-disable", "--apply"]) == 1
    assert not (root / policy.POLICY_NAME).exists()
    assert manager.main(original + ["--apply"]) == 0
    assert manager.main(replacement + ["--apply"]) == 1
    assert policy.load_policy(root).external_controller == "example-controller"
    capsys.readouterr()

    assert manager.main(disable) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "planned"
    assert policy.load_policy(root).owner == "external"
    assert manager.main(disable + ["--apply"]) == 0
    retired = policy.load_policy(root)
    assert retired.owner == "disabled" and retired.user_disabled and retired.external_controller is None
    assert manager.main(replacement + ["--apply"]) == 1
    assert policy.load_policy(root) == retired
    assert manager.main(replacement + ["--after-disable", "--apply"]) == 0
    assert policy.load_policy(root).external_controller == "replacement"
    assert not policy.load_policy(root).user_disabled


def test_explicit_reassignment_cannot_clear_a_different_local_hold(
    account: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = account / ".worktree-manager"
    held = policy.configure(root, owner="disabled", provenance="user")
    monkeypatch.setattr(worker, "worker_status", forbidden)
    monkeypatch.setattr(legacy_inventory, "require_legacy_retired", forbidden)
    assert manager.main(arguments(root) + ["--after-disable", "--apply"]) == 1
    assert policy.load_policy(root) == held


def test_legacy_publisher_front_is_usable_only_with_its_no_provision_guard(account: Path) -> None:
    init = (
        Path(__file__).resolve().parents[2] / "plugins/agent-machines/scripts/init.sh"
    ).read_text(encoding="utf-8")
    _, literal = init.split('cat > "$STUB_TMP" << \'STUBEOF\'\n', 1)
    front, _ = literal.split("\nSTUBEOF\n", 1)
    launcher = account / ".local" / "bin" / "agent-machines"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(front.encode("utf-8"))
    launcher.chmod(0o700)
    assert scheduled.scheduled_inventory_command(account, ["unused"]) == [str(launcher)]
    without_guard = front.replace(
        'if [ -n "${AGENT_MACHINES_NO_SELFPROVISION:-}" ]; then', 'if [ -z "" ]; then',
    )
    launcher.write_bytes(without_guard.encode("utf-8"))
    with pytest.raises(policy.PolicyError, match="no recognized ready-only front"):
        scheduled.scheduled_inventory_command(account, ["unused"])
