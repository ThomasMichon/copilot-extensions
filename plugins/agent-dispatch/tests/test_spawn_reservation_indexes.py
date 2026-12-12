"""Query-plan regression tests for spawn_reservations latest-only and pool-accountable lookups."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Any

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task


class _RecordingConn:
    def __init__(self, conn: sqlite3.Connection, calls: list[tuple[str, Any]]) -> None:
        self._conn = conn
        self._calls = calls

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        self._calls.append((sql, parameters))
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_spawn_reservation_latest_only_and_pool_accountable_query_plans(tmp_path: Path) -> None:
    """Latest-attempt, state-ordered, and pool-accountable queries must avoid O(N^2) scans."""
    repo = "owner/repo"
    queue = TaskQueue(tmp_path / "tasks.db")
    task_ids: list[str] = []
    for idx in range(40):
        task = queue.create(title=f"Task {idx}", repo=repo, prompt="work")
        assert isinstance(task, Task)
        task_ids.append(task.id)
        res1, ok1 = queue.reserve_spawn(task.id, now=1000.0 + idx * 10 + 1)
        assert ok1 and res1.attempt == 1
        queue.fail_spawn(res1.key, detail="boom", now=1000.0 + idx * 10 + 1.5)
        res2, ok2 = queue.reserve_spawn(task.id, now=1000.0 + idx * 10 + 2)
        assert ok2 and res2.attempt == 2
        if idx % 3 == 0:
            queue.fail_spawn(res2.key, detail="boom2", now=1000.0 + idx * 10 + 2.5)
        else:
            queue.settle_spawn(res2.key, now=1000.0 + idx * 10 + 2.5)

    bound_res, ok3 = queue.reserve_spawn(task_ids[0], now=2000.0)
    assert ok3 and bound_res.attempt == 3
    with queue._connect() as conn:
        # Retain historical bindings across prior attempts so selective reservation
        # filters (native_release_pending / conclusion_state) must stay on their
        # reservation indexes instead of scanning retained bindings.
        prior_keys = [
            row["key"]
            for row in conn.execute(
                "SELECT key FROM spawn_reservations WHERE key != ?",
                (bound_res.key,),
            ).fetchall()
        ]
        conn.executemany(
            "INSERT INTO pool_reservation_bindings (reservation_key, registration_id, machine, env, capabilities) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (key, "declared:test:pool", "host-a", "default", "[]")
                for key in prior_keys[:60]
            ],
        )
        conn.execute(
            "INSERT INTO pool_reservation_bindings (reservation_key, registration_id, machine, env, capabilities) "
            "VALUES (?, ?, ?, ?, ?)",
            (bound_res.key, "declared:test:pool", "host-a", "default", "[]"),
        )
        conn.execute(
            "UPDATE spawn_reservations SET native_release_pending = 1, conclusion_state = 'pending' "
            "WHERE key = ?",
            (bound_res.key,),
        )

    executed: list[tuple[str, Any]] = []
    orig_connect = queue._connect

    @contextmanager
    def _recording_connect() -> Iterator[Any]:
        with orig_connect() as conn:
            yield _RecordingConn(conn, executed)

    setattr(queue, "_connect", _recording_connect)
    try:
        latest = queue.latest_reservation(task_ids[0])
        assert latest is not None and latest.attempt == 3
        latest_sqls = [(s, p) for s, p in executed if "FROM spawn_reservations" in s]
        executed.clear()

        latest_rows = queue.list_reservations(latest_only=True, limit=10)
        assert len(latest_rows) == 10
        assert all(r.attempt >= 2 for r in latest_rows)
        unfiltered_sqls = [(s, p) for s, p in executed if "FROM spawn_reservations" in s]
        executed.clear()

        failed_rows = queue.list_reservations(state="failed", latest_only=True, limit=10)
        assert len(failed_rows) == 10
        assert all(r.state == "failed" and r.attempt == 2 for r in failed_rows)
        failed_sqls = [(s, p) for s, p in executed if "FROM spawn_reservations" in s]
        executed.clear()

        acct_rows = queue.list_reservations(pool_accountable=True, limit=10)
        assert len(acct_rows) <= 10
        acct_sqls = [(s, p) for s, p in executed if "pool_reservation_bindings" in s and "SELECT r.*" in s]
        executed.clear()

        inst_rows = queue.list_reservations(
            pool_accountable=True,
            pool_instance=("declared:test:pool", "host-a", "default"),
            limit=10,
        )
        assert len(inst_rows) <= 10
        inst_sqls = [(s, p) for s, p in executed if "pool_reservation_bindings" in s and "SELECT r.*" in s]
        executed.clear()

        rel_rows = queue.list_reservations(
            pool_accountable=True,
            native_release_pending=True,
            limit=10,
        )
        assert len(rel_rows) <= 1
        rel_sqls = [(s, p) for s, p in executed if "SELECT r.*" in s and "native_release_pending" in s]
        executed.clear()

        conc_rows = queue.list_reservations(
            pool_accountable=True,
            conclusion_state="pending",
            limit=10,
        )
        assert len(conc_rows) <= 1
        conc_sqls = [(s, p) for s, p in executed if "SELECT r.*" in s and "conclusion_state" in s]
        executed.clear()

        settled_conc_rows = queue.list_reservations(
            state="settled",
            conclusion_state="pending",
            limit=10,
        )
        assert len(settled_conc_rows) == 0
        settled_conc_sqls = [
            (s, p) for s, p in executed
            if "SELECT r.*" in s and "conclusion_state" in s and "r.state IN" in s
        ]
        executed.clear()

        single_state_acct_rows = queue.list_reservations(
            pool_accountable=True,
            state="spawned",
            limit=10,
        )
        assert len(single_state_acct_rows) == 0
        single_state_acct_sqls = [
            (s, p) for s, p in executed
            if "SELECT r.*" in s and "r.state IN" in s and "pool_reservation_bindings" in s
        ]
        executed.clear()

        broad_state_acct_rows = queue.list_reservations(
            pool_accountable=True,
            state=("reserved", "spawned", "settled"),
            limit=10,
        )
        assert len(broad_state_acct_rows) <= 10
        broad_state_acct_sqls = [
            (s, p) for s, p in executed
            if "SELECT r.*" in s and "r.state IN" in s and "CROSS JOIN spawn_reservations" in s
        ]
    finally:
        setattr(queue, "_connect", orig_connect)

    assert (
        latest_sqls and unfiltered_sqls and failed_sqls and acct_sqls
        and inst_sqls and rel_sqls and conc_sqls and settled_conc_sqls
        and single_state_acct_sqls and broad_state_acct_sqls
    )

    def _explain(sql: str, params: Any) -> str:
        with queue._connect() as conn:
            return " | ".join(
                str(row["detail"])
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            )

    p_latest = _explain(*latest_sqls[0])
    assert "idx_spawn_res_task_attempt" in p_latest and "USE TEMP B-TREE" not in p_latest, p_latest

    p_unfiltered = _explain(*unfiltered_sqls[0])
    assert "idx_spawn_res_reserved_at" in p_unfiltered, p_unfiltered
    assert "COVERING INDEX idx_spawn_res_task_attempt" in p_unfiltered, p_unfiltered
    assert "USE TEMP B-TREE" not in p_unfiltered, p_unfiltered

    p_failed = _explain(*failed_sqls[0])
    assert "idx_spawn_res_state_reserved_at" in p_failed, p_failed
    assert "COVERING INDEX idx_spawn_res_task_attempt" in p_failed, p_failed
    assert "USE TEMP B-TREE" not in p_failed, p_failed

    p_acct = _explain(*acct_sqls[0])
    assert "SCAN r" not in p_acct and "pool_reservation_bindings" in p_acct, p_acct

    p_inst = _explain(*inst_sqls[0])
    assert "idx_pool_reservation_identity" in p_inst and "SCAN r" not in p_inst, p_inst

    p_rel = _explain(*rel_sqls[0])
    assert "idx_spawn_res_native_release_pending" in p_rel and "SCAN p" not in p_rel, p_rel

    p_conc = _explain(*conc_sqls[0])
    assert "idx_spawn_res_conclusion" in p_conc and "SCAN p" not in p_conc, p_conc

    p_settled_conc = _explain(*settled_conc_sqls[0])
    assert "idx_spawn_res_conclusion_state_reserved_at" in p_settled_conc, p_settled_conc
    assert "USE TEMP B-TREE" not in p_settled_conc, p_settled_conc

    p_single_state_acct = _explain(*single_state_acct_sqls[0])
    assert "idx_spawn_res_state_reserved_at" in p_single_state_acct, p_single_state_acct
    assert "SCAN p" not in p_single_state_acct, p_single_state_acct
    assert "USE TEMP B-TREE" not in p_single_state_acct, p_single_state_acct

    p_broad_state_acct = _explain(*broad_state_acct_sqls[0])
    assert "SCAN r" not in p_broad_state_acct and "pool_reservation_bindings" in p_broad_state_acct, p_broad_state_acct


def test_task_list_queries_use_created_at_indexes_without_temp_sort(tmp_path: Path) -> None:
    """Task listing and claim scans use created_at indexes instead of full scans / temp sorts."""
    from agent_dispatch.core_v2 import schema as v2_schema

    v2_conn = sqlite3.connect(":memory:")
    v2_conn.row_factory = sqlite3.Row
    v2_schema.migrate_core_v2_schema(v2_conn)
    v2_indexes = {
        str(row[0])
        for row in v2_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tasks'"
        ).fetchall()
    }
    v2_conn.close()
    expected_indexes = {
        "idx_tasks_created_at",
        "idx_tasks_status_created_at",
        "idx_tasks_repo_created_at",
        "idx_tasks_repo_status_created_at",
    }
    assert expected_indexes <= v2_indexes

    queue = TaskQueue(tmp_path / "tasks.db")
    for idx in range(12):
        repo = "repo-a" if idx % 2 == 0 else "repo-b"
        task = queue.create(title=f"task-{idx}", prompt="p", repo=repo)
        assert isinstance(task, Task)
        if idx % 3 == 0:
            queue.abandon(task.id, permitted=True, reason="done")

    with queue._connect() as conn:
        indexes = {
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tasks'"
            ).fetchall()
        }
        assert expected_indexes <= indexes

    executed: list[tuple[str, Any]] = []
    orig_connect = queue._connect

    @contextmanager
    def _recording_connect() -> Iterator[Any]:
        with orig_connect() as conn:
            yield _RecordingConn(conn, executed)

    setattr(queue, "_connect", _recording_connect)
    try:
        unfiltered = queue.list(limit=5)
        assert len(unfiltered) == 5
        unfiltered_sql = [(s, p) for s, p in executed if "FROM tasks" in s and "ORDER BY created_at DESC" in s]
        executed.clear()

        by_repo = queue.list(repo="repo-a", limit=5)
        assert len(by_repo) == 5
        repo_sql = [(s, p) for s, p in executed if "FROM tasks" in s and "ORDER BY created_at DESC" in s]
        executed.clear()

        by_status = queue.list(status="abandoned", limit=5)
        assert len(by_status) == 4
        status_sql = [(s, p) for s, p in executed if "FROM tasks" in s and "ORDER BY created_at DESC" in s]
        executed.clear()

        by_repo_status = queue.list(repo="repo-a", status="abandoned", limit=5)
        assert len(by_repo_status) == 2
        repo_status_sql = [(s, p) for s, p in executed if "FROM tasks" in s and "ORDER BY created_at DESC" in s]
        executed.clear()
    finally:
        setattr(queue, "_connect", orig_connect)

    assert unfiltered_sql and repo_sql and status_sql and repo_status_sql

    def _explain(sql: str, params: Any) -> str:
        with queue._connect() as conn:
            return " | ".join(
                str(row["detail"])
                for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            )

    p_unfiltered = _explain(*unfiltered_sql[0])
    assert "idx_tasks_created_at" in p_unfiltered and "USE TEMP B-TREE" not in p_unfiltered, p_unfiltered

    p_repo = _explain(*repo_sql[0])
    assert "idx_tasks_repo_created_at" in p_repo and "USE TEMP B-TREE" not in p_repo, p_repo

    p_status = _explain(*status_sql[0])
    assert "idx_tasks_status_created_at" in p_status and "USE TEMP B-TREE" not in p_status, p_status

    p_repo_status = _explain(*repo_status_sql[0])
    assert "idx_tasks_repo_status_created_at" in p_repo_status and "USE TEMP B-TREE" not in p_repo_status, p_repo_status

