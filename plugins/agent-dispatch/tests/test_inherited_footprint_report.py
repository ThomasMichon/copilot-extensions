"""Verify ordinary Dispatch configuration reads across a footprint switch."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import configuration_layers_adapter as adapter
from agent_dispatch import hosting_policy


def _report(home: Path, repository: Path) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "fixture", "execution_machine": "fixture",
            "installation_cell": str(home / ".agent-worktrees"),
            "binding": "unbound", "base_root": str(repository),
        },
    }


@pytest.fixture(autouse=True)
def ordinary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(hosting_policy, "selected_marketplace_id", lambda: None)


def test_foreign_report_does_not_consult_an_absent_migration_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = tmp_path / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv(
        "AGENT_CONFIGURATION_CONTEXT", json.dumps(_report(tmp_path, tmp_path / "other")),
    )
    assert adapter.configuration_report(tmp_path / "chosen") is None


def test_qualified_report_is_returned_from_one_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _report(tmp_path, tmp_path)
    replies = iter([report, {}])
    monkeypatch.setattr(adapter, "delivered_context", lambda **_: next(replies))
    assert adapter.configuration_report(tmp_path) is report
    assert next(replies) == {}
