"""Unit tests for agent_procutil.footprint and its PowerShell/POSIX shell helpers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agent_procutil import footprint, no_window_kwargs


def _write_complete_marker(slot: Path, version: str) -> None:
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-12-19T00:00:00Z", "pid": 1234}),
        encoding="utf-8",
    )


def test_install_footprint_defaults_to_legacy_and_enforces_exact_selector(tmp_path: Path) -> None:
    assert footprint.read_install_footprint_selector(home=tmp_path) == "absent"
    assert footprint.install_footprint(home=tmp_path) == "legacy"

    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    for valid_new in (b"new", b"new\n", b"new\r\n"):
        selector.write_bytes(valid_new)
        assert footprint.read_install_footprint_selector(home=tmp_path) == "new"
        assert footprint.install_footprint(home=tmp_path) == "new"

    for valid_legacy in (b"legacy", b"legacy\n", b"legacy\r\n"):
        selector.write_bytes(valid_legacy)
        assert footprint.read_install_footprint_selector(home=tmp_path) == "legacy"
        assert footprint.install_footprint(home=tmp_path) == "legacy"

    for malformed in (b"NEW\n", b"n e w\n", b"new \n", b"new\n\n", b"unknown\n", b"\xff\xfe", b"new" + b" " * 70):
        selector.write_bytes(malformed)
        assert footprint.read_install_footprint_selector(home=tmp_path) == "invalid"
        assert footprint.install_footprint(home=tmp_path) == "legacy"
        with pytest.raises(ValueError, match="Invalid install-footprint selector"):
            footprint.install_footprint(home=tmp_path, strict=True)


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
    # SSH carriers stay in their legacy roots under new footprint unless explicitly overridden.
    assert footprint.peer_root("agent-ssh", home=tmp_path, env={}) == tmp_path / ".agent-ssh"
    assert footprint.peer_root("agent-ssh-service", home=tmp_path, env={}) == tmp_path / ".agent-ssh-service"
    assert footprint.TOOL_MODULES["agent-remote-driver"] == "agent_remote_driver_app"

    # AGENT_WORKTREES_HOME overrides registry_root only, never agent-worktrees app root.
    custom_reg = tmp_path / "custom-registry"
    assert (
        footprint.registry_root(home=tmp_path, env={"AGENT_WORKTREES_HOME": str(custom_reg)})
        == custom_reg
    )
    assert (
        footprint.peer_root("agent-worktrees", home=tmp_path, env={"AGENT_WORKTREES_HOME": str(custom_reg)})
        == tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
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


def test_running_suite_root_and_rollback_selector_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_home = tmp_path / "profile"
    profile_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile_home))
    for var in ("AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_HOME", "AGENT_WORKTREES_HOME", "AGENT_WORKTREES_ROOT"):
        monkeypatch.delenv(var, raising=False)

    # Retained process inside profile's app slot after rollback to legacy must follow selector.
    retained_venv = profile_home / ".copilot-extensions" / "apps" / "agent-bridge" / "versions" / "1.0.0" / ".venv"
    assert footprint.running_suite_root(prefix=retained_venv) == profile_home / ".copilot-extensions"
    assert footprint.running_suite_root(prefix=tmp_path / ".agent-bridge" / "versions" / "1.0.0") is None
    assert footprint.peer_root("agent-bridge", prefix=retained_venv) == profile_home / ".agent-bridge"
    assert footprint.registry_root(prefix=retained_venv) == profile_home / ".agent-worktrees"

    # Explicitly scoped installation outside profile suite stays scoped.
    scoped_suite = tmp_path / "isolated-suite"
    scoped_venv = scoped_suite / "apps" / "agent-bridge" / "versions" / "1.0.0" / ".venv"
    assert footprint.peer_root("agent-bridge", prefix=scoped_venv) == scoped_suite / "apps" / "agent-bridge"
    assert footprint.registry_root(prefix=scoped_venv) == scoped_suite / "registry"


def test_peer_root_rejects_invalid_tool_names(tmp_path: Path) -> None:
    for bad in ("", "../escape", "agent_bridge", "a/b"):
        with pytest.raises(ValueError, match="Invalid copilot-extensions tool name"):
            footprint.peer_root(bad, home=tmp_path, env={})


def test_resolve_slot_python_requires_completed_slot_and_falls_back_to_lkg(tmp_path: Path) -> None:
    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)
    selector.write_text("new\n", encoding="utf-8")

    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    rel_py = Path(".venv") / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    v1_slot = app_root / "versions" / "1.0.0"
    v1_py = v1_slot / rel_py
    v1_py.parent.mkdir(parents=True)
    v1_py.write_bytes(b"")
    if os.name != "nt":
        v1_py.chmod(0o755)
    _write_complete_marker(v1_slot, "1.0.0")

    # Incomplete 2.0.0 slot has a Python file but no completion marker -> must be skipped.
    v2_slot = app_root / "versions" / "2.0.0"
    v2_py = v2_slot / rel_py
    v2_py.parent.mkdir(parents=True)
    v2_py.write_bytes(b"")
    if os.name != "nt":
        v2_py.chmod(0o755)

    (app_root / "current-version").write_text("2.0.0\n", encoding="utf-8")
    (app_root / "last-known-good").write_text("1.0.0\n", encoding="utf-8")

    assert footprint.resolve_slot_python(app_root) == v1_py
    cmd = footprint.resolve_peer_command("agent-worktrees", home=tmp_path, env={})
    assert cmd == [str(v1_py), "-I", "-X", "utf8", "-B", "-m", "agent_worktrees"]

    # Once 2.0.0 writes a valid completion marker, current-version wins.
    _write_complete_marker(v2_slot, "2.0.0")
    assert footprint.resolve_slot_python(app_root) == v2_py

    # When a slot carries .runtime-bootstrap/runtime_launcher.py, peer commands route through it.
    bootstrap = v2_slot / ".runtime-bootstrap" / "runtime_launcher.py"
    bootstrap.parent.mkdir(parents=True)
    bootstrap.write_text("# bootstrap\n", encoding="utf-8")
    assert footprint.resolve_peer_command("agent-worktrees", home=tmp_path, env={}) == [
        str(v2_py), "-I", "-S", "-X", "utf8", "-B", str(bootstrap), "-m", "agent_worktrees",
    ]

    # On POSIX, a non-executable current Python falls back to executable last-known-good.
    if os.name != "nt":
        v2_py.chmod(0o644)
        assert footprint.resolve_slot_python(app_root) == v1_py
        v2_py.chmod(0o755)

    # Without explicit markers, resolve_slot_python returns None consistently across all consumers.
    (app_root / "current-version").unlink()
    (app_root / "last-known-good").unlink()
    assert footprint.resolve_slot_python(app_root) is None


def test_launch_peer_runs_resolved_command_headlessly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(footprint, "resolve_peer_command", lambda *a, **kw: [sys.executable, "-m", "agent_bridge"])
    monkeypatch.setattr(subprocess, "run", fake_run)
    res = footprint.launch_peer(
        "agent-bridge", ["status", "--json"],
        env={"AGENT_BRIDGE_INSTALL_DIR": "/tmp/conflicting"}, respect_env=False, capture_output=True,
    )
    assert res.returncode == 0
    assert len(captured) == 1
    argv, kwargs = captured[0]
    assert argv == [sys.executable, "-m", "agent_bridge", "status", "--json"]
    assert "AGENT_BRIDGE_INSTALL_DIR" not in kwargs["env"]  # type: ignore[operator]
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
        f"Set-Content -LiteralPath '{tmp_path}\\.copilot-extensions\\install-footprint' -Value 'NEW' -NoNewline; "
        f"$bad = Get-CopilotExtensionsFootprint -HomeDir '{tmp_path}'; "
        f"Set-Content -LiteralPath '{tmp_path}\\.copilot-extensions\\install-footprint' -Value 'new' -NoNewline; "
        f"$n = Resolve-CopilotExtensionRoot -Name 'agent-worktrees' -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"$nr = Resolve-CopilotExtensionsRegistry -HomeDir '{tmp_path}' -IgnoreEnv; "
        f"Write-Output \"$l|$lr|$bad|$n|$nr\""
    )
    proc = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, check=True, timeout=15, **no_window_kwargs(),
    )
    legacy_root, legacy_reg, bad_sel, new_root, new_reg = proc.stdout.strip().splitlines()[-1].split("|")
    assert Path(legacy_root) == tmp_path / ".agent-worktrees"
    assert Path(legacy_reg) == tmp_path / ".agent-worktrees"
    assert bad_sel == "legacy"
    assert Path(new_root) == tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    assert Path(new_reg) == tmp_path / ".copilot-extensions" / "registry"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell helper test runs on POSIX")
def test_posix_footprint_helper_rejects_malformed_selectors(tmp_path: Path) -> None:
    sh = shutil.which("sh") or shutil.which("bash")
    assert sh is not None
    helper = Path(footprint.__file__).with_name("footprint_paths.sh")
    selector = tmp_path / ".copilot-extensions" / "install-footprint"
    selector.parent.mkdir(parents=True)

    def run_sh(body: str, extra_env: dict[str, str] | None = None) -> str:
        env = {**os.environ, **(extra_env or {})}
        env.pop("AGENT_WORKTREES_ROOT", None)
        proc = subprocess.run(
            [sh, "-c", f'. "{helper.as_posix()}" && {body}'],
            capture_output=True, text=True, check=True, timeout=15, env=env, **no_window_kwargs(),
        )
        return str(proc.stdout).strip()

    home_arg = tmp_path.as_posix()
    for bad in (b"n e w\n", b"NEW\n", b"new\n\n", b"new\x00\n"):
        selector.write_bytes(bad)
        assert run_sh(f'copilot_extensions_footprint "{home_arg}"') == "legacy"
    for good in (b"new", b"new\n", b"new\r\n"):
        selector.write_bytes(good)
        assert run_sh(f'copilot_extensions_footprint "{home_arg}"') == "new"
    # AGENT_WORKTREES_HOME must not override the agent-worktrees app root.
    assert run_sh(
        f'resolve_copilot_extension_root agent-worktrees "{home_arg}"',
        extra_env={"AGENT_WORKTREES_HOME": "/tmp/custom-reg"},
    ).endswith("/.copilot-extensions/apps/agent-worktrees")
