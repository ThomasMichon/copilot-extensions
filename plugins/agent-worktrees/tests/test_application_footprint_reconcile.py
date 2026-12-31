"""E9 regression tests: selector=new reconciles apps/<app>, never legacy roots."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import reconcile, update_runtime_plan


def _set_selector(home: Path, value: str) -> None:
    path = home / ".copilot-extensions" / "install-footprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")


def _fake_plugin(tmp_path: Path, name: str, version: str = "0.5.0") -> Path:
    pdir = tmp_path / "plugins" / name
    (pdir / "scripts").mkdir(parents=True)
    (pdir / "plugin.json").write_text(
        f'{{"name": "{name}", "version": "{version}", "runtimeScope": "universal"}}\n',
        encoding="utf-8",
    )
    (pdir / "scripts" / "install.ps1").write_text("# legacy installer\n", encoding="utf-8")
    (pdir / "scripts" / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return pdir


def test_resolve_runtime_installation_returns_application_root_on_new_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    _set_selector(tmp_path, "new")
    pdir = _fake_plugin(tmp_path, "agent-logger")

    resolution = reconcile.resolve_runtime_installation("agent-logger", pdir, home=tmp_path)

    assert resolution.actual_mode == "application"
    assert resolution.desired_mode == "application"
    assert resolution.status == "ready"
    assert resolution.runtime_root == tmp_path / ".copilot-extensions" / "apps" / "agent-logger"


def test_ssh_carriers_stay_on_legacy_footprint_when_selector_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.reconcile_application_footprint import (
        application_footprint_runtime_diagnostic,
        is_application_footprint_managed,
    )

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")
    ssh_dir = _fake_plugin(tmp_path, "agent-ssh")

    assert is_application_footprint_managed("agent-ssh", tmp_path) is False
    assert is_application_footprint_managed("agent-ssh-service", tmp_path) is False
    assert application_footprint_runtime_diagnostic("agent-ssh", {}, tmp_path) is None

    resolution = reconcile.resolve_runtime_installation("agent-ssh", ssh_dir, home=tmp_path)
    assert resolution.actual_mode == "legacy"
    assert resolution.runtime_root == tmp_path / ".agent-ssh"


def test_plan_module_and_engine_block_legacy_installer_when_selector_new_without_app_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    logger_dir = _fake_plugin(tmp_path, "agent-logger")
    aw_dir = _fake_plugin(tmp_path, "agent-worktrees")
    expected_status = "application footprint requires prepared application packet (run worktree-manager update)"

    mod_step = update_runtime_plan.plan_module(
        "agent-logger", logger_dir, "windows", force=True, source=None,
    )
    assert mod_step.argv == ()
    assert mod_step.status == expected_status
    assert mod_step.blocked is True
    assert mod_step.runtime_root == tmp_path / ".copilot-extensions" / "apps" / "agent-logger"

    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: logger_dir if name == "agent-logger" else None)
    reg_step = update_runtime_plan.plan_registered(
        "agent-logger", "windows", force=True, source=None,
    )
    assert reg_step.argv == ()
    assert reg_step.status == expected_status
    assert reg_step.blocked is True
    assert reg_step.runtime_root == tmp_path / ".copilot-extensions" / "apps" / "agent-logger"

    eng_step = update_runtime_plan.plan_engine(
        aw_dir, "windows", force=True, source=None,
    )
    assert eng_step.argv == ()
    assert eng_step.status == expected_status
    assert eng_step.blocked is True
    assert eng_step.runtime_root == tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"

    # Inventory-only planning (check_footprint=False) must still report outdated
    # runtimes as updatable so Manager includes them when preparing the app packet.
    inv_mod = update_runtime_plan.plan_module(
        "agent-logger", logger_dir, "windows", force=True, source=None, check_footprint=False,
    )
    assert inv_mod.blocked is False
    assert inv_mod.argv

    inv_reg = update_runtime_plan.plan_registered(
        "agent-logger", "windows", force=True, source=None, check_footprint=False,
    )
    assert inv_reg.blocked is False
    assert inv_reg.argv

    inv_eng = update_runtime_plan.plan_engine(
        aw_dir, "windows", force=True, source=None, check_footprint=False,
    )
    assert inv_eng.blocked is False
    assert inv_eng.argv


def test_ssh_carriers_excluded_from_new_footprint_portfolio_and_source_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With selector=new, enabled SSH carriers (current or outdated) must not fail check_source_coverage."""
    from agent_worktrees import update_runtime_source

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    ssh_dir = _fake_plugin(tmp_path, "agent-ssh", version="0.4.12-dev1")
    logger_dir = _fake_plugin(tmp_path, "agent-logger", version="0.8.0-dev1")
    # Simulate an already-current legacy SSH runtime on disk too.
    (tmp_path / ".agent-ssh" / "versions" / "0.4.12-dev1").mkdir(parents=True)
    (tmp_path / ".agent-ssh" / "current-version").write_text("0.4.12-dev1\n", encoding="utf-8")

    monkeypatch.setattr(
        reconcile,
        "core_installed_payload_dir",
        lambda name: {"agent-ssh": ssh_dir, "agent-logger": logger_dir}.get(name),
    )

    ssh_reg = update_runtime_plan.plan_registered("agent-ssh", "windows", force=False, source=None)
    ssh_mod = update_runtime_plan.plan_module("agent-ssh", ssh_dir, "windows", force=True, source=None)
    for step in (ssh_reg, ssh_mod):
        assert step.eligible is False
        assert step.blocked is False
        assert step.argv == ()
        assert "protected carrier" in step.status

    app_source = update_runtime_source.PreparedRuntimeSource(
        payload=logger_dir,
        identity=json.dumps({
            "runtime_source": {
                "plugin": "agent-logger",
                "package_version": "0.8.0-dev1",
                "commit": "a" * 40,
                "tree": "b" * 40,
            },
            "runtime_version": "0.8.0-dev1",
        }),
    )
    logger_step = update_runtime_plan.plan_module(
        "agent-logger", logger_dir, "windows", force=True, source=app_source, check_footprint=False,
    )
    assert logger_step.eligible is True
    # Only agent-logger is prepared (SSH was excluded by runtime_source_update);
    # check_source_coverage must accept the portfolio without "missing: agent-ssh".
    update_runtime_source.check_source_coverage(
        {"agent-logger": app_source},
        (ssh_reg, ssh_mod, logger_step),
    )


def test_install_footprint_rejects_malformed_selector_values(tmp_path: Path) -> None:
    from agent_worktrees.reconcile_application_footprint import install_footprint

    assert install_footprint(tmp_path) == "legacy"
    _set_selector(tmp_path, "bogus")
    with pytest.raises(ValueError, match="Unrecognized install-footprint selector"):
        install_footprint(tmp_path)


def test_machines_runtime_accepts_application_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import machines_runtime

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")
    payload = _fake_plugin(tmp_path, "agent-machines")
    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-machines"
    slot = app_root / "versions" / "0.5.0"
    (slot / ".venv" / "Scripts").mkdir(parents=True)
    fake_py = slot / ".venv" / "Scripts" / "python.exe"
    fake_py.write_text("", encoding="utf-8")
    (app_root / "current-version").write_text("0.5.0\n", encoding="utf-8")
    monkeypatch.setattr(machines_runtime, "_payload_root", lambda _p: payload)
    monkeypatch.setattr(
        machines_runtime,
        "selected",
        machines_runtime.selected,
    )
    from agent_worktrees import _peer_launch

    monkeypatch.setattr(_peer_launch, "_peer_python_inprocess", lambda _meta: fake_py)
    prefix, _env, python = machines_runtime.selected()
    assert python == fake_py
    assert prefix[0] == str(fake_py)


def _write_promoted_app_slot(
    home: Path,
    name: str,
    version: str,
    *,
    commit: str = "a" * 40,
    assembly: str = "b" * 64,
    profile: str = "c" * 16,
    complete: bool = True,
    declared_name: str | None = None,
) -> tuple[Path, str, dict[str, object]]:
    import os

    app_root = home / ".copilot-extensions" / "apps" / name
    source_ver = f"{version}+source.{commit}.{assembly[:16]}"
    slot_name = f"{source_ver}.profile.{profile}"
    slot_dir = app_root / "versions" / slot_name
    interp_dir = slot_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    interp_dir.mkdir(parents=True, exist_ok=True)
    (interp_dir / ("python.exe" if os.name == "nt" else "python")).write_bytes(b"fixture")
    runtime_source: dict[str, object] = {
        "schema": "copilot-extensions.runtime-source",
        "version": 1,
        "plugin": name,
        "package_version": version,
        "source_commit": commit,
        "source_tree": "d" * 40,
        "assembly_hash": assembly,
        "runtime_version": source_ver,
    }
    application = {
        "name": declared_name or name,
        "module": f"{name.replace('-', '_')}.__main__:main",
        "commands": [name],
        "root_environment": f"{name.upper().replace('-', '_')}_HOME",
        "construction": {
            "identity": {
                "runtime_version": source_ver,
                "runtime_source": runtime_source,
            },
            "runtime_version": slot_name,
            "payload_hash": "e" * 64,
        },
    }
    (slot_dir / "application.json").write_text(json.dumps(application), encoding="utf-8")
    (slot_dir / "runtime-source.json").write_text(json.dumps(runtime_source), encoding="utf-8")
    if complete:
        (slot_dir / ".install-complete.json").write_text(
            json.dumps({
                "version": slot_name,
                "completed_at": "2026-12-16T00:00:00Z",
                "pid": 0,
                "payload_hash": "e" * 64,
            }),
            encoding="utf-8",
        )
    (app_root / "current-version").write_text(slot_name + "\n", encoding="utf-8")
    return app_root, slot_name, runtime_source


def _copy_versioned_runtime_helpers(payload: Path) -> None:
    import shutil

    src_dir = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for helper in src_dir.glob("versioned_runtime*.py"):
        shutil.copyfile(helper, scripts / helper.name)


