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


def test_budget_guidance_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    guid = cli_convergence.BUDGET_GUIDANCE_CONVERGENCE_GUID
    ks_file = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_file))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)

    ks_file.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    ks_file.write_text(
        f"guids:\n  {guid}:\n    tripped: false\n"
        f"tripped_guids:\n  {guid}:\n    tripped: false\n"
        "subsystems:\n  budget-guidance:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    ks_file.write_text(
        "subsystems:\n  budget-guidance:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False

