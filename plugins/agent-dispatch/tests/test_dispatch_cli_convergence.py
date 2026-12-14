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
    _LIVE_STATES = frozenset({"proposed", "queued", "claimed", "started", "suspended"})

    def __init__(
        self,
        store: dict[str, dict[str, Any]],
        *,
        base_url: str = "http://127.0.0.1:4771",
    ) -> None:
        self._store = store
        self.base_url = base_url
        self.last_create_disposition: str | None = None

    def health(self) -> dict[str, Any]:
        return {"task_creation_intent": 1}

    def __enter__(self) -> _FakeDispatchClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._store.values()
            if row.get("repo") == repo
            and row.get("dedup_key") == dedup_key
            and row.get("status") in self._LIVE_STATES
        ]

    def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
        dedup_key = kwargs.get("dedup_key")
        repo = kwargs.get("repo")
        if dedup_key:
            existing = self.lookup_dedup(str(dedup_key), repo=repo)
            if existing:
                self.last_create_disposition = "deduplicated"
                return existing[0]
        self.last_create_disposition = "created"
        tid = f"task-{len(self._store) + 1:03d}"
        row: dict[str, Any] = {
            "id": tid,
            "title": title,
            "repo": repo,
            "prompt": kwargs.get("prompt", ""),
            "status": "proposed" if kwargs.get("proposed") else "queued",
            "category": kwargs.get("category", "work"),
            "execution_mode": kwargs.get("execution_mode", "legacy"),
            "requires": list(kwargs.get("requires") or []),
            "excludes": list(kwargs.get("excludes") or []),
            "affinity": dict(kwargs.get("affinity") or {}),
            "labels": list(kwargs.get("labels") or []),
            "payload_ref": kwargs.get("payload_ref"),
            "payload_inline": kwargs.get("payload_inline"),
            "has_payload": kwargs.get("payload_inline") is not None,
            "dedup_key": dedup_key,
            "target_machine": kwargs.get("target_machine"),
            "target_worktree": kwargs.get("target_worktree"),
            "target_repo": kwargs.get("target_repo"),
            "exclusive_key": kwargs.get("exclusive_key"),
            "source": kwargs.get("source"),
            "origin_ref": kwargs.get("origin_ref"),
            "evaluator_ref": kwargs.get("evaluator_ref"),
            "require_verification": bool(kwargs.get("require_verification", False)),
            "standing_parent_id": kwargs.get("standing_parent_id"),
            "goal": kwargs.get("goal"),
            "done_criteria": kwargs.get("done_criteria"),
            "not_before": float(kwargs.get("not_before") or 0.0),
            "owner": kwargs.get("claim_as"),
        }
        raw_ci = kwargs.get("creation_intent")
        ci: dict[str, object] = {
            "proposed": bool(kwargs.get("proposed")),
            "claim": bool(kwargs.get("claim_as") and not kwargs.get("proposed")),
            "claim_as": kwargs.get("claim_as") if not kwargs.get("proposed") else None,
            "supersede_exclusive_key": bool(kwargs.get("supersede_exclusive_key")),
            "spawn": bool(raw_ci.get("spawn", False)) if isinstance(raw_ci, dict) else False,
        }
        if isinstance(raw_ci, dict) and isinstance(raw_ci.get("request_fingerprint"), str):
            ci["request_fingerprint"] = raw_ci["request_fingerprint"]
        row["creation_intent"] = ci
        if kwargs.get("claim_as"):
            row["status"] = "claimed"
        self._store[tid] = row
        return dict(row)

    def get(self, task_id: str) -> dict[str, Any]:
        return dict(self._store[task_id])

    def payload(self, task_id: str) -> dict[str, Any]:
        return {"payload": self._store[task_id].get("payload_inline")}

    def progress_log(self, _task_id: str) -> builtins.list[dict[str, Any]]:
        return []

    def worktree_status_relays(
        self, _refs: builtins.list[tuple[str, str]]
    ) -> dict[tuple[str, str], dict[str, Any] | None]:
        return {}

    def list(self, **kwargs: Any) -> builtins.list[dict[str, Any]]:
        rows = [dict(row) for row in self._store.values()]
        repo = kwargs.get("repo")
        if repo is not None:
            rows = [r for r in rows if r.get("repo") == repo]
        status = kwargs.get("status")
        if isinstance(status, str) and status:
            allowed = {s.strip() for s in status.split(",") if s.strip()}
            rows = [r for r in rows if r.get("status") in allowed]
        return rows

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
        "task",
        f"dispatch-task:{task_id}",
    ]
    assert "--owner-ref" in claimed_calls[0] and "host-alpha/control/wt-parent" in claimed_calls[0]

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