def test_reconcile_build_plan_accepts_current_promoted_app_without_deploy_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Up-to-date promoted apps without deploy-manifest.json emit zero diagnostics."""
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    repo = tmp_path / "repo"
    (repo / ".github" / "copilot").mkdir(parents=True)
    (repo / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {f"agent-codespaces@{reconcile.MARKETPLACE}": True}}),
        encoding="utf-8",
    )
    payload = _fake_plugin(tmp_path, "agent-codespaces", version="0.8.41-dev1")
    _copy_versioned_runtime_helpers(payload)
    app_root, _slot, _rs = _write_promoted_app_slot(tmp_path, "agent-codespaces", "0.8.41-dev1")
    assert not (app_root / "deploy-manifest.json").exists()

    monkeypatch.setattr(
        reconcile,
        "core_installed_payload_dir",
        lambda name: payload if name == "agent-codespaces" else None,
    )

    assert reconcile.runtime_deployed_version("agent-codespaces", root=app_root) == "0.8.41-dev1"

    plan = reconcile.build_plan(repo, machine="test", cache={}, save=False)
    assert plan["action"] == "continue"
    assert "diagnostics" not in plan
    assert "updates" not in plan


def test_check_runtime_freshness_supports_promoted_app_slot_and_fails_closed_on_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Freshness checks read canonical app-slot metadata without deploy-manifest.json."""
    from agent_worktrees.reconcile_freshness import check_runtime_freshness

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    payload = _fake_plugin(tmp_path, "agent-codespaces", version="0.8.40-dev1")
    _copy_versioned_runtime_helpers(payload)
    app_root, _slot, runtime_source = _write_promoted_app_slot(
        tmp_path, "agent-codespaces", "0.8.41-dev1",
    )

    # Older payload -> runtime-payload-older (NOT runtime-freshness-unavailable).
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, app_root)
    assert diag is not None
    assert diag["reason"] == "runtime-payload-older"

    # Newer marketplace payload without matching runtime-source.json ->
    # runtime-source-selection-required.
    (payload / "plugin.json").write_text(
        json.dumps({
            "name": "agent-codespaces",
            "version": "0.8.42-dev1",
            "runtimeScope": "universal",
        }),
        encoding="utf-8",
    )
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, app_root)
    assert diag is not None
    assert diag["reason"] == "runtime-source-selection-required"

    # Matching source receipt + kind="source" -> refuses legacy shell installer
    # with application-footprint-managed rather than admitting legacy overwrite.
    (payload / "runtime-source.json").write_text(json.dumps(runtime_source), encoding="utf-8")
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, app_root)
    assert diag is not None
    assert diag["reason"] == "application-footprint-managed"

    # Incomplete slot (no .install-complete.json) -> fails closed.
    bad_home = tmp_path / "bad-incomplete"
    bad_root, _, _ = _write_promoted_app_slot(
        bad_home, "agent-codespaces", "0.8.41-dev1", complete=False,
    )
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, bad_root)
    assert diag is not None
    assert diag["reason"] == "runtime-freshness-unavailable"

    # Mismatched declared plugin name -> fails closed with runtime-freshness-unavailable.
    wrong_home = tmp_path / "bad-name"
    wrong_root, _, _ = _write_promoted_app_slot(
        wrong_home, "agent-codespaces", "0.8.41-dev1", declared_name="agent-logger",
    )
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, wrong_root)
    assert diag is not None
    assert diag["reason"] == "runtime-freshness-unavailable"

    # Legacy root without application.json and without deploy-manifest.json -> still fails closed.
    legacy_root = tmp_path / ".agent-codespaces"
    (legacy_root / "versions" / "0.8.41-dev1").mkdir(parents=True)
    (legacy_root / "current-version").write_text("0.8.41-dev1\n", encoding="utf-8")
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, legacy_root)
    assert diag is not None
    assert diag["reason"] == "runtime-freshness-unavailable"
    assert "no deployment manifest" in diag["message"]


def _write_pluginless_prepared_app_snapshot(
    tmp_path: Path,
    component: str,
    *,
    runtime_scope: str | None = "universal",
    version: str = "0.8.41-dev1",
    scriptless: bool = False,
    extras: tuple[str, ...] = (),
) -> Path:
    """Create a PreparedApplication snapshot with NO plugin.json anywhere."""
    import importlib.util
    import shutil
    import sys

    snapshot = tmp_path / f"snapshot-{component}"
    payload = snapshot / "payloads" / component
    payload.mkdir(parents=True)
    app_dir = snapshot / "applications" / component
    app_dir.mkdir(parents=True)
    helper_dir = (app_dir / "runtime") if scriptless else (payload / "scripts")
    helper_dir.mkdir(parents=True, exist_ok=True)
    # Deliberately NO plugin.json in payload!
    src_dir = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    for hfile in src_dir.glob("versioned_runtime*.py"):
        shutil.copyfile(hfile, helper_dir / hfile.name)
    helper = helper_dir / "install_source.py"
    vrs_spec = importlib.util.spec_from_file_location("_test_vrs", helper_dir / "versioned_runtime_source.py")
    assert vrs_spec is not None and vrs_spec.loader is not None
    vrs_mod = importlib.util.module_from_spec(vrs_spec)
    sys.modules["_test_vrs"] = vrs_mod
    vrs_spec.loader.exec_module(vrs_mod)
    helper.write_text(
        "import json, sys\n"
        "APPLICATION_INSTALL_CONTRACT = {'schema': 'copilot-extensions.prepared-application-install', 'version': 1}\n"
        "if '--native-inputs' in sys.argv:\n"
        "    from pathlib import Path\n"
        "    p = Path(__file__).resolve()\n"
        "    app_json = (p.parents[1] / 'application.json') if p.parent.name == 'runtime' else (p.parents[3] / 'applications' / p.parents[1].name / 'application.json')\n"
        "    c = json.loads(app_json.read_text(encoding='utf-8'))['construction']\n"
        "    print(json.dumps({**c, 'source_descriptor': None}))\n",
        encoding="utf-8",
    )
    (payload / "pyproject.toml").write_text(
        f'[project]\nname = "{component}"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    assembly = vrs_mod.assembly_hash(payload)
    source_ver = vrs_mod.runtime_version(version, "a" * 40, assembly)
    slot_ver = f"{source_ver}.profile.{'d' * 16}"
    runtime_source = {
        "schema": "copilot-extensions.runtime-source",
        "version": 1,
        "plugin": component,
        "package_version": version,
        "source_commit": "a" * 40,
        "source_tree": "b" * 40,
        "assembly_hash": assembly,
        "runtime_version": source_ver,
    }
    (payload / "runtime-source.json").write_text(json.dumps(runtime_source), encoding="utf-8")
    (app_dir / "install.py").write_text("# stub\n", encoding="utf-8")
    declaration: dict[str, object] = {
        "name": component,
        "module": f"{component.replace('-', '_')}.__main__:main",
        "commands": [component],
        "root_environment": f"{component.upper().replace('-', '_')}_HOME",
        "default_directory": f".{component}",
        "setup": [],
        "start": [],
        "construction": {
            "identity": {
                "runtime_source": runtime_source,
                "runtime_version": source_ver,
            },
            "runtime_version": slot_ver,
            "payload_hash": "e" * 64,
            "extras": list(extras),
            "local_packages": [],
        },
    }
    if runtime_scope is not None:
        declaration["runtime_scope"] = runtime_scope
    (app_dir / "application.json").write_text(json.dumps(declaration), encoding="utf-8")
    (snapshot / "profiles").mkdir(parents=True)
    (snapshot / "profiles" / f"{component}.json").write_text(
        json.dumps({"roots": [], "wheels": []}), encoding="utf-8",
    )
    (snapshot / "wheels" / component).mkdir(parents=True)
    (snapshot / "install-source.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.install-source",
            "version": 1,
            "kind": "source",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "main_head": "f" * 40,
            "composition": {"main_seed": "f" * 40, "tree": "1" * 40},
            "projects": {
                component: {
                    "source": runtime_source,
                    "payload": f"payloads/{component}",
                    "profile": f"profiles/{component}.json",
                    "wheel_inputs": f"wheels/{component}",
                    "artifact": f"wheels/{component}",
                    "application": f"applications/{component}",
                },
            },
        }),
        encoding="utf-8",
    )
    return snapshot


