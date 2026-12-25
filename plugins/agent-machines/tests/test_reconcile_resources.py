"""Reconcile-level tests: resources flow through plan / restore / JSON.

These verify the engine wiring (not the handler internals, which
``test_resources.py`` covers): resolved resources appear in the plan, a restore
applies them between surfaces and modules, ``--only`` selects a resource, and
the JSON payload carries a ``resources`` list.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from agent_machines import reconcile as reconcile_module
from agent_machines import resources as R
from agent_machines import modules, runtime_repair
from agent_machines.manifest import RequirementPackage, load_package
from agent_machines.reconcile import plan, restore, restore_result_to_dict
from agent_machines.surfaces._common import SurfaceResult

from ._helpers import base_package, write_package


def _pkg(tmp_path: Path, name: str, resources: list[dict[str, Any]]) -> RequirementPackage:
    data = base_package(name=name, gate=["box-1"], resources=resources)
    path = write_package(tmp_path / name.replace("/", "_"), "pkg.yaml", data)
    return load_package(path, source_repo=name.split("/")[0])


def test_plan_lists_resolved_resources(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [
        {"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
         "strategy": "ensure-present", "content": "x\n"},
    ])
    p = plan([pkg], "box-1", "windows")
    assert any(r["type"] == "file" and r["id"] == "conf" for r in p.resources)


def test_restore_applies_file_resource(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    pkg = _pkg(tmp_path, "acme/a", [
        {"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
         "strategy": "ensure-present", "content": "created\n"},
    ])
    result = restore([pkg], "box-1", dry_run=False, plat="windows", home=tmp_path)
    assert any(r.type == "file" and r.changed for r in result.resource_results)
    assert (tmp_path / ".psmux.conf").read_text(encoding="utf-8") == "created\n"


def test_restore_dry_run_does_not_apply(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [
        {"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
         "strategy": "enforce", "content": "y\n"},
    ])
    result = restore([pkg], "box-1", dry_run=True, plat="windows", home=tmp_path)
    fr = next(r for r in result.resource_results if r.type == "file")
    assert fr.dry_run and not (tmp_path / ".psmux.conf").exists()


def test_only_selects_resource_and_skips_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A module that would run on box-1; --only a resource id must skip it.
    called = {"module": False}
    monkeypatch.setattr(R, "apply_resources",
                        lambda *a, **k: [_stub_result()])

    def _fake_run_modules(*a: Any, **k: Any) -> list[modules.ModuleResult]:
        called["module"] = True
        return []

    from agent_machines import modules as _modules
    monkeypatch.setattr(_modules, "run_modules", _fake_run_modules)

    pkg = _pkg(tmp_path, "acme/a", [
        {"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
         "strategy": "enforce", "content": "y\n"},
    ])
    restore([pkg], "box-1", dry_run=True, plat="windows", home=tmp_path,
            only=["file:conf"])
    assert called["module"] is False  # module runner skipped for a resource-only --only


def test_restore_json_includes_resources(tmp_path: Path) -> None:
    pkg = _pkg(tmp_path, "acme/a", [
        {"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
         "strategy": "ensure-present", "content": "z\n"},
    ])
    result = restore([pkg], "box-1", dry_run=True, plat="windows", home=tmp_path)
    payload = restore_result_to_dict(result)
    assert "resources" in payload
    assert payload["plan"]["resources"][0]["id"] == "conf"


def test_maintenance_safe_restore_still_applies_manage_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: dict[str, object] = {}

    def fake_apply_surfaces(
        resolved: list[RequirementPackage], *, home: Path | None = None,
        dry_run: bool = True, only: list[str] | None = None,
    ) -> list[SurfaceResult]:
        called["packages"] = [pkg.name for pkg in resolved]
        return [
            SurfaceResult(
                surface="copilot.settings",
                file="settings.json",
                changed=True,
                dry_run=dry_run,
                changes=[{"key": "model", "before": "old", "after": "new"}],
            )
        ]

    monkeypatch.setattr("agent_machines.reconcile.apply_surfaces", fake_apply_surfaces)
    pkg = _pkg(
        tmp_path,
        "acme/a",
        [{"type": "file", "id": "conf", "path": "$HOME/.psmux.conf",
          "strategy": "enforce", "content": "x\n"}],
    )
    result = restore(
        [pkg],
        "box-1",
        dry_run=False,
        plat="windows",
        home=tmp_path,
        maintenance_safe=True,
    )
    assert called["packages"] == ["acme/a"]
    assert result.surface_results[0].surface == "copilot.settings"
    assert result.resource_results[0].status == "skipped"


def test_maintenance_safe_restore_skips_modules_without_optin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unreviewed repo-local commands remain outside blanket maintenance."""
    from agent_machines import modules as _modules

    executed: list[str] = []

    def _fail_if_run(
        pkg: RequirementPackage, module: dict[str, Any], plat: str, dry_run: bool,
    ) -> modules.ModuleResult:
        executed.append(str(module.get("name")))
        raise AssertionError("a module without opt-in must never execute in maintenance")

    monkeypatch.setattr(_modules, "run_module", _fail_if_run)
    data = base_package(
        name="acme/a",
        modules=[
            {
                "name": "uv-feed",
                "windows": {"command": ["pwsh", "-File", "restore.ps1"], "dry_run_args": ["-DryRun"]},
            }
        ],
    )
    path = write_package(tmp_path / "acme_a", "pkg.yaml", data)
    pkg = load_package(path, source_repo="acme")

    result = restore([pkg], "box-1", dry_run=False, plat="windows", home=tmp_path, maintenance_safe=True)
    assert executed == []
    assert len(result.module_results) == 1
    mod = result.module_results[0]
    assert mod.ran is False
    assert mod.ok is True  # a documented skip, not a failure
    assert "not maintenance-safe" in (mod.skipped_reason or "")

    # An explicit --only <module> request still executes normally even under
    # --maintenance-safe (operator-directed, not a blanket unattended sweep).
    monkeypatch.setattr(_modules, "run_module", lambda pkg, module, plat, dry_run: _modules.ModuleResult(
        str(module.get("name")), pkg.source_repo, ran=True, dry_run=dry_run, returncode=0,
    ))
    only_result = restore(
        [pkg], "box-1", dry_run=False, plat="windows", home=tmp_path,
        maintenance_safe=True, only=["uv-feed"],
    )
    assert only_result.module_results[0].ran is True


