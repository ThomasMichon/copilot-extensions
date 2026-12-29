"""Verify ordinary Container configuration reads across a footprint switch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_containers import configuration_report as adapter


def _report(home: Path, repository: Path) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "fixture", "execution_machine": "fixture",
            "installation_cell": str(home / ".agent-worktrees"),
            "binding": "unbound", "base_root": str(repository),
        },
    }


def test_foreign_report_does_not_consult_an_absent_migration_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv(
        "AGENT_CONFIGURATION_CONTEXT", json.dumps(_report(tmp_path, tmp_path / "other")),
    )
    assert adapter.read_configuration_report(None, tmp_path / "chosen") is None


def test_qualified_report_is_returned_from_one_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _report(tmp_path, tmp_path)
    replies = iter([report, {}])
    monkeypatch.setattr(adapter, "delivered_context", lambda **_: next(replies))
    assert adapter.read_configuration_report(None, tmp_path) is report
    assert next(replies) == {}
