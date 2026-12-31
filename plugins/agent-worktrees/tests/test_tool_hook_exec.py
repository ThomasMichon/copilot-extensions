"""Native exec transport preserves decisions and never replays a started client."""

from __future__ import annotations

import json
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest
from agent_procutil import no_window_kwargs
from agent_worktrees.hook_ipc import HookIpcServer

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows exec transport")
PLUGIN = Path(__file__).resolve().parents[1]


def _run(
    tmp_path: Path, event: str, *, client: str | None, python: bool = True,
    version: tuple[int, int, int] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    plugin = tmp_path / "plugin with spaces"
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True)
    for name in ("tool-hook.cmd", "tool-hook-fallback.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    if client is not None:
        (scripts / "hook_client.py").write_text(client, encoding="utf-8")
    if version is not None:
        source = (PLUGIN / "scripts/hook_client.py").read_text(encoding="utf-8")
        ast.parse(source, feature_version=version[:2])
        target = scripts / "compat_client.py"
        target.write_text(source, encoding="utf-8")
        (scripts / "hook_client.py").write_text(
            f"import runpy, sys\nsys.version_info = {version!r}\n"
            f"runpy.run_path({str(target)!r}, run_name='__main__')\n", encoding="utf-8",
        )
    (scripts / "pre-tool-hook.ps1").write_text(
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n"
        "$reader=[IO.StreamReader]::new([Console]::OpenStandardInput(),[Text.UTF8Encoding]::new($false,$true),$false)\n"
        "try { [Console]::Out.Write($reader.ReadToEnd()) } finally { $reader.Dispose() }\n",
        encoding="utf-8",
    )
    (scripts / "post-tool-hook.ps1").write_text(
        "function Invoke-PostToolHook { param([string]$Raw) "
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "[Console]::Out.Write($Raw) }\n", encoding="utf-8",
    )
    alias = tmp_path / "WindowsApps"
    alias.mkdir()
    (alias / "python.exe").write_bytes(b"not an executable")
    (alias / "python3.exe").write_bytes(b"not an executable")
    environment = dict(os.environ)
    environment.update(
        COPILOT_PLUGIN_ROOT=str(plugin), USERPROFILE=str(tmp_path), HOME=str(tmp_path),
        PATH=(str(Path(sys.executable).parent) if python else str(alias)),
    )
    payload = json.dumps({
        "permissionDecision": "deny", "permissionDecisionReason": "fixture",
        "toolArgs": {"command": "echo \u00e9\nsecond line"},
    }, ensure_ascii=False)
    entries = json.loads((PLUGIN / "hooks.json").read_text())["hooks"][event]
    (entry,) = [item for item in entries if "exec" in item]
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"), *entry["args"]],
        input=payload, text=True, encoding="utf-8", capture_output=True,
        cwd=tmp_path, env=environment, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    return result, payload


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_exec_passes_stdin_and_decision_unchanged(tmp_path: Path, event: str) -> None:
    result, payload = _run(
        tmp_path, event, client="import sys\nsys.stdout.write(sys.stdin.read())\n",
    )
    assert result.stdout == payload
    assert result.stderr == ""


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("missing", ["python", "client"])
def test_exec_uses_native_fallback_before_consuming_stdin(
    tmp_path: Path, event: str, missing: str,
) -> None:
    result, payload = _run(
        tmp_path, event, python=missing != "python",
        client=None if missing == "client" else "raise AssertionError('alias must be skipped')\n",
    )
    assert result.stdout == payload
    assert result.stderr == ""


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_failed_client_is_not_replayed_or_replaced(tmp_path: Path, event: str) -> None:
    result, _ = _run(
        tmp_path, event,
        client=(
            "import sys\nsys.stdout.write('{\"additionalContext\":\"partial\"}')\n"
            "sys.exit(1)\n"
        ),
    )
    assert result.stdout == '{"additionalContext":"partial"}'
    assert "no retry was run" in result.stderr


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
def test_incompatible_interpreter_delegates_before_consuming_stdin(tmp_path: Path, event: str) -> None:
    result, payload = _run(tmp_path, event, client=None, version=(3, 8, 20))
    assert result.stdout == payload
    assert result.stderr == ""


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("layout", ["new_venv", "legacy_direct"])
def test_exec_discovers_installed_worktrees_venv_when_path_has_no_python(
    tmp_path: Path, event: str, layout: str,
) -> None:
    slot = "1.0.0-test"
    if layout == "new_venv":
        app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
        venv_root = app_root / "versions" / slot / ".venv"
    else:
        app_root = tmp_path / ".agent-worktrees"
        venv_root = app_root / "versions" / slot
    venv_scripts = venv_root / "Scripts"
    venv_scripts.mkdir(parents=True)
    (app_root / "current-version").write_text(f"{slot}\n", encoding="utf-8")
    shutil.copyfile(sys.executable, venv_scripts / "python.exe")
    exe_dir = Path(sys.executable).parent
    pyvenv_cfg = exe_dir.parent / "pyvenv.cfg"
    if pyvenv_cfg.is_file():
        shutil.copyfile(pyvenv_cfg, venv_root / "pyvenv.cfg")
    for dll in exe_dir.glob("python*.dll"):
        shutil.copyfile(dll, venv_scripts / dll.name)
    marker = f"from-{layout}-fastpath"
    result, _ = _run(
        tmp_path, event, python=False,
        client=f"import sys\nsys.stdout.write({marker!r})\n",
    )
    assert result.stdout == marker
    assert result.stderr == ""


def _managed_environment(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    profile, workspace = tmp_path / "profile", tmp_path / "consumer"
    selected = profile / "registry"
    git_dir = workspace / ".git"
    for folder in ("objects", "refs"):
        (git_dir / folder).mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for home in (profile, selected):
        registry = home / ".agent-worktrees"
        registry.mkdir(parents=True)
        (registry / "projects.yaml").write_text('{"projects":{"fixture":{}}}', encoding="utf-8")
        (registry / "repos.yaml").write_text(json.dumps({
            "repos": {"fixture": {platform: str(workspace) for platform in ("windows", "linux", "wsl")}},
        }), encoding="utf-8")
        (home / ".copilot" / "session-state" / "exec-fixture").mkdir(parents=True)
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("AGENT_", "COPILOT_", "CROSS_REPO_", "ANCHOR_WRITE_", "PR_SUPERSEDE_"))
        and key not in {"PYTHONPATH", "PRETOOL_KILLSWITCH_STATE_FILE"}
    }
    environment.update(
        HOME=str(profile), USERPROFILE=str(profile), AGENT_HOME="registry",
        COPILOT_PLUGIN_ROOT=str(PLUGIN), COPILOT_AGENT_SESSION_ID="exec-fixture",
        COPILOT_PROJECT_DIR=str(workspace),
        PRETOOL_KILLSWITCH_STATE_FILE=str(profile / "absent-killswitch.json"),
        PATH=str(Path(sys.executable).parent), PR_SUPERSEDE_GUARD_MODE="deny",
    )
    return profile, selected, workspace, environment