@pytest.mark.parametrize("maintenance_safe", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_restore_module_maintenance_selection(
    tmp_path: Path, maintenance_safe: bool, dry_run: bool,
) -> None:
    declarations: list[dict[str, Any]] = []
    for name, flag in [("omitted", None), ("disabled", False), ("enabled", True)]:
        module: dict[str, Any] = {
            "name": name,
            "linux": {
                "command": [sys.executable, "-c", "print('executed')"],
                "dry_run_args": ["--preview"],
            },
        }
        if flag is not None:
            module["maintenance_safe"] = flag
        declarations.append(module)
    declarations.append({
        "name": "no-preview", "maintenance_safe": True,
        "linux": {"command": [sys.executable, "-c", "print('executed')"]},
    })
    data = base_package(manage={}, modules=declarations)
    pkg = load_package(write_package(tmp_path / "example", "modules.yaml", data))
    result = restore(
        [pkg], "box-1", plat="linux", home=tmp_path,
        dry_run=dry_run, maintenance_safe=maintenance_safe,
    )
    by_name = {item.name: item for item in result.module_results}
    assert len(by_name) == 4
    assert by_name["enabled"].ran
    assert by_name["omitted"].ran is (not maintenance_safe)
    assert by_name["disabled"].ran is (not maintenance_safe)
    assert by_name["no-preview"].ran is (not dry_run)
    if dry_run:
        assert "dry_run_args" in (by_name["no-preview"].skipped_reason or "")
        assert "--preview" in by_name["enabled"].command
    assert result.ok
    assert all(item.dry_run is dry_run for item in result.module_results)
    assert all(item.stdout_tail.strip() == "executed" for item in by_name.values() if item.ran)


@pytest.mark.parametrize("maintenance_safe", [False, True])
def test_only_module_selection_precedes_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance_safe: bool,
) -> None:
    from agent_machines import modules

    pkg = load_package(write_package(
        tmp_path / "example", "modules.yaml",
        base_package(manage={}, modules=[
            {"name": name, "maintenance_safe": flag,
             "linux": {"command": ["unused"]}}
            for name, flag in [("selected", False), ("unsafe", False), ("safe", True)]
        ]),
    ))
    executed: list[str] = []

    def run(
        pkg: RequirementPackage, module: dict[str, Any], plat: str, dry_run: bool,
    ) -> modules.ModuleResult:
        executed.append(module["name"])
        return modules.ModuleResult(
            module["name"], pkg.source_repo, ran=True, dry_run=dry_run, returncode=0,
        )

    monkeypatch.setattr(modules, "run_module", run)
    result = restore(
        [pkg], "box-1", plat="linux", home=tmp_path, dry_run=False,
        maintenance_safe=maintenance_safe, only=["selected"],
    )
    assert executed == ["selected"]
    assert [item.name for item in result.module_results] == ["selected"]


def test_maintenance_safe_module_failure_propagates_and_continues(tmp_path: Path) -> None:
    pkg = load_package(write_package(
        tmp_path / "example", "modules.yaml",
        base_package(manage={}, modules=[
            {"name": name, "maintenance_safe": True,
             "linux": {"command": [sys.executable, "-c", f"raise SystemExit({code})"]}}
            for name, code in [("a-fails", 3), ("b-continues", 0)]
        ]),
    ))
    result = restore(
        [pkg], "box-1", plat="linux", home=tmp_path,
        dry_run=False, maintenance_safe=True,
    )
    assert not result.ok
    assert [item.returncode for item in result.module_results] == [3, 0]
    assert all(item.ran for item in result.module_results)


