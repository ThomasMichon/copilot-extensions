"""The worktree steering store can qualify a standing wake event without delivering it."""

from dataclasses import asdict
from types import SimpleNamespace
from typing import Any, TypedDict, cast

import pytest
from fastapi import FastAPI

from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from tests.test_local_standing_admission import grant_recovery
from tests.test_local_standing_admission import local as local
from tests.test_standing_admission import admission as admission
from tests.test_standing_admission import materialization as materialization
from tests.test_standing_charter_exposure import CONTROL, DATA, app
from tests.test_standing_idle import observe_idle, request as idle_request


@pytest.fixture
def parked(local: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Task:
    paired: Task = grant_recovery(local)  # type: ignore[no-untyped-call]
    observe_idle(local, monkeypatch)
    queue: TaskQueue = local.queue
    with app(queue) as api:
        response = api.put(
            f"/tasks/{paired.id}/standing/idle-posture", json=idle_request(paired, local),
            headers=CONTROL,
        )
        assert response.status_code == 200, response.text
    current = queue.get(paired.id)
    assert current is not None
    return current


class Location(TypedDict):
    repo: str
    machine: str


def location(local: SimpleNamespace, task: Task) -> Location:
    assert task.repo is not None
    return {"repo": task.repo, "machine": local.workspace.machine}


def post(
    store: WorktreeSteerStore,
    local: SimpleNamespace,
    task: Task,
    *,
    posture: str = "suspended_idle",
    supersede: bool = False,
) -> dict[str, Any]:
    return store.post_worktree_steer(
        local.workspace.worktree,
        **location(local, task),
        task_id=task.id,
        posture=posture,
        supersede=supersede,
        card={"title": "Need direction"},
    )


def answer(
    store: WorktreeSteerStore,
    local: SimpleNamespace,
    task: Task,
    card: dict[str, Any],
    *,
    wake: bool = True,
) -> dict[str, Any]:
    return store.submit_worktree_steer(
        local.workspace.worktree,
        **location(local, task),
        fields={"context": "not copied to the wake record"},
        expected_revision=card["steering_revision"],
        wake=wake,
    )


def request(local: SimpleNamespace, task: Task, card: dict[str, Any]) -> dict[str, Any]:
    return {
        "workspace": asdict(local.workspace),
        "expected_revision": task.standing_revision,
        "expected_generation": task.generation,
        "owner_session_id": task.owner_session_id,
        "expected_head_revision": local.head["revision"],
        "card_id": card["id"],
        "card_revision": card["steering_revision"],
    }


def test_recorded_wake_is_exact_durable_and_distinct_from_consumption(
    local: SimpleNamespace,
    parked: Task,
) -> None:
    path = f"/tasks/{parked.id}/standing/steering-wake"
    with app(local.queue) as api:
        store: WorktreeSteerStore = cast(FastAPI, api.app).state.worktree_steers
        card = post(store, local, parked)
        arm = request(local, parked, card)
        assert api.post(f"{path}/arm", json=arm, headers=DATA).status_code == 403
        armed_response = api.post(f"{path}/arm", json=arm, headers=CONTROL)
        assert armed_response.status_code == 200, armed_response.text
        armed = local.queue.get(parked.id)
        assert armed.standing_charter["steering_wake"]["state"] == "armed"

        answered = answer(store, local, parked, card)
        assert answered["status"] == "answered" and not answered["woken"]
        record = request(local, armed, answered)
        recorded_response = api.post(f"{path}/record", json=record, headers=CONTROL)
        assert recorded_response.status_code == 200, recorded_response.text
        wake = recorded_response.json()["standing_charter"]["steering_wake"]
        assert wake["state"] == "recorded" and wake["card_id"] == card["id"]
        assert wake["answer_revision"] == answered["steering_revision"]
        assert "not copied to the wake record" not in recorded_response.text
        assert (
            api.post(f"{path}/arm", json=arm, headers=CONTROL).json() == recorded_response.json()
        )

        newer = answer(store, local, parked, post(store, local, parked))
        take_path = f"/worktree-steers/{local.workspace.worktree}/take"
        take = {
            **location(local, parked), "steer_id": card["id"],
            "expected_revision": answered["steering_revision"], "request_id": "consume-exact",
        }
        stale = api.post(
            take_path, json={**take, "expected_revision": card["steering_revision"]}, headers=DATA,
        )
        assert stale.status_code == 409, stale.text
        taken = api.post(take_path, json=take, headers=DATA)
        assert taken.status_code == 200, taken.text
        assert (taken.json()["id"], taken.json()["status"]) == (card["id"], "consumed")
        assert api.post(take_path, json=take, headers=DATA).json()["idempotent_replay"]
        assert api.post(
            take_path, json={**take, "steer_id": newer["id"]}, headers=DATA,
        ).status_code == 409
        assert store.get_worktree_steer(
            local.workspace.worktree, **location(local, parked), steer_id=newer["id"],
        ) == {key: value for key, value in newer.items() if key != "idempotent_replay"}
        assert (
            api.post(f"{path}/record", json=record, headers=CONTROL).json()
            == recorded_response.json()
        )
    restarted = TaskQueue(local.queue.db_path).get(parked.id)
    assert restarted is not None and restarted.standing_charter is not None
    assert restarted.owner_session_id == parked.owner_session_id
    assert restarted.standing_charter["steering_wake"] == wake
    assert not local.recovery_calls


@pytest.mark.parametrize("fault", ["skipped", "consumed", "hold-race", "successor", "replacement"])
def test_wake_event_does_not_follow_a_different_card_or_pairing(
    local: SimpleNamespace,
    parked: Task,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = f"/tasks/{parked.id}/standing/steering-wake"
    with app(local.queue) as api:
        store: WorktreeSteerStore = cast(FastAPI, api.app).state.worktree_steers
        bg = post(store, local, parked, posture="background_working")
        assert (
            api.post(f"{path}/arm", json=request(local, parked, bg), headers=CONTROL).status_code
            == 409
        )
        card = post(store, local, parked, supersede=True)
        response = api.post(f"{path}/arm", json=request(local, parked, card), headers=CONTROL)
        assert response.status_code == 200, response.text
        original = local.queue.get(parked.id)
        if fault == "replacement":
            card = post(store, local, parked, supersede=True)
        answered = answer(store, local, parked, card, wake=fault != "skipped")
        record = request(local, original, answered)
        if fault == "consumed":
            store.take_worktree_steer(local.workspace.worktree, **location(local, parked))
        elif fault == "successor":
            record["owner_session_id"] = "a-different-native"
        elif fault == "hold-race":
            read = store.get_worktree_steer

            def hold_on_read(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
                observed = read(*args, **kwargs)
                local.queue.set_hold(parked.id, reason="operator hold", actor="operator")
                return observed

            monkeypatch.setattr(store, "get_worktree_steer", hold_on_read)
        response = api.post(f"{path}/record", json=record, headers=CONTROL)
        assert response.status_code == 409, response.text
        assert local.queue.get(parked.id).standing_charter == original.standing_charter
        assert not local.recovery_calls
