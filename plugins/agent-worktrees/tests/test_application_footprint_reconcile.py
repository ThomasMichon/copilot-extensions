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
