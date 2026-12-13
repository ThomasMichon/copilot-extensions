"""Qualification tests for Wave 4D ``agent-dispatch`` CLI convergence and Drill 2."""

from __future__ import annotations

import builtins
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from agent_cli_core import CE_JOB_ID, CE_PARENT_CLAIM_REF, JobLedger, default_jobs_db_path

from agent_dispatch import __main__ as cli
from agent_dispatch import cli_convergence


class _FakeDispatchClient:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    def __enter__(self) -> _FakeDispatchClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._store.values()
            if row.get("repo") == repo and row.get("dedup_key") == dedup_key
        ]

    def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
        dedup_key = kwargs.get("dedup_key")
        repo = kwargs.get("repo")
        if dedup_key:
            existing = self.lookup_dedup(str(dedup_key), repo=repo)
            if existing:
                return existing[0]
        tid = f"task-{len(self._store) + 1:03d}"
        row: dict[str, Any] = {
            "id": tid,
            "title": title,
            "repo": repo,
            "prompt": kwargs.get("prompt", ""),
            "status": "proposed" if kwargs.get("proposed") else "queued",
            "category": kwargs.get("category", "work"),
            "execution_mode": kwargs.get("execution_mode", "legacy"),
            "payload_inline": kwargs.get("payload_inline"),
            "dedup_key": dedup_key,
            "target_machine": kwargs.get("target_machine"),
            "target_worktree": kwargs.get("target_worktree"),
            "target_repo": kwargs.get("target_repo"),
            "exclusive_key": kwargs.get("exclusive_key"),
            "goal": kwargs.get("goal"),
            "owner": kwargs.get("claim_as"),
        }
        if kwargs.get("claim_as"):
            row["status"] = "claimed"
        self._store[tid] = row
        return dict(row)

    def get(self, task_id: str) -> dict[str, Any]:
        return dict(self._store[task_id])

    def progress_log(self, _task_id: str) -> builtins.list[dict[str, Any]]:
        return []

    def list(self, **_kwargs: Any) -> builtins.list[dict[str, Any]]:
        return [dict(row) for row in self._store.values()]

    def events(self, task_id: str) -> builtins.list[dict[str, Any]]:
        return [
            {"id": 1, "task_id": task_id, "type": "task.created"},
            {"id": 2, "task_id": task_id, "type": "task.claimed"},
        ]

    def claim(self, worker_id: str, **kwargs: Any) -> dict[str, Any] | None:
        tid = kwargs.get("task_id")
        if not isinstance(tid, str) or tid not in self._store:
            return None
        row = self._store[tid]
        if row.get("status") != "queued":
            return None
        row["status"] = "claimed"
        row["owner"] = worker_id
        return dict(row)


