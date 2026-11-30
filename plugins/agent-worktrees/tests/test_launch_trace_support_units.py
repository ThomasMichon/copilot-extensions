"""Actor-free selected-runtime metadata and mixed-version launch contracts."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, relative: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    assets = _load(
        "launch_trace_assets_fixture",
        "libs/process-telemetry/src/process_telemetry/command_errors_assets.py",
    )
    output = _load("launch_trace_output_fixture", "plugins/agent-worktrees/src/agent_worktrees/output.py")
    package = ModuleType("process_telemetry")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "process_telemetry", package)
    monkeypatch.setitem(sys.modules, "process_telemetry.command_errors_assets", assets)
    return assets, output


def test_native_support_uses_selected_resources_without_staging(
    owners: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assets, output = owners
    native = tmp_path / "process_telemetry/native/command-errors.ps1"
    permissions = tmp_path / "agent_procutil/private_paths.ps1"
    for path in (native, permissions):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# selected resource\n")
    selected = {
        "process_telemetry": tmp_path / "process_telemetry",
        "agent_procutil": tmp_path / "agent_procutil",
    }
    monkeypatch.setattr(assets, "files", selected.__getitem__)
    original: dict[str, Any] = {
        "worktree": {"id": "fixture-worktree"},
        "launch": {"action": "exec", "cmd": ["fixture", "private-argument-canary"]},
    }
    result = output.with_launch_trace_support(original)
    assert result["launch"]["command_trace_support"] == {
        "version": 1, "available": True,
        "powershell": str(native.resolve()), "permissions": str(permissions.resolve()),
    }
    assert "command_trace_support" not in original["launch"]
    assert result["launch"]["cmd"] == original["launch"]["cmd"]
    assert sorted(p for p in tmp_path.rglob("*") if p.is_file()) == sorted((native, permissions))


def test_missing_old_or_zipped_provider_degrades_without_replacing_launch(
    owners: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assets, output = owners
    plan = {"action": "exec", "cmd": ["fixture"], "env": {"FIXTURE": "unchanged"}}
    monkeypatch.setattr(assets, "files", lambda _name: tmp_path / "absent")
    assert output.with_launch_trace_support(plan)["command_trace_support"] == {
        "version": 1, "available": False,
    }
    zipped = tmp_path / "provider.zip"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("native/command-errors.ps1", "# zipped\n")
        archive.writestr("private_paths.ps1", "# zipped\n")
    with zipfile.ZipFile(zipped) as archive:
        monkeypatch.setattr(assets, "files", lambda _name: zipfile.Path(archive))
        assert assets.native_powershell_support() == {"version": 1, "available": False}
    monkeypatch.delattr(assets, "native_powershell_support")
    result = output.with_launch_trace_support(plan)
    assert result == {**plan, "command_trace_support": {"version": 1, "available": False}}
    assert plan == {"action": "exec", "cmd": ["fixture"], "env": {"FIXTURE": "unchanged"}}


def test_real_json_writer_and_interactive_plan_adapter_share_metadata(
    owners: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch,
) -> None:
    assets, output = owners
    support = {"version": 1, "available": False}
    monkeypatch.setattr(assets, "native_powershell_support", lambda: support)
    emitted: list[str] = []
    monkeypatch.setattr(output, "write_real_stdout", emitted.append)
    plan = {"action": "refresh"}
    output._json_output(plan)
    assert emitted == [output.json_output_text({**plan, "command_trace_support": support})]
    source = (ROOT / "plugins/agent-worktrees/src/agent_worktrees/resolve_launch_cli.py").read_text()
    import ast

    tree = ast.parse(source)
    definition, = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_emit_plan"
    ]
    calls: list[dict[str, Any]] = []
    namespace: dict[str, Any] = {
        "output": output, "_core_helper": lambda *_args: calls.append,
    }
    exec(compile(ast.Module(body=[definition], type_ignores=[]), "<plan-adapter>", "exec"), namespace)
    namespace["_emit_plan"](plan)
    assert calls == [{**plan, "command_trace_support": support}]


def test_nonlaunch_output_never_probes_optional_provider(
    owners: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch,
) -> None:
    assets, output = owners

    def forbidden() -> object:
        raise AssertionError("nonlaunch output probed native resources")

    monkeypatch.setattr(assets, "native_powershell_support", forbidden)
    for plan in ({"action": "none"}, {"error": "fixture"}, {"worktree": {"id": "fixture"}}):
        assert output.with_launch_trace_support(plan) is plan