def test_prepared_application_plans_without_plugin_json_or_installed_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decoupled prepared applications plan cleanly from application.json without plugin.json."""
    from agent_worktrees import update_runtime_application, update_runtime_source

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    snapshot = _write_pluginless_prepared_app_snapshot(tmp_path, "agent-logger", runtime_scope="universal")
    app = update_runtime_application.PreparedApplication(snapshot, "agent-logger", "null")
    assert app.runtime_scope == "universal"
    source = update_runtime_source.PreparedRuntimeSource(app.payload, app.identity, app)

    # No ~/.copilot/installed-plugins/ entry exists at all.
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _name: None)
    reg_step = update_runtime_plan.plan_registered("agent-logger", "windows", force=True, source=source)
    assert reg_step.blocked is False, reg_step.status
    assert reg_step.eligible is True
    assert reg_step.argv
    assert reg_step.runtime_root == tmp_path / ".copilot-extensions" / "apps" / "agent-logger"

    # Also works in plan_module even if the legacy plugin path does not exist.
    mod_step = update_runtime_plan.plan_module(
        "agent-logger", tmp_path / "nonexistent-plugin", "windows", force=True, source=source,
    )
    assert mod_step.blocked is False, mod_step.status
    assert mod_step.argv

    # Guidance-only local plugin checkout (plugin.json only, no scripts/ runtime helpers) alongside
    # a prepared application on install-footprint=new validates against the application payload.
    guidance_mp = tmp_path / "guidance-only-marketplace"
    (guidance_mp / ".github" / "plugin").mkdir(parents=True)
    (guidance_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "agent-logger", "source": "./plugins/agent-logger"}]}),
        encoding="utf-8",
    )
    (guidance_mp / "plugins" / "agent-logger").mkdir(parents=True)
    (guidance_mp / "plugins" / "agent-logger" / "plugin.json").write_text(
        json.dumps({"name": "agent-logger", "version": "0.1.0", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    guidance_repo = tmp_path / "guidance-repo"
    (guidance_repo / ".github" / "copilot").mkdir(parents=True)
    (guidance_repo / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": {"source": {"source": "directory", "path": str(guidance_mp)}}}}),
        encoding="utf-8",
    )
    guidance_step = update_runtime_plan.plan_registered(
        "agent-logger", "windows", force=True, gate_context=guidance_repo, source=source,
    )
    assert guidance_step.blocked is False, guidance_step.status
    assert guidance_step.eligible is True
    assert guidance_step.argv
    assert guidance_step.payload == app.payload

    # Mixed-version fallback: prepared app without runtime_scope alongside a guidance-only checkout
    # still resolves scope from the checkout while persisting app.payload as the runtime owner.
    mixed_snap = _write_pluginless_prepared_app_snapshot(tmp_path / "mixed-guidance", "agent-logger", runtime_scope=None)
    mixed_app = update_runtime_application.PreparedApplication(mixed_snap, "agent-logger", "null")
    mixed_source = update_runtime_source.PreparedRuntimeSource(mixed_app.payload, mixed_app.identity, mixed_app)
    mixed_step = update_runtime_plan.plan_registered(
        "agent-logger", "windows", force=True, gate_context=guidance_repo, source=mixed_source,
    )
    assert mixed_step.blocked is False, mixed_step.status
    assert mixed_step.eligible is True
    assert mixed_step.payload == mixed_app.payload

    # Machine-gated app declared in application.json still enforces the machine gate
    # AND retains its prepared source so check_source_coverage() does not abort the update.
    gated_snap = _write_pluginless_prepared_app_snapshot(tmp_path, "agent-bridge", runtime_scope="machine-gated")
    gated_app = update_runtime_application.PreparedApplication(gated_snap, "agent-bridge", "null")
    gated_source = update_runtime_source.PreparedRuntimeSource(gated_app.payload, gated_app.identity, gated_app)
    monkeypatch.setattr(update_runtime_plan, "_machine_gate_blocks", lambda name, scope, _ctx: scope == "machine-gated")
    gated_step = update_runtime_plan.plan_registered("agent-bridge", "windows", force=True, source=gated_source)
    assert gated_step.eligible is False
    assert "SKIPPED" in gated_step.status
    assert gated_step.source is gated_source
    gated_mod_step = update_runtime_plan.plan_module(
        "agent-bridge", tmp_path / "missing-bridge", "windows", force=True, source=gated_source,
    )
    assert gated_mod_step.eligible is False
    assert gated_mod_step.source is gated_source
    update_runtime_source.check_source_coverage(
        {"agent-logger": source, "agent-bridge": gated_source},
        (reg_step, gated_step),
    )

    # Multi-repository agent-vault prepared app declaring universal ignores a legacy machine-gated plugin.json.
    vault_snap = _write_pluginless_prepared_app_snapshot(tmp_path, "agent-vault", runtime_scope="universal")
    vault_app = update_runtime_application.PreparedApplication(vault_snap, "agent-vault", "null")
    vault_source = update_runtime_source.PreparedRuntimeSource(vault_app.payload, vault_app.identity, vault_app)
    legacy_vault = tmp_path / "legacy-vault-plugin"
    legacy_vault.mkdir()
    _copy_versioned_runtime_helpers(legacy_vault)
    (legacy_vault / "plugin.json").write_text(
        json.dumps({"name": "agent-vault", "version": "1.0.0", "runtimeScope": "machine-gated"}),
        encoding="utf-8",
    )
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    monkeypatch.setattr(update_runtime_plan, "_vault_inactive", lambda _p, _c, _e: False)
    vault_step = update_runtime_plan.plan_module(
        "agent-vault", legacy_vault, "windows", force=True,
        source=vault_source, repository_contexts=(repo_a, repo_b),
    )
    assert vault_step.blocked is False, vault_step.status
    assert vault_step.eligible is True
    assert vault_step.argv

    # Older snapshot without runtime_scope in application.json still preserves an explicit
    # install-source.json project["runtime_scope"]="machine-gated" over a universal plugin.json.
    compat_snap = _write_pluginless_prepared_app_snapshot(tmp_path / "compat-scope", "agent-bridge", runtime_scope=None)
    compat_manifest = json.loads((compat_snap / "install-source.json").read_text(encoding="utf-8"))
    (compat_snap / compat_manifest["projects"]["agent-bridge"]["payload"] / "plugin.json").write_text(
        json.dumps({"name": "agent-bridge", "version": "1.0.0", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    compat_manifest["projects"]["agent-bridge"]["runtime_scope"] = "machine-gated"
    (compat_snap / "install-source.json").write_text(json.dumps(compat_manifest), encoding="utf-8")
    compat_app = update_runtime_application.PreparedApplication(compat_snap, "agent-bridge", "null")
    assert compat_app.runtime_scope == "machine-gated"
    assert compat_app.resolved_runtime_scope() == "machine-gated"

    # Fail closed if neither application.json nor fallback payload declares a valid runtime_scope.
    missing_snap = _write_pluginless_prepared_app_snapshot(tmp_path / "missing-scope", "agent-logger", runtime_scope=None)
    missing_app = update_runtime_application.PreparedApplication(missing_snap, "agent-logger", "null")
    missing_source = update_runtime_source.PreparedRuntimeSource(missing_app.payload, missing_app.identity, missing_app)
    missing_step = update_runtime_plan.plan_module(
        "agent-logger", tmp_path / "missing-plugin", "windows", force=True, source=missing_source,
    )
    assert missing_step.blocked is True
    assert "runtimeScope" in missing_step.status

    # Decoupled update helpers skip global plugin refresh on selector=new and resolve engine payload.
    assert update_runtime_application.uses_decoupled_applications({"agent-logger": source}) is True
    aw_snap = _write_pluginless_prepared_app_snapshot(tmp_path, "agent-worktrees", runtime_scope="universal")
    aw_app = update_runtime_application.PreparedApplication(aw_snap, "agent-worktrees", "null")
    aw_source = update_runtime_source.PreparedRuntimeSource(aw_app.payload, aw_app.identity, aw_app)
    assert update_runtime_application.fallback_engine_payload(None, {"agent-worktrees": aw_source}) == aw_app.payload

    _set_selector(tmp_path, "legacy")
    assert update_runtime_application.uses_decoupled_applications({"agent-logger": source}) is False


def test_update_cli_decoupled_application_skips_plugin_acquisition_and_marketplace_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end CLI update with selector=new + prepared apps never calls copilot plugin install or marketplace auth."""
    import argparse
    from agent_worktrees import update_acquisition, update_auth_context, update_cli, update_runtime_application

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    aw_snap = _write_pluginless_prepared_app_snapshot(tmp_path, "agent-worktrees", runtime_scope="universal")
    packet = json.dumps({
        "schema": "copilot-extensions.prepared-runtime-sources",
        "version": 2,
        "source": {"commit": "a" * 40, "tree": "b" * 40, "main_seed": "f" * 40},
        "sources": {"agent-worktrees": {"snapshot": str(aw_snap), "profile": None}},
    })
    aw_app = update_runtime_application.PreparedApplication(aw_snap, "agent-worktrees", "null")

    def _fail_acquire(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("global plugin acquisition must not run for decoupled applications")

    monkeypatch.setattr(update_acquisition, "acquire", _fail_acquire)
    monkeypatch.setattr(update_cli, "_core_helper", lambda _name, local: local)
    monkeypatch.setattr(update_cli, "_update_registered_plugins", _fail_acquire)
    monkeypatch.setattr(update_cli, "_registered_plugin_targets", lambda: {})
    monkeypatch.setattr(update_cli, "_find_installed_plugin_dir", lambda: None)

    # 1. --phase payloads is a clean no-op without calling global acquisition.
    payload_args = argparse.Namespace(
        phase="payloads", runtime_sources=packet, plugin=None, target=None,
        recreate_venv=False, no_anchor_sync=True,
    )
    assert update_cli._update_in_plugin_steps(payload_args) == 0

    # 2. Mixed runtime + local-checkout payload-only plugin (agent-roles, runtimeScope="none",
    #    no global installed-plugins copy) with nonstandard pluginRoot + declared source resolves
    #    via load_marketplace()/plugin_dir(), rejects undeclared directories, and passes real
    #    cmd_update(phase=None, no_manager=True, runtime_sources=packet) validation.
    local_mp = tmp_path / "local-marketplace"
    (local_mp / ".github" / "plugin").mkdir(parents=True)
    (local_mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "metadata": {"pluginRoot": "./custom-root"},
            "plugins": [
                {"name": "agent-roles", "source": "./extra/agent-roles"},
                {"name": "agent-worktrees", "source": "./core/agent-worktrees"},
            ],
        }),
        encoding="utf-8",
    )
    roles_dir = local_mp / "custom-root" / "extra" / "agent-roles"
    roles_dir.mkdir(parents=True)
    (roles_dir / "plugin.json").write_text(
        json.dumps({"name": "agent-roles", "version": "0.6.0", "runtimeScope": "none"}),
        encoding="utf-8",
    )
    aw_checkout_dir = local_mp / "custom-root" / "core" / "agent-worktrees"
    aw_checkout_dir.mkdir(parents=True)
    (aw_checkout_dir / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees", "version": "1.47.2", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    # No synthetic scripts/install.{sh,ps1} -- guidance-only checkout must still report updatable on selector=new.
    # Undeclared directory under plugins/ghost must NOT be selected by the catalog fallback.
    (local_mp / "plugins" / "ghost").mkdir(parents=True)
    (local_mp / "plugins" / "ghost" / "plugin.json").write_text(
        json.dumps({"name": "ghost", "version": "0.1.0", "runtimeScope": "none"}),
        encoding="utf-8",
    )
    repo = tmp_path / "consumer-repo"
    (repo / ".github" / "copilot").mkdir(parents=True)
    (repo / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "copilot-extensions": {"source": {"source": "directory", "path": str(local_mp)}},
            },
        }),
        encoding="utf-8",
    )
    from agent_worktrees import installation_updates, update_runtime

    assert update_runtime_plan._local_checkout_plugin_dir("agent-roles", repo) == roles_dir
    assert update_runtime_plan._local_checkout_plugin_dir("ghost", repo) is None

    roles_target = update_runtime._RegisteredPluginTarget(repo, update_runtime._PluginActivation.ACTIVE, (repo,))
    monkeypatch.setattr(update_cli, "_registered_plugin_targets", lambda: {"agent-roles": roles_target})

    # Checkout-only inventory (no promoted override, no installed-plugins) marks agent-worktrees updatable
    # so Manager runtime_source_update._targets() can prepare a source packet without a prebuilt packet.
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _name: None)
    monkeypatch.setattr(reconcile, "discover_core_payload_dirs", lambda: ())
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {"agent-roles": roles_target})
    monkeypatch.setattr(update_runtime, "_invocation_update_context", lambda: repo)
    inv = installation_updates.inventory()
    entries = {row["id"]: row for row in inv["entries"]}
    assert entries["agent-worktrees"]["installed"] is True
    assert entries["agent-worktrees"]["updatable"] is True, entries["agent-worktrees"]
    assert entries["agent-worktrees"]["kind"] == "universal"
    assert entries["agent-roles"]["installed"] is True
    assert entries["agent-roles"]["kind"] == "none"

    from worktree_manager import application_footprints, runtime_source_update

    monkeypatch.setattr(application_footprints, "install_footprint", lambda: "new")
    assert runtime_source_update._targets(inv, ["--no-manager"]) == ["agent-worktrees"]

    # Application-only agent-containers inventory (no plugin payload) populates application_profiles
    # so Manager _application_profiles() succeeds rather than aborting the suite update.
    containers_root, _cslot, _crs = _write_promoted_app_slot(tmp_path, "agent-containers", "0.5.0")
    cdecl_path = containers_root / "versions" / _cslot / "application.json"
    cdecl = json.loads(cdecl_path.read_text(encoding="utf-8"))
    cdecl["runtime_scope"] = "machine-gated"
    cdecl_path.write_text(json.dumps(cdecl), encoding="utf-8")
    containers_target = update_runtime._RegisteredPluginTarget(repo, update_runtime._PluginActivation.ACTIVE, (repo,))
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {"agent-roles": roles_target, "agent-containers": containers_target},
    )
    from agent_worktrees import update_runtime_target

    fake_profile = {
        "schema": "copilot-extensions.runtime-application-profile",
        "version": 1,
        "plugin": "agent-containers",
        "runtime_root": str(containers_root),
        "profile": "base",
        "extras": [],
    }
    monkeypatch.setattr(
        update_runtime_target, "installed_application_profile", lambda *_a, **_kw: fake_profile,
    )
    inv_containers = installation_updates.inventory()
    assert inv_containers["runtime_sources"]["application_profiles"]["agent-containers"] == {"selection": fake_profile}
    assert runtime_source_update._application_profiles(inv_containers, ["agent-worktrees", "agent-containers"]) == {
        "agent-worktrees": None,
        "agent-containers": fake_profile,
    }
    # Installed non-Containers app with a declared runtime-source-target.json provider (e.g. agent-vault)
    # also preserves provider-profile discovery through application_profile().
    vault_root, _vslot, _vrs = _write_promoted_app_slot(tmp_path, "agent-vault", "0.6.0")
    vdecl_path = vault_root / "versions" / _vslot / "application.json"
    vdecl = json.loads(vdecl_path.read_text(encoding="utf-8"))
    vdecl["runtime_scope"] = "universal"
    vdecl_path.write_text(json.dumps(vdecl), encoding="utf-8")
    vault_checkout = local_mp / "custom-root" / "core" / "agent-vault"
    (vault_checkout / "scripts").mkdir(parents=True)
    (vault_checkout / "plugin.json").write_text(
        json.dumps({"name": "agent-vault", "version": "0.6.0", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    (vault_checkout / "runtime-source-target.json").write_text(
        json.dumps({"schema": "copilot-extensions.runtime-source-target-provider", "version": 1, "planner": "scripts/runtime_profile.py"}),
        encoding="utf-8",
    )
    (vault_checkout / "scripts" / "runtime_profile.py").write_text("# stub\n", encoding="utf-8")
    mp_doc = json.loads((local_mp / ".github" / "plugin" / "marketplace.json").read_text(encoding="utf-8"))
    mp_doc["plugins"].append({"name": "agent-vault", "source": "./core/agent-vault"})
    (local_mp / ".github" / "plugin" / "marketplace.json").write_text(json.dumps(mp_doc), encoding="utf-8")
    vault_profile = {
        "schema": "copilot-extensions.runtime-application-profile",
        "version": 1,
        "plugin": "agent-vault",
        "runtime_root": str(vault_root),
        "profile": "federated-relay",
        "extras": ["relay"],
    }
    monkeypatch.setattr(
        update_runtime_target,
        "application_profile",
        lambda name, *_a, **_kw: vault_profile if name == "agent-vault" else None,
    )
    vault_target = update_runtime._RegisteredPluginTarget(repo, update_runtime._PluginActivation.ACTIVE, (repo,))
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {"agent-roles": roles_target, "agent-vault": vault_target},
    )
    inv_vault = installation_updates.inventory()
    assert inv_vault["runtime_sources"]["application_profiles"]["agent-vault"] == {"selection": vault_profile}
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {"agent-roles": roles_target})

    # Real CLI entrypoint cmd_update() with valid phase=None, no_manager=True, runtime_sources=packet
    # passes update_options.validate_auth_flags(), skips plugin acquisition & marketplace auth, and executes.
    seen_plugin_dirs: list[Path] = []
    executed_steps: list[str] = []
    orig_plan = update_runtime_plan.plan_portfolio

    def _capture_plan(pdir: Path, *args: object, **kwargs: object) -> object:
        seen_plugin_dirs.append(pdir)
        return orig_plan(pdir, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(update_runtime_plan, "plan_portfolio", _capture_plan)
    def _fake_engine_installer(_argv: object, pdir: Path, *_a: object, **_kw: object) -> int:
        executed_steps.append(str(pdir))
        return 0

    monkeypatch.setattr(update_cli, "_run_engine_installer", _fake_engine_installer)
    from agent_worktrees import update_integration

    monkeypatch.setattr(update_cli, "_update_modules", lambda *_a, **_kw: True)
    monkeypatch.setattr(update_cli, "_reconcile_registered_runtimes", lambda *_a, **_kw: True)
    monkeypatch.setattr(update_integration, "finish", lambda *_a, **_kw: True)
    monkeypatch.setattr(update_cli, "_prune_stale_pivots_after_update", lambda: None)

    calls: list[str] = []

    class _FakeSession:
        reports: dict[object, object] = {}
        anchor_reports: dict[object, object] = {}
        anchor_failed = False
        unresolved = False

        def prepare(self, *_a: object, **_kw: object) -> None:
            calls.append("marketplace")
            self.unresolved = True

        def prepare_anchors(self) -> None:
            calls.append("anchors")

    import contextlib
    from collections.abc import Iterator

    @contextlib.contextmanager
    def _fake_session() -> Iterator[_FakeSession]:
        yield _FakeSession()

    monkeypatch.setattr(update_auth_context, "session", _fake_session)
    cli_args = argparse.Namespace(
        phase=None, no_manager=True, runtime_sources=packet, plugin=None, target=None,
        recreate_venv=False, force=True, force_runtime=None, skip_modules=None,
        no_anchor_sync=True, no_prune_pivots=True, inventory=False, auth_report=False,
        auth_environment=False, auth_cleanup=False, apply_auth_cleanup=None,
        revert_auth_cleanup=None, request_status=False, recovery_status=False,
        recover_after_restart=False, recover_for_repair=False,
    )
    assert update_cli.cmd_update(cli_args) == 0
    assert seen_plugin_dirs == [aw_app.payload]
    assert executed_steps == [str(aw_app.payload)]
    assert calls == []

    # Direct isolated_engine_step accepts canonical PreparedApplication without legacy scripts/install.{sh,ps1}.
    from agent_worktrees import update_runtime_source

    aw_source = update_runtime_source.PreparedRuntimeSource(aw_app.payload, aw_app.identity, aw_app)
    eng = update_runtime_plan.plan_engine(aw_app.payload, "windows", force=True, source=aw_source)
    iso = installation_updates.isolated_engine_step(eng)
    assert iso.environment.get("AGENT_WORKTREES_TARGETED_UPDATE") == "1"

    # Legacy footprint still requires scripts/command_binding.py during PreparedRuntimeSource.validate().
    _set_selector(tmp_path, "legacy")
    with pytest.raises(ValueError, match="command lifecycle helper"):
        aw_source.validate("agent-worktrees", aw_app.payload, {})
    _set_selector(tmp_path, "new")

    # 3. _auth.run_update skips marketplace auth prep (preventing exit 4 on denied marketplace)
    #    while still preparing anchor auth when anchor sync is enabled.
    calls.clear()
    full_args = argparse.Namespace(
        phase=None, runtime_sources=packet, plugin=None, target=None,
        no_anchor_sync=False,
    )
    assert update_auth_context.run_update(full_args, lambda _a: 0) == 0
    assert calls == ["anchors"]

    # Legacy mode still runs marketplace auth prep.
    _set_selector(tmp_path, "legacy")
    calls.clear()
    assert update_auth_context.run_update(full_args, lambda _a: 0) == 4
    assert calls == ["marketplace"]


def test_installed_application_profile_queries_slot_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """installed_application_profile() invokes the slot venv interpreter and validates responses."""
    import os
    import subprocess
    from agent_worktrees import update_runtime_target

    app_root, slot_name, _rs = _write_promoted_app_slot(tmp_path, "agent-containers", "0.5.0")
    slot_dir = app_root / "versions" / slot_name
    expected_python = slot_dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    seen_argv: list[list[str]] = []

    def _run_ok(profile_name: str, extras: list[str]) -> object:
        payload = json.dumps({
            "schema": "copilot-extensions.runtime-application-profile",
            "version": 1,
            "plugin": "agent-containers",
            "runtime_root": str(app_root),
            "profile": profile_name,
            "extras": extras,
        })

        def _fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            seen_argv.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

        return _fake_run

    monkeypatch.setattr(subprocess, "run", _run_ok("base", []))
    base = update_runtime_target.installed_application_profile("agent-containers", app_root, slot_dir, {})
    assert base is not None and base["profile"] == "base" and base["extras"] == []
    assert seen_argv[-1][0] == str(expected_python)
    assert seen_argv[-1][1:4] == ["-I", "-B", "-c"]
    assert "_runtime_profile.application_profile" in seen_argv[-1][4]
    assert seen_argv[-1][5] == str(app_root)

    monkeypatch.setattr(subprocess, "run", _run_ok("provider-exec", ["provider-exec"]))
    pe = update_runtime_target.installed_application_profile("agent-containers", app_root, slot_dir, {})
    assert pe is not None and pe["profile"] == "provider-exec" and pe["extras"] == ["provider-exec"]

    # Non-zero exit fails closed.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 2, stdout="", stderr="boom"),
    )
    with pytest.raises(ValueError, match="query failed: boom"):
        update_runtime_target.installed_application_profile("agent-containers", app_root, slot_dir, {})

    # Malformed / invalid profile response fails closed.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout='{"bad": true}', stderr=""),
    )
    with pytest.raises(ValueError, match="invalid selection"):
        update_runtime_target.installed_application_profile("agent-containers", app_root, slot_dir, {})

    # Missing slot interpreter fails closed.
    expected_python.unlink()
    with pytest.raises(ValueError, match="profile owner is unavailable"):
        update_runtime_target.installed_application_profile("agent-containers", app_root, slot_dir, {})