def test_maintenance_safe_optin_does_not_bypass_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_machines import modules
    from agent_machines.reconcile import RestoreValidationError

    packages = [
        load_package(write_package(
            tmp_path / name, "modules.yaml",
            base_package(name=f"example/{name}", manage={
                "copilot.settings": {"disposition": "enforce", "values": {"model": name}},
            }, modules=[{
                "name": "probe", "maintenance_safe": True,
                "linux": {"command": ["unused"]},
            }]),
        ))
        for name in ["first", "second"]
    ]
    monkeypatch.setattr(
        modules, "run_module",
        lambda *args: pytest.fail("conflicted restore must not execute opted-in modules"),
    )
    with pytest.raises(RestoreValidationError, match="enforce-conflict"):
        restore(packages, "box-1", plat="linux", home=tmp_path,
                dry_run=False, maintenance_safe=True)


def test_runtime_spot_check_repairs_only_after_failed_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tmp_path / ".copilot" / "installed-plugins" / "copilot-extensions" / "agent-machines"
    (payload / "scripts").mkdir(parents=True)
    (payload / "plugin.json").write_text(
        '{"name":"agent-machines","runtimeScope":"machine-gated","installerReadiness":"installer-readiness.json"}',
        encoding="utf-8",
    )
    (payload / "scripts" / "init.ps1").write_text("# noop\n", encoding="utf-8")
    environment = {"AGENT_HOME": str(tmp_path)}
    selection = runtime_repair.EngineSelection(["retained-engine"], tmp_path / "engine", environment)
    monkeypatch.setattr(runtime_repair, "select_engine", lambda home: selection)
    state = {"healthy": False}
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    ) -> R.RunOutcome:
        calls.append(list(argv))
        if argv == ["agent-machines", "installer-readiness"]:
            assert environment is None
            return R.RunOutcome(0, "", "") if state["healthy"] else R.RunOutcome(1, "", "broken")
        assert environment == selection.environment
        if argv == ["retained-engine", "update", "--inventory", "--json"]:
            return R.RunOutcome(0, json.dumps({
                "contract": 1, "execution_source": str(selection.root),
                "automatic_update_capabilities": sorted(runtime_repair.REQUIRED_CAPABILITIES),
                "project_controller_delegation": {
                    "schema": runtime_repair.DELEGATION_SCHEMA, "version": 1,
                    "isolated_runtime_phase": True,
                },
            }), "")
        if argv == [
            "retained-engine", "update", "--phase", "runtimes", "--plugin", "agent-machines",
            "--force-runtime", "agent-machines", "--auto", "--no-manager",
        ]:
            state["healthy"] = True
            return R.RunOutcome(0, "", "")
        raise AssertionError(argv)

    repaired = reconcile_module.runtime_spot_check_results(
        home=tmp_path, plat="windows", dry_run=False, runner=runner
    )
    assert repaired[0].status == "changed"
    assert repaired[0].action == "repair"
    assert calls == [
        ["agent-machines", "installer-readiness"],
        ["retained-engine", "update", "--inventory", "--json"],
        ["retained-engine", "update", "--phase", "runtimes", "--plugin", "agent-machines",
         "--force-runtime", "agent-machines", "--auto", "--no-manager"],
        ["agent-machines", "installer-readiness"],
    ]

    calls.clear()
    already_healthy = reconcile_module.runtime_spot_check_results(
        home=tmp_path, plat="windows", dry_run=False, runner=runner
    )
    assert already_healthy[0].status == "ok"
    assert already_healthy[0].action == "none"
    assert calls == [["agent-machines", "installer-readiness"]]


def _stub_result() -> R.ResourceResult:
    return R.ResourceResult("file", "conf", changed=False, dry_run=True, action="none")


def test_runtime_command_runner_resolves_pathext_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: `_runtime_command_runner`'s default (non-test-injected)
    subprocess call must resolve a bare plugin binstub name (a `.cmd` shim on
    Windows) the same way self_update.default_command_runner does, or the
    runtime spot-check silently fails with WinError 2 on every real Windows
    machine despite the binstub genuinely being on PATH."""
    captured: dict[str, list[str]] = {}

    def fake_which(name: str) -> str | None:
        return f"C:\\Users\\owner_user\\.local\\bin\\{name}.cmd" if name == "agent-machines" else None

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)
    reconcile_module._runtime_command_runner(["agent-machines", "installer-readiness"], timeout=60)
    assert captured["argv"][0] == "C:\\Users\\owner_user\\.local\\bin\\agent-machines.cmd"
