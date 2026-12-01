"""Ordinary project updates must not ask a stale Manager to verify its successor."""

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import manager_recovery, update_cli


@pytest.mark.parametrize("valid", [True, False], ids=["published-release", "invalid-release"])
def test_project_update_admits_release_before_manager_handoff(tmp_path: Path, monkeypatch, valid: bool):
    root = tmp_path / "manager"
    root.mkdir()
    selector = root / "current-version"
    selector.write_text("0.7.251-dev1", encoding="utf-8")
    command = (str(tmp_path / "registered-manager"),)
    calls = []

    def prepare(selected, project):
        assert tuple(selected) == command and project == "example"
        calls.append("preparation")
        if not valid:
            raise ValueError("artifact digest mismatch")
        selector.write_text("0.7.261-dev1", encoding="utf-8")

    def handoff(selected, project, *, subcommand):
        assert tuple(selected) == command and project == "example" and subcommand == ["update"]
        calls.append("manager")
        assert selector.read_text(encoding="utf-8") == "0.7.261-dev1"
        return 0

    monkeypatch.setattr(update_cli, "_usable_worktree_manager", lambda: command)
    monkeypatch.setattr(update_cli.cfg, "active_project", lambda: "example")
    monkeypatch.setattr(update_cli, "_core", lambda: SimpleNamespace())
    monkeypatch.setattr(update_cli, "_invocation_update_context", lambda: None)
    monkeypatch.setattr(update_cli, "_exec_worktree_manager", handoff)
    monkeypatch.setattr(manager_recovery, "prepare_project_manager_release", prepare, raising=False)
    result = update_cli.manager_handoff(argparse.Namespace())
    assert result == (0 if valid else 1)
    assert calls == (["preparation", "manager"] if valid else ["preparation"])
    if not valid:
        assert selector.read_text(encoding="utf-8") == "0.7.251-dev1"
