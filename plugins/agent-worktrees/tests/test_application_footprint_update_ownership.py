"""E27 regression tests: selector=new app-footprint updates bypass legacy command_binding and verify app front doors."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import reconcile, update_events, update_runtime, update_runtime_plan
from agent_worktrees.update_runtime_application import (
    PreparedApplication,
    _historical_global_binstubs,
    _load_trusted_binstubs_module,
)
from agent_worktrees.update_runtime_source import PIN_ENV, PreparedRuntimeSource

ROOT = Path(__file__).resolve().parents[3]


def _setup_app_footprint_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    component: str = "agent-worktrees",
    commands: list[str] | None = None,
    root_environment: str = "AGENT_WORKTREES_HOME",
    default_directory: str = ".agent-worktrees",
    selector: str = "new",
) -> tuple[Path, Path, Path, update_runtime_plan.RuntimeUpdateStep]:
    home = tmp_path / "home"
    owner = tmp_path / "owner"
    artifact = tmp_path / "artifact"
    snapshot = tmp_path / "snapshot"
    home.mkdir(parents=True)
    owner.mkdir(parents=True)
    snapshot.mkdir(parents=True)
    if selector:
        sel = home / ".copilot-extensions" / "install-footprint"
        sel.parent.mkdir(parents=True, exist_ok=True)
        sel.write_text(f"{selector}\n", encoding="utf-8")

    app_root = (
        home / ".copilot-extensions" / "apps" / component
        if selector == "new"
        else home / f".{component}"
    )
    app_root.mkdir(parents=True, exist_ok=True)

    scripts = owner / "scripts"
    scripts.mkdir()
    for path in (ROOT / "libs/versioned-runtime").glob("versioned_runtime*.py"):
        shutil.copyfile(path, scripts / path.name)
    (scripts / "command_binding.py").write_text("# legacy command_binding fixture\n", encoding="utf-8")
    (owner / "plugin.json").write_text(
        json.dumps({"name": component, "version": "1.38.5", "runtimeScope": "universal"}),
        encoding="utf-8",
    )
    (owner / "pyproject.toml").write_text(
        f'[project]\nname = "{component}"\nversion = "1.38.5"\n',
        encoding="utf-8",
    )
    shutil.copytree(owner, artifact)
    (artifact / "scripts" / "install_source.py").write_text(
        'APPLICATION_INSTALL_CONTRACT = '
        '{"schema": "copilot-extensions.prepared-application-install", "version": 1}\n',
        encoding="utf-8",
    )
    (artifact / "scripts" / "installer_provider_roots.py").write_text("# marker\n", encoding="utf-8")

    helper = ROOT / "libs/versioned-runtime/versioned_runtime_source.py"
    spec = importlib.util.spec_from_file_location("_e27_source_fixture", helper)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    digest = module.assembly_hash(artifact)
    identity = module.SourceIdentity(
        component, "1.38.5", "a" * 40, "b" * 40, digest,
        module.runtime_version("1.38.5", "a" * 40, digest),
    )
    (artifact / "runtime-source.json").write_text(
        json.dumps(identity.document()), encoding="utf-8",
    )

    shutil.copytree(artifact, snapshot / "artifact")
    app_dir = snapshot / "application"
    app_dir.mkdir()
    cmd_list = commands if commands is not None else [component]
    (app_dir / "application.json").write_text(
        json.dumps({
            "name": component,
            "module": component.replace("-", "_"),
            "commands": cmd_list,
            "root_environment": root_environment,
            "default_directory": default_directory,
            "construction": {
                "identity": module.manifest_fields(identity),
                "runtime_version": identity.runtime_version + ".profile." + "e" * 16,
                "payload_hash": "9" * 64,
                "extras": [],
                "local_packages": [component],
                "wheel_inputs": {
                    "lock_id": "sha256:" + "e" * 64,
                    "binding": {
                        "roots": [f"{component}==1.38.5"],
                        "wheels": [{"name": component, "selected_extras": []}],
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    (snapshot / "install-source.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.install-source",
            "version": 1,
            "kind": "main",
            "source_commit": identity.source_commit,
            "source_tree": identity.source_tree,
            "main_head": identity.source_commit,
            "projects": {
                component: {
                    "payload": "artifact",
                    "source": identity.document(),
                    "profile": "profile.json",
                    "wheel_inputs": "wheels",
                    "artifact": {},
                    "application": "application",
                }
            },
        }),
        encoding="utf-8",
    )

    prepared = PreparedApplication(snapshot, component, "null")
    source = PreparedRuntimeSource(
        snapshot / "artifact", json.dumps(module.manifest_fields(identity)), prepared,
    )

    real_run = subprocess.run

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        if "--native-inputs" in argv:
            return SimpleNamespace(returncode=0, stdout=prepared.selection, stderr="")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda name: sys.executable if name == "uv" else name)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(
        reconcile,
        "runtime_installer_environment",
        lambda name, payload: (
            {**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
            app_root,
        ),
    )
    monkeypatch.setattr(reconcile, "core_installed_payload_dir", lambda name: owner)
    monkeypatch.setattr(update_runtime, "_machine_gate_blocks", lambda *args: False)
    monkeypatch.setattr(
        "agent_worktrees.update_runtime_target.application_profile",
        lambda *_a, **_kw: None,
    )

    platform_name = "windows" if os.name == "nt" else "linux"
    step = update_runtime_plan.plan_engine(owner, platform_name, force=True, source=source)
    assert not step.status, step.status
    return home, owner, app_root, step


def test_e27_selector_new_app_update_accepts_authentic_app_front_doors_without_legacy_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On selector=new, authentic app-footprint ~/.local/bin front doors pass and run install_source directly."""
    home, owner, app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    binstubs_mod = _load_trusted_binstubs_module()
    rendered: dict[str, str] = binstubs_mod.global_binstubs(
        "agent-worktrees", "AGENT_WORKTREES_HOME", ".agent-worktrees", root=app_root,
    )
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    for filename, text in rendered.items():
        (local_bin / filename).write_text(text, encoding="utf-8", newline="")

    captured: list[list[str]] = []

    def fake_human(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        captured.append(argv)
        return SimpleNamespace(status="OK", diagnostics=None)

    monkeypatch.setattr(update_runtime, "_run_human_installer", fake_human)
    monkeypatch.setattr(update_events, "installer_diagnostics", lambda *_a, **_kw: None)

    assert update_runtime._execute_runtime_step(step) == "OK"
    assert len(captured) == 1
    invoked = captured[0]
    assert str(owner / "scripts" / "command_binding.py") not in invoked
    assert "--install-application" in invoked
    assert invoked[invoked.index("--root") + 1] == str(app_root)
    assert step.environment[PIN_ENV] == step.source.identity  # type: ignore[union-attr]


@pytest.mark.parametrize("bind_root", [True, False])
def test_e27_selector_new_accepts_historical_pre_15940_app_front_doors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bind_root: bool,
) -> None:
    """Pre-#15940 (and pre-#15751) app-footprint front doors for the same app root are admitted."""
    home, _owner, app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    rendered = _historical_global_binstubs(
        "agent-worktrees", "AGENT_WORKTREES_HOME", ".agent-worktrees",
        str(app_root), bind_root=bind_root,
    )
    for filename, text in rendered.items():
        (local_bin / filename).write_text(text, encoding="utf-8", newline="")

    captured: list[list[str]] = []

    def fake_human(argv: list[str], **_kw: Any) -> SimpleNamespace:
        captured.append(argv)
        return SimpleNamespace(status="OK", diagnostics=None)

    monkeypatch.setattr(update_runtime, "_run_human_installer", fake_human)
    monkeypatch.setattr(update_events, "installer_diagnostics", lambda *_a, **_kw: None)
    assert update_runtime._execute_runtime_step(step) == "OK"
    assert len(captured) == 1 and "--install-application" in captured[0]


