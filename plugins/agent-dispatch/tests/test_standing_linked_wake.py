"""The coordinator retains a linked event without admitting the child or a wake."""

from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from tests.test_local_standing_admission import local as local
from tests.test_standing_admission import admission as admission
from tests.test_standing_admission import materialization as materialization
from tests.test_standing_charter_exposure import CONTROL, DATA, app
from tests.test_standing_steering_wake import parked as parked


def request(local: SimpleNamespace, parent: Task, child: Task) -> dict[str, Any]:
    return {
        "workspace": asdict(local.workspace),
        "expected_revision": parent.standing_revision,
        "expected_generation": parent.generation,
        "owner_session_id": parent.owner_session_id,
        "expected_head_revision": local.head["revision"],
        "child_id": child.id,
        "child_updated_at": child.updated_at,
    }


def endpoint(parent: Task) -> str:
    return f"/tasks/{parent.id}/standing/linked-work-wake/record"


def test_linked_work_record_is_durable_and_does_not_claim_or_retarget(
    local: SimpleNamespace, parked: Task,
) -> None:
    queue: TaskQueue = local.queue
    child = queue.create(
        "Review queued change", repo=parked.repo, standing_parent_id=parked.id,
        prompt="Private task details", target_repo="example/target",
    )
    other = queue.create("Other ready child", repo=parked.repo, standing_parent_id=parked.id)
    assert isinstance(child, Task) and isinstance(other, Task)
    body = request(local, parked, child)
    with app(queue) as api:
        assert api.post(endpoint(parked), json=body, headers=DATA).status_code == 403
        response = api.post(endpoint(parked), json=body, headers=CONTROL)
        assert response.status_code == 200, response.text
        result = response.json()
        wake = result["standing_charter"]["linked_work_wake"]
        assert wake["state"] == "recorded" and wake["child_id"] == child.id
        assert wake["child_updated_at"] == child.updated_at
        assert wake["child_event_id"] > 0 and wake["child_generation"] == child.generation
        assert "Private task details" not in response.text
        assert result["standing_revision"] == parked.standing_revision + 1
        assert api.post(endpoint(parked), json=body, headers=CONTROL).json() == result
        different = {
            **request(local, parked, other), "expected_revision": result["standing_revision"],
        }
        assert api.post(endpoint(parked), json=different, headers=CONTROL).status_code == 409
    assert queue.get(child.id) == child and queue.get(other.id) == other
    assert queue.latest_reservation(child.id) is None
    reopened = TaskQueue(queue.db_path).get(parked.id)
    assert reopened is not None and reopened.standing_charter is not None
    assert reopened.owner_session_id == parked.owner_session_id
    assert reopened.status == parked.status
    assert reopened.standing_charter["linked_work_wake"] == wake
    assert not local.recovery_calls


@pytest.mark.parametrize(
    "case", ["unlinked", "stale", "held", "wrong-target", "exclusive", "pending-conclusion"],
)
def test_linked_work_record_refuses_ineligible_child(
    local: SimpleNamespace, parked: Task, case: str,
) -> None:
    queue: TaskQueue = local.queue
    exclusive_key = "same-lane" if case == "exclusive" else None
    child = queue.create(
        "Candidate", repo=parked.repo,
        standing_parent_id=None if case == "unlinked" else parked.id,
        target_worktree="different-worktree" if case == "wrong-target" else None,
        exclusive_key=exclusive_key,
    )
    assert isinstance(child, Task)
    if case == "held":
        queue.set_hold(child.id, reason="Await review", actor="operator")
        refreshed = queue.get(child.id)
        assert refreshed is not None
        child = refreshed
    if case == "pending-conclusion":
        reservation, created = queue.reserve_spawn(child.id, reserved_by="legacy")
        assert created
        queue.fail_spawn(reservation.key, conclusion_state="pending")
        pending = queue.get_reservation(reservation.key)
        assert pending is not None and not pending.native_release_pending
        assert pending.state == "failed" and pending.conclusion_state == "pending"
        refreshed = queue.get(child.id)
        assert refreshed is not None and refreshed.status == "queued"
        child = refreshed
    body = request(local, parked, child)
    if case == "stale":
        body["child_updated_at"] -= 1.0
    with app(queue) as api:
        response = api.post(endpoint(parked), json=body, headers=CONTROL)
        assert response.status_code == 409, response.text
        assert "currently eligible finite child" in response.text
    assert queue.get(parked.id) == parked
    assert queue.get(child.id) == child
    assert not local.recovery_calls
