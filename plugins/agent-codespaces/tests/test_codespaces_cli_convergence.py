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

    # 3. `[PROC]` `--dry-run` on destructive verbs emits `reversible: False`;
    #    non-destructive verbs emit `MUTATE` with `reversible: True`:
    deleted: list[str] = []
    monkeypatch.setattr(cli, "delete_codespace", lambda n, **_k: deleted.append(n))
    assert cli.main(["space", "delete", "cs-alpha-01", "--dry-run"]) == 0
    del_plan = json.loads(capsys.readouterr().out)
    assert del_plan["dry_run"] is True and del_plan["tier"] == "DESTRUCTIVE"
    assert del_plan["reversible"] is False
    assert del_plan["target"] == "cs-alpha-01" and deleted == []

    assert cli.main(["space", "finalize", "cs-alpha-01", "--delete", "--dry-run"]) == 0
    fin_del_plan = json.loads(capsys.readouterr().out)
    assert fin_del_plan["tier"] == "DESTRUCTIVE" and fin_del_plan["reversible"] is False

    assert cli.main(["space", "finalize", "cs-alpha-01", "--dry-run"]) == 0
    fin_plan = json.loads(capsys.readouterr().out)
    assert fin_plan["tier"] == "MUTATE" and fin_plan["reversible"] is True

    # `space borrow <effort> <cs> --dry-run` emits `MUTATE` + `reversible: True`:
    assert cli.main(["space", "borrow", "eff-1", "cs-alpha-01", "--dry-run"]) == 0
    bor_plan = json.loads(capsys.readouterr().out)
    assert bor_plan["tier"] == "MUTATE" and bor_plan["reversible"] is True
    assert bor_plan["steps"][0]["effort"] == "eff-1"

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


