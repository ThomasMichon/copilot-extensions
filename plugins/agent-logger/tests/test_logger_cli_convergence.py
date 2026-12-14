"""Qualification tests for Wave 4F2 ``agent-logger`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_logger import __main__ as cli
from agent_logger import cli_convergence


def test_logger_cli_convergence_dry_run_ndjson_relearn_noun_verb_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "logger-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    assert cli.main(["config-migrate", "--dry-run"]) == 0
    mig_plan = json.loads(capsys.readouterr().out)
    assert mig_plan["dry_run"] is True and mig_plan["tier"] == "MUTATE"

    assert cli.main(["chronicle", "tick", "--dry-run"]) == 0
    tick_plan = json.loads(capsys.readouterr().out)
    assert tick_plan["action"] == "agent-logger chronicle tick"

    assert cli.main(["config", "show", "--format", "jsonl"]) == 0
    cfg_row = json.loads(capsys.readouterr().out.strip())
    assert "store_dir" in cfg_row

    cli.main(["show-config", "--format", "json"])
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    assert json.loads(cap.out)["store_dir"]

    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_LOGGER_CONVERGENCE_GUID)
    assert cli.main(["config-migrate", "--dry-run"]) == 2
    assert cli.main(["config", "--format", "jsonl"]) == 2
    capsys.readouterr()
