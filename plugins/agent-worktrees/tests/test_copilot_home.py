"""Regression tests for COPILOT_HOME relocation across agent-worktrees."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from agent_worktrees import (
    config as cfg,
    copilot_identity,
    copilot_launch_prefs,
    permissions,
    sessions,
    status_monitor_runtime,
)

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str) -> ModuleType:
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_copilot_home_honors_absolute_env_and_ignores_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "custom-copilot"
    custom.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(custom))

    assert cfg.copilot_home() == custom
    assert sessions._session_state_dir() == custom / "session-state"
    assert permissions._copilot_dir() == custom
    assert copilot_identity._copilot_home() == custom
    assert status_monitor_runtime._monitor_session_state_handoff_path("sid-1") == (
        custom / "session-state" / "sid-1" / "handoff-request.json"
    )
    assert "COPILOT_HOME" not in status_monitor_runtime._DAEMON_PATH_ENV_KEYS
    daemon_env = status_monitor_runtime._daemon_environment()
    assert daemon_env.get("COPILOT_HOME") == str(custom)

    (custom / "settings.json").write_text(json.dumps({"model": "gpt-test"}), encoding="utf-8")
    assert copilot_launch_prefs._user_copilot_settings() == {"model": "gpt-test"}

    # Relative COPILOT_HOME is ignored by foreground and not anchored by daemon_environment.
    monkeypatch.setenv("COPILOT_HOME", "relative/copilot")
    assert cfg.copilot_home() != Path("relative/copilot")
    assert cfg.copilot_home().name == ".copilot"
    assert status_monitor_runtime._daemon_environment().get("COPILOT_HOME") == "relative/copilot"


def test_managed_session_marker_honors_copilot_home_and_rejects_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed = _load_script("managed_session")
    custom = tmp_path / "q-copilot"
    session_dir = custom / "session-state" / "sess-1"
    session_dir.mkdir(parents=True)
    monkeypatch.setenv("COPILOT_HOME", str(custom))

    marker = managed._session_marker("sess-1", None)
    assert marker == session_dir / "agent-worktrees" / "managed-session.json"

    # Explicit home override stays isolated from ambient COPILOT_HOME.
    explicit_home = tmp_path / "explicit-home"
    explicit_session = explicit_home / ".copilot" / "session-state" / "sess-1"
    explicit_session.mkdir(parents=True)
    assert managed._session_marker("sess-1", explicit_home) == (
        explicit_session / "agent-worktrees" / "managed-session.json"
    )

    # Relative COPILOT_HOME fails closed.
    monkeypatch.setenv("COPILOT_HOME", "relative/copilot")
    assert managed._session_marker("sess-1", None) is None


def test_hook_runtime_guidance_target_honors_copilot_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _load_script("hook_runtime")
    custom = tmp_path / "q-copilot"
    monkeypatch.setenv("COPILOT_HOME", str(custom))

    target = runtime.guidance_target(Path.home(), "sess-guidance-1")
    assert target == (
        custom / "session-state" / "sess-guidance-1"
        / "instructions" / "agent-worktrees" / "session-guidance.instructions.md"
    )

    # Relative COPILOT_HOME fails closed.
    monkeypatch.setenv("COPILOT_HOME", "relative/copilot")
    assert runtime.guidance_target(Path.home(), "sess-guidance-1") is None
