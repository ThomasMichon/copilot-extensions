"""E27 regression tests: selector=new app-footprint updates bypass legacy command_binding and verify app front doors."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import reconcile, update_events, update_runtime, update_runtime_plan
from agent_worktrees import update_runtime_application as ura
from agent_worktrees.update_runtime_application import PreparedApplication
from agent_worktrees.update_runtime_source import PIN_ENV, PreparedRuntimeSource

ROOT = Path(__file__).resolve().parents[3]


def _load_canonical_binstubs() -> ModuleType:
    """Load canonical libs/installer-engine/runtime_application_binstubs.py."""
    path = ROOT / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    spec = importlib.util.spec_from_file_location("_e27_canonical_binstubs", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    """On selector=new, authentic post-#15940 app front doors pass and run install_source directly."""
    home, owner, app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    canonical = _load_canonical_binstubs()
    rendered: dict[str, str] = canonical.global_binstubs(
        "agent-worktrees", "AGENT_WORKTREES_HOME", ".agent-worktrees", root=app_root,
    )
    assert "INHERITED_PIN" in rendered["agent-worktrees.cmd"]
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    for filename, text in rendered.items():
        (local_bin / filename).write_bytes(text.encode("utf-8"))

    captured: list[tuple[list[str], dict[str, str]]] = []

    def fake_human(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured.append((argv, dict(kwargs["env"])))
        return SimpleNamespace(status="OK", diagnostics=None)

    monkeypatch.setattr(update_runtime, "_run_human_installer", fake_human)
    monkeypatch.setattr(update_events, "installer_diagnostics", lambda *_a, **_kw: None)

    assert update_runtime._execute_runtime_step(step) == "OK"
    assert len(captured) == 1
    invoked, child_env = captured[0]
    assert str(owner / "scripts" / "command_binding.py") not in invoked
    assert "--install-application" in invoked
    assert invoked[invoked.index("--root") + 1] == str(app_root)
    assert child_env[PIN_ENV] == step.source.identity  # type: ignore[union-attr]


def test_e27_explicit_update_replaces_damaged_declared_launchers_while_preserving_unrelated_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authoritative replacement replaces damaged declared launchers without touching unrelated commands or state."""
    home, owner, app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    for filename in ("agent-worktrees", "agent-worktrees.sh", "agent-worktrees.ps1", "agent-worktrees.cmd"):
        (local_bin / filename).write_bytes(b"damaged or unrecognized old launcher\n")
    unrelated = local_bin / "another-command"
    unrelated.write_bytes(b"unrelated command\n")
    state_db = app_root / "state" / "application.db"
    state_db.parent.mkdir(parents=True, exist_ok=True)
    state_db.write_bytes(b"preserved application state")

    # Wire the executor to actually invoke canonical runtime_application_install.install() on a staged slot.
    install_mod_path = ROOT / "libs" / "installer-engine" / "runtime_application_install.py"
    spec = importlib.util.spec_from_file_location("_e27_app_install", install_mod_path)
    assert spec is not None and spec.loader is not None
    app_install = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app_install
    spec.loader.exec_module(app_install)

    slot = app_root / "versions" / "1.38.6"
    (slot / ".venv").mkdir(parents=True)
    (slot / ".venv" / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    shutil.copyfile(
        ROOT / "libs" / "installer-engine" / "runtime_application_binstubs.py",
        slot / "runtime_application_binstubs.py",
    )
    record = {
        "name": "agent-worktrees",
        "commands": ["agent-worktrees"],
        "root_environment": "AGENT_WORKTREES_HOME",
        "default_directory": ".agent-worktrees",
        "setup": [],
        "start": [],
        "construction": {"payload_hash": "9" * 64},
    }
    fake_pub = SimpleNamespace(
        target_leases=lambda *_a, **_kw: nullcontext(),
        publish_selectors=lambda root, ver, *_a: (root / "current-version").write_text(f"{ver}\n", encoding="utf-8"),
    )
    fake_runtime = SimpleNamespace(
        is_complete=lambda *_a, **_kw: True,
        _runtime_component=lambda _name: fake_pub,
        _publication_lease=lambda *_a, **_kw: nullcontext(),
    )
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.setattr(app_install, "_materialize_interpreter", lambda _s: None)
    monkeypatch.setattr(app_install, "_application", lambda _s: record)
    monkeypatch.setattr(app_install, "callback_timeouts", lambda _r: {"setup": 60, "start": 60})
    monkeypatch.setattr(app_install, "_publication_current", lambda *_a, **_kw: False)
    monkeypatch.setattr(app_install, "_run", lambda *_a, **_kw: None)
    monkeypatch.setattr(app_install, "_qualified", lambda *_a, **_kw: nullcontext((fake_runtime, lambda: None)))

    invoked: list[list[str]] = []

    def fake_human(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        invoked.append(argv)
        res = app_install.install(slot, stage=False, global_bin=local_bin)
        assert res["state"] == "installed"
        return SimpleNamespace(status="OK", diagnostics=None)

    monkeypatch.setattr(update_runtime, "_run_human_installer", fake_human)
    monkeypatch.setattr(update_events, "installer_diagnostics", lambda *_a, **_kw: None)

    assert update_runtime._execute_runtime_step(step) == "OK"
    assert len(invoked) == 1
    assert str(owner / "scripts" / "command_binding.py") not in invoked[0]
    canonical = _load_canonical_binstubs()
    expected: dict[str, str] = canonical.global_binstubs(
        "agent-worktrees", "AGENT_WORKTREES_HOME", ".agent-worktrees", root=app_root,
    )
    for filename, text in expected.items():
        assert (local_bin / filename).read_bytes() == text.encode("utf-8")
    assert unrelated.read_bytes() == b"unrelated command\n"
    assert state_db.read_bytes() == b"preserved application state"


@pytest.mark.parametrize("fault", ["linked-parent", "linked-command", "directory-command", "oversized-command"])
def test_e27_selector_new_refuses_linked_non_regular_or_oversized_global_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """Symlinked/reparse parents (even when bin is absent), linked files, dirs, and >64 KiB targets fail closed."""
    home, _owner, _app_root, step = _setup_app_footprint_step(tmp_path, monkeypatch)
    local_dir = home / ".local"
    local_bin = local_dir / "bin"
    if fault == "linked-parent":
        outside = tmp_path / "outside-local"
        outside.mkdir()
        try:
            os.symlink(outside, local_dir, target_is_directory=True)
        except OSError:
            local_dir.mkdir()
            real_indirect = ura._is_indirect
            monkeypatch.setattr(ura, "_is_indirect", lambda p: p == local_dir or real_indirect(p))
        assert not local_bin.exists()
    else:
        local_bin.mkdir(parents=True)
        target = local_bin / "agent-worktrees.ps1"
        if fault == "linked-command":
            outside_file = tmp_path / "outside.ps1"
            outside_file.write_text("# external\n", encoding="utf-8")
            try:
                os.symlink(outside_file, target)
            except OSError:
                target.write_text("# external\n", encoding="utf-8")
                real_indirect = ura._is_indirect
                monkeypatch.setattr(ura, "_is_indirect", lambda p: p == target or real_indirect(p))
        elif fault == "directory-command":
            target.mkdir()
        else:
            target.write_bytes(b"x" * 65537)

    monkeypatch.setattr(
        update_runtime, "_run_human_installer",
        lambda *_a, **_kw: pytest.fail("invalid global target must refuse before running installer"),
    )
    status = update_runtime._execute_runtime_step(step)
    assert "prepared source execution refused:" in status
    assert "Command ownership conflict" in status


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

