"""Query-plan regression tests for standing-source partial indexes."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_standing_charters import StandingCharterDeclaration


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
    queue.reconcile_standing_source_set(
        repo, "ns-a", [{"title": "Dispatcher", "declaration": asdict(decl), "enabled": True}],
        revision="r1", expected_observation=None,
    )
    assert queue.standing_source_repositories("ns-a") == [repo]
    assert queue.standing_source_repositories("ns-empty") == []

    with queue._connect() as conn:
        plan_repos = " | ".join(
            str(row["detail"]) for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT repo FROM standing_source_observations WHERE namespace=? "
                "UNION SELECT repo FROM tasks WHERE kind='standing-charter' "
                "AND json_extract(standing_charter, '$.declaration.namespace')=? ORDER BY repo",
                ("ns-a", "ns-a"),
            ).fetchall()
        )
        assert "idx_standing_source_obs_namespace" in plan_repos, plan_repos
        assert "idx_tasks_standing_namespace_repo" in plan_repos, plan_repos

        plan_source = " | ".join(
            str(row["detail"]) for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id FROM tasks WHERE repo=? AND kind='standing-charter' "
                "AND json_extract(standing_charter, '$.declaration.namespace')=?",
                (repo, "ns-a"),
            ).fetchall()
        )
        assert (
            "idx_standing_identity" in plan_source
            or "idx_tasks_standing_namespace_repo" in plan_source
        ), plan_source
