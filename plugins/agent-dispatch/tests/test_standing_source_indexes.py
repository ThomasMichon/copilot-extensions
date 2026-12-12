"""Query-plan regression tests for standing-source partial indexes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
import sqlite3
from typing import Any

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_standing_charters import StandingCharterDeclaration


class _RecordingConn:
    def __init__(self, conn: sqlite3.Connection, calls: list[tuple[str, Any]]) -> None:
        self._conn = conn
        self._calls = calls

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        self._calls.append((sql, parameters))
        return self._conn.execute(sql, parameters)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_standing_source_queries_use_partial_indexes(tmp_path: Path) -> None:
    """Standing source repository and reconciliation queries must use partial indexes."""
    repo = "owner/repo"
    queue = TaskQueue(tmp_path / "tasks.db")
    for idx in range(30):
        queue.create(title=f"Finite {idx}", repo=repo, prompt="work")

    decl = StandingCharterDeclaration(
        namespace="ns-a",
        charter_key="charter",
        lane_key="lane",
        effort_ref="efforts/active/example",
        materialization_ref="docs/example.md",
        source_revision="rev-1",
        expected_materialization_revision="mat-1",
    )

    executed: list[tuple[str, Any]] = []
    orig_connect = queue._connect

    @contextmanager
    def _recording_connect() -> Iterator[Any]:
        with orig_connect() as conn:
            yield _RecordingConn(conn, executed)

    setattr(queue, "_connect", _recording_connect)
    try:
        queue.reconcile_standing_source_set(
            repo, "ns-a", [{"title": "Dispatcher", "declaration": asdict(decl), "enabled": True}],
            revision="r1", expected_observation=None,
        )
        reconcile_queries = [
            (sql, params) for sql, params in executed
            if sql.lstrip().upper().startswith("SELECT ID FROM TASKS")
            and "standing_charter" in sql
        ]
        executed.clear()

        assert queue.standing_source_repositories("ns-a") == [repo]
        assert queue.standing_source_repositories("ns-empty") == []
        repo_queries = [
            (sql, params) for sql, params in executed
            if "standing_source_observations" in sql and "UNION" in sql.upper()
        ]
    finally:
        setattr(queue, "_connect", orig_connect)

    assert reconcile_queries, "expected standing-source reconciliation query on tasks"
    assert repo_queries, "expected standing_source_repositories UNION query"

    with queue._connect() as conn:
        repo_sql, repo_params = repo_queries[0]
        plan_repos = " | ".join(
            str(row["detail"])
            for row in conn.execute(f"EXPLAIN QUERY PLAN {repo_sql}", repo_params).fetchall()
        )
        assert "idx_standing_source_obs_namespace" in plan_repos, plan_repos
        assert "idx_tasks_standing_namespace_repo" in plan_repos, plan_repos

        rec_sql, rec_params = reconcile_queries[0]
        plan_source = " | ".join(
            str(row["detail"])
            for row in conn.execute(f"EXPLAIN QUERY PLAN {rec_sql}", rec_params).fetchall()
        )
        assert (
            "idx_standing_identity" in plan_source
            or "idx_tasks_standing_namespace_repo" in plan_source
        ), plan_source