def test_codespaces_cli_convergence_create_streaming_artifacts_help_and_dry_run_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(cli, "_gh_binary_available", lambda: True)

    # Dry-run parser validation matches execution grammar:
    with pytest.raises(SystemExit) as missing_repo:
        cli.main(["space", "create", "--dry-run"])
    assert missing_repo.value.code == 2
    capsys.readouterr()

    from agent_codespaces import status as status_mod

    monkeypatch.setattr(status_mod, "list_by_state", lambda _st: [])
    assert (
        cli.main(["space", "create", "--display-name", "demo", "acme/control", "--dry-run"]) == 0
    )
    create_plan = json.loads(capsys.readouterr().out)
    assert create_plan["target"] == "acme/control"
    assert create_plan["tier"] == "MUTATE" and create_plan["reversible"] is True
    assert create_plan["steps"][0]["display_name"] == "demo"
    assert "branch" not in create_plan["steps"][0]
    assert "force_create" not in create_plan["steps"][0]

    assert (
        cli.main(
            [
                "space",
                "create",
                "acme/control",
                "--branch",
                "feat/x",
                "--force-create",
                "--no-wait",
                "--dry-run",
            ]
        )
        == 0
    )
    create_opts_plan = json.loads(capsys.readouterr().out)
    assert create_opts_plan != create_plan
    assert create_opts_plan["steps"][0]["branch"] == "feat/x"
    assert create_opts_plan["steps"][0]["force_create"] is True
    assert create_opts_plan["steps"][0]["no_wait"] is True

    assert cli.main(["space", "delete", "cs-1", "--dry-run"]) == 0
    del_sync_plan = json.loads(capsys.readouterr().out)
    assert cli.main(["space", "delete", "cs-1", "--no-sync", "--dry-run"]) == 0
    del_nosync_plan = json.loads(capsys.readouterr().out)
    assert del_nosync_plan != del_sync_plan
    assert del_nosync_plan["steps"][0]["no_sync"] is True

    # When `prunable` CodeSpaces exist, `create --dry-run` discloses destructive quota reclaim:
    monkeypatch.setattr(
        status_mod,
        "list_by_state",
        lambda st: (
            [status_mod.CodespaceStatus("cs-stale-prunable-01", st, 1.0)]
            if st == status_mod.STATE_PRUNABLE
            else []
        ),
    )
    assert cli.main(["space", "create", "acme/control", "--dry-run"]) == 0
    reclaim_plan = json.loads(capsys.readouterr().out)
    assert reclaim_plan["tier"] == "DESTRUCTIVE" and reclaim_plan["reversible"] is False
    assert reclaim_plan["steps"][1] == {
        "step": "codespace-quota-reclaim",
        "conditional": "on_total_codespace_quota",
        "effect": "delete",
        "candidates": ["cs-stale-prunable-01"],
    }

    with pytest.raises(SystemExit) as unknown_flag:
        cli.main(["delete", "cs-1", "--unknown", "--dry-run"])
    assert unknown_flag.value.code == 2
    capsys.readouterr()

    with pytest.raises(SystemExit) as start_dry_run:
        cli.main(["start", "cs-1", "--dry-run"])
    assert start_dry_run.value.code == 2
    capsys.readouterr()

    # `--format ... --help` and `create/borrow --help` flush help and exit 0:
    for argv in (
        ["list", "--format", "jsonl", "--help"],
        ["space", "create", "--help"],
        ["space", "borrow", "--help"],
    ):
        with pytest.raises(SystemExit) as help_exit:
            cli.main(argv)
        assert help_exit.value.code == 0
        help_out = capsys.readouterr().out
        assert "usage:" in help_out

    # Fresh `--no-wait` and full provisioned `space create` stream live stdout and record
    # structured `codespace` artifacts under `$CE_JOB_ID`:
    from agent_codespaces import allocation, relay_launch
    from agent_codespaces import pool as pool_mod

    monkeypatch.setattr(cli, "load_merged_config", lambda: object())
    monkeypatch.setattr(
        allocation,
        "allocation_context",
        lambda _repo: ("operator", {"GH_TOKEN": "tok-placeholder"}),
    )
    monkeypatch.setattr(
        allocation,
        "plan_creation",
        lambda *_a, **_k: type("_D", (), {"action": pool_mod.ALLOC_CREATE})(),
    )
    monkeypatch.setattr(cli, "_require_codespace_scope", lambda *_a, **_k: None)

    monkeypatch.setenv(CE_JOB_ID, "job-cs-create")
    monkeypatch.setattr(
        cli,
        "create_codespace",
        lambda *_a, **_k: type("_Info", (), {"name": "cs-nowait-01"})(),
    )
    assert cli.main(["space", "create", "acme/control", "--no-wait"]) == 0
    nowait_out = capsys.readouterr().out
    assert "Creating CodeSpace for acme/control..." in nowait_out
    assert "Created: cs-nowait-01" in nowait_out

    # Full provisioned create: confirm stdout is live (unbuffered) during wait_for_available:
    observed_live_stdout: list[str] = []

    def fake_wait(name: str, **_k: object) -> bool:
        observed_live_stdout.append(capsys.readouterr().out)
        assert name == "cs-full-02"
        return True

    class _FakeRelay:
        async def stop(self) -> None:
            return None

    class _FakeConnMgr:
        async def ensure_connected(self, *_a: object, **_k: object) -> object:
            return type("_Conn", (), {"config": object()})()

        async def disconnect(self, *_a: object, **_k: object) -> None:
            return None

    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    async def _fake_start_relay(*_a: object, **_k: object) -> _FakeRelay:
        return _FakeRelay()

    import ssh_manager

    monkeypatch.setattr(
        cli,
        "create_codespace",
        lambda *_a, **_k: type("_Info", (), {"name": "cs-full-02"})(),
    )
    monkeypatch.setattr(cli, "wait_for_available", fake_wait)
    monkeypatch.setattr(relay_launch, "effective_relay_port", lambda _cfg: 9999)
    monkeypatch.setattr(relay_launch, "build_relay_launch_env", lambda _n, _p: ({}, 9999))
    monkeypatch.setattr(cli, "CodespaceSource", lambda *_a, **_k: object())
    monkeypatch.setattr(ssh_manager, "ConnectionManager", _FakeConnMgr)
    monkeypatch.setattr(cli, "_start_supervised_relay", _fake_start_relay)
    monkeypatch.setattr(cli, "_provision_relay_helpers", _noop_async)
    monkeypatch.setattr(cli, "_provision_dotfiles", _noop_async)
    monkeypatch.setattr(cli, "_provision_harness", _noop_async)
    monkeypatch.setattr(cli, "_provision_repo_hooks", _noop_async)

    assert cli.main(["space", "create", "acme/control"]) == 0
    post_wait_out = capsys.readouterr().out
    assert observed_live_stdout and "Created: cs-full-02" in observed_live_stdout[0]
    assert "Waiting for CodeSpace to become Available..." in observed_live_stdout[0]
    assert "[OK] cs-full-02 created and provisioned" in post_wait_out

    # Reuse path (`ALLOC_REUSE`) also records the structured reused CodeSpace name:
    from agent_codespaces import reuse as reuse_mod

    monkeypatch.setattr(
        allocation,
        "plan_creation",
        lambda *_a, **_k: type(
            "_D",
            (),
            {
                "action": pool_mod.ALLOC_REUSE,
                "codespace": "cs-reused-03",
                "requires_reservation": False,
                "reason": "existing box",
            },
        )(),
    )
    monkeypatch.setattr(
        reuse_mod,
        "reuse_for_create",
        lambda d, *_a, **_k: (print(d.codespace), 0)[1],
    )
    assert cli.main(["space", "create", "acme/control"]) == 0
    assert capsys.readouterr().out.strip() == "cs-reused-03"

    # Allocated CodeSpace is recorded immediately even if `wait_for_available` times out:
    monkeypatch.setattr(
        allocation,
        "plan_creation",
        lambda *_a, **_k: type("_D", (), {"action": pool_mod.ALLOC_CREATE})(),
    )
    monkeypatch.setattr(
        cli,
        "create_codespace",
        lambda *_a, **_k: type("_Info", (), {"name": "cs-timeout-04"})(),
    )
    monkeypatch.setattr(cli, "wait_for_available", lambda *_a, **_k: False)
    assert cli.main(["space", "create", "acme/control"]) == 1
    capsys.readouterr()

    # Quota-reclaim retry path (`_reclaim_for_quota` -> retry `create_codespace`):
    calls_quota: list[int] = []

    def flaky_quota_create(*_a: object, **_k: object) -> object:
        calls_quota.append(1)
        if len(calls_quota) == 1:
            raise RuntimeError("maximum number of codespaces reached")
        return type("_Info", (), {"name": "cs-reclaimed-05"})()

    monkeypatch.setattr(cli, "create_codespace", flaky_quota_create)
    monkeypatch.setattr(
        cli,
        "_reclaim_for_quota",
        lambda *_a, **_k: "pruned 'cs-stale-prunable-01' to free total-codespace quota",
    )
    assert cli.main(["space", "create", "acme/control", "--no-wait"]) == 0
    quota_out = capsys.readouterr().out
    assert "pruned 'cs-stale-prunable-01'" in quota_out

    ledger = JobLedger(db_path=default_jobs_db_path())
    refs = {a.ref for a in ledger.list_artifacts(job_id="job-cs-create") if a.kind == "codespace"}
    assert {
        "cs-nowait-01",
        "cs-full-02",
        "cs-reused-03",
        "cs-timeout-04",
        "cs-reclaimed-05",
    } <= refs
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    from agent_killswitch import load_registry

    reg_path = Path(__file__).resolve().parents[3] / "schemas" / "killswitch-registry.json"
    reg_guids = {entry["guid"] for entry in load_registry(reg_path)}
    assert cli_convergence.AGENT_CODESPACES_CONVERGENCE_GUID in reg_guids
    assert "2e8b5c41-6d19-4a73-9b04-8f3c1e7a5d29" in reg_guids