def _run_client(event: str, payload: dict[str, object], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    entries = json.loads((PLUGIN / "hooks.json").read_text())["hooks"][event]
    (entry,) = [item for item in entries if "exec" in item]
    return subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"), *entry["args"]],
        input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True,
        cwd=environment["USERPROFILE"], env=environment, timeout=30, **no_window_kwargs(),
    )


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("relative", [False, True])
def test_real_exec_admits_selected_registry_without_moving_session_state(
    tmp_path: Path, event: str, relative: bool,
) -> None:
    profile, selected, workspace, environment = _managed_environment(tmp_path)
    environment["AGENT_HOME"] = "registry" if relative else str(selected)

    def answer(name: str) -> Callable[[str, dict[str, Any], float], dict[str, Any]]:
        return lambda kind, payload, deadline: {"additionalContext": name}

    servers = {name: HookIpcServer(answer(name)) for name in ("profile", "selected")}
    try:
        for name, home in (("profile", profile), ("selected", selected)):
            servers[name].start()
            (home / ".agent-worktrees" / "status-monitor.lock").write_text(
                json.dumps(servers[name].rendezvous()), encoding="utf-8",
            )
        result = _run_client(event, {
            "toolName": "powershell", "workingDirectory": str(workspace),
            "toolArgs": {"command": "Set-Content file.txt value"},
        }, environment)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"additionalContext": "selected"}
        marker = Path(".copilot/session-state/exec-fixture/agent-worktrees/managed-session.json")
        assert (profile / marker).is_file()
        assert not (selected / marker).exists()
    finally:
        for server in servers.values():
            server.close()


