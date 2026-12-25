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
    assert rm_plan["reversible"] is False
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
    with sqlite3.connect(str(durable / "state" / "jobs.sqlite3")) as conn:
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


def test_vault_add_password_secret_never_leaks_to_dry_run_or_job_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.delenv("CE_JOBS_DB_FILE", raising=False)

    seen_calls: list[list[str]] = []

    def fake_command(argv: list[str]) -> int | None:
        seen_calls.append(list(argv))
        return 0

    # 1. `--dry-run` with `--password SENTINEL` before entry must NEVER leak SENTINEL:
    rc = invocation.invoke_cli(
        fake_command, ["add", "--password", "SENTINEL", "Group/New", "--dry-run"]
    )
    assert rc == 0
    cap = capsys.readouterr()
    assert "SENTINEL" not in cap.out
    assert "SENTINEL" not in cap.err
    plan = json.loads(cap.out)
    assert plan["target"] == "Group/New"
    assert plan["reversible"] is True
    assert seen_calls == []

    # 2. Successful `add --password SENTINEL Group/New` with CE_JOB_ID records only Group/New:
    monkeypatch.setenv("CE_JOB_ID", "job-secret-safe")
    rc2 = invocation.invoke_cli(
        fake_command, ["add", "--password", "SENTINEL", "Group/New"]
    )
    assert rc2 == 0
    cap2 = capsys.readouterr()
    assert "SENTINEL" not in cap2.out
    assert "SENTINEL" not in cap2.err
    with sqlite3.connect(str(durable / "state" / "jobs.sqlite3")) as conn:
        rows = conn.execute(
            "SELECT kind, ref, metadata_json FROM job_artifacts WHERE job_id = ?",
            ("job-secret-safe",),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "vault-entry"
    assert rows[0][1] == "Group/New"
    assert "SENTINEL" not in rows[0][1]
    assert "SENTINEL" not in rows[0][2]


def test_vault_standalone_artifact_schema_readable_by_real_job_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    cli_core_src = Path(__file__).resolve().parents[3] / "libs" / "cli-core" / "src"
    monkeypatch.syspath_prepend(str(cli_core_src))

    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_JOBS_DB_FILE", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setenv("CE_JOB_ID", "job-standalone-parity")
    monkeypatch.setenv("CE_PARENT_CLAIM_REF", "claim-42")

    # Block agent_cli_core so standalone SQLite fallback writes the DB:
    monkeypatch.setitem(sys.modules, "agent_cli_core", None)
    assert invocation.invoke_cli(lambda _argv: 0, ["add", "Group/ParityEntry"]) == 0

    # Re-enable real agent_cli_core and read back through JobLedger:
    monkeypatch.delitem(sys.modules, "agent_cli_core", raising=False)
    import importlib

    agent_cli_core = importlib.import_module("agent_cli_core")

    ledger = agent_cli_core.JobLedger()
    assert ledger.db_path == durable / "state" / "jobs.sqlite3"
    artifacts = ledger.list_artifacts(job_id="job-standalone-parity")
    assert len(artifacts) == 1
    art = artifacts[0]
    assert art.kind == "vault-entry"
    assert art.ref == "Group/ParityEntry"
    assert art.parent_claim_ref == "claim-42"
    assert art.metadata == {"entry": "Group/ParityEntry"}


def test_vault_real_cli_list_search_ping_json_and_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_vault import cache_warm_client, cli, config

    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    monkeypatch.setattr(
        config, "configuration_selection", lambda strict=False: (str(tmp_path), False)
    )
    monkeypatch.setattr(
        config,
        "resolve_context",
        lambda strict=False: config.ResolvedVault(
            kpdb=str(tmp_path / "vault.kdbx"),
            group="Aperture",
            port=18923,
            vault_name="test",
            sources={"vault": "test", "kpdb": "test", "group": "test", "port": "default"},
        ),
    )
    monkeypatch.setattr(cli, "ensure_service", lambda *_a, **_k: True)

    def fake_send(request: dict[str, object], *_a: object, **_k: object) -> dict[str, object]:
        action = request.get("action")
        if action == "ping":
            return {
                "ok": True,
                "accepting_work": True,
                "pid": 4321,
                "cli": "unlocked",
                "cached": 2,
            }
        if action == "list":
            return {"ok": True, "entries": ["Aperture/Gitea", "Aperture/SSH"]}
        if action == "search":
            return {"ok": True, "results": ["Aperture/Gitea"]}
        raise AssertionError(f"unexpected action: {action!r}")

    monkeypatch.setattr(cli, "send_command", fake_send)
    monkeypatch.setattr(
        cache_warm_client,
        "scoped_status",
        lambda: {
            "ok": True,
            "pid": 4321,
            "cli": "unlocked",
            "cached": 2,
            "ttl": 300,
            "daemon_persistent": False,
            "accepting_work": True,
            "_transport": "unix",
            "password": "MUST_NOT_APPEAR",
        },
    )

    assert cli.main(["list", "--format", "jsonl"]) == 0
    list_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["path"] for r in list_rows] == ["Aperture/Gitea", "Aperture/SSH"]

    assert cli.main(["ls", "--format", "jsonl"]) == 0
    ls_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["path"] for r in ls_rows] == ["Aperture/Gitea", "Aperture/SSH"]

    assert cli.main(["search", "Gitea", "--format", "jsonl"]) == 0
    search_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["path"] for r in search_rows] == ["Aperture/Gitea"]

    assert cli.main(["ping", "--format", "json"]) == 0
    ping_out = capsys.readouterr().out
    assert "MUST_NOT_APPEAR" not in ping_out
    ping_doc = json.loads(ping_out)
    assert ping_doc["ok"] is True
    assert ping_doc["running"] is True
    assert ping_doc["pid"] == 4321
    assert ping_doc["cli"] == "unlocked"
    assert ping_doc["status"] == "available"

    # `--help` is never swallowed by `--format` or `add`:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["add", "--help"])
    assert exc_info.value.code == 0
    assert "usage: agent-vault add" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_info2:
        cli.main(["list", "--format", "jsonl", "--help"])
    assert exc_info2.value.code == 0
    assert "usage: agent-vault list" in capsys.readouterr().out

    # `--` separator: `--json` is inserted BEFORE `--`, and table mode preserves `-- --json`:
    seen_paths: list[str] = []

    def fake_send_with_path(
        request: dict[str, object], *_a: object, **_k: object
    ) -> dict[str, object]:
        action = request.get("action")
        if action == "ping":
            return {
                "ok": True,
                "accepting_work": True,
                "pid": 4321,
                "cli": "unlocked",
                "cached": 2,
            }
        if action == "list":
            seen_paths.append(str(request.get("path")))
            return {"ok": True, "entries": ["Aperture/DashEntry"]}
        raise AssertionError(f"unexpected action: {action!r}")

    monkeypatch.setattr(cli, "send_command", fake_send_with_path)
    assert cli.main(["list", "--format", "jsonl", "--", "--dash"]) == 0
    dash_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [r["path"] for r in dash_rows] == ["Aperture/DashEntry"]
    assert seen_paths[-1] == "--dash"

    assert cli.main(["list", "--format", "table", "--", "--json"]) == 0
    assert capsys.readouterr().out.strip() == "Aperture/DashEntry"
    assert seen_paths[-1] == "--json"


