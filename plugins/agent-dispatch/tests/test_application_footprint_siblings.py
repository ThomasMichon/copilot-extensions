"""Standalone application-footprint sibling resolution and supervisor marking."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_dispatch import (
    _registrar_plugin_cache,
    bridge_events,
    bridge_owner_launch,
    bridge_remote,
    install_paths,
    pr_service_client,
    procutil,
    supervisor_processes,
    supervisor_registration,
    worktree_owner_launch,
)
from agent_dispatch.core_v2 import resolve_bridge_config_dir


def _make_nested_slot(root: Path, version: str) -> Path:
    sub = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    python = root / "versions" / version / ".venv" / sub
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    (root / "current-version").write_text(version, encoding="utf-8")
    return python


def _make_legacy_slot(root: Path, version: str) -> Path:
    sub = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    python = root / "versions" / version / sub
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    (root / "current-version").write_text(version, encoding="utf-8")
    return python


def test_application_footprint_slot_auto_detects_dispatch_install_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    app_root = home / ".copilot-extensions" / "apps" / "agent-dispatch"
    venv = app_root / "versions" / "0.28.18-dev1" / ".venv"
    module_file = venv / "Lib" / "site-packages" / "agent_dispatch" / "install_paths.py"
    module_file.parent.mkdir(parents=True)
    module_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(install_paths, "__file__", str(module_file))

    assert install_paths.install_dir() == app_root.resolve()
    assert install_paths.uses_application_install_dir() is True
    assert install_paths.sibling_install_dir("agent-bridge") == app_root.resolve().parent / "agent-bridge"
    assert install_paths.worktrees_registry_dir() == (home / ".copilot-extensions" / "registry").resolve()


def test_application_footprint_sibling_launch_prefixes_ignore_stale_legacy_slots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    apps = suite / "apps"
    dispatch_app = apps / "agent-dispatch"
    dispatch_app.mkdir(parents=True)

    # Stale legacy slots must never be selected by an app-footprint Dispatch install.
    _make_legacy_slot(home / ".agent-bridge", "0.19.0-dev1")
    _make_legacy_slot(home / ".agent-worktrees", "1.36.7-dev1")
    _make_legacy_slot(home / ".agent-pull-requests", "0.10.0-dev1")

    bridge_py = _make_nested_slot(apps / "agent-bridge", "0.22.28-dev1")
    worktrees_py = _make_nested_slot(apps / "agent-worktrees", "1.48.6-dev1")
    pr_py = _make_nested_slot(apps / "agent-pull-requests", "0.15.0-dev1")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(dispatch_app))

    bridge_prefix = procutil.agent_bridge_launch_prefix()
    assert bridge_prefix is not None
    assert bridge_prefix[0] == str(bridge_py)
    assert bridge_prefix[-3:] == [str(apps / "agent-bridge"), "agent_bridge", "--"]
    assert procutil.agent_worktrees_launch_prefix() == [str(worktrees_py), "-m", "agent_worktrees"]
    pr_prefix = procutil.agent_pull_requests_launch_prefix()
    assert pr_prefix is not None
    assert pr_prefix[:2] == [str(pr_py), "-I"]
    assert pr_prefix[-3:] == [str(apps / "agent-pull-requests"), "agent_pull_requests", "--"]

    # Missing app-footprint sibling must NOT fall back to the stale legacy slot on Windows.
    monkeypatch.setattr(procutil, "os", SimpleNamespace(name="nt", environ=os.environ))
    (apps / "agent-bridge" / "current-version").unlink()
    for p in (apps / "agent-bridge" / "versions").rglob("*"):
        if p.is_file():
            p.unlink()
    assert procutil.agent_bridge_launch_prefix() is None


def test_app_sibling_launch_binds_root_inprocess_and_enforces_single_process_timeout(
    tmp_path: Path,
) -> None:
    from agent_dispatch import _app_sibling_launch

    bridge_root = tmp_path / ".copilot-extensions" / "apps" / "agent-bridge"
    pr_root = tmp_path / ".copilot-extensions" / "apps" / "agent-pull-requests"
    site = tmp_path / "fake-site"
    site.mkdir()
    (site / "agent_bridge.py").write_text(
        "import json, os, sys, time\n"
        "if sys.argv[1:] == ['--hang']:\n"
        "    time.sleep(30)\n"
        "print(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'install': os.environ.get('AGENT_BRIDGE_INSTALL_DIR'),\n"
        "    'config': os.environ.get('AGENT_BRIDGE_CONFIG_DIR'),\n"
        "}))\n",
        encoding="utf-8",
    )
    (site / "agent_pull_requests.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'home': os.environ.get('AGENT_PULL_REQUESTS_HOME')}))\n",
        encoding="utf-8",
    )

    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in {"AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_CONFIG_DIR", "AGENT_PULL_REQUESTS_HOME"}
    }
    clean_env["PYTHONPATH"] = str(site)

    bridge_prefix = _app_sibling_launch.launch_prefix(bridge_root, Path(sys.executable), "agent_bridge")
    result = subprocess.run(
        [*bridge_prefix, "live-sessions", "--json"],
        capture_output=True, text=True, env=clean_env, timeout=15, check=True,
    )
    assert result.stdout.strip()
    import json
    payload = json.loads(result.stdout)
    assert payload == {
        "argv": ["live-sessions", "--json"],
        "install": str(bridge_root),
        "config": str(bridge_root),
    }

    # Explicit AGENT_BRIDGE_INSTALL_DIR without AGENT_BRIDGE_CONFIG_DIR keeps both on the override.
    custom_bridge = tmp_path / "custom-bridge"
    override_result = subprocess.run(
        [*bridge_prefix, "live-sessions"],
        capture_output=True,
        text=True,
        env={**clean_env, "AGENT_BRIDGE_INSTALL_DIR": str(custom_bridge)},
        timeout=15,
        check=True,
    )
    assert json.loads(override_result.stdout) == {
        "argv": ["live-sessions"],
        "install": str(custom_bridge),
        "config": str(custom_bridge),
    }

    # Explicit AGENT_BRIDGE_CONFIG_DIR without AGENT_BRIDGE_INSTALL_DIR binds install to app root
    # while preserving the explicit config override (prevents legacy fallback on older Bridge builds).
    custom_cfg = tmp_path / "custom-bridge-cfg"
    cfg_only_result = subprocess.run(
        [*bridge_prefix, "live-sessions"],
        capture_output=True,
        text=True,
        env={**clean_env, "AGENT_BRIDGE_CONFIG_DIR": str(custom_cfg)},
        timeout=15,
        check=True,
    )
    assert json.loads(cfg_only_result.stdout) == {
        "argv": ["live-sessions"],
        "install": str(bridge_root),
        "config": str(custom_cfg),
    }

    pr_prefix = _app_sibling_launch.launch_prefix(pr_root, Path(sys.executable), "agent_pull_requests")
    pr_result = subprocess.run(
        [*pr_prefix, "health"],
        capture_output=True, text=True, env=clean_env, timeout=15, check=True,
    )
    assert json.loads(pr_result.stdout) == {"argv": ["health"], "home": str(pr_root)}

    # Single-process execution: subprocess.run(timeout=...) kills the sibling directly
    # without waiting on an orphaned child holding captured stdout/stderr pipes.
    import time
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(
            [*bridge_prefix, "--hang"],
            capture_output=True, text=True, env=clean_env, timeout=0.5,
        )
    assert time.monotonic() - started < 5.0


def test_application_footprint_bridge_clients_and_registry_ignore_legacy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    apps = suite / "apps"
    dispatch_app = apps / "agent-dispatch"
    bridge_app = apps / "agent-bridge"
    pr_app = apps / "agent-pull-requests"
    registry = suite / "registry"
    legacy_bridge = home / ".agent-bridge"
    for directory in (dispatch_app, bridge_app, pr_app, registry, legacy_bridge):
        directory.mkdir(parents=True, exist_ok=True)

    (legacy_bridge / "auth.yaml").write_text("token: stale-legacy-token\n", encoding="utf-8")
    (bridge_app / "auth.yaml").write_text("token: migrated-app-token\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_HOME", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_MASTER_CONFIG", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(dispatch_app))

    seen_dirs: list[Path] = []

    def fake_endpoint(root: Path, *, verify_listener: bool) -> SimpleNamespace:
        seen_dirs.append(root)
        return SimpleNamespace(base_url="http://127.0.0.1:60202")

    monkeypatch.setattr("zdd.routing.read_active_endpoint", fake_endpoint)

    assert bridge_events.LocalBridgeEventClient()._connection() == (
        "http://127.0.0.1:60202", "migrated-app-token",
    )
    assert bridge_remote.LocalBridgeRemoteClient()._connection() == (
        "http://127.0.0.1:60202", "migrated-app-token",
    )
    assert seen_dirs == [bridge_app, bridge_app]
    assert resolve_bridge_config_dir() == bridge_app
    assert pr_service_client.default_master_config_path() == pr_app / "master.json"

    watch_paths = _registrar_plugin_cache._base_watch_paths(dispatch_app / "registrar")
    assert registry / "repos.yaml" in watch_paths
    assert registry / "projects.yaml" in watch_paths


def test_application_footprint_owner_launch_resolves_sibling_and_refuses_cell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    dispatch_app = apps / "agent-dispatch"
    cell_dispatch = home / ".copilot-extensions" / "marketplaces" / "demo" / "plugins" / "agent-dispatch"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    assert bridge_owner_launch._legacy_owner(dispatch_app) == apps / "agent-bridge"
    assert worktree_owner_launch._legacy_owner(dispatch_app) == apps / "agent-worktrees"

    with pytest.raises(ValueError, match="installation context"):
        bridge_owner_launch._legacy_owner(cell_dispatch)
    with pytest.raises(ValueError, match="installation context"):
        worktree_owner_launch._legacy_owner(cell_dispatch)


def test_windows_registration_launcher_stamps_install_dir_marker_for_retirement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-dispatch"
    app_root.mkdir(parents=True)
    captured: dict[str, list[str]] = {}

    def fake_spawn(command: list[str], *, instance: object, **kwargs: object) -> SimpleNamespace:
        captured["command"] = list(command)
        return SimpleNamespace()

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(app_root))
    monkeypatch.setattr(
        supervisor_registration,
        "os",
        SimpleNamespace(name="nt", path=os.path, environ=os.environ),
    )
    monkeypatch.setattr(supervisor_registration, "spawn_instance", fake_spawn)

    base_py = str(tmp_path / "python.exe")
    launcher = supervisor_registration.SubprocessLauncher()
    launcher.launch({}, [base_py, "-m", "agent_dispatch", "supervise", "--supervisor-id", "pool-a"])

    assert captured["command"][:4] == [
        base_py, "-X", f"agent_dispatch_install_dir={app_root.resolve()}", "-m",
    ]

    # An orphaned child supervisor running under the shared uv base interpreter
    # is now directly attributable to its install_dir during supervisor retirement.
    win_py = r"C:\Users\u\AppData\Roaming\uv\python\cpython-3.11\python.exe"
    win_root = r"C:\Users\u\.copilot-extensions\apps\agent-dispatch"
    orphan = supervisor_processes.WindowsProcess(
        pid=47688,
        parent_pid=32092,
        executable=win_py,
        command_line=f'"{win_py}" -X "agent_dispatch_install_dir={win_root}" -m agent_dispatch supervise --supervisor-id pool-a',
    )
    other = supervisor_processes.WindowsProcess(
        pid=47689,
        parent_pid=32092,
        executable=win_py,
        command_line=rf'"{win_py}" -X "agent_dispatch_install_dir=C:\Users\u\.agent-dispatch" -m agent_dispatch supervise --supervisor-id pool-a',
    )
    selected = supervisor_processes.select_supervisor_generation_pids(
        [orphan, other], win_root, run_dir=win_root + r"\run",
    )
    assert selected == [47688]