def test_e27_selector_new_refuses_foreign_or_tampered_global_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Truly foreign or user-modified ~/.local/bin/<app>* commands are still refused fail-closed."""
    home, _owner, _app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "agent-worktrees.ps1").write_text("# custom user wrapper\nWrite-Host 'hi'\n", encoding="utf-8")

    monkeypatch.setattr(
        update_runtime, "_run_human_installer",
        lambda *_a, **_kw: pytest.fail("foreign global command must refuse before running installer"),
    )
    status = update_runtime._execute_runtime_step(step)
    assert "prepared source execution refused:" in status
    assert "Command ownership conflict" in status
    assert "agent-worktrees.ps1" in status


def test_e27_selector_legacy_still_wraps_with_command_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On selector=legacy, prepared application installs keep legacy command_binding.py wrapping."""
    _home, owner, _legacy_root, step = _setup_app_footprint_step(
        tmp_path, monkeypatch, selector="legacy",
    )
    captured: list[list[str]] = []

    def fake_human(argv: list[str], **_kw: Any) -> SimpleNamespace:
        captured.append(argv)
        return SimpleNamespace(status="OK", diagnostics=None)

    monkeypatch.setattr(update_runtime, "_run_human_installer", fake_human)
    monkeypatch.setattr(update_events, "installer_diagnostics", lambda *_a, **_kw: None)
    assert update_runtime._execute_runtime_step(step) == "OK"
    assert len(captured) == 1
    assert captured[0][3] == str(owner / "scripts" / "command_binding.py")
    assert "--deferred-runtime" in captured[0]
