"""The decision input is a read-only, bounded view of proven finite work."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.standing_next_snapshot import MAX_OPTIONS, MAX_ROWS
from tests.test_standing_admission import accept
from tests.test_standing_admission import admission as admission
from tests.test_standing_admission import materialization as materialization
from tests.test_standing_charter_exposure import CONTROL, DATA, app


def test_next_snapshot_carries_exact_revisions_without_claiming_work(
    admission: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue: TaskQueue = admission.queue
    charter: Task = accept(admission)  # type: ignore[no-untyped-call]
    child = queue.create(
        "Review documents", prompt="Private task text" * 10_000,
        repo=charter.repo, standing_parent_id=charter.id,
    )
    assert isinstance(child, Task)
    queue.create("Other target", repo=charter.repo, standing_parent_id=charter.id,
                 target_worktree="different")
    queue.create("Other owner", repo=charter.repo, standing_parent_id=charter.id,
                 exclusive_key="exclusive")
    queue.create("Work with a related identity", repo=charter.repo, standing_parent_id=charter.id,
                 dedup_key="related")
    original = queue._open_connection

    def projected(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = original(*args, **kwargs)
        if kwargs.get("configure_wal") is False:
            def authorize(
                action: int, table: str | None, column: str | None,
                _schema: str | None, _source: str | None,
            ) -> int:
                if (
                    action == sqlite3.SQLITE_READ and table == "tasks"
                    and column in {"prompt", "payload_inline", "result", "card", "card_draft"}
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(queue, "_open_connection", projected)
    path = f"/standing-charters/{charter.id}/next-candidates"
    params = {"repo": charter.repo} if charter.repo is not None else {}
    with app(queue) as api:
        assert api.get(path, params=params, headers=DATA).status_code == 403
        assert api.get(path, params={"repo": "different/repo"}, headers=CONTROL).status_code == 409
        response = api.get(path, params=params, headers=CONTROL)
        assert response.status_code == 200, response.text
        snapshot = response.json()
        assert snapshot["standing_revision"] == charter.standing_revision
        assert snapshot["assignment_generation"] == charter.generation
        assert snapshot["head_revision"] > 0
        assert snapshot["unavailable"] is None
        result, = snapshot["candidates"]
        assert result["id"] == child.id and result["generation"] == child.generation
        assert result["updated_at"] == child.updated_at and result["event_id"] > 0
        assert "Private task text" not in response.text
        assert queue.get(charter.id) == charter and queue.get(child.id) == child

        queue.set_hold(child.id, reason="Wait for review", actor="operator")
        response = api.get(path, params=params, headers=CONTROL)
        assert response.json()["unavailable"] == "no_available_child"
        assert response.json()["candidates"] == []


@pytest.mark.parametrize(("count", "reason"), [
    (MAX_OPTIONS + 1, "candidate_set_too_large"),
    (MAX_ROWS + 1, "child_scope_too_large"),
])
def test_next_snapshot_refuses_incomplete_candidate_sets(
    admission: SimpleNamespace, count: int, reason: str,
) -> None:
    queue: TaskQueue = admission.queue
    charter: Task = accept(admission)  # type: ignore[no-untyped-call]
    params = {"repo": charter.repo} if charter.repo is not None else {}
    for index in range(count):
        queue.create(f"Child {index}", repo=charter.repo, standing_parent_id=charter.id)
    with app(queue) as api:
        response = api.get(f"/standing-charters/{charter.id}/next-candidates",
                           params=params, headers=CONTROL)
        assert response.status_code == 200, response.text
        assert response.json()["unavailable"] == reason
        assert response.json()["candidates"] == []
