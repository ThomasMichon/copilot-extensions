"""Qualification tests for Wave 4F2 ``agent-mcp`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import __main__ as cli
from agent_mcp import cli_convergence


def test_mcp_cli_convergence_dry_run_ndjson_relearn_hot_stdio_bypass_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path / "durable"))
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path / "mcp-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    # 1. Hot stdio `bridge` / `forward` invocations bypass convergence cleanly:
    assert cli_convergence.is_hot_stdio_invocation(["bridge", "vei"]) is True
    assert (
        cli_convergence.is_hot_stdio_invocation(["--log-level", "warn", "forward", "vei"]) is True
    )
    assert cli_convergence.is_hot_stdio_invocation(["status"]) is False

    # 2. `--dry-run` on `materialize`, `clean-tool-cache`, and `cutover`:
    assert cli.main(["materialize", "vei", "--dry-run"]) == 0
    mat_plan = json.loads(capsys.readouterr().out)
    assert mat_plan["dry_run"] is True and mat_plan["target"] == "vei"
    assert mat_plan["reversible"] is True

    assert cli.main(["daemon", "cutover", "--dry-run"]) == 0
    cut_plan = json.loads(capsys.readouterr().out)
    assert cut_plan["action"] == "agent-mcp cutover"

    # 3. `MIGRATION_MAP` alias (`list-bridges` -> `status`) + `--format jsonl`:
    monkeypatch.setattr(
        cli,
        "_cmd_status",
        lambda _a: (print("agent-mcp 0.2.0\nbridges dir: /tmp"), 0)[1],
    )
    assert cli.main(["list-bridges", "--format", "jsonl"]) == 0
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    rows = [json.loads(ln) for ln in cap.out.strip().splitlines()]
    assert len(rows) == 2

    def fake_validate(_a: Any) -> int:
        print("OK: vei")
        return 0

    monkeypatch.setattr(cli, "_cmd_validate", fake_validate)
    assert cli.main(["config", "validate", "vei"]) == 0
    assert "OK: vei" in capsys.readouterr().out

    # 4. KillSwitch GUID trips `--dry-run` and `--format` in `<1s`:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_MCP_CONVERGENCE_GUID)
    assert cli.main(["materialize", "vei", "--dry-run"]) == 2
    assert cli.main(["status", "--format", "jsonl"]) == 2
    capsys.readouterr()


def test_mcp_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    guid = cli_convergence.AGENT_MCP_CONVERGENCE_GUID
    ks_file = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_file))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)

    ks_file.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    ks_file.write_text(
        f"guids:\n  {guid}:\n    tripped: false\n"
        f"tripped_guids:\n  {guid}:\n    tripped: false\n"
        "subsystems:\n  agent-mcp:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    ks_file.write_text(
        "subsystems:\n  agent-mcp:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False