def test_dispatch_round2_scope_completed_dedup_spawn_deferred_claims_and_peer_board_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers coordinator scope, terminal dedup, `--spawn`, deferred claims, and peer/board."""
    from agent_dispatch import remote_dispatch

    durable = tmp_path / "durable"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent-home"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    local_store: dict[str, dict[str, Any]] = {}
    shared_store: dict[str, dict[str, Any]] = {}

    def select_client(args: Any, **_kw: Any) -> _FakeDispatchClient:
        if getattr(args, "shared", False):
            return _FakeDispatchClient(shared_store, base_url="https://shared.example/dispatch")
        return _FakeDispatchClient(local_store, base_url="http://127.0.0.1:4771")

    monkeypatch.setattr(cli, "_client", select_client)
    monkeypatch.setattr(cli, "_scope_repo", lambda _a: "https://github.com/acme/control.git")
    monkeypatch.setattr(cli, "_enrich", lambda val, **_k: val)

    # 1. `--local` vs `--shared` isolate receipt scopes:
    assert (
        cli.main(["--local", "create", "Scoped task", "--prompt", "Run", "--key", "scope-k1"]) == 0
    )
    loc_created = json.loads(capsys.readouterr().out)
    assert loc_created["created"] is True and len(local_store) == 1 and len(shared_store) == 0

    assert (
        cli.main(["--shared", "create", "Scoped task", "--prompt", "Run", "--key", "scope-k1"])
        == 0
    )
    shr_created = json.loads(capsys.readouterr().out)
    assert shr_created["created"] is True and len(shared_store) == 1

    # 2. Completed task without local receipt deduplicates via terminal history (no duplicate!)
    #    and rejects mismatched `--require-verification` / `--not-before` / `--payload-inline`:
    local_store["task-done"] = {
        "id": "task-done",
        "title": "Already finished",
        "repo": "https://github.com/acme/control.git",
        "prompt": "Verify",
        "status": "completed",
        "category": "work",
        "execution_mode": "legacy",
        "requires": [],
        "excludes": [],
        "affinity": {},
        "labels": [],
        "payload_ref": None,
        "payload_inline": "body-v1",
        "has_payload": True,
        "dedup_key": "done-k1",
        "creation_intent": {
            "proposed": False,
            "claim": False,
            "claim_as": None,
            "supersede_exclusive_key": False,
            "spawn": False,
        },
        "require_verification": True,
        "not_before": 100.0,
    }
    assert (
        cli.main(
            [
                "create",
                "Already finished",
                "--prompt",
                "Verify",
                "--payload-inline",
                "body-v1",
                "--require-verification",
                "--not-before",
                "100",
                "--key",
                "done-k1",
            ]
        )
        == 0
    )
    done_replay = json.loads(capsys.readouterr().out)
    assert done_replay["id"] == "task-done" and done_replay["replayed"] is True
    assert len(local_store) == 2

    # Mismatched `--payload-inline` against coordinator history fails closed:
    assert (
        cli.main(
            [
                "create",
                "Already finished",
                "--prompt",
                "Verify",
                "--payload-inline",
                "CHANGED-BODY",
                "--require-verification",
                "--not-before",
                "100",
                "--key",
                "done-k2-mismatch",
            ]
        )
        == 0
    )
    capsys.readouterr()
    # Wipe local SQLite DB to force cross-machine coordinator reconciliation check:
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            [
                "create",
                "Already finished",
                "--prompt",
                "Verify",
                "--payload-inline",
                "DIFFERENT",
                "--require-verification",
                "--not-before",
                "100",
                "--key",
                "done-k2-mismatch",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # 3. `create --key ... --spawn` settles receipt structurally when `_spawn_worker_for` writes:
    def noisy_spawn(_args: Any, task: dict[str, Any]) -> None:
        print(f"[spawn] worker launched for {task['id']}")

    monkeypatch.setattr(cli, "_spawn_worker_for", noisy_spawn)
    assert (
        cli.main(["create", "Spawned keyed", "--prompt", "Go", "--spawn", "--key", "sp-k1"]) == 0
    )
    spawn_out = capsys.readouterr().out
    assert "[spawn] worker launched" in spawn_out
    assert (
        cli.main(["create", "Spawned keyed", "--prompt", "Go", "--spawn", "--key", "sp-k1"]) == 0
    )
    spawn_replay = json.loads(capsys.readouterr().out)
    assert spawn_replay["replayed"] is True and spawn_replay["created"] is False

    # 4. Deferred cross-machine claim (`{"deferred": true}`) sets `claim_deferred: true`:
    monkeypatch.setenv(CE_PARENT_CLAIM_REF, "remote-box/control/wt-parent")
    monkeypatch.setattr(
        cli_convergence,
        "_run_claims_subprocess",
        lambda argv: subprocess.CompletedProcess(
            argv, 0, stdout='{"deferred": true, "reason": "cross-machine-owner"}\n', stderr=""
        ),
    )
    target_tid = str(loc_created["id"])
    assert (
        cli.main(
            [
                "bind",
                target_tid,
                "--allocate",
                "--machine",
                "host-b",
                "--worktree",
                "wt-b",
                "--worktrees-command",
                "/fake/agent-worktrees",
            ]
        )
        == 0
    )
    deferred_res = json.loads(capsys.readouterr().out)
    assert deferred_res["claim_recorded"] is False and deferred_res["claim_deferred"] is True

    # 5. Peer `list --machine` and `inbox --board` honor `--format jsonl`:
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", lambda m: m == "peer-host")
    monkeypatch.setattr(
        remote_dispatch,
        "browse_remote",
        lambda _m, _argv: subprocess.CompletedProcess(
            ["ssh"],
            0,
            stdout=json.dumps([{"id": "p-1", "status": "queued", "title": "Peer item"}]),
            stderr="",
        ),
    )
    assert cli.main(["list", "--machine", "peer-host", "--format", "jsonl"]) == 0
    peer_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert peer_lines == [{"id": "p-1", "status": "queued", "title": "Peer item"}]

    local_store["prop-1"] = {
        "id": "prop-1",
        "title": "Board item",
        "repo": "https://github.com/acme/control.git",
        "status": "proposed",
        "category": "work",
        "target_machine": "local-box",
    }
    assert cli.main(["inbox", "--machine", "local-box", "--board", "--format", "jsonl"]) == 0
    board_lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert any(r.get("id") == "prop-1" and r.get("group") == "Proposed" for r in board_lines)

    # 6. Global `--task-*` flags preserve `task <verb>` noun rewriting:
    rewritten_worker = cli_convergence.rewrite_legacy_argv(
        ["--task-token", "tok-1", "--task-scope", "prop-1", "task", "show", "prop-1"]
    )
    assert rewritten_worker == [
        "--task-token",
        "tok-1",
        "--task-scope",
        "prop-1",
        "show",
        "prop-1",
    ]

    # 7. Unreadable stored payload fails closed rather than silently matching changed payload:
    local_store["unreadable-1"] = {
        "id": "unreadable-1",
        "title": "Has remote payload",
        "repo": "https://github.com/acme/control.git",
        "prompt": "Go",
        "status": "completed",
        "category": "work",
        "execution_mode": "legacy",
        "has_payload": True,
        "dedup_key": "unread-k1",
    }
    from agent_dispatch._dispatch_key_ledger import compare_normalized_create_request

    assert (
        compare_normalized_create_request(
            local_store["unreadable-1"],
            {"title": "Has remote payload", "prompt": "Go", "payload_inline": "anything"},
            client=object(),
        )
        == "unreadable"
    )

    # 8. Concurrent create race returning a conflicting winner fails closed (exit 2):
    class _RacingConflictClient(_FakeDispatchClient):
        last_create_disposition: str | None = "deduplicated"

        def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
            del dedup_key, repo
            return []

        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            del title, kwargs
            return {
                "id": "race-winner",
                "title": "OTHER HOST WINNER TITLE",
                "repo": "https://github.com/acme/control.git",
                "prompt": "Different",
                "status": "queued",
                "category": "work",
                "execution_mode": "legacy",
                "dedup_key": "race-k1",
            }

    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: _RacingConflictClient({}))
    assert cli.main(["create", "Loser title", "--prompt", "Mine", "--key", "race-k1"]) == 2
    capsys.readouterr()

    # 9. Spilled `blob:<sha256>` payload (>4096B), canonicalized `--require repo:...` + trimmed
    #    `--exclusive-key`, `--local` qualified claim ref (`dispatch-local-task:<id>`), and
    #    task-worker `show --format jsonl`:
    import hashlib

    spilled_store: dict[str, dict[str, Any]] = {}

    class _SpilledCanonicalClient(_FakeDispatchClient):
        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            row = super().create(title, **kwargs)
            inline = row.get("payload_inline")
            if isinstance(inline, str) and len(inline) > 4096:
                digest = hashlib.sha256(inline.encode("utf-8")).hexdigest()
                spilled_store[row["id"]] = dict(row)
                row = {
                    **row,
                    "payload_ref": f"blob:{digest}",
                    "payload_inline": None,
                }
                row.pop("has_payload", None)
                self._store[row["id"]] = {**row, "_blob_body": inline}
            return row

        def payload(self, task_id: str) -> dict[str, Any]:
            stored = self._store[task_id]
            return {"payload": stored.get("_blob_body") or stored.get("payload_inline")}

    real_spilled = _SpilledCanonicalClient(local_store)
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: real_spilled)
    big_body = "X" * 5000
    assert (
        cli.main(
            [
                "create",
                "Spilled task",
                "--prompt",
                "Run big",
                "--payload-inline",
                big_body,
                "--require",
                "repo:https://github.com/acme/control.git",
                "--exclusive-key",
                "  lock-trim  ",
                "--key",
                "spill-k1",
            ]
        )
        == 0
    )
    sp_out = json.loads(capsys.readouterr().out)
    assert sp_out["created"] is True and str(sp_out.get("payload_ref", "")).startswith("blob:")

    # Wipe local DB to force coordinator reconciliation against spilled `blob:` + canonical fields:
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            [
                "create",
                "Spilled task",
                "--prompt",
                "Run big",
                "--payload-inline",
                big_body,
                "--require",
                "repo:https://github.com/acme/control.git",
                "--exclusive-key",
                "  lock-trim  ",
                "--key",
                "spill-k1",
            ]
        )
        == 0
    )
    sp_rep = json.loads(capsys.readouterr().out)
    assert sp_rep["replayed"] is True and sp_rep["id"] == sp_out["id"]

    # Authority-qualified `bind --local --allocate` journals `dispatch-local-task:<id>`:
    qual_calls: list[list[str]] = []

    def _rec_qual(argv: list[str]) -> subprocess.CompletedProcess[str]:
        qual_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(cli_convergence, "_run_claims_subprocess", _rec_qual)
    assert (
        cli.main(
            [
                "--local",
                "bind",
                str(sp_out["id"]),
                "--allocate",
                "--machine",
                "host-b",
                "--worktree",
                "wt-b",
                "--worktrees-command",
                "/fake/agent-worktrees",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert f"dispatch-local-task:{sp_out['id']}" in qual_calls[0]

    # Projected task-worker `show --format jsonl` emits single-line NDJSON and honors KillSwitch:
    from agent_dispatch import task_worker_cli

    monkeypatch.setattr(task_worker_cli.TaskWorker, "client", lambda _self: real_spilled)
    assert (
        cli.main(
            [
                "--task-token",
                "tok-w1",
                "--task-scope",
                str(sp_out["id"]),
                "--task-url",
                "http://127.0.0.1:4771",
                "--task-worker",
                "host-b:wt-b",
                "task",
                "show",
                str(sp_out["id"]),
                "--format",
                "jsonl",
            ]
        )
        == 0
    )
    tw_lines = capsys.readouterr().out.strip().splitlines()
    assert len(tw_lines) == 1 and json.loads(tw_lines[0])["id"] == sp_out["id"]

    # 10. Real `TaskQueue` preserves `creation_intent` (`propose` vs `create` vs `--claim`),
    #     even after mutable task status changes, and `create --spawn --key` retries spawn
    #     when `reserve_spawn` fails on Attempt 1:
    from dataclasses import asdict

    from agent_dispatch.client import DispatchError
    from agent_dispatch.create_cli import _spawn_worker_for
    from agent_dispatch.queue import TaskQueue

    real_q = TaskQueue(tmp_path / "real-coord.sqlite3")
    proposed_task = real_q.propose(
        "Draft plan",
        repo="https://github.com/acme/control.git",
        prompt="Review first",
        dedup_key="mode-k1",
    )
    # Approve/queue the proposed task so mutable `status` becomes `queued`!
    real_q.approve(proposed_task.id)

    class _RealQueueBackedClient(_FakeDispatchClient):
        def __init__(self, q: TaskQueue) -> None:
            super().__init__({})
            self._q = q
            self.reserve_attempts = 0

        def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
            found = self._q.lookup_dedup(dedup_key, repo=repo)
            if found is None:
                return []
            row = asdict(found)
            latest = self._q.latest_reservation(found.id)
            if latest is not None:
                row["spawn_reservation"] = asdict(latest)
            return [row]

        def get(self, task_id: str) -> dict[str, Any]:
            found = self._q.get(task_id)
            assert found is not None
            row = asdict(found)
            latest = self._q.latest_reservation(task_id)
            if latest is not None:
                row["spawn_reservation"] = asdict(latest)
            return row

        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            proposed = bool(kwargs.pop("proposed", False))
            outcome = (
                self._q.propose_outcome(title, **kwargs)
                if proposed
                else self._q.create_outcome(title, **kwargs)
            )
            self.last_create_disposition = outcome.disposition
            return asdict(outcome.task)

        def reserve_spawn(self, task_id: str, *, reserved_by: str, **_kw: Any) -> dict[str, Any]:
            self.reserve_attempts += 1
            if self.reserve_attempts == 1:
                raise DispatchError(503, "transient coordinator lock")
            res, reserved = self._q.reserve_spawn(
                task_id, reserved_by=reserved_by, driver="ordinary-bridge"
            )
            return {"reserved": reserved, "reservation": asdict(res)}

        def record_spawn(self, key: str, **kwargs: Any) -> dict[str, Any]:
            kwargs.pop("session_info", None)
            res = self._q.record_spawn(key, **kwargs)
            return asdict(res)

    q_client = _RealQueueBackedClient(real_q)
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: q_client)
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()

    # Cross-machine `create` against a task originally created via `propose` (even after confirm!)
    # must fail closed (exit 2), while `propose` with matching intent replays cleanly:
    assert cli.main(["create", "Draft plan", "--prompt", "Review first", "--key", "mode-k1"]) == 2
    capsys.readouterr()
    assert cli.main(["propose", "Draft plan", "--prompt", "Review first", "--key", "mode-k1"]) == 0
    prop_rep = json.loads(capsys.readouterr().out)
    assert prop_rep["id"] == proposed_task.id and prop_rep["replayed"] is True

    # Failed-first / successful-retry `create --spawn --key`:
    monkeypatch.setattr(cli, "_spawn_worker_for", _spawn_worker_for)
    monkeypatch.setattr(cli, "_spawn_route", lambda _a: "")
    do_spawn_calls: list[str] = []

    def fake_do_spawn(
        _args: Any, task: dict[str, Any], *, route: str = ""
    ) -> tuple[subprocess.CompletedProcess[str], str, dict[str, Any]]:
        del route
        do_spawn_calls.append(str(task["id"]))
        return (
            subprocess.CompletedProcess(["bridge"], 0, stdout="", stderr=""),
            "bridge",
            {"session": "sess-99", "worktree": "wt-99", "session_info": {"id": "sess-99"}},
        )

    monkeypatch.setattr(cli, "_do_spawn", fake_do_spawn)
    # Attempt 1: task is created, then `reserve_spawn` raises DispatchError(503) -> SystemExit(1)
    sp_argv = [
        "create",
        "Retryable spawn",
        "--prompt",
        "Start worker",
        "--spawn",
        "--async",
        "--key",
        "sp-retry-k1",
    ]
    with pytest.raises(SystemExit) as sp_fail:
        cli.main(sp_argv)
    assert sp_fail.value.code == 1
    capsys.readouterr()
    assert q_client.reserve_attempts == 1 and do_spawn_calls == []

    # Attempt 2: preserves created task identity AND retries `_spawn_worker_for` to completion:
    assert cli.main(sp_argv) == 0
    sp_retry_out = json.loads(capsys.readouterr().out)
    assert sp_retry_out["replayed"] is True
    assert q_client.reserve_attempts == 2 and do_spawn_calls == [sp_retry_out["id"]]

    # Attempt 3: receipt is completed, so cached replay returns immediately without re-spawning:
    assert cli.main(sp_argv) == 0
    capsys.readouterr()
    assert q_client.reserve_attempts == 2 and len(do_spawn_calls) == 1

    # 11. Unspawned task retried with `--spawn` from another host fails closed (exit 2),
    #     older coordinators without `task_creation_intent=1` are rejected before mutation,
    #     and missing `X-Dispatch-Create-Disposition` never fabricates `created: true`:
    real_q.create(
        "Unspawned task",
        repo="https://github.com/acme/control.git",
        prompt="No spawn",
        dedup_key="no-spawn-k1",
    )
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            ["create", "Unspawned task", "--prompt", "No spawn", "--spawn", "--key", "no-spawn-k1"]
        )
        == 2
    )
    capsys.readouterr()
    assert len(do_spawn_calls) == 1

    class _OldHealthClient(_FakeDispatchClient):
        def health(self) -> dict[str, Any]:
            return {"exact_dedup_lookup": 1}

    old_store: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: _OldHealthClient(old_store))
    assert cli.main(["create", "Needs upgrade", "--prompt", "Run", "--key", "old-c-k1"]) == 2
    assert old_store == {}
    capsys.readouterr()

    class _NoDispositionHeaderClient(_FakeDispatchClient):
        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            res = super().create(title, **kwargs)
            self.last_create_disposition = None
            return res

    no_disp_store: dict[str, dict[str, Any]] = {}
    no_disp_client = _NoDispositionHeaderClient(no_disp_store)
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: no_disp_client)
    monkeypatch.setenv(CE_JOB_ID, "job-nodisp-1")
    assert cli.main(["create", "Unknown disp", "--prompt", "Run", "--key", "nodisp-k1"]) == 0
    nodisp_out = json.loads(capsys.readouterr().out)
    assert nodisp_out["created"] is None and nodisp_out["disposition_unavailable"] is True
    job_ledger = JobLedger(db_path=default_jobs_db_path())
    assert [a for a in job_ledger.list_artifacts(job_id="job-nodisp-1")] == []
    monkeypatch.delenv(CE_JOB_ID, raising=False)

    # 12. Two-host interleaving where Host A creates + completes before Host B's POST:
    #     coordinator's `BEGIN IMMEDIATE` `keyed_create_requests` replays identical `--key`
    #     across terminal states, rejects conflicting `--key` with HTTP 409 (exit 2), and
    #     preserves live-only reuse for ordinary unkeyed `--dedup-key`:
    from agent_dispatch.task_execution import KeyedCreateConflictError

    class _InterleavedHostBClient(_RealQueueBackedClient):
        def __init__(self, q: TaskQueue) -> None:
            super().__init__(q)
            self._preflight_done = False

        def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> list[dict[str, Any]]:
            del dedup_key, repo
            self._preflight_done = True
            return []

        def list(self, **_kw: Any) -> builtins.list[dict[str, Any]]:
            return []

        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            live_miss = self._q.lookup_dedup("race-fin-k1", repo=kwargs.get("repo")) is None
            if self._preflight_done and live_miss:
                # Simulate Host A creating and completing `race-fin-k1` after Host B's preflight!
                existing_rows = self._q.list(repo=kwargs.get("repo"), status="completed")
                if not any(r.dedup_key == "race-fin-k1" for r in existing_rows):
                    host_a_ci = {
                        "keyed": True,
                        "proposed": False,
                        "claim": False,
                        "claim_as": None,
                        "supersede_exclusive_key": False,
                        "spawn": False,
                    }
                    t_a = self._q.create_outcome(
                        "Interleaved task",
                        repo=kwargs.get("repo"),
                        prompt="Same prompt",
                        dedup_key="race-fin-k1",
                        creation_intent=host_a_ci,
                    ).task
                    self._q.claim_one("host-a:wt-a", task_id=t_a.id)
                    self._q.start(t_a.id, worker_id="host-a:wt-a")
                    self._q.complete(t_a.id, worker_id="host-a:wt-a", result={"summary": "done"})
            try:
                return super().create(title, **kwargs)
            except KeyedCreateConflictError as exc:
                raise DispatchError(409, json.dumps(exc.detail())) from exc

    inter_client = _InterleavedHostBClient(real_q)
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: inter_client)
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()

    # Identical parameters replay `t_a` (`replayed: true`, `created: false`) without duplicate row:
    assert (
        cli.main(["create", "Interleaved task", "--prompt", "Same prompt", "--key", "race-fin-k1"])
        == 0
    )
    inter_out = json.loads(capsys.readouterr().out)
    assert inter_out["replayed"] is True and inter_out["created"] is False
    all_fin = [
        r
        for st in ("completed", "queued")
        for r in real_q.list(repo="https://github.com/acme/control.git", status=st)
        if r.dedup_key == "race-fin-k1"
    ]
    assert len(all_fin) == 1

    # Conflicting parameters on Host C after preflight miss fail closed via 409 (exit 2):
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            ["create", "Interleaved task", "--prompt", "CHANGED PROMPT", "--key", "race-fin-k1"]
        )
        == 2
    )
    capsys.readouterr()

    # Ordinary unkeyed `--dedup-key` preserves live-only reuse once prior task is completed:
    d1 = real_q.create_outcome(
        "Live-only dedup",
        repo="https://github.com/acme/control.git",
        prompt="v1",
        dedup_key="live-only-d1",
    ).task
    real_q.claim_one("host-a:wt-a", task_id=d1.id)
    real_q.start(d1.id, worker_id="host-a:wt-a")
    real_q.complete(d1.id, worker_id="host-a:wt-a", result={"summary": "done"})
    d2 = real_q.create_outcome(
        "Live-only dedup",
        repo="https://github.com/acme/control.git",
        prompt="v2",
        dedup_key="live-only-d1",
    ).task
    assert d2.id != d1.id and d2.status == "queued"

    # 13. Yielded/rescheduled task (`excludes` + `not_before` mutated post-create) still replays
    #     via authoritative `request_fingerprint`, and `idx_tasks_all_dedup` is installed:
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: q_client)
    assert cli.main(["create", "Yielded replay", "--prompt", "Run", "--key", "yield-k1"]) == 0
    y_created = json.loads(capsys.readouterr().out)
    real_q.claim_one("host-a:wt-a", task_id=y_created["id"])
    real_q.yield_task(
        y_created["id"], worker_id="host-a:wt-a", note="env", exclude="worktree:wt-a"
    )
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert cli.main(["create", "Yielded replay", "--prompt", "Run", "--key", "yield-k1"]) == 0
    y_replayed = json.loads(capsys.readouterr().out)
    assert y_replayed["id"] == y_created["id"] and y_replayed["replayed"] is True
    with real_q._connect() as chk_conn:
        idx_names = {
            str(r["name"])
            for r in chk_conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    assert "idx_tasks_all_dedup" in idx_names


def test_dispatch_round9_mixed_keyed_unkeyed_dedup_history_and_deferred_spawn_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers bound-first `/tasks/dedup-history` ordering and deferred-spawn retries."""
    from dataclasses import asdict

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_dispatch import admission_page
    from agent_dispatch.client import DispatchError
    from agent_dispatch.coordinator_task_views import _bulk_task_dict
    from agent_dispatch.create_cli import _spawn_worker_for
    from agent_dispatch.queue import TaskQueue

    durable = tmp_path / "durable-r9"
    durable.mkdir()
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)

    q = TaskQueue(tmp_path / "r9-coord.sqlite3")
    app = FastAPI()
    admission_page.register(app, q, lambda tasks: [_bulk_task_dict(t) for t in tasks])
    http_client = TestClient(app)

    class _HttpBackedQueueClient(_FakeDispatchClient):
        def __init__(self) -> None:
            super().__init__({})
            self._http = http_client

        def _unwrap(self, resp: Any) -> Any:
            if resp.status_code >= 400:
                raise DispatchError(resp.status_code, resp.text)
            return resp.json()

        def get(self, task_id: str) -> dict[str, Any]:
            found = q.get(task_id)
            assert found is not None
            row = asdict(found)
            latest = q.latest_reservation(task_id)
            if latest is not None:
                row["spawn_reservation"] = asdict(latest)
            return row

        def create(self, title: str, **kwargs: Any) -> dict[str, Any]:
            proposed = bool(kwargs.pop("proposed", False))
            outcome = (
                q.propose_outcome(title, **kwargs)
                if proposed
                else q.create_outcome(title, **kwargs)
            )
            self.last_create_disposition = outcome.disposition
            return asdict(outcome.task)

        def reserve_spawn(self, task_id: str, *, reserved_by: str, **_kw: Any) -> dict[str, Any]:
            res, reserved = q.reserve_spawn(
                task_id, reserved_by=reserved_by, driver="ordinary-bridge"
            )
            return {"reserved": reserved, "reservation": asdict(res)}

        def defer_spawn(self, key: str, *, detail: str = "") -> dict[str, Any]:
            return asdict(q.defer_spawn(key, detail=detail))

        def record_spawn(self, key: str, **kwargs: Any) -> dict[str, Any]:
            kwargs.pop("session_info", None)
            return asdict(q.record_spawn(key, **kwargs))

    client = _HttpBackedQueueClient()
    monkeypatch.setattr(cli, "_client", lambda *_a, **_k: client)
    monkeypatch.setattr(cli, "_scope_repo", lambda _a: "https://github.com/acme/control.git")
    monkeypatch.setattr(cli, "_enrich", lambda val, **_k: val)

    # 1. Mixed `--key` (completed) followed by ordinary `--dedup-key` reuse:
    #    `/tasks/dedup-history` orders the `keyed_create_requests`-bound task FIRST, so
    #    a cross-host retry of the original `--key` replays the bound task and rejects
    #    changed parameters rather than matching the newer unkeyed row:
    assert cli.main(["create", "Keyed original", "--prompt", "Orig", "--key", "mix-k1"]) == 0
    orig_out = json.loads(capsys.readouterr().out)
    orig_id = str(orig_out["id"])
    q.claim_one("host-a:wt-a", task_id=orig_id)
    q.start(orig_id, worker_id="host-a:wt-a")
    q.complete(orig_id, worker_id="host-a:wt-a", result={"summary": "done"})

    later_unkeyed = q.create_outcome(
        "Unkeyed reuse",
        repo="https://github.com/acme/control.git",
        prompt="Newer unkeyed",
        dedup_key="mix-k1",
    ).task
    assert later_unkeyed.id != orig_id

    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()

    assert cli.main(["create", "Keyed original", "--prompt", "Orig", "--key", "mix-k1"]) == 0
    rep_orig = json.loads(capsys.readouterr().out)
    assert rep_orig["id"] == orig_id and rep_orig["replayed"] is True

    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(["create", "Unkeyed reuse", "--prompt", "Newer unkeyed", "--key", "mix-k1"]) == 2
    )
    capsys.readouterr()

    # 2. Deferred-first / successful-retry `create --spawn --key`:
    monkeypatch.setattr(cli, "_spawn_worker_for", _spawn_worker_for)
    monkeypatch.setattr(cli, "_spawn_route", lambda _a: "")
    spawn_calls = 0

    def deferred_then_ok(
        _args: Any, _task: dict[str, Any], *, route: str = ""
    ) -> tuple[subprocess.CompletedProcess[str], str, dict[str, Any]]:
        nonlocal spawn_calls
        del route
        spawn_calls += 1
        if spawn_calls == 1:
            return (
                subprocess.CompletedProcess(["bridge"], 0, stdout="", stderr="carried busy"),
                "bridge",
                {"deferred": True},
            )
        return (
            subprocess.CompletedProcess(["bridge"], 0, stdout="", stderr=""),
            "bridge",
            {"session": "sess-ok", "worktree": "wt-ok", "session_info": {"id": "sess-ok"}},
        )

    monkeypatch.setattr(cli, "_do_spawn", deferred_then_ok)
    def_argv = [
        "create",
        "Deferred spawn",
        "--prompt",
        "Go",
        "--spawn",
        "--async",
        "--key",
        "def-sp-k1",
    ]

    # Attempt 1: task created, spawn deferred -> receipt stays uncommitted/retryable:
    assert cli.main(def_argv) == 0
    def_out1 = json.loads(capsys.readouterr().out)
    capsys.readouterr()
    assert spawn_calls == 1

    # Attempt 2: retries `_spawn_worker_for` on the SAME task, succeeds, and completes receipt:
    assert cli.main(def_argv) == 0
    def_out2 = json.loads(capsys.readouterr().out)
    capsys.readouterr()
    assert def_out2["id"] == def_out1["id"] and spawn_calls == 2

    # Attempt 3: completed receipt replays from cache without invoking `_do_spawn` again:
    assert cli.main(def_argv) == 0
    capsys.readouterr()
    assert spawn_calls == 2

    # 3. Round 10a: `--spawn-backend`, `--spawn-agent`, and `--spawn-charter` are fingerprinted:
    cfg_base = [
        "create",
        "Configured spawn",
        "--prompt",
        "Run",
        "--spawn",
        "--async",
        "--spawn-backend",
        "bridge",
        "--spawn-agent",
        "worker-alpha",
        "--spawn-charter",
        "charter-v1",
        "--key",
        "sp-cfg-k1",
    ]
    assert cli.main(cfg_base) == 0
    capsys.readouterr()
    for variant in (
        [
            "--spawn-backend",
            "bridge",
            "--spawn-agent",
            "worker-alpha",
            "--spawn-charter",
            "charter-v2",
        ],
        [
            "--spawn-backend",
            "bridge",
            "--spawn-agent",
            "worker-beta",
            "--spawn-charter",
            "charter-v1",
        ],
        [
            "--spawn-backend",
            "embody",
            "--spawn-agent",
            "worker-alpha",
            "--spawn-charter",
            "charter-v1",
        ],
    ):
        # Rejects on same-host ledger:
        assert (
            cli.main(
                [
                    "create",
                    "Configured spawn",
                    "--prompt",
                    "Run",
                    "--spawn",
                    "--async",
                    *variant,
                    "--key",
                    "sp-cfg-k1",
                ]
            )
            == 2
        )
        capsys.readouterr()
        # Rejects on cross-host coordinator reconciliation too:
        for db_file in durable.rglob("*.sqlite3*"):
            db_file.unlink()
        assert (
            cli.main(
                [
                    "create",
                    "Configured spawn",
                    "--prompt",
                    "Run",
                    "--spawn",
                    "--async",
                    *variant,
                    "--key",
                    "sp-cfg-k1",
                ]
            )
            == 2
        )
        capsys.readouterr()

    # 4. Round 10b: Unkeyed `--dedup-key` adopted by `create --key`, followed by completion
    #    and later unkeyed reuse, persists coordinator `keyed_create_requests` binding so
    #    another host still replays the adopted task and rejects the newer unkeyed parameters:
    unkeyed_orig = q.create_outcome(
        "Adopted unkeyed",
        repo="https://github.com/acme/control.git",
        prompt="Adopted v1",
        dedup_key="adopt-u-k1",
    ).task
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(["create", "Adopted unkeyed", "--prompt", "Adopted v1", "--key", "adopt-u-k1"])
        == 0
    )
    adopted_out = json.loads(capsys.readouterr().out)
    assert adopted_out["id"] == unkeyed_orig.id and adopted_out["replayed"] is True

    # Mutate & complete `unkeyed_orig`, then reuse `adopt-u-k1` unkeyed:
    q.claim_one("host-a:wt-a", task_id=unkeyed_orig.id)
    q.yield_task(unkeyed_orig.id, worker_id="host-a:wt-a", note="env", exclude="worktree:wt-a")
    q.claim_one("host-b:wt-b", task_id=unkeyed_orig.id)
    q.start(unkeyed_orig.id, worker_id="host-b:wt-b")
    q.complete(unkeyed_orig.id, worker_id="host-b:wt-b", result={"summary": "ok"})
    unkeyed_reuse = q.create_outcome(
        "Later unkeyed reuse",
        repo="https://github.com/acme/control.git",
        prompt="Later v2",
        dedup_key="adopt-u-k1",
    ).task
    assert unkeyed_reuse.id != unkeyed_orig.id

    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(["create", "Adopted unkeyed", "--prompt", "Adopted v1", "--key", "adopt-u-k1"])
        == 0
    )
    host2_adopt = json.loads(capsys.readouterr().out)
    assert host2_adopt["id"] == unkeyed_orig.id and host2_adopt["replayed"] is True

    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(["create", "Later unkeyed reuse", "--prompt", "Later v2", "--key", "adopt-u-k1"])
        == 2
    )
    capsys.readouterr()

    # 5. Round 10c: Historical replay, refreshed-spawn replay, and uncertain reconciliation
    #    all apply `qualify_task()` (`task_authority` + `claim_ref`) before caching and emitting:
    assert (
        cli.main(
            ["--local", "create", "Qualified task", "--prompt", "Local auth", "--key", "qual-k1"]
        )
        == 0
    )
    q_fresh = json.loads(capsys.readouterr().out)
    q_tid = str(q_fresh["id"])
    assert q_fresh["task_authority"] == "local"
    assert q_fresh["claim_ref"] == f"dispatch-local-task:{q_tid}"

    # Cross-host historical replay with `--local` preserves `task_authority` + `claim_ref`
    # both on immediate coordinator replay AND subsequent SQLite-WAL cache hit:
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            ["--local", "create", "Qualified task", "--prompt", "Local auth", "--key", "qual-k1"]
        )
        == 0
    )
    q_hist = json.loads(capsys.readouterr().out)
    assert q_hist["replayed"] is True
    assert q_hist["task_authority"] == "local"
    assert q_hist["claim_ref"] == f"dispatch-local-task:{q_tid}"

    assert (
        cli.main(
            ["--local", "create", "Qualified task", "--prompt", "Local auth", "--key", "qual-k1"]
        )
        == 0
    )
    q_cached = json.loads(capsys.readouterr().out)
    assert q_cached["replayed"] is True
    assert q_cached["task_authority"] == "local"
    assert q_cached["claim_ref"] == f"dispatch-local-task:{q_tid}"

    # Uncertain-ledger `_reconcile_coord` recovery with `--shared` also qualifies before caching:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "http://127.0.0.1:4780")
    assert (
        cli.main(
            [
                "--shared",
                "create",
                "Shared qualified",
                "--prompt",
                "Central auth",
                "--key",
                "qual-shared-k1",
            ]
        )
        == 0
    )
    qs_fresh = json.loads(capsys.readouterr().out)
    qs_tid = str(qs_fresh["id"])
    assert qs_fresh["task_authority"] == "central"

    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    # Seed an `uncertain` receipt in the ledger and verify `_reconcile_coord` qualifies it:
    from agent_dispatch._dispatch_key_ledger import (
        DispatchKeyLedger,
        prepare_normalized_create_request,
    )
    from agent_dispatch.cli_convergence import _resolve_coordinator_scope

    sh_args = cli.build_parser().parse_args(
        [
            "--shared",
            "create",
            "Shared qualified",
            "--prompt",
            "Central auth",
            "--key",
            "qual-shared-k1",
        ]
    )
    sh_norm, _ = prepare_normalized_create_request(
        sh_args, cli, "https://github.com/acme/control.git"
    )
    assert sh_norm is not None
    sh_scope = _resolve_coordinator_scope(sh_args, cli, "https://github.com/acme/control.git")
    sh_ledger = DispatchKeyLedger()
    sh_tok, _ = sh_ledger.acquire_or_wait(
        sh_scope, "qual-shared-k1", DispatchKeyLedger.fingerprint(sh_norm)
    )
    sh_ledger.mark_uncertain(sh_scope, "qual-shared-k1", sh_tok, "simulated lost HTTP response")

    assert (
        cli.main(
            [
                "--shared",
                "create",
                "Shared qualified",
                "--prompt",
                "Central auth",
                "--key",
                "qual-shared-k1",
            ]
        )
        == 0
    )
    qs_rec = json.loads(capsys.readouterr().out)
    assert qs_rec["replayed"] is True
    assert qs_rec["task_authority"] == "central"
    assert qs_rec["claim_ref"] == f"dispatch-central-task:{qs_tid}"
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_URL", raising=False)

    # 6. Round 13: Keyed task created without `request_fingerprint` (`client_fingerprint == ''`)
    #    persists the first accepted binding's fingerprint into BOTH `keyed_create_requests`
    #    and `tasks.creation_intent`, rejects subsequent conflicting bindings, and survives
    #    task mutations (`excludes` on yield):
    no_fp_task = q.create_outcome(
        "Unfingerprinted keyed",
        repo="https://github.com/acme/control.git",
        prompt="Initial prompt",
        dedup_key="nofp-bind-k1",
        creation_intent={"keyed": True, "proposed": False, "claim": False, "spawn": False},
    ).task
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()

    # First CLI replay binds and persists `request_fingerprint` into both tables:
    assert (
        cli.main(
            [
                "create",
                "Unfingerprinted keyed",
                "--prompt",
                "Initial prompt",
                "--key",
                "nofp-bind-k1",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Second `/tasks/keyed-bind` with a conflicting `request_fingerprint` is rejected (409):
    bad_bind = http_client.post(
        "/tasks/keyed-bind",
        json={
            "repo": "https://github.com/acme/control.git",
            "dedup_key": "nofp-bind-k1",
            "task_id": no_fp_task.id,
            "request_fingerprint": "deadbeef" * 8,
        },
    )
    assert bad_bind.status_code == 409

    # Mutate task fields via `yield_task` (`excludes` changes) and verify another host still
    # replays `no_fp_task` via the persisted `request_fingerprint`:
    q.claim_one("host-a:wt-a", task_id=no_fp_task.id)
    q.yield_task(no_fp_task.id, worker_id="host-a:wt-a", note="env", exclude="worktree:wt-a")
    for db_file in durable.rglob("*.sqlite3*"):
        db_file.unlink()
    assert (
        cli.main(
            [
                "create",
                "Unfingerprinted keyed",
                "--prompt",
                "Initial prompt",
                "--key",
                "nofp-bind-k1",
            ]
        )
        == 0
    )
    nofp_rep = json.loads(capsys.readouterr().out)
    assert nofp_rep["id"] == no_fp_task.id and nofp_rep["replayed"] is True
