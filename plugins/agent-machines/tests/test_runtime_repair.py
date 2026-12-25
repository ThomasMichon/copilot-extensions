"""Automatic repairs retain a qualified receiver and never fall back to scripts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_machines import _peer_launch, reconcile, resources, runtime_repair
from agent_machines.manifest import load_package
from agent_procutil.owned_process import OwnedCleanupError

from ._helpers import base_package, write_package


@pytest.fixture
def selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> runtime_repair.EngineSelection:
    payload = tmp_path / ".copilot/installed-plugins/copilot-extensions/agent-example"
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(json.dumps({
        "name": "agent-example", "runtimeScope": "machine",
        "installerReadiness": "installer-readiness.json",
    }), encoding="utf-8")
    (payload / "scripts/install.sh").write_text("exit 99\n", encoding="utf-8")
    selected = runtime_repair.EngineSelection(
        ["retained-engine"], tmp_path / ".agent-worktrees", {"SELECTED": "receiver"},
    )
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selected)
    return selected


def _inventory(selection: runtime_repair.EngineSelection) -> dict[str, Any]:
    return {
        "contract": 1, "execution_source": str(selection.root),
        "automatic_update_capabilities": sorted(runtime_repair.REQUIRED_CAPABILITIES),
        "project_controller_delegation": {
            "schema": runtime_repair.DELEGATION_SCHEMA, "version": 1,
            "isolated_runtime_phase": True,
        },
    }


@pytest.mark.parametrize("defect", [
    "old", "missing-borrowed", "missing-queue", "foreign", "relative", "malformed",
    "duplicate", "boolean-contract", "non-list", "non-string", "oversize", "failed", "nonfinite",
    "no-isolated-phase", "unqualified-phase",
])
def test_unqualified_inventory_never_dispatches(
    tmp_path: Path, selection: runtime_repair.EngineSelection, defect: str,
) -> None:
    data = _inventory(selection)
    if defect == "old":
        data.pop("automatic_update_capabilities")
    elif defect == "missing-borrowed":
        data["automatic_update_capabilities"] = ["queued-automatic-ownership/v1"]
    elif defect == "missing-queue":
        data["automatic_update_capabilities"] = ["borrowed-engine-automatic-ownership/v1"]
    elif defect == "foreign":
        data["execution_source"] = str(tmp_path / "other")
    elif defect == "relative":
        data["execution_source"] = "relative"
    elif defect == "boolean-contract":
        data["contract"] = True
    elif defect == "non-list":
        data["automatic_update_capabilities"] = "queued-automatic-ownership/v1"
    elif defect == "non-string":
        data["automatic_update_capabilities"].append({})
    elif defect == "no-isolated-phase":
        data.pop("project_controller_delegation")
    elif defect == "unqualified-phase":
        data["project_controller_delegation"]["isolated_runtime_phase"] = False
    text = json.dumps(data)
    if defect == "malformed":
        text = "{"
    elif defect == "duplicate":
        text = '{"contract":1,' + text[1:]
    elif defect == "oversize":
        text = " " * (runtime_repair.INVENTORY_LIMIT + 1)
    elif defect == "nonfinite":
        text = '{"future":NaN,' + text[1:]
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        calls.append(argv)
        if argv == ["agent-example", "installer-readiness"]:
            return resources.RunOutcome(1, "", "not ready")
        assert argv == [*selection.prefix, "update", "--inventory", "--json"]
        assert environment == selection.environment
        return resources.RunOutcome(7 if defect == "failed" else 0, text, "")

    result = reconcile.runtime_spot_check_results(
        home=tmp_path, plat="linux", dry_run=False, runner=runner,
    )
    assert len(calls) == 2
    assert result[0].status == "error" and not result[0].changed
    assert "automatic repair refused" in result[0].detail


@pytest.mark.parametrize("outcome", ["failed", "timeout", "postcheck", "dry-run"])
def test_repair_failure_and_unknown_outcome_never_retry(
    tmp_path: Path, selection: runtime_repair.EngineSelection, outcome: str,
) -> None:
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        calls.append(argv)
        if argv == ["agent-example", "installer-readiness"]:
            return resources.RunOutcome(1, "", "not ready")
        assert environment == selection.environment
        if "--inventory" in argv:
            data = _inventory(selection)
            data["future-field"] = True
            data["automatic_update_capabilities"].append("future-capability/v2")
            return resources.RunOutcome(0, json.dumps(data), "")
        assert argv == [
            *selection.prefix, "update", "--phase", "runtimes", "--plugin", "agent-example",
            "--force-runtime", "agent-example", "--auto", "--no-manager",
        ]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        return resources.RunOutcome(3 if outcome == "failed" else 0, "", "receiver result")

    result = reconcile.runtime_spot_check_results(
        home=tmp_path, plat="linux", dry_run=outcome == "dry-run", runner=runner,
    )[0]
    assert result.changed
    if outcome == "dry-run":
        assert len(calls) == 2 and result.dry_run
    else:
        assert result.status == "error"
        assert len(calls) == (4 if outcome == "postcheck" else 3)
    if outcome == "failed":
        assert "exited 3" in result.detail
    elif outcome == "timeout":
        assert "outcome unconfirmed" in result.detail


def test_healthy_readiness_does_not_select_or_query_engine(
    tmp_path: Path, selection: runtime_repair.EngineSelection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        runtime_repair, "select_engine",
        lambda home: pytest.fail("healthy runtime must not select an Engine"),
    )
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        calls.append(argv)
        return resources.RunOutcome(0, "", "")

    result = reconcile.runtime_spot_check_results(
        home=tmp_path, plat="linux", dry_run=False, runner=runner,
    )
    assert result[0].ok and not result[0].changed
    assert calls == [["agent-example", "installer-readiness"]]


def test_legacy_selection_uses_completed_resolver_and_retained_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_RT_ROOT", str(tmp_path / ".agent-machines"))
    monkeypatch.setenv("AGENT_MACHINES_DATA_DIR", "caller-only")
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", "caller-only")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(tmp_path / "manager"))
    root = tmp_path / ".agent-worktrees"
    python = root / "versions/release/bin/python"
    observed: dict[str, Any] = {}

    def resolver(
        selected: Path, *, resolver: Path, environment: dict[str, str], runner: Any,
    ) -> Path:
        observed.update(root=selected, resolver=resolver, environment=environment)
        return python

    def identity(selected: Path, executable: Path, module: str) -> str:
        assert (selected, executable, module) == (root, python, "agent_worktrees")
        return "retained-build"

    def prefix(
        selected: Path, executable: Path, module: str, *, runtime_identity: str,
    ) -> list[str]:
        assert (selected, executable, module, runtime_identity) == (
            root, python, "agent_worktrees", "retained-build",
        )
        return ["retained", str(executable)]

    monkeypatch.setattr(runtime_repair, "deployed_runtime_python", resolver)
    monkeypatch.setattr(_peer_launch, "retained_runtime_identity", identity)
    monkeypatch.setattr(_peer_launch, "retained_runtime_prefix", prefix)
    selected = runtime_repair.select_engine(tmp_path)
    assert selected.root == root
    assert selected.prefix == ["retained", str(python)]
    assert observed["resolver"] == tmp_path / ".agent-machines/bin" / (
        "resolve-runtime.ps1" if os.name == "nt" else "resolve-runtime.sh"
    )
    assert selected.environment["AGENT_HOME"] == str(tmp_path)
    assert selected.environment["WORKTREE_MANAGER_ROOT"] == str(tmp_path / "manager")
    assert "AGENT_MACHINES_DATA_DIR" not in selected.environment
    assert "AGENT_CONFIGURATION_CONTEXT" not in selected.environment


@pytest.mark.parametrize("defect", ["foreign-owner", "cell-owned", "unready"])
def test_legacy_selection_refuses_without_effectful_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_RT_ROOT", str(tmp_path / (
        "foreign" if defect == "foreign-owner" else ".agent-machines"
    )))
    if defect == "cell-owned":
        root = tmp_path / ".agent-worktrees"
        root.mkdir()
        (root / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runtime_repair, "deployed_runtime_python", lambda *args, **kwargs: None)
    with pytest.raises(ValueError):
        runtime_repair.select_engine(tmp_path)


def test_explicit_peer_selection_is_pinned_and_does_not_use_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "cell/plugins/agent-machines"
    monkeypatch.setenv("AGENT_RT_ROOT", str(root))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit-owner")
    monkeypatch.setattr(_peer_launch, "validate_owner", lambda *args: {
        "cellRoot": str(tmp_path / "cell"),
    })
    calls: list[tuple[str, Path, str, str]] = []

    def pinned(owner: str, own: Path, raw: str, peer: str) -> tuple[list[str], Path]:
        calls.append((owner, own, raw, peer))
        return ["pinned-peer"], tmp_path / "immutable/bin/python"

    monkeypatch.setattr(_peer_launch, "pinned_launch_prefix", pinned)
    monkeypatch.setattr(
        runtime_repair, "deployed_runtime_python",
        lambda *args, **kwargs: pytest.fail("explicit selection must not fall back"),
    )
    selected = runtime_repair.select_engine(tmp_path)
    assert selected.prefix == ["pinned-peer"]
    assert selected.root == tmp_path / "cell/plugins/agent-worktrees"
    assert calls == [("agent-machines", root, "explicit-owner", "agent-worktrees")]
    assert selected.environment["COPILOT_EXTENSIONS_CONTEXT"] == "explicit-owner"


def test_default_runner_keeps_selected_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = {"SELECTED": "receiver"}
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs["env"] is environment
        assert kwargs["timeout"] == 10
        assert kwargs["max_stdout_bytes"] == runtime_repair.INVENTORY_LIMIT
        return subprocess.CompletedProcess(argv, 3, "real result", "diagnostic")

    monkeypatch.setattr(runtime_repair, "run_caller_owned", run)
    monkeypatch.setattr(shutil, "which", lambda *args: pytest.fail("no PATH selection"))
    result = reconcile._runtime_command_runner(
        ["retained-engine", "update"], timeout=10, environment=environment,
    )
    assert calls == [["retained-engine", "update"]]
    assert (result.returncode, result.stdout, result.stderr) == (3, "real result", "diagnostic")


def test_refused_repair_preserves_independent_restore_work(
    tmp_path: Path, selection: runtime_repair.EngineSelection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / ".copilot"))
    package = load_package(write_package(
        tmp_path / "repo", "maintenance.yaml", base_package(
            name="example/maintenance", manage={}, resources=[{
                "type": "file", "id": "preserved", "path": "$HOME/preserved.txt",
                "strategy": "enforce", "content": "preserved\n", "maintenance_safe": True,
            }],
        ),
    ))

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        if argv == ["agent-example", "installer-readiness"]:
            return resources.RunOutcome(1, "", "not ready")
        assert argv == [*selection.prefix, "update", "--inventory", "--json"]
        return resources.RunOutcome(0, json.dumps({"contract": 1}), "")

    spot_checks = reconcile.runtime_spot_check_results
    monkeypatch.setattr(
        reconcile, "runtime_spot_check_results",
        lambda **kwargs: spot_checks(**kwargs, runner=runner),
    )
    result = reconcile.restore(
        [package], "box-1", plat="linux", home=tmp_path, dry_run=False, maintenance_safe=True,
    )
    assert not result.ok
    assert any(item.status == "error" for item in result.resource_results)
    assert (tmp_path / "preserved.txt").read_bytes() == b"preserved\n"


@pytest.mark.parametrize("supported", [False, True])
def test_current_and_prior_receiver_process_boundary(
    tmp_path: Path, supported: bool,
) -> None:
    """Exercise JSON, argv and selected environment through the real bounded runner."""
    inventory = {
        "contract": 1, "execution_source": str(tmp_path),
        "automatic_update_capabilities": (
            sorted(runtime_repair.REQUIRED_CAPABILITIES) if supported else []
        ),
        "project_controller_delegation": {
            "schema": runtime_repair.DELEGATION_SCHEMA, "version": 1,
            "isolated_runtime_phase": True,
        },
    }
    script = tmp_path / "receiver.py"
    script.write_text(
        "import argparse, json, os, sys\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('verb', choices=['update'])\n"
        "parser.add_argument('--inventory', action='store_true')\n"
        "parser.add_argument('--json', action='store_true')\n"
        "parser.add_argument('--phase', choices=['runtimes'])\n"
        "parser.add_argument('--plugin')\n"
        "parser.add_argument('--force-runtime')\n"
        "parser.add_argument('--auto', action='store_true')\n"
        "parser.add_argument('--no-manager', action='store_true')\n"
        "args = parser.parse_args()\n"
        "assert os.environ['SELECTED'] == 'receiver'\n"
        f"inventory = json.loads({json.dumps(inventory)!r})\n"
        "if args.inventory:\n"
        "    assert args.json and not args.plugin\n"
        "    print(json.dumps(inventory))\n"
        "else:\n"
        "    assert args.phase == 'runtimes' and args.plugin == args.force_runtime == 'agent-example'\n"
        "    assert args.auto and args.no_manager\n"
        "    print('automatic suite updates belong to the manager owner; nothing ran', file=sys.stderr)\n"
        "    raise SystemExit(3)\n",
        encoding="utf-8",
    )
    selection = runtime_repair.EngineSelection(
        [sys.executable, "-I", str(script)], tmp_path, {"SELECTED": "receiver"},
    )
    if not supported:
        with pytest.raises(ValueError, match="lacks guarded automatic runtime repair"):
            runtime_repair.repair_command(
                selection, "agent-example", runner=reconcile._runtime_command_runner,
            )
        return
    command = runtime_repair.repair_command(
        selection, "agent-example", runner=reconcile._runtime_command_runner,
    )
    result = reconcile._runtime_command_runner(
        command, timeout=10, environment=selection.environment,
    )
    assert result.returncode == 3
    assert "manager owner; nothing ran" in result.stderr


class _RetainedCleanup(OwnedCleanupError):
    def __init__(self, *, settles: bool) -> None:
        super().__init__(None)
        self.settles = settles
        self.attempts = 0

    def retry_cleanup(self, *, deadline: float) -> None:
        self.attempts += 1
        if not self.settles:
            raise RuntimeError("fixture cleanup is unsettled")


@pytest.mark.parametrize("phase", ["check", "selection", "inventory", "repair", "postcheck"])
@pytest.mark.parametrize("settles", [False, True])
def test_cleanup_custody_is_settled_or_propagated_before_further_work(
    tmp_path: Path, selection: runtime_repair.EngineSelection, monkeypatch: pytest.MonkeyPatch,
    phase: str, settles: bool,
) -> None:
    retained = _RetainedCleanup(settles=settles)
    calls: list[str] = []
    checks = 0
    raised = False

    def fail() -> None:
        nonlocal raised
        raised = True
        if phase == "selection":
            raise ValueError("translated resolver error") from retained
        raise retained

    def select(home: Path) -> runtime_repair.EngineSelection:
        if phase == "selection":
            fail()
        return selection

    monkeypatch.setattr(runtime_repair, "select_engine", select)

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        nonlocal checks
        if argv[0] == "agent-example":
            checks += 1
            current = "check" if checks == 1 else "postcheck"
        else:
            current = "inventory" if "--inventory" in argv else "repair"
        if raised:
            assert settles and retained.attempts == 1
        calls.append(current)
        if current == phase and not raised:
            fail()
        if current == "inventory":
            return resources.RunOutcome(0, json.dumps(_inventory(selection)), "")
        return resources.RunOutcome(1 if current == "check" else 0, "", "")

    if settles:
        reconcile.runtime_spot_check_results(
            home=tmp_path, plat="linux", dry_run=False, runner=runner,
        )
    else:
        with pytest.raises(OwnedCleanupError) as caught:
            reconcile.runtime_spot_check_results(
                home=tmp_path, plat="linux", dry_run=False, runner=runner,
            )
        assert caught.value is retained
        assert calls[-1] == ("check" if phase == "selection" else phase)
    assert retained.attempts == 1


@pytest.mark.parametrize("phase", ["inventory", "repair", "postcheck"])
@pytest.mark.parametrize("error", [UnicodeError, RuntimeError])
def test_completed_transport_failures_are_error_results(
    tmp_path: Path, selection: runtime_repair.EngineSelection,
    phase: str, error: type[Exception],
) -> None:
    checks = 0

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome:
        nonlocal checks
        if argv[0] == "agent-example":
            checks += 1
            current = "check" if checks == 1 else "postcheck"
        else:
            current = "inventory" if "--inventory" in argv else "repair"
        if current == phase:
            raise error("fixture transport failed")
        if current == "inventory":
            return resources.RunOutcome(0, json.dumps(_inventory(selection)), "")
        return resources.RunOutcome(1 if current == "check" else 0, "", "")

    result = reconcile.runtime_spot_check_results(
        home=tmp_path, plat="linux", dry_run=False, runner=runner,
    )[0]
    assert result.status == "error" and "fixture transport failed" in result.detail
