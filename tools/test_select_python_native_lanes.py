"""Unit tests for tools/select_python_native_lanes.py."""

from __future__ import annotations

from pathlib import Path

import yaml

import select_python_native_lanes as lanes

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "python-selection-native.yml"


def test_single_plugin_change_selects_only_its_subsystem() -> None:
    result = lanes.classify_paths(["plugins/agent-ssh/scripts/install.sh"])
    assert result["all"] is False
    assert result["ssh"] is True
    assert all(
        result[name] is False for name in lanes.SUBSYSTEMS if name != "ssh"
    )


def test_payload_plugin_test_selects_only_its_subsystem() -> None:
    result = lanes.classify_paths(
        ["libs/payload-invocation/tests/test_machines_ready_source.py"]
    )
    assert result["all"] is False
    assert result["machines"] is True
    assert sum(1 for name in lanes.SUBSYSTEMS if result[name]) == 1


def test_dispatch_change_also_selects_command_bootstrap() -> None:
    result = lanes.classify_paths(["plugins/agent-dispatch/scripts/install.ps1"])
    assert result["all"] is False
    assert result["dispatch"] is True
    assert result["command_bootstrap"] is True
    assert result["ssh"] is False


def test_shared_or_unknown_path_fails_closed_to_all() -> None:
    for path in (
        "libs/installer-engine/bootstrap-uv.ps1",
        "libs/agent-procutil/src/agent_procutil/daemon_instances.ps1",
        "libs/payload-invocation/generate.py",
        ".github/workflows/python-selection-native.yml",
        "tools/installer_engine_ref.py",
        "README.md",
    ):
        result = lanes.classify_paths([path])
        assert result["all"] is True
        assert all(result[name] is True for name in lanes.SUBSYSTEMS)


def test_empty_diff_fails_closed_to_all() -> None:
    result = lanes.classify_paths([])
    assert result["all"] is True
    assert all(result[name] is True for name in lanes.SUBSYSTEMS)


def test_every_workflow_trigger_path_selects_at_least_one_subsystem() -> None:
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = raw.get("on", raw.get(True))
    paths = on["pull_request"]["paths"]
    assert paths
    for trigger_path in paths:
        sample = trigger_path.replace("*.py", "sample.py").replace("**", "sample.py")
        result = lanes.classify_paths([sample])
        assert result["all"] or any(result[name] for name in lanes.SUBSYSTEMS), trigger_path
