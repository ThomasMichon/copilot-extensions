"""Authoritative waiter-generation claim status snapshot, HTTP route, and CLI tests."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from typing import Any, Iterator

from fastapi.testclient import TestClient
import pytest

from agent_dispatch import __main__ as cli
from agent_dispatch import config as cfg
from agent_dispatch import coordinator, task_lifecycle_cli, waiter_claim_status
from agent_dispatch.client import DispatchError
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task


def _make_suspended_task_with_waiter(
    queue: TaskQueue,
    *,
    worktree: str = "wt-src",
    host: str = "host-a",
) -> tuple[str, int]:
    task = queue.create(title="waiter test", repo="demo/repo")
    assert isinstance(task, Task)
    claimed = queue.claim_one(f"{host}/{worktree}", repo="demo/repo", task_id=task.id)
    assert claimed is not None
    queue.start(task.id, f"{host}/{worktree}", owner_session_id="sess-1")
    queue.suspend(task.id, f"{host}/{worktree}", reason="waiting")
    prepared = queue.prepare_run_waiter(
        task.id,
        worker_id=f"{host}/{worktree}",
        reason="waiting",
        host=host,
        resume_worktree=f"{host}/{worktree}",
        command=["sleep", "1"],
    )
    return task.id, int(prepared["generation"])


def test_waiter_claim_status_lifecycle_states_and_abort_rollback_guard(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "queue.db")
    task_id, gen1 = _make_suspended_task_with_waiter(queue)

    # 1. Preparing waiter is live -> not released.
    s_prep = waiter_claim_status.read_snapshot(queue, task_id, gen1)
    assert waiter_claim_status.valid_snapshot(s_prep, task_id=task_id, generation=gen1)
    assert s_prep["released"] is False
    assert s_prep["waiter_state"] == "preparing"
    assert s_prep["reason"] == "waiter-active"

    # 2. Aborting preparing waiter WITHOUT resuming (failed rollback resume) stays unreleased!
    cancelled = queue.cancel_preparing_run_waiter(task_id, generation=gen1, reason="spawn failed")
    assert cancelled is not None
    s_aborted = waiter_claim_status.read_snapshot(queue, task_id, gen1)
    assert waiter_claim_status.valid_snapshot(s_aborted, task_id=task_id, generation=gen1)
    assert s_aborted["waiter_state"] == "retired"
    assert s_aborted["task_state"] == "suspended"
    assert s_aborted["released"] is False
    assert s_aborted["reason"] == "task-still-suspended-without-settlement"

    # 3. Once rollback resume moves the task out of suspended, gen1 is proven released.
    queue.resume(task_id, "host-a/wt-src", reuse_session=True)
    s_resumed = waiter_claim_status.read_snapshot(queue, task_id, gen1)
    assert s_resumed["released"] is True
    assert s_resumed["reason"] == "waiter-released"
    assert s_resumed["resume_worktree"] == "host-a/wt-src"

    # 4. Armed waiter retired with wake: pending/stale/failed stay unreleased; delivered is released.
    queue.suspend(task_id, "host-a/wt-src", reason="waiting again")
    prep2 = queue.prepare_run_waiter(
        task_id,
        worker_id="host-a/wt-src",
        reason="waiting again",
        host="host-a",
        resume_worktree="host-a/wt-src",
        command=["sleep", "2"],
    )
    gen2 = int(prep2["generation"])
    queue.arm_run_waiter(task_id, generation=gen2, pid=4242, host="host-a", start_token="tok-2")
    s_active = waiter_claim_status.read_snapshot(queue, task_id, gen2)
    assert s_active["released"] is False and s_active["waiter_state"] == "active"

    retired = queue.retire_run_waiter_with_wake(
        task_id,
        generation=gen2,
        pid=4242,
        host="host-a",
        start_token="tok-2",
        reason="done",
        message="wake",
        sender="agent-dispatch-hibernate",
    )
    assert retired is not None
    s_pending_wake = waiter_claim_status.read_snapshot(queue, task_id, gen2)
    assert s_pending_wake["released"] is False
    assert s_pending_wake["unsettled_wakes"] is True
    assert s_pending_wake["reason"] == "waiter-wake-unsettled"

    # Simulate stale wake -> still unsettled (legacy missing-receipt gap must stay preserved).
    with queue._connect() as conn:
        conn.execute(
            "UPDATE run_waiter_wakes SET status = 'stale' WHERE task_id = ? AND waiter_generation = ?",
            (task_id, gen2),
        )
        conn.commit()
    s_stale = waiter_claim_status.read_snapshot(queue, task_id, gen2)
    assert s_stale["released"] is False
    assert s_stale["reason"] == "waiter-wake-unsettled"

    # Once delivered -> affirmatively released.
    with queue._connect() as conn:
        conn.execute(
            "UPDATE run_waiter_wakes SET status = 'delivered' WHERE task_id = ? AND waiter_generation = ?",
            (task_id, gen2),
        )
        conn.commit()
    s_delivered = waiter_claim_status.read_snapshot(queue, task_id, gen2)
    assert s_delivered["released"] is True
    assert s_delivered["reason"] == "waiter-released"

    # 4b. Superseded waiter generation with newer generation is proven released.
    prep3 = queue.prepare_run_waiter(
        task_id,
        worker_id="host-a/wt-src",
        reason="waiting 3",
        host="host-a",
        resume_worktree="host-a/wt-src",
        command=["sleep", "3"],
    )
    gen3 = int(prep3["generation"])
    queue.arm_run_waiter(task_id, generation=gen3, pid=4343, host="host-a", start_token="tok-3")
    prep4 = queue.prepare_run_waiter(
        task_id,
        worker_id="host-a/wt-src",
        reason="waiting 4",
        host="host-a",
        resume_worktree="host-a/wt-src",
        command=["sleep", "4"],
    )
    gen4 = int(prep4["generation"])
    assert gen4 > gen3
    s_superseded_pending = waiter_claim_status.read_snapshot(queue, task_id, gen3)
    assert s_superseded_pending["waiter_state"] == "superseded"
    assert s_superseded_pending["unsettled_wakes"] is True
    assert s_superseded_pending["released"] is False
    assert s_superseded_pending["reason"] == "waiter-wake-unsettled"

    with queue._connect() as conn:
        conn.execute(
            "UPDATE run_waiter_wakes SET status = 'delivered' WHERE task_id = ? AND waiter_generation = ?",
            (task_id, gen3),
        )
        conn.commit()
    s_superseded = waiter_claim_status.read_snapshot(queue, task_id, gen3)
    assert s_superseded["waiter_state"] == "superseded"
    assert s_superseded["released"] is True
    assert s_superseded["reason"] == "waiter-released"
    s_latest = waiter_claim_status.read_snapshot(queue, task_id, gen4)
    assert s_latest["released"] is False
    assert s_latest["reason"] == "waiter-active"

    # 5. Unknown generation on existing task and missing task return versioned negative snapshots.
    s_missing_gen = waiter_claim_status.read_snapshot(queue, task_id, 99)
    assert s_missing_gen["task_exists"] is True
    assert s_missing_gen["waiter_exists"] is False
    assert s_missing_gen["released"] is False
    assert s_missing_gen["reason"] == "waiter-generation-not-found"

    missing_id = "f" * 32
    s_missing_task = waiter_claim_status.read_snapshot(queue, missing_id, 1)
    assert waiter_claim_status.valid_snapshot(s_missing_task, task_id=missing_id, generation=1)
    assert s_missing_task["authority_configured"] is True
    assert s_missing_task["task_exists"] is False
    assert s_missing_task["released"] is False
    assert s_missing_task["reason"] == "task-not-found"


def test_http_route_returns_versioned_positive_and_negative_snapshots(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "queue.db")
    task_id, gen = _make_suspended_task_with_waiter(queue)
    app = coordinator.create_app(queue=queue)
    client = TestClient(app)

    live_resp = client.get(f"/tasks/{task_id}/run-waiter/{gen}/claim-status")
    assert live_resp.status_code == 200
    body = live_resp.json()
    assert body["exists"] is True
    assert body["waiter_claim_status"]["released"] is False

    missing_resp = client.get(f"/tasks/{'0' * 32}/run-waiter/1/claim-status")
    assert missing_resp.status_code == 200
    miss_body = missing_resp.json()
    assert miss_body["exists"] is False
    assert miss_body["waiter_claim_status"]["task_exists"] is False
    assert miss_body["waiter_claim_status"]["authority_configured"] is True

    bad_resp = client.get("/tasks/not-hex/run-waiter/1/claim-status")
    assert bad_resp.status_code == 400


def test_cli_claim_status_waiter_generation_authorities_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_id = "a" * 32

    # 1. Local-only host: --shared with no AGENT_DISPATCH_SHARED_URL -> versioned authority_configured=False.
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_URL", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    monkeypatch.setattr(cfg, "shared_url", lambda: None)
    args_shared = argparse.Namespace(
        task_id=task_id,
        waiter_generation=1,
        native_restart_policy=False,
        local=False,
        shared=True,
        url=None,
        token=None,
    )
    assert task_lifecycle_cli._cmd_claim_status(args_shared) == 0
    out_shared = json.loads(capsys.readouterr().out)
    assert out_shared["exists"] is False
    assert out_shared["waiter_claim_status"]["authority_configured"] is False
    assert out_shared["waiter_claim_status"]["authority"] == "central"

    # 2. Central-only host: --local with central default authority and no local config/artifacts -> authority_configured=False.
    monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", "central")
    for env_name in waiter_claim_status._LOCAL_CONFIG_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setattr(cfg, "shared_url", lambda: "https://example.com/dispatch")
    monkeypatch.setattr(cfg, "default_db_path", lambda: tmp_path / "absent.db")
    monkeypatch.setattr(cfg, "run_dir", lambda: tmp_path / "empty-run")
    monkeypatch.setattr(cfg, "routing_dir", lambda: tmp_path / "empty-routing")
    monkeypatch.setattr(cfg, "has_live_local_coordinator", lambda **_kw: False)
    args_local = argparse.Namespace(
        task_id=task_id,
        waiter_generation=1,
        native_restart_policy=False,
        local=True,
        shared=False,
        url=None,
        token=None,
    )
    assert task_lifecycle_cli._cmd_claim_status(args_local) == 0
    out_local = json.loads(capsys.readouterr().out)
    assert out_local["waiter_claim_status"]["authority_configured"] is False
    assert out_local["waiter_claim_status"]["authority"] == "local"

    # 2b. Central-default host WITH custom AGENT_DISPATCH_DB or existing endpoint.json -> NOT unconfigured!
    class _UnreachableClient:
        def waiter_claim_status(self, _tid: str, _gen: int) -> dict[str, Any]:
            raise RuntimeError("connection refused")

    @contextmanager
    def unreachable_client(_args: Any, **_kwargs: Any) -> Iterator[_UnreachableClient]:
        yield _UnreachableClient()

    monkeypatch.setattr(cli, "_client", unreachable_client)
    monkeypatch.setenv("AGENT_DISPATCH_DB", str(tmp_path / "custom.db"))
    assert task_lifecycle_cli._cmd_claim_status(args_local) == 1
    assert "unreachable" in capsys.readouterr().err.lower()
    monkeypatch.delenv("AGENT_DISPATCH_DB", raising=False)

    run_path = tmp_path / "configured-run"
    run_path.mkdir()
    (run_path / "endpoint.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cfg, "run_dir", lambda: run_path)
    assert task_lifecycle_cli._cmd_claim_status(args_local) == 1
    assert "unreachable" in capsys.readouterr().err.lower()
    monkeypatch.setattr(cfg, "run_dir", lambda: tmp_path / "empty-run")

    # 2c. Legacy authority (--waiter-generation without --local/--shared/--url) is refused before client open.
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    monkeypatch.setattr(
        cli,
        "_client",
        lambda *_a, **_kw: pytest.fail("legacy authority must be rejected before opening client"),
    )
    args_legacy = argparse.Namespace(
        task_id=task_id,
        waiter_generation=1,
        native_restart_policy=False,
        local=False,
        shared=False,
        url=None,
        token=None,
    )
    assert task_lifecycle_cli._cmd_claim_status(args_legacy) == 1
    assert "explicit task authority" in capsys.readouterr().err.lower()

    # 3. Older coordinator returning HTTP 404 (no versioned snapshot) -> exit 1 (unavailable).
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    monkeypatch.setattr(cfg, "shared_url", lambda: "https://example.com/dispatch")

    class _OldClient:
        def waiter_claim_status(self, _tid: str, _gen: int) -> dict[str, Any]:
            raise DispatchError(404, "Not Found")

    @contextmanager
    def fake_client(_args: Any, **kwargs: Any) -> Iterator[_OldClient]:
        assert kwargs.get("ensure") is False
        assert kwargs.get("allow_ssh_failover") is False
        assert kwargs.get("read_only") is not True  # preserves command-backed shared_token()
        yield _OldClient()

    monkeypatch.setattr(cli, "_client", fake_client)
    assert task_lifecycle_cli._cmd_claim_status(args_shared) == 1
    assert "404" in capsys.readouterr().err