@pytest.mark.parametrize("cwd_source", ["cwd", "workingDirectory", "environment"])
def test_real_exec_local_policy_uses_event_workspace(tmp_path: Path, cwd_source: str) -> None:
    _, selected, workspace, environment = _managed_environment(tmp_path)
    environment["AGENT_HOME"] = str(selected)
    config = workspace / ".agent-worktrees" / "config.yaml"
    config.parent.mkdir()
    config.write_text("stateless: true\n", encoding="utf-8")
    payload: dict[str, object] = {
        "toolName": "powershell",
        "toolArgs": {"command": f'gh pr close 42; Set-Content "{workspace / "efforts" / "note.md"}" x'},
    }
    if cwd_source != "environment":
        payload[cwd_source] = str(workspace)
        environment["COPILOT_PROJECT_DIR"] = environment["USERPROFILE"]
    if cwd_source == "cwd":
        payload["workingDirectory"] = environment["USERPROFILE"]
    result = _run_client("preToolUse", payload, environment)
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout)
    assert decision["permissionDecision"] == "deny"
    assert "stateless" in decision["permissionDecisionReason"].lower()


@pytest.mark.parametrize("base_repo", [False, True])
def test_real_exec_compound_command_respects_json_anchor_registry(tmp_path: Path, base_repo: bool) -> None:
    _, selected, workspace, environment = _managed_environment(tmp_path)
    environment["AGENT_HOME"] = str(selected)
    environment["ANCHOR_WRITE_GUARD_MODE"] = "deny"
    registry = selected / ".agent-worktrees"
    (registry / "repos.yaml").write_text(json.dumps({
        "repos": {"fixture": {"class": "worktree", "windows": str(workspace)}},
    }), encoding="utf-8")
    (registry / "projects.yaml").write_text(json.dumps({
        "projects": {"fixture": {"base_repo": base_repo}},
    }), encoding="utf-8")
    result = _run_client("preToolUse", {
        "toolName": "powershell", "cwd": str(workspace),
        "toolArgs": {"command": f'gh pr close 42; Set-Content "{workspace / "file.txt"}" x'},
    }, environment)
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout)
    if base_repo:
        assert decision.get("permissionDecision") != "deny"
        assert "supersede SDK unavailable" in decision["additionalContext"]
    else:
        assert decision["permissionDecision"] == "deny"
        assert "anchor" in decision["permissionDecisionReason"].lower()


@pytest.mark.parametrize("event", ["preToolUse", "postToolUse"])
@pytest.mark.parametrize("footprint", ["new", "legacy"])
def test_exec_prefers_installed_worktrees_venv_over_older_path_python(
    tmp_path: Path, event: str, footprint: str,
) -> None:
    """Installed slot Python wins over ambient PATH Python (e.g. system Python 3.9)."""
    plugin = tmp_path / "plugin"
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True)
    for name in ("tool-hook.cmd", "tool-hook-fallback.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    (scripts / "hook_client.py").write_text(
        "import json, sys\n"
        "sys.stdout.write(json.dumps({'exe': sys.executable, 'stdin': sys.stdin.read()}))\n",
        encoding="utf-8",
    )
    (scripts / "pre-tool-hook.ps1").write_text("throw 'fallback must not run'\n", encoding="utf-8")
    (scripts / "post-tool-hook.ps1").write_text("throw 'fallback must not run'\n", encoding="utf-8")

    slot = "1.99.0-test"
    ce_dir = tmp_path / ".copilot-extensions"
    ce_dir.mkdir(parents=True)
    (ce_dir / "install-footprint").write_text(f"{footprint}\n", encoding="utf-8")
    app_root = (
        ce_dir / "apps" / "agent-worktrees"
        if footprint == "new"
        else tmp_path / ".agent-worktrees"
    )
    venv_root = app_root / "versions" / slot / (".venv" if footprint == "new" else "")
    venv_scripts = venv_root / "Scripts"
    venv_scripts.mkdir(parents=True)
    (app_root / "current-version").write_text(f"{slot}\n", encoding="utf-8")
    shutil.copyfile(sys.executable, venv_scripts / "python.exe")
    exe_dir = Path(sys.executable).parent
    pyvenv_cfg = exe_dir.parent / "pyvenv.cfg"
    if pyvenv_cfg.is_file():
        shutil.copyfile(pyvenv_cfg, venv_root / "pyvenv.cfg")
    for dll in exe_dir.glob("python*.dll"):
        shutil.copyfile(dll, venv_scripts / dll.name)

    # Place a bogus python.exe first on PATH to simulate an unusable/old system Python.
    bad_path_dir = tmp_path / "bad-system-python"
    bad_path_dir.mkdir()
    (bad_path_dir / "python.exe").write_bytes(b"not-a-valid-python")

    env = dict(os.environ)
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    env.update(
        COPILOT_PLUGIN_ROOT=str(plugin),
        USERPROFILE=str(tmp_path),
        HOME=str(tmp_path),
        PATH=str(bad_path_dir),
    )
    entries = json.loads((PLUGIN / "hooks.json").read_text())["hooks"][event]
    (entry,) = [item for item in entries if "exec" in item]
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"), *entry["args"]],
        input='{"ok":true}', text=True, encoding="utf-8", capture_output=True,
        cwd=tmp_path, env=env, timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    observed = json.loads(result.stdout)
    assert Path(observed["exe"]).samefile(venv_scripts / "python.exe")
    assert observed["stdin"] == '{"ok":true}'