def test_prepared_application_without_scripts_uses_bundled_runtime_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decoupled application payloads without scripts/ resolve helpers from applications/<app>/runtime/."""
    from agent_worktrees import update_runtime_application, update_runtime_source

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    snap = _write_pluginless_prepared_app_snapshot(
        tmp_path / "scriptless", "agent-bridge", runtime_scope="universal", scriptless=True,
    )
    manifest = json.loads((snap / "install-source.json").read_text(encoding="utf-8"))
    payload = snap / manifest["projects"]["agent-bridge"]["payload"]
    runtime_dir = snap / manifest["projects"]["agent-bridge"]["application"] / "runtime"
    assert not (payload / "scripts").exists()

    app = update_runtime_application.PreparedApplication(snap, "agent-bridge", "null")
    assert app.helper("install_source.py") == runtime_dir / "install_source.py"
    assert app.helper("versioned_runtime_source.py") == runtime_dir / "versioned_runtime_source.py"
    assert app.helper("versioned_runtime.py", owner=payload) == runtime_dir / "versioned_runtime.py"

    source = update_runtime_source.PreparedRuntimeSource(app.payload, app.identity, app)
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda _name: None)
    step = update_runtime_plan.plan_registered("agent-bridge", "windows", force=True, source=source)
    assert step.blocked is False, step.status
    assert step.eligible is True
    assert str(runtime_dir / "install_source.py") in step.argv

    # Legacy footprint still requires owner/scripts/versioned_runtime_source.py and fails closed.
    _set_selector(tmp_path, "legacy")
    with pytest.raises(ValueError, match="Prepared source validation failed"):
        source.validate("agent-bridge", payload, {})

    # Linked helper file or linked parent directory must fail closed rather than falling through.
    _set_selector(tmp_path, "new")
    linked_file = payload / "scripts" / "install_source.py"
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda p: p == linked_file)
    with pytest.raises(ValueError, match="must not be linked"):
        app.helper("install_source.py")

    linked_dir = runtime_dir
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda p: p == linked_dir)
    with pytest.raises(ValueError, match="must not be linked"):
        app.helper("install_source.py")

    # Linked application ancestor (applications/<app>) must also fail closed.
    linked_app_ancestor = app.application_dir
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda p: p == linked_app_ancestor)
    with pytest.raises(ValueError, match="must not be linked"):
        app.helper("install_source.py")

    # Mixed-layout compatibility: an older payload/scripts/install_source.py omitting provider_roots
    # must check installer_provider_roots.py beside the selected helper, not in applications/<app>/runtime/.
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda _p: False)
    from agent_worktrees import update_runtime_target

    real_application_profile = update_runtime_target.application_profile
    monkeypatch.setattr(update_runtime_target, "application_profile", lambda *_a, **_kw: None)
    mixed_snap = _write_pluginless_prepared_app_snapshot(
        tmp_path / "mixed-layout", "agent-bridge", runtime_scope="universal", scriptless=True,
    )
    mixed_manifest = json.loads((mixed_snap / "install-source.json").read_text(encoding="utf-8"))
    mixed_payload = mixed_snap / mixed_manifest["projects"]["agent-bridge"]["payload"]
    mixed_runtime = mixed_snap / mixed_manifest["projects"]["agent-bridge"]["application"] / "runtime"
    (mixed_runtime / "installer_provider_roots.py").write_text("# newer bundled helper\n", encoding="utf-8")
    mixed_app = update_runtime_application.PreparedApplication(mixed_snap, "agent-bridge", "null")
    legacy_selection = {k: v for k, v in json.loads(mixed_app.selection).items() if k != "provider_roots"}
    (mixed_payload / "scripts").mkdir(parents=True, exist_ok=True)
    (mixed_payload / "scripts" / "install_source.py").write_text(
        "import json\n"
        "APPLICATION_INSTALL_CONTRACT = {'schema': 'copilot-extensions.prepared-application-install', 'version': 1}\n"
        f"print(json.dumps({legacy_selection!r}, sort_keys=True))\n",
        encoding="utf-8",
    )
    assert mixed_app.helper("install_source.py") == mixed_payload / "scripts" / "install_source.py"
    mixed_app.validate(mixed_payload, tmp_path / "mixed-app-root", {})
    # When installer_provider_roots.py sits beside the selected helper, omitting provider_roots still fails.
    sibling_provider = mixed_payload / "scripts" / "installer_provider_roots.py"
    sibling_provider.write_text("# sibling helper\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing=provider_roots"):
        mixed_app.validate(mixed_payload, tmp_path / "mixed-app-root", {})

    # A linked sibling installer_provider_roots.py must be rejected BEFORE subprocess execution.
    import subprocess as _subprocess

    invoked: list[object] = []
    with monkeypatch.context() as scoped:
        scoped.setattr(
            _subprocess,
            "run",
            lambda *args, **kwargs: invoked.append((args, kwargs)),
        )
        scoped.setattr(update_runtime_application, "_is_indirect", lambda p: p == sibling_provider)
        with pytest.raises(ValueError, match="must not be linked"):
            mixed_app.validate(mixed_payload, tmp_path / "mixed-app-root", {})
    assert not invoked

    # Scriptless agent-vault and agent-index prepared apps fall back to the local marketplace payload
    # for activation helpers on selector=new, refuse linked helpers, and refuse scriptless sources on legacy.
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda _p: False)
    monkeypatch.setattr(update_runtime_plan, "_machine_gate_blocks", lambda *_a, **_kw: False)

    # 1. Planner-level agent-vault regression with multiple repository contexts.
    vault_snap = _write_pluginless_prepared_app_snapshot(
        tmp_path / "vault-act", "agent-vault", runtime_scope="universal", scriptless=True,
    )
    vault_app = update_runtime_application.PreparedApplication(vault_snap, "agent-vault", "null")
    vault_source = update_runtime_source.PreparedRuntimeSource(vault_app.payload, vault_app.identity, vault_app)
    vault_fallback = tmp_path / "vault-marketplace" / "plugins" / "agent-vault"
    (vault_fallback / "scripts").mkdir(parents=True)
    vault_calls = tmp_path / "vault-calls.log"
    repo_inactive = tmp_path / "repo-vault-inactive"
    repo_active = tmp_path / "repo-vault-active"
    repo_inactive.mkdir()
    repo_active.mkdir()
    (vault_fallback / "scripts" / "runtime-activation.py").write_text(
        "import argparse, json, pathlib, sys\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--cwd'); p.add_argument('--invocation-cwd')\n"
        "a = p.parse_args()\n"
        f"with open({str(vault_calls)!r}, 'a', encoding='utf-8') as f: f.write(a.cwd + '\\n')\n"
        f"active = pathlib.Path(a.cwd).resolve() == pathlib.Path({str(repo_active)!r}).resolve()\n"
        "state = 'configured' if active else 'configuration-empty'\n"
        "print(json.dumps({'schema': 'copilot-extensions.module-readiness', 'version': 1, "
        "'module': 'agent-vault/runtime', 'state': state}))\n"
        "raise SystemExit(0 if active else 2)\n",
        encoding="utf-8",
    )
    vault_step = update_runtime_plan.plan_module(
        "agent-vault",
        vault_fallback,
        "windows",
        force=True,
        source=vault_source,
        repository_contexts=(repo_inactive, repo_active),
    )
    assert vault_step.blocked is False, vault_step.status
    assert vault_step.eligible is True
    assert vault_step.project_root == repo_active.resolve()
    logged_vault_cwds = [Path(line).resolve() for line in vault_calls.read_text(encoding="utf-8").splitlines()]
    assert logged_vault_cwds == [repo_inactive.resolve(), repo_active.resolve()]

    # Linked activation helper fails closed.
    monkeypatch.setattr(
        update_runtime_application,
        "_is_indirect",
        lambda p: p == vault_fallback / "scripts" / "runtime-activation.py",
    )
    linked_vault_step = update_runtime_plan.plan_module(
        "agent-vault",
        vault_fallback,
        "windows",
        force=True,
        source=vault_source,
        repository_contexts=(repo_inactive, repo_active),
    )
    assert linked_vault_step.blocked is True
    assert "must not be linked" in linked_vault_step.status

    # Legacy footprint refuses the scriptless Vault source rather than using the fallback.
    monkeypatch.setattr(update_runtime_application, "_is_indirect", lambda _p: False)
    _set_selector(tmp_path, "legacy")
    legacy_vault_step = update_runtime_plan.plan_module(
        "agent-vault",
        vault_fallback,
        "windows",
        force=True,
        source=vault_source,
        repository_contexts=(repo_inactive, repo_active),
    )
    assert legacy_vault_step.blocked is True
    _set_selector(tmp_path, "new")

    # 2. Planner-level agent-index regression with multiple repository contexts.
    index_snap = _write_pluginless_prepared_app_snapshot(
        tmp_path / "index-act", "agent-index", runtime_scope="universal", scriptless=True,
    )
    index_app = update_runtime_application.PreparedApplication(index_snap, "agent-index", "null")
    index_source = update_runtime_source.PreparedRuntimeSource(index_app.payload, index_app.identity, index_app)
    index_fallback = tmp_path / "index-marketplace" / "plugins" / "agent-index"
    (index_fallback / "scripts").mkdir(parents=True)
    index_calls = tmp_path / "index-calls.log"
    repo_client = tmp_path / "repo-index-client"
    repo_host = tmp_path / "repo-index-host"
    repo_client.mkdir()
    repo_host.mkdir()
    (index_fallback / "scripts" / "resolve-activation-role.py").write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--repo'); p.add_argument('--machine')\n"
        "a = p.parse_args()\n"
        f"with open({str(index_calls)!r}, 'a', encoding='utf-8') as f: f.write(a.repo + '\\n')\n"
        f"is_host = pathlib.Path(a.repo).resolve() == pathlib.Path({str(repo_host)!r}).resolve()\n"
        "print('host' if is_host else 'client')\n",
        encoding="utf-8",
    )
    index_step = update_runtime_plan.plan_module(
        "agent-index",
        index_fallback,
        "windows",
        force=True,
        source=index_source,
        repository_contexts=(repo_client, repo_host),
    )
    assert index_step.blocked is False, index_step.status
    assert index_step.eligible is True
    assert index_step.project_root == repo_host.resolve()
    assert index_step.environment.get("AGENT_INDEX_REPO") == str(repo_host.resolve())
    logged_index_repos = [Path(line).resolve() for line in index_calls.read_text(encoding="utf-8").splitlines()]
    assert logged_index_repos == [repo_client.resolve(), repo_host.resolve()]

    # Legacy footprint refuses the scriptless Index source rather than using the fallback.
    _set_selector(tmp_path, "legacy")
    legacy_index_step = update_runtime_plan.plan_module(
        "agent-index",
        index_fallback,
        "windows",
        force=True,
        source=index_source,
        repository_contexts=(repo_client, repo_host),
    )
    assert legacy_index_step.blocked is True
    _set_selector(tmp_path, "new")

    # 3. Planner-to-executor regression for scriptless agent-containers with NO incumbent slot,
    # using the REAL application_profile reader (not mocked) and verifying execution revalidation
    # preserves profile_owner and reaches installation with selected extras intact.
    from types import SimpleNamespace as _SimpleNamespace
    from agent_worktrees import update_runtime

    containers_root = tmp_path / ".copilot-extensions" / "apps" / "agent-containers"
    containers_profile = {
        "schema": "copilot-extensions.runtime-application-profile",
        "version": 1,
        "plugin": "agent-containers",
        "runtime_root": str(containers_root),
        "profile": "provider-exec",
        "extras": ["provider-exec"],
    }
    containers_snap = _write_pluginless_prepared_app_snapshot(
        tmp_path / "containers-act",
        "agent-containers",
        runtime_scope="universal",
        scriptless=True,
        extras=("provider-exec",),
    )
    containers_app = update_runtime_application.PreparedApplication(
        containers_snap, "agent-containers", json.dumps(containers_profile, sort_keys=True),
    )
    containers_source = update_runtime_source.PreparedRuntimeSource(
        containers_app.payload, containers_app.identity, containers_app,
    )
    containers_fallback = tmp_path / "containers-marketplace" / "plugins" / "agent-containers"
    (containers_fallback / "scripts").mkdir(parents=True)
    (containers_fallback / "runtime-source-target.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.runtime-source-target-provider",
            "version": 1,
            "planner": "scripts/runtime_profile.py",
        }),
        encoding="utf-8",
    )
    (containers_fallback / "scripts" / "runtime_profile.py").write_text(
        "import json\n"
        f"print(json.dumps({containers_profile!r}, sort_keys=True))\n",
        encoding="utf-8",
    )
    executed_commands: list[list[str]] = []

    def _fake_human_installer(cmd: list[str], **_kwargs: object) -> object:
        executed_commands.append(list(cmd))
        return _SimpleNamespace(status="OK", receipt_complete=True, diagnostics=None)

    with monkeypatch.context() as scoped:
        scoped.setattr(update_runtime_target, "application_profile", real_application_profile)
        scoped.setattr(update_runtime, "_run_human_installer", _fake_human_installer)
        containers_step = update_runtime_plan.plan_module(
            "agent-containers",
            containers_fallback,
            "windows",
            force=True,
            source=containers_source,
        )
        assert containers_step.blocked is False, containers_step.status
        assert containers_step.profile_owner == containers_fallback
        assert json.loads(containers_app.selection)["extras"] == ["provider-exec"]
        exec_status = update_runtime._execute_runtime_installer_step(containers_step)
        assert exec_status == "OK", exec_status
        assert len(executed_commands) == 1
        assert str(containers_app.helper("install_source.py")) in executed_commands[0]
        # Linked profile provider declaration fails closed.
        scoped.setattr(
            update_runtime_application,
            "_is_indirect",
            lambda p: p == containers_fallback / "runtime-source-target.json",
        )
        with pytest.raises(ValueError, match="must not be linked"):
            containers_app.validate(
                containers_app.payload, containers_root, {}, profile_owner=containers_fallback,
            )

    # 4. Containers installed-slot fallback with NEITHER owner NOR profile_owner having a
    # runtime-source-target.json declaration: verifies selected slot reaches reader, changed
    # profiles are refused, and linked or escaping selectors never invoke the reader.
    slot_root = tmp_path / "slot-fallback-root"
    slot_dir = slot_root / "versions" / "0.5.0-test"
    slot_dir.mkdir(parents=True)
    (slot_root / "current-version").write_text("0.5.0-test\n", encoding="utf-8")
    empty_fallback = tmp_path / "empty-containers-marketplace"
    empty_fallback.mkdir()
    slot_profile = {
        "schema": "copilot-extensions.runtime-application-profile",
        "version": 1,
        "plugin": "agent-containers",
        "runtime_root": str(slot_root),
        "profile": "provider-exec",
        "extras": ["provider-exec"],
    }
    slot_app = update_runtime_application.PreparedApplication(
        containers_snap, "agent-containers", json.dumps(slot_profile, sort_keys=True),
    )
    seen_slots: list[Path] = []
    returned_profile: dict[str, object] = dict(slot_profile)

    def _capture_installed_profile(
        _name: str, _root: Path, slot: Path, _env: object,
    ) -> dict[str, object]:
        seen_slots.append(slot)
        return dict(returned_profile)

    with monkeypatch.context() as scoped:
        scoped.setattr(update_runtime_target, "application_profile", real_application_profile)
        scoped.setattr(update_runtime_target, "installed_application_profile", _capture_installed_profile)
        slot_app.validate(slot_app.payload, slot_root, {}, profile_owner=empty_fallback)
        assert seen_slots == [slot_dir]

        # Changed profile returned by installed slot is refused.
        returned_profile = {**slot_profile, "profile": "base", "extras": []}
        with pytest.raises(ValueError, match="Application profile changed after preparation"):
            slot_app.validate(slot_app.payload, slot_root, {}, profile_owner=empty_fallback)

        # Escaping current-version selector never invokes installed_application_profile.
        seen_slots.clear()
        returned_profile = dict(slot_profile)
        (slot_root / "current-version").write_text("../escape\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Containers application profile owner is unavailable"):
            slot_app.validate(slot_app.payload, slot_root, {}, profile_owner=empty_fallback)
        assert not seen_slots

        # Linked current-version, versions dir, or slot dir never invokes installed_application_profile.
        (slot_root / "current-version").write_text("0.5.0-test\n", encoding="utf-8")
        for linked_target in (slot_root / "current-version", slot_root / "versions", slot_dir):
            seen_slots.clear()
            scoped.setattr(update_runtime_application, "_is_indirect", lambda p, t=linked_target: p == t)
            with pytest.raises(ValueError, match="Containers application profile owner is unavailable"):
                slot_app.validate(slot_app.payload, slot_root, {}, profile_owner=empty_fallback)
            assert not seen_slots


def test_corrupt_deploy_manifest_and_tampered_app_slot_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Present invalid deploy-manifest.json, bad markers, or receipt/slot mismatches fail closed."""
    from agent_worktrees.reconcile_freshness import check_runtime_freshness

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    repo = tmp_path / "repo"
    (repo / ".github" / "copilot").mkdir(parents=True)
    (repo / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {f"agent-codespaces@{reconcile.MARKETPLACE}": True}}),
        encoding="utf-8",
    )
    payload = _fake_plugin(tmp_path, "agent-codespaces", version="0.8.41-dev1")
    _copy_versioned_runtime_helpers(payload)
    monkeypatch.setattr(
        reconcile,
        "core_installed_payload_dir",
        lambda name: payload if name == "agent-codespaces" else None,
    )

    # 1. Present corrupt deploy-manifest.json must NOT fall back to app-slot metadata.
    app_root, slot_name, _rs = _write_promoted_app_slot(
        tmp_path, "agent-codespaces", "0.8.41-dev1",
    )
    (app_root / "deploy-manifest.json").write_text("{corrupt json", encoding="utf-8")
    assert reconcile.runtime_deployed_version("agent-codespaces", root=app_root) is None
    plan = reconcile.build_plan(repo, machine="test", cache={}, save=False)
    assert plan["diagnostics"][0]["reason"] == "runtime-freshness-unavailable"
    (app_root / "deploy-manifest.json").unlink()

    # 2. Malformed/wrong-slot/mismatched-hash .install-complete.json must fail closed.
    marker_path = app_root / "versions" / slot_name / ".install-complete.json"
    for bad_marker in (
        {},
        {"version": "0.9.0", "completed_at": "2026-12-16T00:00:00Z", "pid": 0},
        {
            "version": slot_name,
            "completed_at": "2026-12-16T00:00:00Z",
            "pid": 0,
            "payload_hash": "f" * 64,
        },
    ):
        marker_path.write_text(json.dumps(bad_marker), encoding="utf-8")
        assert reconcile.runtime_deployed_version("agent-codespaces", root=app_root) is None
        _snap, diag = check_runtime_freshness("agent-codespaces", payload, app_root)
        assert diag is not None
        assert diag["reason"] == "runtime-freshness-unavailable"

    # 3. Mismatched package_version or source_commit vs construction.runtime_version fails closed.
    for field, bad_value in (("package_version", "0.9.99-dev1"), ("source_commit", "9" * 40)):
        mismatch_home = tmp_path / f"mismatch-{field}"
        m_root, m_slot, m_rs = _write_promoted_app_slot(
            mismatch_home, "agent-codespaces", "0.8.41-dev1",
        )
        m_rs[field] = bad_value
        m_sep = "." if "+" in str(m_rs["package_version"]) else "+"
        m_rs["runtime_version"] = (
            f"{m_rs['package_version']}{m_sep}source."
            f"{m_rs['source_commit']}.{str(m_rs['assembly_hash'])[:16]}"
        )
        slot_dir = m_root / "versions" / m_slot
        app_doc = json.loads((slot_dir / "application.json").read_text(encoding="utf-8"))
        app_doc["construction"]["identity"]["runtime_source"] = m_rs
        app_doc["construction"]["identity"]["runtime_version"] = m_rs["runtime_version"]
        (slot_dir / "application.json").write_text(json.dumps(app_doc), encoding="utf-8")
        (slot_dir / "runtime-source.json").write_text(json.dumps(m_rs), encoding="utf-8")
        assert reconcile.runtime_deployed_version("agent-codespaces", root=m_root) is None
        _snap, diag = check_runtime_freshness("agent-codespaces", payload, m_root)
        assert diag is not None
        assert diag["reason"] == "runtime-freshness-unavailable"

    # 4. Damaged slot missing its .venv Python interpreter must fail closed.
    import os

    damaged_home = tmp_path / "damaged-venv"
    d_root, d_slot, _d_rs = _write_promoted_app_slot(
        damaged_home, "agent-codespaces", "0.8.41-dev1",
    )
    interp = (
        d_root / "versions" / d_slot / ".venv"
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    interp.unlink()
    assert reconcile.runtime_deployed_version("agent-codespaces", root=d_root) is None
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, d_root)
    assert diag is not None
    assert diag["reason"] == "runtime-freshness-unavailable"

    # 5. Hard-linked completion marker must fail closed (st_nlink != 1).
    hl_home = tmp_path / "hardlinked-marker"
    hl_root, hl_slot, _hl_rs = _write_promoted_app_slot(
        hl_home, "agent-codespaces", "0.8.41-dev1",
    )
    os.link(
        hl_root / "versions" / hl_slot / ".install-complete.json",
        hl_home / "marker-hardlink.json",
    )
    assert reconcile.runtime_deployed_version("agent-codespaces", root=hl_root) is None
    _snap, diag = check_runtime_freshness("agent-codespaces", payload, hl_root)
    assert diag is not None
    assert diag["reason"] == "runtime-freshness-unavailable"