def test_wave4f2_guids_registered_in_killswitch_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    repo_root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo_root / "libs" / "killswitch" / "src"))
    ks = importlib.import_module("agent_killswitch")
    reg_path = repo_root / "schemas" / "killswitch-registry.json"
    raw = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "switches" not in raw
    registered = {str(entry["guid"]) for entry in ks.load_registry(reg_path)}
    expected = {
        "a4d82f61-5b39-4e17-8c93-2f7b6e1d4a82",
        "6e2d8b47-9a14-4c58-b306-7d4f1a8e5c20",
        "3c7a9f15-4d82-4e63-8b20-5f1d8e4a6c93",
        "8a5f1c39-2e74-4b91-9d42-1c6e7b3a9f58",
        "1b6d4e92-8c35-4a70-9f14-3e8a2c5d7b01",
    }
    assert expected <= registered


def test_vault_standalone_killswitch_yaml_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    guid = cli_convergence.AGENT_VAULT_CONVERGENCE_GUID
    ks_file = tmp_path / "killswitches.yaml"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(ks_file))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setitem(sys.modules, "agent_killswitch", None)

    ks_file.write_text(f"tripped_guids: [{guid}]\n", encoding="utf-8")
    assert cli_convergence.convergence_enabled() is False

    ks_file.write_text(
        f"guids:\n  {guid}:\n    tripped: false\n"
        f"tripped_guids:\n  {guid}:\n    tripped: false\n"
        "subsystems:\n  agent-vault:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is True

    ks_file.write_text(
        "subsystems:\n  agent-vault:\n    enabled: false\n",
        encoding="utf-8",
    )
    assert cli_convergence.convergence_enabled() is False

