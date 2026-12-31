"""Focused regression tests for AgendaRuntime.reconcile query, lock, and path bounds."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import agenda_runtime, tracking
from agent_worktrees.worktrees_runtime import WorktreesRuntime


def _graphed_observation(project: str, wid: str, session: str, revision: int = 1) -> dict[str, Any]:
    return {
        "schema": "efforts.agenda-observation",
        "version": 2,
        "source": {"worktree": wid, "session": session, "store_id": "a" * 32},
        "revision": revision,
        "committed_at": "2026-11-01T07:00:00Z",
        "snapshot": {
            "worktree": wid,
            "revision": revision,
            "status": "replanning",
            "root": f"Complete {project} task",
            "stack": ["Original root", "Subqueue"],
            "next_action": "Run bounded tests",
            "exit_criteria": ["Contract preserved"],
            "declared_outcomes": {"done": "All checks pass"},
            "queued": ["Tail item"],
            "parked": 0,
            "notes": [],
            "cursor_version": 4,
            "deferred": [],
            "due_rechecks": [],
            "next_revisit_at": None,
        },
        "graph": {
            "version": 1,
            "revision": revision,
            "cursor": {"frame": "child", "item": "probe", "stack": ["root", "child"]},
            "frames": [
                {
                    "id": "root",
                    "parent": None,
                    "via": None,
                    "state": "active",
                    "label": "task:assignment",
                    "returns": None,
                },
                {
                    "id": "child",
                    "parent": "root",
                    "via": "parent",
                    "state": "active",
                    "label": "subqueue: Run parent",
                    "returns": "Reassess parent",
                },
            ],
            "items": [
                {
                    "id": "parent",
                    "frame": "root",
                    "label": "Run parent",
                    "state": "replanning",
                    "attempts": 1,
                },
                {
                    "id": "probe",
                    "frame": "child",
                    "label": "Probe",
                    "state": "running",
                    "attempts": 1,
                },
            ],
            "history": [],
            "omitted": {"frames": 0, "items": 0, "history": 0},
        },
    }


def _make_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorktreesRuntime:
    directories: dict[str, Path] = {}
    for project in ("alpha", "beta"):
        directory = tmp_path / project / "records"
        directory.mkdir(parents=True)
        directories[project] = directory
        record = tracking.WorktreeRecord(
            worktree_id=f"{project}-lane",
            branch=f"worktree/{project}-lane",
            worktree_path=str(directory),
            repo=project,
            machine="synthetic-machine",
            platform="linux",
            started_at="2026-11-01T00:00:00",
            last_resumed_at="",
            resume_count=0,
            title=None,
            status="active",
            completed_at=None,
            sessions=[tracking.SessionEntry(f"head-{project}", "2026-11-01T00:00:00")],
        )
        tracking.save_record(record, directory / f"{project}-lane.yaml")

    def owning_dir(wid: str, repo: str | None = None) -> Path:
        assert repo is not None
        return directories[repo]

    monkeypatch.setattr(tracking, "_owning_tracking_dir", owning_dir)
    owner = WorktreesRuntime(tmp_path / "current.sqlite3", elected=lambda: True)
    owner.activate()
    return owner


def test_reconcile_skips_full_decode_write_lock_and_unchanged_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _make_runtime(tmp_path, monkeypatch)
    try:
        alpha_rows = [{"id": "alpha-lane"}] + [{"id": f"alpha-extra-{i}"} for i in range(15)]
        beta_rows = [{"id": "beta-lane"}] + [{"id": f"beta-extra-{i}"} for i in range(10)]
        owner.publish("alpha", alpha_rows, observed_at=1)
        owner.publish("beta", beta_rows, observed_at=1)

        body = _graphed_observation("alpha", "alpha-lane", "head-alpha")
        pub_result = owner.agendas.publish(
            {
                "contract_version": 2,
                "project": "alpha",
                "expected_generation": owner.store.generation,
                "observation": body,
            }
        )
        assert pub_result["ok"] is True

        # On an unchanged-ID republish, reconcile must not decode full projection rows,
        # must not re-resolve tracking dirs for unchanged worktrees, and must not take
        # a BEGIN IMMEDIATE write lock.
        monkeypatch.setattr(
            owner.store,
            "read",
            lambda *a, **kw: pytest.fail("reconcile decoded full roster"),
        )
        path_calls: list[tuple[str, str | None]] = []
        original_dir = tracking._owning_tracking_dir

        def spy_dir(wid: str, repo: str | None = None) -> Path:
            path_calls.append((wid, repo))
            return original_dir(wid, repo=repo)

        monkeypatch.setattr(tracking, "_owning_tracking_dir", spy_dir)
        real_connect = sqlite3.connect
        real_reconcile = owner.agendas.reconcile
        executed_sql: list[str] = []
        in_reconcile = [False]

        class TracingConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                if in_reconcile[0]:
                    executed_sql.append(sql)
                return self._inner.execute(sql, *args, **kwargs)

            def executemany(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                if in_reconcile[0]:
                    executed_sql.append(sql)
                return self._inner.executemany(sql, *args, **kwargs)

            def __enter__(self) -> TracingConn:
                self._inner.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self._inner.__exit__(*args)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        def traced_reconcile(project: str) -> None:
            in_reconcile[0] = True
            try:
                real_reconcile(project)
            finally:
                in_reconcile[0] = False

        monkeypatch.setattr(owner.agendas, "reconcile", traced_reconcile)
        monkeypatch.setattr(
            sqlite3,
            "connect",
            lambda *a, **kw: TracingConn(real_connect(*a, **kw)),
        )

        owner.publish("alpha", alpha_rows, observed_at=2)
        assert path_calls == [("alpha-lane", "alpha")]  # only _head() for the 1 qualified worktree
        assert not any("BEGIN IMMEDIATE" in sql for sql in executed_sql)
        cache_selects = [sql for sql in executed_sql if "FROM worktrees_agenda_cache" in sql]
        assert len(cache_selects) == 1
        read_reply = owner.agendas.read(
            {
                "contract_version": 2,
                "project": "alpha",
                "worktree_id": "alpha-lane",
                "session_id": "head-alpha",
                "graph": 1,
            }
        )
        assert read_reply["observation"] == body

        # Removing the cached worktree and adding a new one prunes all three durable tables
        # and resolves tracking paths ONLY for the newly added worktree (not all 25 rows).
        path_calls.clear()
        executed_sql.clear()
        updated_alpha = [r for r in alpha_rows if r["id"] != "alpha-lane"] + [{"id": "alpha-new"}]
        owner.publish("alpha", updated_alpha, observed_at=3)
        assert path_calls == [("alpha-new", "alpha")]
        assert any("BEGIN IMMEDIATE" in sql for sql in executed_sql)
        assert ("alpha", "alpha-lane") not in owner.agendas._rows
        assert ("alpha", "alpha-lane") not in owner.agendas._paths
        assert ("alpha", "alpha-new") in owner.agendas._rows
        assert ("alpha", "alpha-new") in owner.agendas._paths
        assert ("beta", "beta-lane") in owner.agendas._rows
        assert ("beta", "beta-lane") in owner.agendas._paths
        assert agenda_runtime._SCHEMA  # keep import used
        with real_connect(owner.store.db_path) as conn:
            for table in (
                "worktrees_agenda_cache",
                "worktrees_agenda_source",
                "worktrees_agenda_graph",
            ):
                count = conn.execute(
                    f"SELECT count(*) FROM {table} WHERE project='alpha'"
                ).fetchone()[0]
                assert count == 0
    finally:
        owner.shutdown()
