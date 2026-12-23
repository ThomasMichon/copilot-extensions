"""Core status, doctor --json, and runtime smoke agreement on direct app footprints."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from _installation_context_fixtures import patch_profile
from worktree_manager import __main__ as wm
from worktree_manager import (
    agent_plugin_runtime,
    core_install,
    daemon_health,
    doctor_cli,
    footprint_follow,
    source_config,
)
from worktree_manager.model import Coverage


def _load_smoke_probes() -> ModuleType:
    repo_root = Path(__file__).resolve().parents[2]
    tools_dir = repo_root / "tools"
    probes_path = tools_dir / "_runtime_smoke_test_probes.py"
    sys.path.insert(0, str(tools_dir))
    try:
        spec = importlib.util.spec_from_file_location("_wm_test_smoke_probes", probes_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if str(tools_dir) in sys.path:
            sys.path.remove(str(tools_dir))


def _write_slot(
    root: Path,
    version: str = "1.51.24-dev1",
    *,
    nested_venv: bool = True,
    with_application_json: bool = True,
    application_payload: dict[str, object] | None = None,
    with_deploy_manifest: bool = False,
    deploy_manifest_payload: dict[str, object] | None = None,
    with_complete_marker: bool = True,
    with_interpreter: bool = True,
) -> Path:
    slot = root / "versions" / version
    slot.mkdir(parents=True, exist_ok=True)
    if with_interpreter:
        env_root = slot / ".venv" if nested_venv else slot
        python = env_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("", encoding="utf-8")
    if with_complete_marker:
        (slot / ".install-complete.json").write_text(
            json.dumps({"version": version, "completed_at": "2026-12-23T00:00:00Z", "pid": 1}),
            encoding="utf-8",
        )
    if with_application_json:
        payload = application_payload if application_payload is not None else {
            "name": "agent-worktrees",
            "commands": ["agent-worktrees"],
            "root_environment": "AGENT_WORKTREES_ROOT",
            "construction": {"runtime_version": version},
        }
        (slot / "application.json").write_text(json.dumps(payload), encoding="utf-8")
    if with_deploy_manifest:
        manifest = deploy_manifest_payload if deploy_manifest_payload is not None else {
            "service": "agent-worktrees",
            "source": {"plugin": "agent-worktrees"},
        }
        (root / "deploy-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    return slot


def _setup_home(monkeypatch: pytest.MonkeyPatch, home: Path, *, footprint: str = "new") -> Path:
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    patch_profile(monkeypatch, agent_plugin_runtime, home)
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True, exist_ok=True)
    (suite / "install-footprint").write_text(f"{footprint}\n", encoding="utf-8")
    return suite


def _patch_doctor_non_core(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_cli,
        "detect_baseline",
        lambda: [
            SimpleNamespace(
                name="git",
                present=True,
                satisfied=True,
                optional=False,
                version="2.45.0",
                min_required="2.30.0",
                path="/usr/bin/git",
                notes=None,
            )
        ],
    )
    monkeypatch.setattr(
        doctor_cli,
        "self_status",
        lambda: SimpleNamespace(
            installed_version="0.20.1",
            binstub="/tmp/bin/worktree-manager",
            root="/tmp/apps/worktree-manager",
        ),
    )
    monkeypatch.setattr(
        doctor_cli,
        "coverage",
        lambda: Coverage(source_kind="checkout", uncovered=(), phantom=(), published_prereq_gaps=()),
    )
    monkeypatch.setattr(doctor_cli, "mis_registered_repos", lambda: [])
    monkeypatch.setattr(source_config, "configured_source", lambda: ("", ""))
    monkeypatch.setattr(source_config, "resolved_repo", lambda: "repo")
    monkeypatch.setattr(source_config, "resolved_ref", lambda: "dev")
    monkeypatch.setattr(
        daemon_health,
        "doctor_report",
        lambda *, apply: {"mode": "apply" if apply else "report", "findings": []},
    )


def test_clean_new_footprint_bootstrap_doctor_and_smoke_gate_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    suite = _setup_home(monkeypatch, tmp_path, footprint="new")
    app = suite / "apps" / "agent-worktrees"
    _write_slot(app, with_application_json=True, with_deploy_manifest=False)
    # Confirm clean bootstrap conditions: no migration receipt, no legacy dir, no deploy-manifest.
    assert not (suite / "footprint-migration").exists()
    assert not (tmp_path / ".agent-worktrees").exists()
    assert not (app / "deploy-manifest.json").exists()

    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    stub = local_bin / ("agent-worktrees.cmd" if os.name == "nt" else "agent-worktrees")
    stub.write_text("# stub\n", encoding="utf-8")

    st = core_install.core_status(home=tmp_path)
    assert st.installed is True
    assert st.state == "installed"
    assert st.runtime_present is True
    assert st.venv_present is True
    assert st.runtime_dir == str(app)
    assert st.binstub == str(stub)

    _patch_doctor_non_core(monkeypatch)
    assert wm.main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["core"]["installed"] is True
    assert payload["core"]["state"] == "installed"
    assert payload["core"]["runtime_dir"] == str(app)

    probes = _load_smoke_probes()
    assert probes.validate_doctor_report(payload) == []


def test_new_footprint_with_deploy_manifest_only_still_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = _setup_home(monkeypatch, tmp_path, footprint="new")
    app = suite / "apps" / "agent-worktrees"
    _write_slot(app, nested_venv=False, with_application_json=False, with_deploy_manifest=True)

    st = core_install.core_status(home=tmp_path)
    assert st.installed is True
    assert st.state == "installed"
    assert st.runtime_dir == str(app)


@pytest.mark.parametrize(
    ("slot_version", "with_manifest", "expected_installed"),
    [
        ("1.51.24-dev1.repair." + "a" * 32, False, True),
        ("1.51.24-dev1+repair." + "0123456789abcdef" * 2, True, True),
        ("1.51.24-dev1.repair.short", False, False),
        ("1.51.24-dev1.repair." + "A" * 32, False, False),
        ("1.51.25-dev1.repair." + "a" * 32, False, False),
    ],
)
def test_new_footprint_repair_suffixed_slot_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slot_version: str,
    with_manifest: bool,
    expected_installed: bool,
) -> None:
    suite = _setup_home(monkeypatch, tmp_path, footprint="new")
    app = suite / "apps" / "agent-worktrees"
    _write_slot(
        app,
        version=slot_version,
        with_application_json=True,
        application_payload={
            "name": "agent-worktrees",
            "commands": ["agent-worktrees"],
            "root_environment": "AGENT_WORKTREES_ROOT",
            "construction": {"runtime_version": "1.51.24-dev1"},
        },
        with_deploy_manifest=with_manifest,
    )

    st = core_install.core_status(home=tmp_path)
    assert st.installed is expected_installed
    assert st.state == ("installed" if expected_installed else "partial")
    assert st.runtime_dir == str(app)


@pytest.mark.parametrize(
    ("case", "expected_state"),
    [
        ("missing-app", "absent"),
        ("missing-interpreter", "partial"),
        ("missing-complete-marker", "partial"),
        ("unowned-slot", "partial"),
        ("wrong-app-name", "partial"),
        ("mismatched-runtime-version", "partial"),
        ("wrong-deploy-manifest", "partial"),
        ("invalid-selector", "partial"),
        ("foreign-context", "partial"),
        ("recovery-hold", "partial"),
        ("marketplaces-present", "partial"),
        ("indirect-versions", "partial"),
    ],
)
def test_new_footprint_doctor_fails_closed_without_legacy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    expected_state: str,
) -> None:
    suite = _setup_home(
        monkeypatch, tmp_path, footprint="invalid" if case == "invalid-selector" else "new",
    )
    # Plant a healthy legacy root to prove fail-closed cases never degrade to legacy.
    legacy = tmp_path / ".agent-worktrees"
    _write_slot(legacy, nested_venv=False, with_application_json=False, with_deploy_manifest=True)

    app = suite / "apps" / "agent-worktrees"
    if case == "missing-interpreter":
        _write_slot(app, with_interpreter=False)
    elif case == "missing-complete-marker":
        _write_slot(app, with_complete_marker=False)
    elif case == "unowned-slot":
        _write_slot(app, with_application_json=False, with_deploy_manifest=False)
    elif case == "wrong-app-name":
        _write_slot(app, application_payload={"name": "other-app", "commands": ["other-app"]})
    elif case == "mismatched-runtime-version":
        _write_slot(
            app,
            version="1.51.24-dev1",
            application_payload={
                "name": "agent-worktrees",
                "commands": ["agent-worktrees"],
                "construction": {"runtime_version": "9.9.9"},
            },
        )
    elif case == "wrong-deploy-manifest":
        _write_slot(
            app,
            with_application_json=True,
            with_deploy_manifest=True,
            deploy_manifest_payload={"service": "other-app", "source": {"plugin": "other-app"}},
        )
    elif case != "missing-app":
        _write_slot(app)

    if case == "foreign-context":
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(suite / "unproven-cell.json"))
    elif case == "recovery-hold":
        footprint_follow.hold_recovery(tmp_path, "test-hold")
        (suite / "install-footprint").write_bytes(b"corrupt\n")
        assert footprint_follow.recovery_hold(tmp_path) == "test-hold"
    elif case == "marketplaces-present":
        (suite / "marketplaces").mkdir(parents=True, exist_ok=True)
    elif case == "indirect-versions":
        from worktree_manager import _dual_layout_fs

        ordinary_probe = _dual_layout_fs.is_link_or_reparse_point
        monkeypatch.setattr(
            _dual_layout_fs,
            "is_link_or_reparse_point",
            lambda path: path == app / "versions" or ordinary_probe(path),
        )

    st = core_install.core_status(home=tmp_path)
    assert st.installed is False
    assert st.state == expected_state
    if case in {
        "missing-app",
        "missing-interpreter",
        "missing-complete-marker",
        "unowned-slot",
        "wrong-app-name",
        "mismatched-runtime-version",
        "wrong-deploy-manifest",
        "indirect-versions",
    }:
        assert st.runtime_dir == str(app)

    _patch_doctor_non_core(monkeypatch)
    if case == "recovery-hold":
        assert wm.main(["doctor", "--json"]) == 75
        capsys.readouterr()
        assert doctor_cli.cmd_doctor(["--json"]) == 0
    else:
        assert wm.main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["core"]["installed"] is False

    probes = _load_smoke_probes()
    issues = probes.validate_doctor_report(payload)
    assert any("core not installed" in issue for issue in issues)
