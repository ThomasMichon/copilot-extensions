"""Core discovery on a clean new-footprint install that has no migration receipt."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from _installation_context_fixtures import patch_profile
from worktree_manager import agent_plugin_runtime
from worktree_manager.core_install import core_status


@pytest.fixture(autouse=True)
def isolated_core_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    patch_profile(monkeypatch, agent_plugin_runtime, tmp_path)


def _new_footprint_app(home: Path) -> tuple[Path, Path]:
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    root = suite / "apps" / "agent-worktrees"
    slot = root / "versions" / "1.2.3"
    python = slot / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    (slot / ".install-complete.json").write_text("{}", encoding="utf-8")
    (root / "current-version").write_text(slot.name, encoding="utf-8")
    (root / "deploy-manifest.json").write_text(json.dumps({
        "service": "agent-worktrees", "source": {"plugin": "agent-worktrees"},
    }), encoding="utf-8")
    return root, python


def _retired_legacy_runtime(home: Path) -> None:
    (home / ".agent-worktrees" / ".venv").mkdir(parents=True)


def test_core_status_finds_complete_app_slot_without_a_migration_receipt(tmp_path: Path) -> None:
    root, _ = _new_footprint_app(tmp_path)
    _retired_legacy_runtime(tmp_path)
    assert not (tmp_path / ".copilot-extensions" / "footprint-migration").exists()
    status = core_status(home=tmp_path)
    assert status.installed
    assert status.runtime_dir == str(root)


@pytest.mark.parametrize("damage", ["python", "install-complete", "marker"])
def test_core_status_still_fails_closed_for_a_damaged_app_slot(tmp_path: Path, damage: str) -> None:
    root, python = _new_footprint_app(tmp_path)
    _retired_legacy_runtime(tmp_path)
    slot = root / "versions" / "1.2.3"
    if damage == "python":
        python.unlink()
    elif damage == "install-complete":
        (slot / ".install-complete.json").unlink()
    else:
        (root / "current-version").write_text("..\\evil", encoding="utf-8")
    status = core_status(home=tmp_path)
    assert not status.installed
    assert status.state == "partial"
