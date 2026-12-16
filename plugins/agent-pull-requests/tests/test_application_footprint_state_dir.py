"""Standalone application-footprint slot detection for agent-pull-requests state."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from agent_pull_requests import watch_storage


def test_application_footprint_slot_auto_detects_state_dir_without_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    app_root = home / ".copilot-extensions" / "apps" / "agent-pull-requests"
    venv = app_root / "versions" / "0.15.0-dev1" / ".venv"
    module_file = venv / "Lib" / "site-packages" / "agent_pull_requests" / "watch_storage.py"
    module_file.parent.mkdir(parents=True)
    module_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("AGENT_PULL_REQUESTS_HOME", raising=False)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(watch_storage, "__file__", str(module_file))

    assert watch_storage.state_dir() == app_root.resolve()

    explicit = tmp_path / "explicit-pr-home"
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(explicit))
    assert watch_storage.state_dir() == explicit
