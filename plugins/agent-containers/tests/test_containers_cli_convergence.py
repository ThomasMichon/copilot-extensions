"""Qualification tests for Wave 4F1 ``agent-containers`` CLI convergence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agent_cli_core import CE_JOB_ID, JobLedger, default_jobs_db_path

from agent_containers import __main__ as cli
from agent_containers import cli_convergence


def test_containers_cli_convergence_ndjson_leases_dry_run_relearn_job_artifact_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    from agent_containers import fleet_cli, lease

    def fake_cmd_fleet(args: Any, _cfg: Any) -> int:
        assert args.json is True
        print(
            json.dumps(
                [
                    {
                        "name": "ctr-w1",
                        "fleet": "workers",
                        "state": "running",
                        "leased_to": None,
                    },
                    {
                        "name": "ctr-w2",
                        "fleet": "workers",
                        "state": "exited",
                        "leased_to": "eff-2",
                    },
                ]
            )
        )
        return 0

    monkeypatch.setattr(fleet_cli, "cmd_fleet", fake_cmd_fleet)
    monkeypatch.setattr(cli, "load_config", lambda **_k: object())

    # 1. Noun-verb `fleet list --format jsonl` and `container list --format jsonl` stream NDJSON:
    assert cli.main(["fleet", "list", "--format", "jsonl"]) == 0
    f_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["name"] for r in f_rows] == ["ctr-w1", "ctr-w2"]

    # 2. `MIGRATION_MAP` `ps --format jsonl` emits `[CLI-RELEARN]` and forwards to `fleet`:
    assert cli.main(["ps", "--format", "jsonl"]) == 0
    ps_cap = capsys.readouterr()
    assert "[CLI-RELEARN]" in ps_cap.err
    assert len(ps_cap.out.strip().splitlines()) == 2

    # 3. `lease list --format jsonl` emits structured NDJSON lease records:
    monkeypatch.setattr(
        lease,
        "list_leases",
        lambda: [
            type(
                "_CL", (), {"container": "ctr-w2", "effort": "eff-2", "host": "host-a", "pid": 42}
            )()
        ],
    )
    assert cli.main(["lease", "list", "--format", "jsonl"]) == 0
    l_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert l_rows == [{"container": "ctr-w2", "effort": "eff-2", "host": "host-a", "pid": 42}]

    # 4. `[PROC]` `--dry-run` on `fleet rm` (`DESTRUCTIVE`) and `fleet up` (`MUTATE`):
    assert cli.main(["fleet", "rm", "workers", "--dry-run"]) == 0
    rm_plan = json.loads(capsys.readouterr().out)
    assert rm_plan["dry_run"] is True and rm_plan["tier"] == "DESTRUCTIVE"

    assert cli.main(["fleet", "up", "workers", "--count", "3", "--dry-run"]) == 0
    up_plan = json.loads(capsys.readouterr().out)
    assert up_plan["tier"] == "MUTATE" and up_plan["target"] == "workers"

    # 5. `$CE_JOB_ID` records emergent `container` artifact on `container borrow`:
    monkeypatch.setattr(
        lease,
        "borrow",
        lambda *_a, **_k: type("_BL", (), {"container": "ctr-w1"})(),
    )
    monkeypatch.setenv(CE_JOB_ID, "job-ctr-1")
    assert cli.main(["container", "borrow", "eff-1", "--fleet", "workers"]) == 0
    assert capsys.readouterr().out.strip() == "ctr-w1"
    ledger = JobLedger(db_path=default_jobs_db_path())
    arts = [a for a in ledger.list_artifacts(job_id="job-ctr-1") if a.ref == "ctr-w1"]
    assert len(arts) == 1 and arts[0].kind == "container"
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    # 6. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without calling Docker:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_CONTAINERS_CONVERGENCE_GUID)
    assert cli.main(["rm", "workers", "--dry-run"]) == 2
    assert cli.main(["fleet", "--format", "jsonl"]) == 2
