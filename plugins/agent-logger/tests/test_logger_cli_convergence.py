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


def test_logger_annotate_dry_run_reports_session_id_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "logger-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    assert (
        cli.main(
            [
                "annotate",
                "sess-abc-123",
                "--repo",
                "owner/repo",
                "--pr-number",
                "42",
                "--dry-run",
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["action"] == "agent-logger annotate"
    assert plan["target"] == "sess-abc-123"
    assert plan["reversible"] is True


def test_logger_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    guid = cli_convergence.AGENT_LOGGER_CONVERGENCE_GUID
    ks_file = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_file))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)

    ks_file.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    ks_file.write_text(
        f"guids:\n  {guid}:\n    tripped: false\n"
        f"tripped_guids:\n  {guid}:\n    tripped: false\n"
        "subsystems:\n  agent-logger:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    ks_file.write_text(
        "subsystems:\n  agent-logger:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False


def test_logger_format_table_renders_structured_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "logger-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    assert cli.main(["config", "--format", "table"]) == 0
    cfg_out = capsys.readouterr().out.strip()
    assert not cfg_out.startswith("{")
    assert "store_dir:" in cfg_out

    assert cli.main(["chronicle", "status", "--format", "table"]) == 0
    chron_out = capsys.readouterr().out.strip()
    assert not chron_out.startswith("{")
    assert "enabled:" in chron_out

    def fake_tenants_list(_args: object) -> int:
        print(
            json.dumps(
                {
                    "machine": "test-host",
                    "tenants": [{"enabled": True, "id": "t-1", "repo": "demo/repo"}],
                }
            )
        )
        return 0

    monkeypatch.setattr(cli, "_cmd_tenants_list", fake_tenants_list)
    assert cli.main(["tenants", "list", "--format", "table"]) == 0
    tenants_out = capsys.readouterr().out.strip()
    assert not tenants_out.startswith("{")
    assert "machine: test-host" in tenants_out
    assert "id=t-1" in tenants_out and "repo=demo/repo" in tenants_out


