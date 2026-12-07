"""Tests for COPILOT_HOME support in harness_state and plugin_contracts."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from worktree_manager import harness_state, plugin_contracts


def test_harness_state_copilot_home_honors_absolute_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "custom-copilot"
    custom.mkdir()
    (custom / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"demo@market": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(custom))
    assert harness_state.copilot_home() == custom
    assert harness_state.user_settings()["enabledPlugins"] == {"demo@market": True}
    assert plugin_contracts.installed_plugins_dir() == custom / "installed-plugins"


def test_harness_state_copilot_home_ignores_relative_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_HOME", "relative/.copilot")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert harness_state.copilot_home() == harness_state.home() / ".copilot"
    assert harness_state.copilot_home(tmp_path) == tmp_path / ".copilot"
