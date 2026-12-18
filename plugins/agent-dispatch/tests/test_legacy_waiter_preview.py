"""Use disposable Dispatch state; no Worktrees or waiter process is contacted."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_dispatch.coordinator import create_app
from agent_dispatch.legacy_waiter_preview import OriginalWaiterClaim
from agent_dispatch.queue_task_recovery import _captured
from tests._helpers import RepoDefaultingQueue as TaskQueue
from tests.test_task_scope_auth import CONTROL_TOKEN, TOKEN, _auth

OWNER = "host-a/project-a/workspace"
WORKER = "host-a/workspace"


def _retired(queue: TaskQueue, *, armed: bool) -> tuple[str, OriginalWaiterClaim]:
    task = queue.create("fixture")
    queue.claim_one(WORKER, task_id=task.id)
    queue.start(task.id, WORKER, owner_session_id="original-session")
    queue.suspend(task.id, WORKER, reason="fixture")
    if armed:
        waiter = queue.register_run_waiter(
            task.id, pid=101, host="host-a", start_token="original-start",
            resume_worktree=WORKER, command=["fixture"],
        )
        queue.recover_dead_run_waiter(
            task.id, generation=1, reason="fixture", message="original prompt", sender="fixture",
        )
    else:
        waiter = queue.prepare_run_waiter(
            task.id, worker_id=WORKER, host="host-a", reason="fixture",
            resume_worktree=WORKER, command=["fixture"],
        )
        queue.cancel_preparing_run_waiter(task.id, generation=1, reason="fixture")
    queue.complete(task.id, WORKER, result_ref="fixture result")
    assert queue.claim_due_run_waiter_wake() is None
    binding = {
        "ref": f"{task.id}:1", "kind": "task", "worktree_id": "workspace",
        "machine": "host-a", "project": "project-a", "creation_nonce": "record-1",
        "claim_nonce": "claim-1", "contract": "context-handoff-creator-claim/v1",
    }
    original = OriginalWaiterClaim.from_launch({
        "detached": True, "pid": 101, "resume_worktree": WORKER,
        "waiter": {**waiter, "state": "preparing"},
        "suspended": {
            "generation": waiter["task_generation"], "waiter_generation": 1,
            "owner_session_id": "original-session", "claim_key": binding["ref"],
            "claim": {**binding, "state": "active", "claim_binding": binding},
        },
        "argv": ["not passed to the coordinator"],
    })
    return task.id, original


def _state(queue: TaskQueue, task: str) -> dict[str, Any]:
    with queue._connect() as conn:
        return _captured(queue, conn, task)


@pytest.mark.parametrize("armed", [True, False])
def test_preview_matches_only_historical_evidence_and_never_mutates(
    tmp_path: Path, armed: bool,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    task, original = _retired(queue, armed=armed)
    before = _state(queue, task)
    route = f"/tasks/{task}/legacy-waiter-preview/1"
    body = {"owner_ref": OWNER, "original": original.model_dump()}
    with TestClient(create_app(queue, token=TOKEN, control_token=CONTROL_TOKEN)) as client:
        assert client.post(route, json=body, headers=_auth(TOKEN)).status_code == 403
        response = client.post(route, json=body, headers=_auth(CONTROL_TOKEN))
        assert response.status_code == 200, response.text
        matched = response.json()
        assert matched["original_receipt_matches"] and matched["missing_qualified_send_receipt"]
        with queue._connect() as conn:
            identity = conn.execute("SELECT identity FROM workspace_queue_identity").fetchone()
        assert matched["queue_identity"] == identity["identity"]
        assert matched["workspace_claim"] == "unobserved" and not matched["dispatch_refusals"]
        assert not {"revision", "settled", "eligible", "argv"} & matched.keys()
        assert len(matched["wake_history"]) == int(armed)
        for owner, receipt in (
            (OWNER, None), ("host-a/other-project/workspace", original.model_dump()),
        ):
            refused = client.post(
                route, json={"owner_ref": owner, "original": receipt},
                headers=_auth(CONTROL_TOKEN),
            ).json()
            assert not refused["original_receipt_matches"] and refused["dispatch_refusals"]
    assert _state(queue, task) == before
