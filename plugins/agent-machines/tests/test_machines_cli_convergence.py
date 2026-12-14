"""Qualification tests for Wave 4E ``agent-machines`` CLI convergence and Drill 3 preview."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from agent_machines import __main__ as cli
from agent_machines import cli_convergence


def test_machines_cli_convergence_drill3_plan_restore_dry_run_ndjson_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("AGENT_HOME", str(fake_home))
    monkeypatch.setenv("COPILOT_HOME", str(fake_home / ".copilot"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(fake_home / ".copilot-extensions"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DELIVERED_CONTEXT", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    repo = tmp_path / "sample-repo"
    repo.mkdir()
    git_bin = shutil.which("git") or "git"
    subprocess.run(  # noqa: S603
        [git_bin, "init", "-b", "main", str(repo)], check=True, capture_output=True
    )
    pkg_dir = repo / ".copilot-extensions" / "agent-machines" / "all"
    pkg_dir.mkdir(parents=True)
    managed_file = fake_home / "managed-demo.txt"
    (pkg_dir / "demo.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 4,
                "package": "acme/demo",
                "gate": ["*"],
                "manage": {},
                "resources": [
                    {
                        "type": "file",
                        "path": str(managed_file),
                        "disposition": "enforce",
                        "content": "hello\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Noun-verb `package plan --format jsonl` streams structured plan steps:
    assert (
        cli.main(
            ["package", "plan", "--repo", str(repo), "--machine", "node-1", "--format", "jsonl"]
        )
        == 0
    )
    plan_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert any(r["kind"] == "resource" and "managed-demo.txt" in str(r["id"]) for r in plan_rows)

    # 2. Drill 3: `machine restore --dry-run --format json` emits DryRunPlan-annotated preview
    #    with zero host mutations, and rejects `--dry-run --apply`:
    assert (
        cli.main(
            [
                "machine",
                "restore",
                "--repo",
                str(repo),
                "--machine",
                "node-1",
                "--dry-run",
                "--format",
                "json",
            ]
        )
        == 0
    )
    res_plan = json.loads(capsys.readouterr().out)
    assert res_plan["dry_run"] is True and res_plan["tier"] == "MUTATE"
    assert res_plan["action"] == "agent-machines restore"
    assert not managed_file.exists()

    assert cli.main(["restore", "--repo", str(repo), "--dry-run", "--apply"]) == 2
    capsys.readouterr()

    # 3. `MIGRATION_MAP` `check` -> `validate` emits `[CLI-RELEARN]` and streams JSON:
    assert cli.main(["check", "--repo", str(repo), "--machine", "node-1", "--format", "json"]) == 0
    val_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in val_cap.err
    assert json.loads(val_cap.out) == []

    # 4. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without mutating:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_MACHINES_CONVERGENCE_GUID)
    assert cli.main(["restore", "--repo", str(repo), "--machine", "node-1", "--dry-run"]) == 2
    assert cli.main(["plan", "--repo", str(repo), "--machine", "node-1", "--format", "jsonl"]) == 2
    assert not managed_file.exists()