def test_plan_pre_launch_never_schedules_legacy_installer_for_promoted_agent_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-launch planning refuses legacy self-update against a promoted app root."""
    from types import SimpleNamespace

    from agent_worktrees import config as cfg, services as svc, update_cli, worktree_identity

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: tmp_path)
    _set_selector(tmp_path, "new")

    repo = tmp_path / "repo"
    repo.mkdir()
    payload = _fake_plugin(tmp_path, "agent-worktrees", version="1.48.8-dev1")
    _copy_versioned_runtime_helpers(payload)
    app_root, _slot, runtime_source = _write_promoted_app_slot(
        tmp_path, "agent-worktrees", "1.48.8-dev1",
    )
    (payload / "runtime-source.json").write_text(json.dumps(runtime_source), encoding="utf-8")
    assert not (app_root / "deploy-manifest.json").exists()

    monkeypatch.setattr(
        reconcile,
        "core_installed_payload_dir",
        lambda name: payload if name == "agent-worktrees" else None,
    )
    monkeypatch.setattr(worktree_identity, "_find_repo_dir", lambda: repo)
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda **_kw: SimpleNamespace(
            default_repo=SimpleNamespace(service_paths=[], bootstrap_services=[]),
        ),
    )
    monkeypatch.setattr(update_cli, "_resolve_environment", lambda _cfg: {})
    monkeypatch.setattr(svc, "discover_services", lambda *_a, **_kw: [])

    plan = update_cli.plan_pre_launch()
    assert plan["action"] == "continue"
    assert "updates" not in plan
    assert plan["diagnostics"][0]["reason"] == "application-footprint-managed"

    # Also when a compat deploy-manifest.json coexists with the promoted app slot.
    (app_root / "deploy-manifest.json").write_text(
        json.dumps({
            "service": "agent-worktrees",
            "version": "1.48.8-dev1",
            "runtime_version": _slot,
            "source": {
                "kind": "source",
                "plugin": "agent-worktrees",
                "version": "1.48.8-dev1",
                "runtime_source": runtime_source,
            },
            "runtime_source": runtime_source,
        }),
        encoding="utf-8",
    )
    plan_with_manifest = update_cli.plan_pre_launch()
    assert plan_with_manifest["action"] == "continue"
    assert "updates" not in plan_with_manifest
    assert plan_with_manifest["diagnostics"][0]["reason"] == "application-footprint-managed"

    # Even if application.json is deleted while deploy-manifest.json coexists,
    # application-root ownership still blocks legacy self-update.
    (app_root / "versions" / _slot / "application.json").unlink()
    plan_missing_app_json = update_cli.plan_pre_launch()
    assert plan_missing_app_json["action"] == "continue"
    assert "updates" not in plan_missing_app_json
    assert plan_missing_app_json["diagnostics"][0]["reason"] == "application-footprint-managed"


def test_update_driver_request_context_uses_app_footprint_manager_root_on_selector_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued controller updates default WORKTREE_MANAGER_ROOT to apps/worktree-manager when selector=new."""
    from update_driver import automatic_updates, core as ud_core, pending_updates

    from agent_worktrees import config as cfg, manager_launch_cli, update_cli, update_driver_cli

    profile_home = tmp_path / "profile"
    agent_home = tmp_path / "agent-state"
    profile_home.mkdir()
    agent_home.mkdir()

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    monkeypatch.setattr(cfg, "_home", lambda: agent_home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile_home))
    monkeypatch.setattr(update_cli, "_invocation_update_context", lambda: None)
    monkeypatch.setattr(
        manager_launch_cli,
        "_control_plane_provider_selection",
        lambda **_kw: (None, ""),
    )

    # Selector lives under Path.home(), not AGENT_HOME.
    _set_selector(profile_home, "new")
    ctx_new = dict(update_driver_cli._request_context(controller=True, cwd=tmp_path))
    expected_app_mgr = (profile_home / ".copilot-extensions" / "apps" / "worktree-manager").resolve()
    assert Path(ctx_new["WORKTREE_MANAGER_ROOT"]).resolve() == expected_app_mgr

    spec = ud_core.RequestSpec(
        backend="engine",
        project="sample-project",
        argv=("update",),
        cwd=str(tmp_path),
        context=(("AGENT_HOME", str(agent_home)),),
        authority="user",
    )
    runner = ud_core.TrustedRunner(
        argv=("python",),
        cwd=str(tmp_path),
    )
    scope = pending_updates._update_scope(spec, runner)
    assert scope is not None
    assert Path(scope[2]).resolve() == expected_app_mgr

    # Worker automatic-maintenance policy consults the same app Manager root on selector=new.
    expected_app_mgr.mkdir(parents=True, exist_ok=True)
    (expected_app_mgr / "config.toml").write_text("[maintenance]\nautomatic = false\n", encoding="utf-8")
    auto_spec = ud_core.RequestSpec(
        backend="engine",
        project="sample-project",
        argv=("update", "--auto"),
        cwd=str(tmp_path),
        context=(("AGENT_HOME", str(agent_home)),),
        authority="standalone",
    )
    refusal = automatic_updates.automatic_update_refusal(auto_spec)
    assert refusal is not None and "maintenance.automatic is false" in refusal

    # If bootstrap wrote selector=new before staging finished (empty current-version or missing slot),
    # both unpinned automatic work and controller automatic work still honor legacy Manager's opt-out.
    (expected_app_mgr / "config.toml").unlink()
    (expected_app_mgr / "current-version").write_text("1.0.0\n", encoding="utf-8")
    legacy_mgr = profile_home / ".worktree-manager"
    legacy_mgr.mkdir(parents=True, exist_ok=True)
    (legacy_mgr / "config.toml").write_text("[maintenance]\nautomatic = false\n", encoding="utf-8")
    assert "WORKTREE_MANAGER_ROOT" not in dict(
        update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
    )
    mid_migration_refusal = automatic_updates.automatic_update_refusal(auto_spec)
    assert mid_migration_refusal is not None and "maintenance.automatic is false" in mid_migration_refusal

    # A malformed completion marker (matching version but missing completed_at/pid) must NOT
    # be treated as ready and must keep legacy Manager's automatic-update opt-out in force.
    slot_dir = expected_app_mgr / "versions" / "1.0.0"
    slot_dir.mkdir(parents=True, exist_ok=True)
    (slot_dir / ".install-complete.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
    assert "WORKTREE_MANAGER_ROOT" not in dict(
        update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
    )
    malformed_marker_refusal = automatic_updates.automatic_update_refusal(auto_spec)
    assert malformed_marker_refusal is not None and "maintenance.automatic is false" in malformed_marker_refusal

    # A valid completion marker WITHOUT a slot Python interpreter must NOT be treated as ready.
    (slot_dir / ".install-complete.json").write_text(
        json.dumps({"version": "1.0.0", "completed_at": "2026-12-16T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    assert "WORKTREE_MANAGER_ROOT" not in dict(
        update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
    )
    no_python_refusal = automatic_updates.automatic_update_refusal(auto_spec)
    assert no_python_refusal is not None and "maintenance.automatic is false" in no_python_refusal

    # Add uv.lock, .venv/pyvenv.cfg, and a .venv Python interpreter (matching runtime_application_binstubs),
    # then verify a hard-linked .install-complete.json is still rejected.
    import os as _os

    (slot_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    py_rel = Path(".venv") / ("Scripts/python.exe" if _os.name == "nt" else "bin/python")
    py_path = slot_dir / py_rel
    py_path.parent.mkdir(parents=True, exist_ok=True)
    (slot_dir / ".venv" / "pyvenv.cfg").write_text("home = /tmp\n", encoding="utf-8")
    py_path.write_bytes(b"fixture")
    if _os.name != "nt":
        py_path.chmod(0o755)

    # Without platform slot launchers, the slot is still NOT ready and keeps legacy opt-out in force.
    assert "WORKTREE_MANAGER_ROOT" not in dict(
        update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
    )
    missing_launcher_refusal = automatic_updates.automatic_update_refusal(auto_spec)
    assert missing_launcher_refusal is not None and "maintenance.automatic is false" in missing_launcher_refusal

    launcher_names = ("worktree-manager.ps1", "worktree-manager.cmd") if _os.name == "nt" else ("worktree-manager.sh",)
    for launcher_name in launcher_names:
        launcher_path = slot_dir / launcher_name
        launcher_path.write_text("#!/bin/sh\n", encoding="utf-8")
        if _os.name != "nt":
            launcher_path.chmod(0o755)

    hardlink = tmp_path / "hardlinked-complete.json"
    _os.link(slot_dir / ".install-complete.json", hardlink)
    try:
        assert "WORKTREE_MANAGER_ROOT" not in dict(
            update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
        )
        hardlink_refusal = automatic_updates.automatic_update_refusal(auto_spec)
        assert hardlink_refusal is not None and "maintenance.automatic is false" in hardlink_refusal
    finally:
        hardlink.unlink()

    # Once app Manager has a valid single-link completed staged slot with an interpreter and
    # platform launchers, profile-following automatic requests stay unpinned (so they always
    # follow live selector switches, rollbacks, and slot-readiness changes) and honor app
    # Manager's policy over a conflicting legacy opt-out; manual/explicit targets still pin.
    (expected_app_mgr / "config.toml").write_text("[maintenance]\nautomatic = true\n", encoding="utf-8")
    ctx_standalone = dict(
        update_driver_cli._request_context(controller=False, cwd=tmp_path, infer_manager_root=True, automatic=True)
    )
    assert "WORKTREE_MANAGER_ROOT" not in ctx_standalone
    ctx_controller_auto = dict(
        update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
    )
    assert "WORKTREE_MANAGER_ROOT" not in ctx_controller_auto
    ctx_standalone_manual = dict(
        update_driver_cli._request_context(controller=False, cwd=tmp_path, infer_manager_root=True, automatic=False)
    )
    assert Path(ctx_standalone_manual["WORKTREE_MANAGER_ROOT"]).resolve() == expected_app_mgr
    profile_auto_spec = ud_core.RequestSpec(
        backend="engine",
        project="sample-project",
        argv=("update", "--auto"),
        cwd=str(tmp_path),
        context=tuple(ctx_standalone.items()),
        authority="standalone",
    )
    assert automatic_updates.automatic_update_refusal(profile_auto_spec) is None

    # If the profile rolls back from selector=new to legacy while that profile-following
    # automatic request is pending, automatic_update_refusal honors the live legacy opt-out.
    _set_selector(profile_home, "legacy")
    rollback_refusal = automatic_updates.automatic_update_refusal(profile_auto_spec)
    assert rollback_refusal is not None and "maintenance.automatic is false" in rollback_refusal

    # By contrast, an explicitly targeted app Manager request is NOT blocked by a legacy opt-out
    # or a malformed selector.
    _set_selector(profile_home, "corrupt-selector")
    explicit_auto_spec = ud_core.RequestSpec(
        backend="engine",
        project="sample-project",
        argv=("update", "--auto"),
        cwd=str(tmp_path),
        context=(("AGENT_HOME", str(agent_home)), ("WORKTREE_MANAGER_ROOT", str(expected_app_mgr))),
        authority="standalone",
    )
    assert automatic_updates.automatic_update_refusal(explicit_auto_spec) is None
    _set_selector(profile_home, "new")

    # Inside an installation cell (COPILOT_EXTENSIONS_CONTEXT set), controller update --auto
    # preserves its legacy Manager binding so legacy maintenance.automatic = false still refuses.
    cell_receipt = tmp_path / "cell" / "plugins" / "agent-worktrees" / "install.json"
    cell_receipt.parent.mkdir(parents=True, exist_ok=True)
    cell_receipt.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(cell_receipt))
    try:
        ctx_cell_auto = dict(
            update_driver_cli._request_context(controller=True, cwd=tmp_path, automatic=True)
        )
        assert Path(ctx_cell_auto["WORKTREE_MANAGER_ROOT"]).resolve() == legacy_mgr.resolve()
        cell_auto_spec = ud_core.RequestSpec(
            backend="engine",
            project="sample-project",
            argv=("update", "--auto"),
            cwd=str(tmp_path),
            context=tuple(ctx_cell_auto.items()),
            authority="standalone",
        )
        cell_refusal = automatic_updates.automatic_update_refusal(cell_auto_spec)
        assert cell_refusal is not None and "maintenance.automatic is false" in cell_refusal
    finally:
        monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # Executor-side refusal for unpinned launch-update --auto --no-update --with-reconcile
    # when selector=new and unready app Manager disables automatic updates while legacy allows them.
    import argparse as _argparse
    from contextlib import nullcontext as _nullcontext
    from types import SimpleNamespace as _SimpleNamespace
    from agent_worktrees import update_driver_json_cli

    py_path.unlink()
    (legacy_mgr / "config.toml").write_text("[maintenance]\nautomatic = true\n", encoding="utf-8")
    (expected_app_mgr / "config.toml").write_text("[maintenance]\nautomatic = false\n", encoding="utf-8")
    install_dir = tmp_path / "engine-install"
    install_dir.mkdir()
    log_path = tmp_path / "launch-auto.log"
    launch_flags = ["automatic", "--auto", "--no-update", "--with-reconcile"]
    launch_spec = ud_core.RequestSpec(
        backend="engine-launch-update",
        project="sample-project",
        argv=tuple(launch_flags),
        cwd=str(tmp_path),
        source=str(install_dir.resolve()),
        context=(("AGENT_HOME", str(agent_home)),),
        authority="standalone",
    )
    fake_request = _SimpleNamespace(id="req-launch-auto", state="running", spec=launch_spec, log_path=log_path)

    class _FakeCustody:
        request_id = "req-launch-auto"
        root = tmp_path

        def __enter__(self) -> _FakeCustody:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def assert_owned(self) -> None:
            pass

        def execution_scope(self) -> object:
            return _nullcontext()

    import update_driver as _driver

    monkeypatch.setattr(_driver, "borrowed_custody", lambda: _FakeCustody())
    monkeypatch.setattr(_driver, "status", lambda *_a, **_kw: fake_request)
    monkeypatch.setattr(cfg, "install_dir", lambda: install_dir)
    called: list[bool] = []

    def _exec(_a: _argparse.Namespace) -> int:
        called.append(True)
        return 0

    rc = update_driver_json_cli._run_request(
        "launch-update",
        launch_flags,
        _argparse.Namespace(),
        _exec,
    )
    assert rc == 3
    assert not called
    published = json.loads(log_path.with_suffix(".result.json").read_text(encoding="utf-8"))
    assert published["ok"] is False
    assert published["reason"] == "automatic-update-refused"
    assert "maintenance.automatic is false" in published["message"]

    # Explicit WORKTREE_MANAGER_ROOT skips selector discovery even if install-footprint is corrupt,
    # and non-policy JSON requests (infer_manager_root=False, e.g. stage-update) never read the selector.
    (profile_home / ".copilot-extensions" / "install-footprint").write_bytes(b"\xff\xfe\x00invalid")
    ctx_stage = dict(update_driver_cli._request_context(controller=False, cwd=tmp_path, infer_manager_root=False))
    assert "WORKTREE_MANAGER_ROOT" not in ctx_stage
    pinned_root = tmp_path / "pinned-manager"
    pinned_spec = ud_core.RequestSpec(
        backend="engine",
        project="sample-project",
        argv=("update",),
        cwd=str(tmp_path),
        context=(
            ("AGENT_HOME", str(agent_home)),
            ("WORKTREE_MANAGER_ROOT", str(pinned_root)),
        ),
        authority="user",
    )
    pinned_scope = pending_updates._update_scope(pinned_spec, runner)
    assert pinned_scope is not None
    assert Path(pinned_scope[2]).resolve() == pinned_root.resolve()

    # Unpinned row with invalid selector yields unknown scope (None) so it never collides with
    # or supersedes a pinned legacy Manager update, while direct submitter rejects fail-closed.
    assert pending_updates._update_scope(spec, runner) is None
    with pytest.raises(ValueError, match="Unrecognized install-footprint selector"):
        update_driver_cli._request_context(controller=True, cwd=tmp_path)

    _set_selector(profile_home, "legacy")
    ctx_legacy = dict(update_driver_cli._request_context(controller=True, cwd=tmp_path))
    assert Path(ctx_legacy["WORKTREE_MANAGER_ROOT"]).resolve() == (profile_home / ".worktree-manager").resolve()




