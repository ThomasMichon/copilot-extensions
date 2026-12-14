"""Qualification tests for Wave 4F2 ``budget-guidance`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from budget_guidance import cli, cli_convergence


def test_budget_guidance_cli_convergence_format_relearn_noun_verb_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    missing_cfg = str(tmp_path / "missing-budget.json")

    assert cli.main(["status", "--config", missing_cfg, "--format", "jsonl"]) == 0
    row = json.loads(capsys.readouterr().out.strip())
    assert row["availability"] == "unavailable"

    assert cli.main(["budget", "status", "--config", missing_cfg, "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["availability"] == "unavailable"

    assert cli.main(["posture", "--config", missing_cfg, "--format", "table"]) == 0
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    assert "Budget posture:" in cap.out

    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.BUDGET_GUIDANCE_CONVERGENCE_GUID)
    assert cli.main(["status", "--config", missing_cfg, "--format", "jsonl"]) == 2
    capsys.readouterr()
