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
                        "lease": None,
                    },
                    {
                        "name": "ctr-w2",
                        "fleet": "workers",
                        "state": "exited",
                        "lease": "eff-2",
                    },
                ]
            )
        )
        return 0

    monkeypatch.setattr(fleet_cli, "cmd_fleet", fake_cmd_fleet)
    monkeypatch.setattr(cli, "load_config", lambda **_k: object())

    # 1. Noun-verb `fleet list --format jsonl` streams NDJSON and `--format table` shows `lease`:
    assert cli.main(["fleet", "list", "--format", "jsonl"]) == 0
    f_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["name"] for r in f_rows] == ["ctr-w1", "ctr-w2"]

    assert cli.main(["fleet", "list", "--format", "table"]) == 0
    assert "eff-2" in capsys.readouterr().out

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

    # 4. `[PROC]` `--dry-run` on `fleet rm` / `container remove` (`DESTRUCTIVE`, non-reversible)
    #    and `fleet up` (`MUTATE`, reversible):
    assert cli.main(["fleet", "rm", "workers", "--dry-run"]) == 0
    rm_plan = json.loads(capsys.readouterr().out)
    assert rm_plan["dry_run"] is True and rm_plan["tier"] == "DESTRUCTIVE"
    assert rm_plan["reversible"] is False

    assert cli.main(["container", "remove", "ctr-w1", "--dry-run"]) == 0
    remove_plan = json.loads(capsys.readouterr().out)
    assert remove_plan["tier"] == "DESTRUCTIVE" and remove_plan["reversible"] is False

    assert cli.main(["fleet", "up", "workers", "--count", "3", "--dry-run"]) == 0
    up_plan = json.loads(capsys.readouterr().out)
    assert up_plan["tier"] == "MUTATE" and up_plan["reversible"] is True
    assert up_plan["target"] == "workers" and up_plan["steps"][0]["count"] == 3

    assert cli.main(["fleet", "up", "workers", "--count", "10", "--dry-run"]) == 0
    up_10_plan = json.loads(capsys.readouterr().out)
    assert up_10_plan != up_plan and up_10_plan["steps"][0]["count"] == 10

    assert (
        cli.main(["fleet", "up", "workers", "--recreate", "--force-abandon", "--dry-run"]) == 0
    )
    rec_plan = json.loads(capsys.readouterr().out)
    assert rec_plan["tier"] == "DESTRUCTIVE" and rec_plan["reversible"] is False
    assert rec_plan["steps"][0]["recreate"] is True
    assert rec_plan["steps"][0]["force_abandon"] is True

    assert cli.main(["fleet", "down", "workers", "--dry-run"]) == 0
    down_safe = json.loads(capsys.readouterr().out)
    assert down_safe["tier"] == "MUTATE" and down_safe["reversible"] is True

    assert cli.main(["fleet", "down", "workers", "--force-abandon", "--dry-run"]) == 0
    down_abandon = json.loads(capsys.readouterr().out)
    assert down_abandon["tier"] == "DESTRUCTIVE" and down_abandon["reversible"] is False
    assert down_abandon["steps"][0]["force_abandon"] is True

    assert (
        cli.main(
            [
                "container",
                "borrow",
                "eff-1",
                "--container",
                "ctr-A",
                "--fleet",
                "workers",
                "--no-grow",
                "--dry-run",
            ]
        )
        == 0
    )
    borrow_plan = json.loads(capsys.readouterr().out)
    assert borrow_plan["target"] == "ctr-A"
    assert borrow_plan["steps"][0]["effort"] == "eff-1"
    assert borrow_plan["steps"][0]["container"] == "ctr-A"
    assert borrow_plan["steps"][0]["fleet"] == "workers"
    assert borrow_plan["steps"][0]["no_grow"] is True

    # 5. `$CE_JOB_ID` records emergent `container` artifact on `container borrow` unbuffered:
    observed_live: list[str] = []

    def fake_borrow(*_a: Any, **_k: Any) -> Any:
        print("preparing ctr-w1")
        observed_live.append(capsys.readouterr().out)
        return type("_BL", (), {"container": "ctr-w1"})()

    monkeypatch.setattr(lease, "borrow", fake_borrow)
    monkeypatch.setenv(CE_JOB_ID, "job-ctr-1")
    assert cli.main(["container", "borrow", "eff-1", "--fleet", "workers"]) == 0
    assert observed_live == ["preparing ctr-w1\n"]
    assert capsys.readouterr().out.strip() == "ctr-w1"
    ledger = JobLedger(db_path=default_jobs_db_path())
    arts = [a for a in ledger.list_artifacts(job_id="job-ctr-1") if a.ref == "ctr-w1"]
    assert len(arts) == 1 and arts[0].kind == "container"
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    # 6. `<1s` GUID KillSwitch refuses `--dry-run` and `--format` without calling Docker:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_CONTAINERS_CONVERGENCE_GUID)
    assert cli.main(["rm", "workers", "--dry-run"]) == 2
    assert cli.main(["fleet", "--format", "jsonl"]) == 2


