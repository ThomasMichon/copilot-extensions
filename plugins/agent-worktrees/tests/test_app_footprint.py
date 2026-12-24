from __future__ import annotations

import json
import os
import importlib
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from agent_worktrees import app_footprint, config, registry_paths, status_monitor_cutover, status_monitor_runtime
from test_manager_provider_card import write_application_binstub

REPO = Path(__file__).resolve().parents[3]

@pytest.fixture
def copied_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    profile, suite = tmp_path / "home", tmp_path / "suite"
    local = profile / ".copilot-extensions"
    local.mkdir(parents=True)
    slot = suite / "apps" / "agent-worktrees" / "versions" / "1.0"
    prefix = slot / ".venv"
    prefix.mkdir(parents=True)
    module = prefix / "app_footprint.py"
    module.write_text("", encoding="utf-8")
    (slot / "application.json").write_text(json.dumps({"name": "agent-worktrees"}), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(app_footprint, "__file__", str(module))
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_PLUGIN_STAGED_FROM", raising=False)
    return suite, slot, local / "install-footprint"


def test_app_owns_monitor_registry_and_project_namespaces(copied_slot: tuple[Path, Path, Path]) -> None:
    suite, slot, selector = copied_slot
    selector.write_bytes(b"new\r\n")
    root = slot.parent.parent
    assert config.install_dir() == config.runtime_install_dir() == root
    assert registry_paths.registry_path("projects.yaml") == suite / "registry/projects.yaml"
    assert config.project_dir("sample") == suite / "repos/sample"
    assert status_monitor_runtime._monitor_lock_path() == root / "status-monitor.lock"
    assert status_monitor_cutover.control_token_path() == root / "status-monitor-control.token"
    assert status_monitor_cutover.routing_dir() == root / "status-monitor-routing"
    assert app_footprint.projection_path(root) == root / "state/worktrees-current.sqlite3"
    # Changing user policy governs the next invocation, not the existing owner's shutdown.
    selector.unlink()
    assert status_monitor_cutover.routing_dir() == root / "status-monitor-routing"
    assert not (suite / "repos").exists() and not (root / "state").exists()
    assert not (selector.parent.parent / ".agent-worktrees").exists()


@pytest.mark.parametrize("value", [None, b"legacy\n", b"new\0\n"])
def test_slot_cannot_fall_back_to_legacy_state(copied_slot: tuple[Path, Path, Path], value: bytes | None) -> None:
    _, _, selector = copied_slot
    if value is not None:
        selector.write_bytes(value)
    with pytest.raises(ValueError, match="not enabled|selector"):
        config.install_dir()


def test_slot_refuses_cross_scope_context(copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, selector = copied_slot
    selector.write_bytes(b"new\n")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "other-cell")
    with pytest.raises(ValueError, match="installation context"):
        registry_paths.registry_root()


def test_legacy_or_source_checkout_keeps_its_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path / ".venv"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    assert registry_paths.registry_root(tmp_path / "legacy") == tmp_path / "legacy"


@pytest.mark.parametrize("layout", ["standalone", "legacy", "not-enabled"])
def test_picker_fast_entry_uses_monitor_namespace(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, layout: str,
) -> None:
    from agent_worktrees import picker_fast_entry

    suite, slot, selector = copied_slot
    expected = slot.parent.parent
    if layout == "legacy":
        monkeypatch.setattr(sys, "prefix", str(suite / "legacy-venv"))
        monkeypatch.setenv("AGENT_HOME", str(suite))
        expected = suite / ".agent-worktrees"
    elif layout == "standalone":
        selector.write_bytes(b"new")
    monkeypatch.delenv("WORKTREE_MANAGER_ENGINE_CMD", raising=False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    requests: list[tuple[Path, str]] = []

    def request(root: Path, project: str) -> None:
        requests.append((root, project))

    monkeypatch.setattr(picker_fast_entry, "_request", request)
    assert picker_fast_entry.dispatch(["--project", "sample"]) is None
    assert requests == ([] if layout == "not-enabled" else [(expected, "sample")])


def test_setup_uses_only_app_scoped_commands_and_receipts(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import application_setup, installer

    suite, slot, selector = copied_slot
    selector.write_bytes(b"new")
    root = slot.parent.parent
    shutil.copyfile(REPO / "libs/installer-engine/runtime_application_binstubs.py",
                    slot / "runtime_application_binstubs.py")
    scripts = REPO / "plugins/agent-worktrees/scripts"
    monkeypatch.setattr(installer, "scripts_dir", lambda: scripts)
    (suite / "registry").mkdir()
    (suite / "registry/projects.yaml").write_text('{"projects":{}}', encoding="utf-8")
    assert application_setup.setup_application() == 0
    assert installer.local_bin() == root / "bin"
    assert installer._command_arbitration_dir() == root / "state/binstub-receipts"
    assert (root / "bin/agent-worktrees.sh").is_file()
    assert (root / "bin/resolve-runtime.ps1").read_bytes() == (scripts / "resolve-runtime.ps1").read_bytes()
    published_sh = (root / "bin/resolve-runtime.sh").read_bytes()
    assert b'_aw_published_root="app"\n' in published_sh
    assert published_sh.replace(b'_aw_published_root="app"\n', b"", 1) == (scripts / "resolve-runtime.sh").read_bytes()
    assert not (selector.parent.parent / ".agent-worktrees").exists()
    assert not (selector.parent.parent / ".local/bin").exists()


@pytest.mark.parametrize("outcome", ["ready", "nonzero", "reselected"])
def test_start_publishes_only_after_healthy_selected_app(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from agent_worktrees import _build_info, _command_binding, runtime_deployment, runtime_monitor_retirements

    _, slot, selector = copied_slot
    selector.write_bytes(b"new\n")
    root = slot.parent.parent
    identity = {"schema": "copilot-extensions.runtime-source", "plugin": "agent-worktrees",
                "package_version": "1.0", "runtime_version": slot.name,
                "source_commit": "a" * 40, "source_tree": "b" * 40, "assembly_hash": "c" * 64}
    monkeypatch.setattr(_build_info, "BUILD_INFO", {
        "version": "1.0", "commit": identity["source_commit"], "branch": "source",
        "source": "source:" + identity["source_commit"], "runtime_version": slot.name,
        "runtime_generation": "d" * 32, "deployment_source": json.dumps(identity),
    })
    monkeypatch.setattr(runtime_deployment, "version", lambda _: "1.0")
    monkeypatch.setattr(_command_binding, "_load_primitive", lambda _: pytest.fail("looked up marketplace"))
    monkeypatch.syspath_prepend(str(REPO / "libs/versioned-runtime"))
    runtime = importlib.import_module("versioned_runtime")
    monkeypatch.setattr(runtime_monitor_retirements, "_runtime", lambda: runtime)
    (slot / "application.json").write_text(json.dumps({
        "name": "agent-worktrees", "construction": {"payload_hash": "e" * 64, "identity": {"runtime_source": identity}},
    }), encoding="utf-8")
    runtime.mark_complete(root, slot.name, payload_hash="e" * 64)
    (root / "current-version").write_text(slot.name + "\n", encoding="utf-8")
    manifest = root / "deploy-manifest.json"

    def start() -> int:
        assert not manifest.exists()
        if outcome == "reselected":
            (root / "current-version").write_text("2.0\n", encoding="utf-8")
        return 7 if outcome == "nonzero" else 0

    monkeypatch.setattr(status_monitor_cutover, "start_application", start)
    if outcome == "ready":
        assert runtime_deployment.start_published_application() == 0
        assert json.loads(manifest.read_bytes())["runtime_source"] == identity
    else:
        with pytest.raises(RuntimeError, match="startup failed|selected complete slot"):
            runtime_deployment.start_published_application()
        assert not manifest.exists()
    assert not (selector.parent.parent / ".agent-worktrees").exists()


def test_e15_sqlite_file_uri_strips_windows_extended_length_prefix(tmp_path: Path) -> None:
    """E15: Windows \\\\?\\ and \\\\?\\UNC\\ paths never emit file://%3F/... authorities."""
    import os
    from pathlib import PureWindowsPath
    import sqlite3
    from agent_worktrees import worktrees_runtime_contract

    drive = PureWindowsPath(r"\\?\C:\Users\example\.copilot-extensions\apps\agent-worktrees\state\worktrees-current.sqlite3")
    assert app_footprint.sqlite_file_uri(drive, "mode=ro") == (
        "file:///C:/Users/example/.copilot-extensions/apps/agent-worktrees/state/worktrees-current.sqlite3?mode=ro"
    )
    unc = PureWindowsPath(r"\\?\UNC\server\share\apps\agent-worktrees\state\worktrees-current.sqlite3")
    unc_uri = app_footprint.sqlite_file_uri(unc, "mode=ro")
    assert unc_uri == (
        "file:////server/share/apps/agent-worktrees/state/worktrees-current.sqlite3?mode=ro"
    )
    # SQLite parses URI authority before checking access mode, avoiding any SMB/network open.
    with pytest.raises(sqlite3.OperationalError, match="no such access mode"):
        sqlite3.connect(app_footprint.sqlite_file_uri(unc, "mode=invalid"), uri=True)

    db = tmp_path / "worktrees-current.sqlite3"
    generation = "a" * 32
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "CREATE TABLE worktrees_projection_owner "
            "(singleton INTEGER PRIMARY KEY CHECK (singleton=1), generation TEXT NOT NULL, writer_id TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO worktrees_projection_owner (singleton, generation, writer_id) VALUES (1, ?, ?)",
            (generation, "w" * 32),
        )
    target = Path("\\\\?\\" + str(db.resolve())) if os.name == "nt" else db
    assert worktrees_runtime_contract.owner_generation(target) == generation


def test_e15_app_footprint_normalizes_extended_prefix_and_promote_propagates_error(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E15: extended-length sys.prefix normalizes app.root and promote() surfaces its error detail."""
    import os
    from zdd import diagnostics, routing

    suite, slot, selector = copied_slot
    selector.write_bytes(b"new\n")
    root = slot.parent.parent
    if os.name == "nt":
        app_footprint._capture.cache_clear()
        ext_prefix = "\\\\?\\" + str((slot / ".venv").resolve())
        monkeypatch.setattr(sys, "prefix", ext_prefix)
        monkeypatch.setattr(app_footprint, "__file__", str((slot / ".venv" / "app_footprint.py").resolve()))
        captured = app_footprint.current()
        assert captured is not None
        assert not str(captured.root).startswith("\\\\?\\")
        assert captured.root == root.resolve()

    guard = SimpleNamespace(release=lambda: None)
    child = SimpleNamespace(pid=4242, poll=lambda: None)
    published_endpoint = SimpleNamespace(generation=7)
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(status_monitor_cutover, "routing_dir", lambda *a, **k: root / "status-monitor-routing")
    monkeypatch.setattr(status_monitor_cutover, "_acquire_cutover_lock", lambda *a, **k: guard)
    monkeypatch.setattr(routing, "read_table", lambda *a, **k: {})
    monkeypatch.setattr(status_monitor_cutover, "load_or_create_control_token", lambda *a, **k: "tok")
    monkeypatch.setattr(status_monitor_cutover, "pick_free_port", lambda *a, **k: 18765)
    monkeypatch.setattr(status_monitor_cutover, "spawn_passive", lambda *a, **k: child)
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: "birth-4242")
    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", lambda *a, **k: {"exit_confirmed": True})
    monkeypatch.setattr(routing, "publish_active_with_previous_guarded", lambda *a, **k: (published_endpoint, None))
    monkeypatch.setattr(routing, "restore_previous_if_owner", lambda *a, **k: True)

    class _RefusingClient:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        def health(self) -> dict[str, object]:
            from agent_worktrees.runtime_identity import PROCESS_GENERATION
            return {
                "status": "ready", "pid": 4242, "runtime_slot": slot.name,
                "runtime_generation": PROCESS_GENERATION, "published": False,
            }

        def promote(self) -> dict[str, object]:
            return {"adopted": False, "error": "current-roster authority unavailable"}

    monkeypatch.setattr(status_monitor_cutover, "ControlClient", _RefusingClient)
    with pytest.raises(RuntimeError, match="New application monitor refused publication: current-roster authority unavailable"):
        status_monitor_cutover.start_application(health_timeout=5.0)


def test_e18_app_footprint_discovers_machine_control_plane_provider_and_manager_root(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """E18: app-footprint agent-worktrees reads machine-global control-plane-providers.d and Manager root."""
    from agent_worktrees import control_plane_providers, manager_launch_cli

    suite, slot, selector = copied_slot
    selector.write_bytes(b"new\n")
    profile = selector.parent.parent
    monkeypatch.delenv(control_plane_providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, raising=False)
    monkeypatch.delenv(manager_launch_cli._CONTROL_PLANE_PROVIDER_ENV, raising=False)
    monkeypatch.delenv(manager_launch_cli._WORKTREE_MANAGER_ROOT_ENV, raising=False)

    machine_dir = profile / ".agent-worktrees" / "control-plane-providers.d"
    machine_dir.mkdir(parents=True)
    manager_root = suite / "apps" / "worktree-manager"
    manager_cmd = str(profile / ".local" / "bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    ))
    write_application_binstub(Path(manager_cmd), manager_root, monkeypatch)
    (machine_dir / "worktree-manager.json").write_text(json.dumps({
        "schema_version": 1,
        "provider": "worktree-manager",
        "command": [manager_cmd],
        "minimum_version": "0.1.0",
        "provider_root": str(manager_root),
        "resident_picker": {"version": 1, "command": [manager_cmd, "--resident-picker"]},
    }), encoding="utf-8")

    # Machine-global registry is used without any copy under apps/agent-worktrees/.
    assert not (slot.parent.parent / "control-plane-providers.d").exists()
    assert control_plane_providers._control_plane_providers_dir() == machine_dir
    manifest, diagnostic = manager_launch_cli._control_plane_provider_selection()
    assert diagnostic == ""
    assert manifest is not None
    assert manifest.provider == "worktree-manager"
    assert manifest.command == (manager_cmd,)

    # Root lookups use the installation layout without parsing the card.
    parse_calls = 0
    real_parse = control_plane_providers._parse_control_plane_provider_manifest

    def counting_parse(payload: object, *, source_path: str) -> control_plane_providers._ControlPlaneProviderManifest:
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(payload, source_path=source_path)

    monkeypatch.setattr(control_plane_providers, "_parse_control_plane_provider_manifest", counting_parse)
    for _ in range(20):
        assert manager_launch_cli._worktree_manager_root() == manager_root
    assert parse_calls == 0

    # A card cannot select a different root's marker or its older generation.
    alt_root = suite / "apps" / "worktree-manager-alt"
    (manager_root / "versions" / "2.0.0").mkdir(parents=True)
    (alt_root / "versions" / "1.0.0").mkdir(parents=True)
    (manager_root / "current-version").write_text("2.0.0\n", encoding="utf-8")
    (alt_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    (machine_dir / "worktree-manager.json").write_text(json.dumps({
        "schema_version": 1,
        "provider": "worktree-manager",
        "command": [manager_cmd],
        "minimum_version": "0.1.0",
        "provider_root": str(alt_root),
    }), encoding="utf-8")
    root = manager_launch_cli._worktree_manager_root()
    assert root == manager_root
    assert manager_launch_cli._current_version_slot(root) == (manager_root / "versions" / "2.0.0").resolve()
    assert parse_calls == 0

    # Without a manifest, app-footprint _worktree_manager_root still resolves to suite/apps/worktree-manager.
    (machine_dir / "worktree-manager.json").unlink()
    assert manager_launch_cli._worktree_manager_root() == manager_root

    # Explicit env overrides stay authoritative.
    custom_dir = tmp_path / "custom-providers"
    monkeypatch.setenv(control_plane_providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, str(custom_dir))
    assert control_plane_providers._control_plane_providers_dir() == custom_dir
    monkeypatch.delenv(control_plane_providers._CONTROL_PLANE_PROVIDERS_DIR_ENV)

    # Monkeypatching config.install_dir (cell/test isolation) still uses install_dir/control-plane-providers.d.
    cell = tmp_path / "cell"
    monkeypatch.setattr(config, "install_dir", lambda: cell)
    assert control_plane_providers._control_plane_providers_dir() == cell / "control-plane-providers.d"


def test_e18_picker_bootstrap_build_discovers_machine_provider_on_app_footprint(
    copied_slot: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """E18: resident picker-bootstrap discovers Worktree Manager from machine-global registry on selector=new."""
    from agent_worktrees import control_plane_providers, picker_bootstrap_runtime

    suite, _slot, selector = copied_slot
    selector.write_bytes(b"new\n")
    profile = selector.parent.parent
    monkeypatch.delenv(control_plane_providers._CONTROL_PLANE_PROVIDERS_DIR_ENV, raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)

    anchor = tmp_path / "sample-repo"
    anchor.mkdir()
    project_cfg_dir = suite / "repos" / "sample"
    project_cfg_dir.mkdir(parents=True)
    (project_cfg_dir / "config.yaml").write_text(
        f"machine: test-host\nplatform: windows\nrepos:\n  sample:\n    anchor: {json.dumps(str(anchor))}\n",
        encoding="utf-8",
    )
    machine_dir = profile / ".agent-worktrees" / "control-plane-providers.d"
    machine_dir.mkdir(parents=True)
    manager_cmd = str(profile / ".local" / "bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    ))
    write_application_binstub(Path(manager_cmd), suite / "apps" / "worktree-manager", monkeypatch)
    (machine_dir / "worktree-manager.json").write_text(json.dumps({
        "schema_version": 1,
        "provider": "worktree-manager",
        "command": [manager_cmd],
        "minimum_version": "0.1.0",
        "provider_root": str(suite / "apps" / "worktree-manager"),
        "resident_picker": {"version": 1, "command": [manager_cmd, "--resident-picker"]},
    }), encoding="utf-8")

    monkeypatch.setattr(picker_bootstrap_runtime, "require_current_execution_space", lambda _cfg: None)
    built = picker_bootstrap_runtime.build({
        "contract_version": 1,
        "project": "sample",
        "cwd": str(anchor),
    })
    assert built["bootstrap"]["project"] == "sample"
    assert built["manager_command"] == [manager_cmd, "--resident-picker"]

    custom = tmp_path / "legacy-wrapper"
    canonical = machine_dir / "worktree-manager.json"
    canonical.write_text(json.dumps({
        "schema_version": 1,
        "provider": "worktree-manager",
        "command": [str(custom)],
        "minimum_version": "0.1.0",
        "resident_picker": {
            "version": 1, "command": [str(custom), "--resident-picker"],
            "session": {"version": 1, "root": str(tmp_path / "legacy-manager")},
        },
    }), encoding="utf-8")
    monkeypatch.setattr(control_plane_providers, "_application_layout_selected", lambda: False)
    legacy = picker_bootstrap_runtime.build({
        "contract_version": 1, "project": "sample", "cwd": str(anchor),
    })
    assert legacy["manager_command"] == [str(custom), "--resident-picker"]
    assert "manager_session" not in legacy


def test_session_start_hook_powershell_resolves_new_footprint_slot_not_legacy(
    tmp_path: Path,
) -> None:
    """Windows sessionStart hook in hooks.json must follow install-footprint=new
    to apps/agent-worktrees (.install-complete.json) instead of legacy ~/.agent-worktrees."""
    import os
    import subprocess

    hooks_data = json.loads((REPO / "plugins/agent-worktrees/hooks.json").read_text(encoding="utf-8"))
    ps_cmd = hooks_data["hooks"]["sessionStart"][0]["powershell"]
    assert "install-footprint" in ps_cmd
    assert ".install-complete.json" in ps_cmd
    assert "'apps', 'agent-worktrees'" in ps_cmd

    if os.name != "nt":
        return
    pwsh = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell not available")

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    # Legacy root points to an invalid/trapped 1.44.1-dev1 slot.
    legacy = home / ".agent-worktrees"
    legacy_slot = legacy / "versions" / "1.44.1-dev1"
    (legacy_slot / "Scripts").mkdir(parents=True)
    (legacy_slot / ".complete").write_text("ok", encoding="utf-8")
    (legacy / "current-version").write_text("1.44.1-dev1\n", encoding="utf-8")
    shutil.copyfile(sys.executable, legacy_slot / "Scripts" / "python.exe")

    # New-footprint app root uses .install-complete.json and nested .venv/Scripts/python.exe.
    app_root = suite / "apps" / "agent-worktrees"
    app_slot = app_root / "versions" / "1.51.20-dev1"
    (app_slot / ".venv" / "Scripts").mkdir(parents=True)
    (app_slot / ".install-complete.json").write_text('{"version":"1.51.20-dev1"}', encoding="utf-8")
    (app_root / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")
    expected_py = app_slot / ".venv" / "Scripts" / "python.exe"
    shutil.copyfile(sys.executable, expected_py)
    # Copy base DLLs/pyvenv.cfg if needed so copied python.exe can run -I -c ...
    py_dir = Path(sys.executable).parent
    for name in ("pyvenv.cfg",):
        src = py_dir.parent / name
        if src.is_file():
            shutil.copyfile(src, app_slot / ".venv" / name)
            shutil.copyfile(src, legacy_slot / name)

    plugin_root = tmp_path / "plugin"
    (plugin_root / "scripts").mkdir(parents=True)
    recorded = tmp_path / "selected-python.txt"
    (plugin_root / "scripts" / "hook_client.py").write_text(
        f"import sys\nopen({str(recorded)!r}, 'w', encoding='utf-8').write(sys.executable)\n",
        encoding="utf-8",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"COPILOT_EXTENSIONS_CONTEXT"}
    }
    env["USERPROFILE"] = str(home)
    env["HOME"] = str(home)
    env["COPILOT_PLUGIN_ROOT"] = str(plugin_root)
    env["COPILOT_PROJECT_DIR"] = str(tmp_path)
    proc = subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert recorded.is_file()
    assert Path(recorded.read_text(encoding="utf-8")).resolve() == expected_py.resolve()

    # When payload hook_client.py and apps/agent-worktrees/bin/hook_client.py are both
    # missing under install-footprint=new, degrade to {} instead of executing legacy hook code.
    (plugin_root / "scripts" / "hook_client.py").unlink()
    (plugin_root / "scripts" / "managed-session.ps1").write_text(
        "function Test-ManagedWorktreesSession { param([string]$Raw) return $true }\n",
        encoding="utf-8",
    )
    legacy_ran = tmp_path / "legacy-hook-ran.txt"
    (legacy / "bin").mkdir(parents=True, exist_ok=True)
    (legacy / "bin" / "hook_client.py").write_text(
        f"open({str(legacy_ran)!r}, 'w', encoding='utf-8').write('legacy')\n",
        encoding="utf-8",
    )
    missing_proc = subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert missing_proc.returncode == 0, missing_proc.stderr
    assert missing_proc.stdout.strip() == "{}"
    assert not legacy_ran.exists()


def test_session_start_hook_bash_selects_new_footprint_client_and_degrades_when_absent(
    tmp_path: Path,
) -> None:
    """Bash sessionStart hook in hooks.json must follow install-footprint=new to
    apps/agent-worktrees/bin/hook_client.py and emit {} when that client is absent."""
    import os
    import subprocess

    hooks_data = json.loads((REPO / "plugins/agent-worktrees/hooks.json").read_text(encoding="utf-8"))
    bash_cmd = hooks_data["hooks"]["sessionStart"][0]["bash"]
    assert "install-footprint" in bash_cmd
    assert ".copilot-extensions/apps/agent-worktrees" in bash_cmd
    assert 's="$aw_root/bin/hook_client.py"' in bash_cmd

    if os.name == "nt":
        return
    bash_bin = shutil.which("bash")
    python3_bin = shutil.which("python3")
    if not bash_bin or not python3_bin:
        pytest.skip("bash or python3 not available")

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    plugin_root = tmp_path / "plugin"
    (plugin_root / "scripts").mkdir(parents=True)
    (plugin_root / "scripts" / "managed_session.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    legacy_ran = tmp_path / "legacy-bash-ran.txt"
    (home / ".agent-worktrees" / "bin").mkdir(parents=True)
    (home / ".agent-worktrees" / "bin" / "hook_client.py").write_text(
        f"open({str(legacy_ran)!r}, 'w', encoding='utf-8').write('legacy')\n",
        encoding="utf-8",
    )

    env = {k: v for k, v in os.environ.items() if k != "COPILOT_EXTENSIONS_CONTEXT"}
    env["HOME"] = str(home)
    env["COPILOT_PLUGIN_ROOT"] = str(plugin_root)
    env["COPILOT_PROJECT_DIR"] = str(tmp_path)

    # Case 1: apps/agent-worktrees/bin/hook_client.py missing -> degrades to {}, never runs legacy.
    missing = subprocess.run(
        [bash_bin, "-c", bash_cmd],
        input="{}", env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert missing.returncode == 0, missing.stderr
    assert missing.stdout.strip() == "{}"
    assert not legacy_ran.exists()

    # Case 2: apps/agent-worktrees/bin/hook_client.py present -> executes new-footprint client.
    app_ran = tmp_path / "app-bash-ran.txt"
    app_client = suite / "apps" / "agent-worktrees" / "bin" / "hook_client.py"
    app_client.parent.mkdir(parents=True)
    app_client.write_text(
        f"import sys\nopen({str(app_ran)!r}, 'w', encoding='utf-8').write('app:' + ' '.join(sys.argv[1:]))\n"
        "sys.stdout.write('{}')\n",
        encoding="utf-8",
    )
    present = subprocess.run(
        [bash_bin, "-c", bash_cmd],
        input="{}", env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert present.returncode == 0, present.stderr
    assert app_ran.read_text(encoding="utf-8") == "app:sessionStart"
    assert not legacy_ran.exists()
