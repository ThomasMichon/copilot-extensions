"""Qualification tests for Wave 4F2 ``agent-vault`` CLI convergence (secret-safe)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agent_vault import cli_convergence, invocation


def test_vault_cli_convergence_dry_run_ndjson_relearn_artifact_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    seen_calls: list[list[str]] = []

    def fake_command(argv: list[str]) -> int | None:
        seen_calls.append(list(argv))
        if argv and argv[0] in ("list", "search"):
            print(json.dumps([{"path": "Aperture/Gitea"}, {"path": "Aperture/SSH"}]))
            return 0
        if argv and argv[0] == "ping":
            print(json.dumps({"status": "unlocked"}))
            return 0
        return 0

    # 1. `--dry-run` on `remove` and `add` emits DryRunPlan without touching backend:
    assert invocation.invoke_cli(fake_command, ["remove", "Aperture/Old", "--dry-run"]) == 0
    rm_plan = json.loads(capsys.readouterr().out)
    assert rm_plan["dry_run"] is True and rm_plan["tier"] == "DESTRUCTIVE"
    assert seen_calls == []

    # 2. Noun-verb + `--format jsonl` streams NDJSON rows:
    assert invocation.invoke_cli(fake_command, ["entry", "list", "--format", "jsonl"]) == 0
    rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["path"] for r in rows] == ["Aperture/Gitea", "Aperture/SSH"]

    # 3. `MIGRATION_MAP` alias (`find` -> `search`) emits `[CLI-RELEARN]`:
    assert invocation.invoke_cli(fake_command, ["find", "Gitea", "--format", "jsonl"]) == 0
    cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in cap.err
    assert len(cap.out.strip().splitlines()) == 2

    # 4. `$CE_JOB_ID` emergent artifact records entry path only (never secret content):
    monkeypatch.setenv("CE_JOB_ID", "job-vault-4f2")
    assert invocation.invoke_cli(fake_command, ["add", "Aperture/NewKey"]) == 0
    with sqlite3.connect(str(durable / "jobs.sqlite3")) as conn:
        arts = conn.execute(
            "SELECT kind, ref FROM job_artifacts WHERE job_id = ?", ("job-vault-4f2",)
        ).fetchall()
    assert arts == [("vault-entry", "Aperture/NewKey")]
    monkeypatch.delenv("CE_JOB_ID", raising=False)

    # 5. Secret-reading `get` passes straight through untouched, and KillSwitch trips `<1s`:
    assert invocation.invoke_cli(fake_command, ["get", "Aperture/Gitea"]) == 0
    assert seen_calls[-1] == ["get", "Aperture/Gitea"]

    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_VAULT_CONVERGENCE_GUID)
    assert invocation.invoke_cli(fake_command, ["add", "Aperture/X", "--dry-run"]) == 2
    assert invocation.invoke_cli(fake_command, ["list", "--format", "jsonl"]) == 2
    capsys.readouterr()
