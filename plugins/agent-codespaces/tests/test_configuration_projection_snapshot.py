"""Qualify and use the same delivered configuration observation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_codespaces import configuration_layers_adapter as adapter, worktrees


def test_codespace_qualifies_the_same_inherited_projection_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report: dict[str, Any] = {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "repo-qualified", "execution_machine": "logical-worker",
            "installation_cell": "selected", "binding": "unbound", "base_root": str(tmp_path),
        },
    }
    later = {**report, "context": {**report["context"], "installation_cell": "changed-selector"}}
    replies = iter([report, later])
    monkeypatch.setattr(worktrees, "validate_context", lambda: None)
    monkeypatch.setattr(adapter, "delivered_context", lambda **_: next(replies))

    assert adapter.configuration_report(tmp_path) is report
    assert next(replies) is later


def test_foreign_ordinary_report_is_discarded_before_footprint_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(worktrees, "validate_context", lambda: None)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "foreign", "execution_machine": "fixture",
            "installation_cell": str(tmp_path / ".agent-worktrees"),
            "binding": "unbound", "base_root": str(tmp_path / "other-repo"),
        },
    }))
    assert adapter.configuration_report(tmp_path / "selected-repo") is None