def test_dispatch_cli_convergence_drill2_ndjson_dry_run_key_and_killswitch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    store: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: _FakeDispatchClient(store))
    monkeypatch.setattr(cli, "_scope_repo", lambda _a: "https://github.com/acme/control.git")
    monkeypatch.setattr(cli, "_enrich", lambda val, **_k: val)

    # 1. `--dry-run` across `[PROC]` mutations emits DryRunPlan without mutating store:
    assert (
        cli.main(
            ["task", "create", "Slice A", "--prompt", "Run checks", "--key", "k-d1", "--dry-run"]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["tier"] == "MUTATE"
    assert plan["steps"][0]["key"] == "k-d1"
    assert store == {}

    assert cli.main(["abandon", "task-001", "--permit", "--dry-run"]) == 0
    ab_plan = json.loads(capsys.readouterr().out)
    assert ab_plan["tier"] == "DESTRUCTIVE"
    assert cli.main(["abandon", "task-001", "--dry-run"]) == 2
    capsys.readouterr()

    # 2. Drill 2: `task create --key <k> --payload-file -` is idempotent (`created: false`
    #    on replay), captures emergent `$CE_JOB_ID` artifact, and rejects conflicting params:
    job_ledger = JobLedger(db_path=default_jobs_db_path())
    monkeypatch.setenv(CE_JOB_ID, "job-drill2")
    monkeypatch.setenv(CE_PARENT_CLAIM_REF, "host-alpha/control/wt-parent")

    monkeypatch.setattr("sys.stdin", io.StringIO("# Mini-Charter\nVerify remote worker.\n"))
    assert (
        cli.main(
            [
                "task",
                "create",
                "Verify remote slice",
                "--prompt",
                "Execute charter",
                "--payload-file",
                "-",
                "--key",
                "k-drill2",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["created"] is True
    assert created["replayed"] is False
    task_id = str(created["id"])
    assert len(store) == 1

    arts = job_ledger.list_artifacts(job_id="job-drill2")
    assert any(a.kind == "dispatch-task" and task_id in a.ref for a in arts)

    # Replay with identical inputs (including stdin mini-charter):
    monkeypatch.setattr("sys.stdin", io.StringIO("# Mini-Charter\nVerify remote worker.\n"))
    assert (
        cli.main(
            [
                "task",
                "create",
                "Verify remote slice",
                "--prompt",
                "Execute charter",
                "--payload-file",
                "-",
                "--key",
                "k-drill2",
            ]
        )
        == 0
    )
    replayed = json.loads(capsys.readouterr().out)
    assert replayed["id"] == task_id
    assert replayed["created"] is False
    assert replayed["replayed"] is True
    assert len(store) == 1

    # Conflicting parameter on same `--key` fails closed with exit 2:
    assert (
        cli.main(
            [
                "task",
                "create",
                "DIFFERENT TITLE",
                "--prompt",
                "Execute charter",
                "--key",
                "k-drill2",
            ]
        )
        == 2
    )
    assert "different parameters" in capsys.readouterr().err

    # 3. Drill 2: `task bind <id> --allocate` binds the task and journals outbound claim
    #    on caller worktree when `CE_PARENT_CLAIM_REF` is set:
    claimed_calls: list[list[str]] = []

    def fake_claims_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        claimed_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(cli_convergence, "_run_claims_subprocess", fake_claims_run)
    assert (
        cli.main(
            [
                "task",
                "bind",
                task_id,
                "--allocate",
                "--machine",
                "host-beta",
                "--worktree",
                "wt-worker-1",
                "--bridge-ref",
                "bridge://host-beta/sess-worker-1",
                "--worktrees-command",
                "/fake/agent-worktrees",
            ]
        )
        == 0
    )
    bound = json.loads(capsys.readouterr().out)
    assert bound["bound"] is True
    assert bound["allocated"] is True
    assert bound["claim_recorded"] is True
    assert len(claimed_calls) == 1
    assert claimed_calls[0][:5] == [
        "/fake/agent-worktrees",
        "claims",
        "add",
        "bridge",
        "bridge://host-beta/sess-worker-1",
    ]
    assert "--worktree" in claimed_calls[0] and "wt-parent" in claimed_calls[0]

    # 4. `[DATA]` `--format jsonl` on `list` and `events`, plus `MIGRATION_MAP` re-learn:
    assert cli.main(["task-list", "--format", "jsonl"]) == 0
    captured = capsys.readouterr()
    assert "[CLI-RELEARN]" in captured.err
    list_rows = [json.loads(ln) for ln in captured.out.strip().splitlines()]
    assert len(list_rows) == 1 and list_rows[0]["id"] == task_id

    assert cli.main(["task", "events", task_id, "--format", "jsonl"]) == 0
    evt_rows = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert [e["type"] for e in evt_rows] == ["task.created", "task.claimed"]

    # 5. `<1s` GUID KillSwitch refuses `--dry-run`, `--key`, and `--format` without mutating:
    monkeypatch.setenv("CE_KILLSWITCH", cli_convergence.AGENT_DISPATCH_CONVERGENCE_GUID)
    assert cli.main(["create", "Blocked", "--dry-run"]) == 2
    assert cli.main(["create", "Blocked", "--key", "k-ks"]) == 2
    assert cli.main(["list", "--format", "jsonl"]) == 2
    assert len(store) == 1