def test_containers_cli_convergence_validation_help_and_leases_fleet_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    from agent_containers import lease
    from agent_containers._invoke import fleet_repository

    # Dry-run rejects invalid option values and unknown flags:
    with pytest.raises(SystemExit) as bad_count:
        cli.main(["up", "workers", "--count", "bogus", "--dry-run"])
    assert bad_count.value.code == 2
    capsys.readouterr()

    with pytest.raises(SystemExit) as bad_flag:
        cli.main(["rm", "workers", "--unknown", "--dry-run"])
    assert bad_flag.value.code == 2
    capsys.readouterr()

    # `--format ... --help` and `borrow --help` flush help and exit 0:
    for argv in (
        ["fleet", "--format", "jsonl", "--help"],
        ["container", "borrow", "--help"],
    ):
        with pytest.raises(SystemExit) as help_exit:
            cli.main(argv)
        assert help_exit.value.code == 0
        assert "usage:" in capsys.readouterr().out

    # Formatted `leases` validates args & `--fleet-repository` before calling `list_leases`:
    lease_calls: list[Path | None] = []

    def tracking_list_leases() -> list[Any]:
        lease_calls.append(fleet_repository.get())
        return [
            type(
                "_CL", (), {"container": "ctr-w2", "effort": "eff-2", "host": "host-a", "pid": 42}
            )()
        ]

    monkeypatch.setattr(lease, "list_leases", tracking_list_leases)

    with pytest.raises(SystemExit) as leases_help:
        cli.main(["leases", "--format", "json", "--help"])
    assert leases_help.value.code == 0
    assert "usage:" in capsys.readouterr().out
    assert lease_calls == []

    with pytest.raises(SystemExit) as leases_unknown:
        cli.main(["leases", "--format", "json", "--unknown"])
    assert leases_unknown.value.code == 2
    capsys.readouterr()
    assert lease_calls == []

    with pytest.raises(SystemExit) as leases_bad_repo:
        cli.main(["--fleet-repository", "relative/checkout", "leases", "--format", "json"])
    assert leases_bad_repo.value.code == 2
    capsys.readouterr()
    assert lease_calls == []

    not_a_git_repo = tmp_path / "not-git"
    not_a_git_repo.mkdir()
    with pytest.raises(SystemExit) as leases_no_git:
        cli.main(["--fleet-repository", str(not_a_git_repo), "leases", "--format", "json"])
    assert leases_no_git.value.code == 2
    capsys.readouterr()
    assert lease_calls == []

    valid_repo = tmp_path / "valid-repo"
    (valid_repo / ".git").mkdir(parents=True)
    assert cli.main(["--fleet-repository", str(valid_repo), "leases", "--format", "json"]) == 0
    assert lease_calls == [valid_repo]
    assert fleet_repository.get() is None
    parsed = json.loads(capsys.readouterr().out)
    assert parsed[0]["container"] == "ctr-w2"
