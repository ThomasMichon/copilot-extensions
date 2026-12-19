"""Unit tests for agent_procutil.footprint and its PowerShell/POSIX shell helpers."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agent_procutil import footprint, no_window_kwargs


def test_install_footprint_defaults_to_legacy_and_honors_new_selector(tmp_path: Path) -> None:
    assert footprint.install_footprint(home=tmp_path) == "legacy"
    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")
    assert footprint.install_footprint(home=tmp_path) == "new"
    selector.write_text("legacy\n", encoding="utf-8")
    assert footprint.install_footprint(home=tmp_path) == "legacy"
    selector.write_text("unknown\n", encoding="utf-8")
    assert footprint.install_footprint(home=tmp_path) == "legacy"


def test_peer_root_and_registry_follow_footprint_and_env_overrides(tmp_path: Path) -> None:
    assert footprint.peer_root("agent-bridge", home=tmp_path, env={}) == tmp_path / ".agent-bridge"
    assert footprint.peer_root("worktree-manager", home=tmp_path, env={}) == tmp_path / ".worktree-manager"
    assert footprint.registry_root(home=tmp_path, env={}) == tmp_path / ".agent-worktrees"

    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")
    assert (
        footprint.peer_root("agent-bridge", home=tmp_path, env={})
        == tmp_path / ".copilot-extensions" / "apps" / "agent-bridge"
    )
    assert (
        footprint.peer_state_path("agent-codespaces", "launch-policy.json", home=tmp_path, env={})
        == tmp_path / ".copilot-extensions" / "apps" / "agent-codespaces" / "launch-policy.json"
    )
    assert (
        footprint.registry_root(home=tmp_path, env={})
        == tmp_path / ".copilot-extensions" / "registry"
    )

    custom = tmp_path / "custom-bridge"
    assert (
        footprint.peer_root(
            "agent-bridge", home=tmp_path, env={"AGENT_BRIDGE_INSTALL_DIR": str(custom)},
        )
        == custom
    )
    assert (
        footprint.peer_root(
            "agent-bridge", home=tmp_path, env={"AGENT_BRIDGE_INSTALL_DIR": str(custom)},
            respect_env=False,
        )
        == tmp_path / ".copilot-extensions" / "apps" / "agent-bridge"
    )


def test_running_suite_root_detects_application_slot_prefix(tmp_path: Path) -> None:
    slot_venv = tmp_path / ".copilot-extensions" / "apps" / "agent-bridge" / "versions" / "1.0.0" / ".venv"
    assert footprint.running_suite_root(prefix=slot_venv) == tmp_path / ".copilot-extensions"
    assert footprint.running_suite_root(prefix=tmp_path / ".agent-bridge" / "versions" / "1.0.0") is None


def test_peer_root_rejects_invalid_tool_names(tmp_path: Path) -> None:
    for bad in ("", "../escape", "agent_bridge", "a/b"):
        with pytest.raises(ValueError, match="Invalid copilot-extensions tool name"):
            footprint.peer_root(bad, home=tmp_path, env={})


def test_resolve_slot_python_and_peer_command_prefer_current_and_fallback_lkg(tmp_path: Path) -> None:
    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")

    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    rel_py = Path(".venv") / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    v1_py = app_root / "versions" / "1.0.0" / rel_py
    v1_py.parent.mkdir(parents=True)
    v1_py.write_bytes(b"")
    (app_root / "current-version").write_text("2.0.0\n", encoding="utf-8")
    (app_root / "last-known-good").write_text("1.0.0\n", encoding="utf-8")

    assert footprint.resolve_slot_python(app_root) == v1_py
    cmd = footprint.resolve_peer_command("agent-worktrees", home=tmp_path, env={})
    assert cmd == [str(v1_py), "-I", "-X", "utf8", "-B", "-m", "agent_worktrees"]

    v2_py = app_root / "versions" / "2.0.0" / rel_py
    v2_py.parent.mkdir(parents=True)
    v2_py.write_bytes(b"")
    assert footprint.resolve_slot_python(app_root) == v2_py


def test_launch_peer_runs_resolved_command_headlessly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(footprint, "resolve_peer_command", lambda *a, **kw: [sys.executable, "-m", "agent_bridge"])
    monkeypatch.setattr(footprint.subprocess, "run", fake_run)
    res = footprint.launch_peer("agent-bridge", ["status", "--json"], env={}, capture_output=True)
    assert res.returncode == 0
    assert len(captured) == 1
    argv, kwargs = captured[0]
    assert argv == [sys.executable, "-m", "agent_bridge", "status", "--json"]
    if os.name == "nt":
        assert kwargs.get("creationflags") == no_window_kwargs()["creationflags"]


@pytest.mark.skipif(os.name != "nt", reason="PowerShell helper test runs on Windows")
def test_powershell_footprint_helper_matches_python_contract(tmp_path: Path) -> None:
    helper = Path(footprint.__file__).with_name("footprint_paths.ps1")
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    assert shell is not None
    script = (
        f". '{helper}'; "
        f"$l = Resolve-CopilotExtensionRoot -Name 'agent-worktrees' -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"$lr = Resolve-CopilotExtensionsRegistry -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"New-Item -ItemType Directory -Force -Path '{tmp_path}\\.copilot-extensions' | Out-Null; "
        f"Set-Content -LiteralPath '{tmp_path}\\.copilot-extensions\\install-footprint' -Value 'new' -NoNewline; "
        f"$n = Resolve-CopilotExtensionRoot -Name 'agent-worktrees' -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"$nr = Resolve-CopilotExtensionsRegistry -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"Write-Output \"$l|$lr|$n|$nr\""
    )
    proc = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, check=True, timeout=15, **no_window_kwargs(),
    )
    legacy_root, legacy_reg, new_root, new_reg = proc.stdout.strip().splitlines()[-1].split("|")
    assert Path(legacy_root) == tmp_path / ".agent-worktrees"
    assert Path(legacy_reg) == tmp_path / ".agent-worktrees"
    assert Path(new_root) == tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    assert Path(new_reg) == tmp_path / ".copilot-extensions" / "registry"
