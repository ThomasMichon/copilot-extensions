"""The manual-task advisory does not confuse compatibility with capacity."""

from typing import Any

import pytest

from agent_dispatch.pool_advisory_cli import recommend_pool
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.registrar import Filters
from agent_dispatch.standing_next_cli import MODELS
from tests.test_pool_placement import pool, publish
from tests.test_pool_placement import q as q
from tests.test_standing_charter_exposure import CONTROL, app
from tests.test_standing_next_cli import choose


def evidence() -> dict[str, Any]:
    return {
        "version": 1, "task_id": "private-task", "repo": "example/tools",
        "task_updated_at": 450.5, "task_generation": 0, "task_event_id": 18,
        "catalog_revision": 5, "capacity_checked": False, "unavailable": None,
        "label": "Review operator docs",
        "candidates": [{
            "registration": "docs-help", "machine": "internal-host", "environment": "private-env",
            "label": "docs-help", "task_types": ["docs"],
        }],
    }


@pytest.mark.parametrize("drift", [False, True])
def test_pool_fit_rechecks_exact_revision_without_sending_placement_identity(drift: bool) -> None:
    original = evidence()
    current = evidence()
    if drift:
        current["catalog_revision"] += 1
    snapshots = iter([original, current])
    calls = 0

    def ask(body: dict[str, Any]) -> object:
        nonlocal calls
        calls += 1
        context = str(body)
        assert "docs" in context
        for identity in (
            "private-task", "internal-host", "private-env", "docs-help", "example/tools",
        ):
            assert identity not in context
        return choose()

    result = recommend_pool(
        lambda: next(snapshots), ask, task_id="private-task", repo="example/tools",
        model=MODELS[0],
    )
    assert calls == 1 and result["capacity_checked"] is False
    assert result["status"] == ("defer" if drift else "suggested")
    if not drift:
        assert result["selected"] == {
            "registration": "docs-help", "machine": "internal-host", "environment": "private-env",
        }


@pytest.mark.parametrize("fault", ["missing-event", "claims-capacity", "duplicate"])
def test_pool_fit_defers_on_incomplete_or_unqualified_input(fault: str) -> None:
    snapshot = evidence()
    if fault == "missing-event":
        del snapshot["task_event_id"]
    if fault == "claims-capacity":
        snapshot["capacity_checked"] = True
    if fault == "duplicate":
        snapshot["candidates"].append(snapshot["candidates"][0])

    def forbidden(_: object) -> object:
        pytest.fail("unqualified fit must not call the model")

    result = recommend_pool(
        lambda: snapshot, forbidden, task_id="private-task", repo="example/tools", model=MODELS[0],
    )
    assert result["status"] == "defer" and result["selected"] is None


@pytest.mark.parametrize("reason", ["indistinguishable_pool_fit", "model_input_too_large"])
def test_pool_fit_defers_before_inference_for_valid_but_unusable_options(reason: str) -> None:
    snapshot = evidence()
    option = snapshot["candidates"][0]
    snapshot["candidates"].append({**option, "registration": "second-pool"})
    if reason == "model_input_too_large":
        for index, row in enumerate(snapshot["candidates"]):
            row["task_types"] = [f"{index}-{n:02d}-" + "x" * 250 for n in range(32)]

    def forbidden(_: object) -> object:
        pytest.fail("unusable options must not call the model")

    result = recommend_pool(
        lambda: snapshot, forbidden, task_id="private-task", repo="example/tools", model=MODELS[0],
    )
    assert result["reason"] == reason
    assert result["status"] == "defer" and result["selected"] is None


def test_pool_advisory_consumes_real_fit_without_placing_or_reserving(q: TaskQueue) -> None:
    label = "x" * 64
    publish(q, pool("private-pool", filters=Filters(permit={"task-type": frozenset({label})})))
    task = q.create("Review operator docs", repo="example/tools", labels=[label])
    assert isinstance(task, Task) and task.repo is not None
    repo = task.repo
    with app(q) as api:
        def read() -> object:
            response = api.get(
                f"/pool-catalog/fit/{task.id}", params={"repo": repo}, headers=CONTROL,
            )
            response.raise_for_status()
            return response.json()

        def ask(request: dict[str, Any]) -> object:
            assert label in str(request) and "private-pool" not in str(request)
            return choose()

        result = recommend_pool(read, ask, task_id=task.id, repo=repo, model=MODELS[0])
    assert result["status"] == "suggested" and result["capacity_checked"] is False
    assert q.get(task.id) == task and q.list_reservations(task_id=task.id) == []