def test_exec_skips_profile_venv_under_installation_context(tmp_path: Path) -> None:
    """When COPILOT_EXTENSIONS_CONTEXT is set, tool-hook.cmd must not use profile venv."""
    plugin = tmp_path / "plugin"
    scripts = plugin / "scripts"
    scripts.mkdir(parents=True)
    for name in ("tool-hook.cmd", "tool-hook-fallback.ps1"):
        shutil.copyfile(PLUGIN / "scripts" / name, scripts / name)
    (scripts / "hook_client.py").write_text(
        "import sys\nsys.stdout.write(sys.executable)\n", encoding="utf-8",
    )
    # Plant a broken profile venv that would fail if selected under context isolation.
    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    bad_venv = app_root / "versions" / "1.0" / ".venv" / "Scripts"
    bad_venv.mkdir(parents=True)
    (app_root / "current-version").write_text("1.0\n", encoding="utf-8")
    (bad_venv / "python.exe").write_bytes(b"profile-venv-must-not-run")

    env = dict(os.environ)
    env.update(
        COPILOT_PLUGIN_ROOT=str(plugin),
        COPILOT_EXTENSIONS_CONTEXT=str(tmp_path / "cell" / "plugins" / "agent-worktrees" / "install.json"),
        USERPROFILE=str(tmp_path),
        HOME=str(tmp_path),
        PATH=str(Path(sys.executable).parent),
    )
    entries = json.loads((PLUGIN / "hooks.json").read_text())["hooks"]["preToolUse"]
    (entry,) = [item for item in entries if "exec" in item]
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"), *entry["args"]],
        input="{}", text=True, encoding="utf-8", capture_output=True,
        cwd=tmp_path, env=env, timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).samefile(Path(sys.executable))


def test_hook_native_tool_prefilters_preserve_guard_superset() -> None:
    """Fast pre-filters skip guard imports on non-matching commands without false negatives."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_test_hook_native_tool", PLUGIN / "scripts" / "hook_native_tool.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # may_need_pr_observations
    assert not mod.may_need_pr_observations({"toolName": "powershell", "toolArgs": {"command": "git status"}})
    assert not mod.may_need_pr_observations({"toolName": "edit", "toolArgs": {"path": "a.py"}})
    assert mod.may_need_pr_observations({"toolName": "powershell", "toolArgs": {"command": "gh pr close 42"}})
    assert mod.may_need_pr_observations({"toolName": "bash", "toolArgs": {"command": "gh pr cl\\\nose 42"}})
    assert mod.may_need_pr_observations({"toolName": "powershell", "toolArgs": '{"command":"gh api repos/o/r/pulls/7 -f state=closed"}'})
    assert mod.may_need_pr_observations({"toolCalls": [{"name": "powershell", "args": {"command": "git status"}}]})

    # may_be_irrelevant_pre
    assert not mod.may_be_irrelevant_pre({"toolName": "powershell", "toolArgs": {"command": "git status"}})
    assert not mod.may_be_irrelevant_pre({"toolName": "powershell", "toolArgs": {"command": "Set-Content a.txt x"}})
    assert not mod.may_be_irrelevant_pre({"toolName": "edit", "toolArgs": {"path": "a.py"}})
    assert mod.may_be_irrelevant_pre({"toolName": "powershell", "toolArgs": {"command": "  Get-Date"}})
    assert mod.may_be_irrelevant_pre({"toolName": "bash", "toolArgs": {"command": "ls -la"}})
    assert mod.may_be_irrelevant_pre({"toolName": "view", "toolArgs": {"path": "a.py"}})
    assert mod.may_be_irrelevant_pre({"toolCalls": [{"name": "view", "args": {}}]})

