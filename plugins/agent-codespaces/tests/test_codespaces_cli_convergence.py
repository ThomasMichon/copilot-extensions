# ruff: noqa: S101
"""Qualification tests for Wave 4F1 ``agent-codespaces`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agent_cli_core import CE_JOB_ID, JobLedger, default_jobs_db_path

from agent_codespaces import __main__ as cli
from agent_codespaces import cli_convergence


def test_codespaces_cli_convergence_ndjson_dry_run_relearn_job_artifact_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(cli, "_gh_binary_available", lambda: True)

    fake_rows = [
        type(
            "_CS",
            (),
            {
                "name": "cs-alpha-01",
                "display_name": "Alpha 01",
                "repository": "acme/control",
                "branch": "dev",
                "state": "Available",
                "machine": "standardLinux32gb",
                "account": "operator",
            },
        )(),
        type(
            "_CS",
            (),
            {
                "name": "cs-beta-02",
                "display_name": "Beta 02",
                "repository": "acme/control",
                "branch": "main",
                "state": "Shutdown",
                "machine": "standardLinux32gb",
                "account": "operator",
            },
        )(),
    ]
    monkeypatch.setattr(cli, "list_codespaces", lambda: fake_rows)
    from agent_codespaces import status as status_mod

    monkeypatch.setattr(status_mod, "list_status", lambda: [])

    # 1. Noun-verb `space list --format jsonl` streams NDJSON CodeSpace rows:
    assert cli.main(["space", "list", "--format", "jsonl"]) == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["name"] for r in rows] == ["cs-alpha-01", "cs-beta-02"]

    # 2. `MIGRATION_MAP` `ls --format jsonl` emits `[CLI-RELEARN]` and forwards cleanly:
    assert cli.main(["ls", "--format", "jsonl"]) == 0
    ls_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in ls_cap.err
    assert len(ls_cap.out.strip().splitlines()) == 2

    # 3. `[PROC]` `--dry-run` on `space delete` emits `DESTRUCTIVE` plan without calling `gh`:
    deleted: list[str] = []
    monkeypatch.setattr(cli, "delete_codespace", lambda n, **_k: deleted.append(n))
    assert cli.main(["space", "delete", "cs-alpha-01", "--dry-run"]) == 0
    del_plan = json.loads(capsys.readouterr().out)
    assert del_plan["dry_run"] is True and del_plan["tier"] == "DESTRUCTIVE"
    assert del_plan["target"] == "cs-alpha-01" and deleted == []

    # `space borrow <effort> <cs> --dry-run` emits `MUTATE` plan:
    assert cli.main(["space", "borrow", "eff-1", "cs-alpha-01", "--dry-run"]) == 0
    bor_plan = json.loads(capsys.readouterr().out)
    assert bor_plan["tier"] == "MUTATE" and bor_plan["steps"][0]["effort"] == "eff-1"

    # 4. `$CE_JOB_ID` records emergent `codespace` artifact on `space borrow`:
    from agent_codespaces import lease as lease_mod

    monkeypatch.setattr(
        lease_mod,
        "borrow",
        lambda _eff, cs, **_k: type("_L", (), {"codespace": cs})(),
    )
    monkeypatch.setattr(cli, "_clear_status_quietly", lambda _cs: None)
    monkeypatch.setenv(CE_JOB_ID, "job-cs-1")
    assert cli.main(["space", "borrow", "eff-1", "cs-alpha-01"]) == 0
    assert capsys.readouterr().out.strip() == "cs-alpha-01"
    ledger = JobLedger(db_path=default_jobs_db_path())
    arts = [a for a in ledger.list_artifacts(job_id="job-cs-1") if a.ref == "cs-alpha-01"]
    assert len(arts) == 1 and arts[0].kind == "codespace"
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    # 5. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without mutating:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_CODESPACES_CONVERGENCE_GUID)
    assert cli.main(["delete", "cs-alpha-01", "--dry-run"]) == 2
    assert cli.main(["list", "--format", "jsonl"]) == 2
    assert deleted == []
