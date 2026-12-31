"""The opt-in fit snapshot uses the actual published pool predicates."""

from agent_dispatch.pool_fit_snapshot import MAX_METADATA_BYTES
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.registrar import Filters
from tests.test_pool_placement import pool, publish
from tests.test_pool_placement import q as q
from tests.test_standing_charter_exposure import CONTROL, DATA, app


def test_pool_fit_uses_published_filters_without_claiming_capacity(q: TaskQueue) -> None:
    match = "z" * 64
    types = frozenset({match, *(f"type-{index}" for index in range(8))})
    revision = publish(
        q,
        pool("docs", filters=Filters(permit={"task-type": types})),
        pool("tests", filters=Filters(permit={"task-type": frozenset({"test"})})),
        pool("elsewhere", machine="host-b"),
    )
    task = q.create(
        "Review docs", prompt="private task body", repo="example/tools",
        labels=[match], target_machine="host-a",
    )
    coordination = q.create(
        "Coordinate docs", repo="example/tools", labels=["docs"], execution_mode="coordination",
    )
    assert isinstance(task, Task) and isinstance(coordination, Task)
    params = {"repo": "example/tools"}
    path = f"/pool-catalog/fit/{task.id}"
    with app(q) as api:
        assert api.get(path, params=params, headers=DATA).status_code == 403
        response = api.get(path, params=params, headers=CONTROL)
        assert response.status_code == 200, response.text
        snapshot = response.json()
        assert snapshot["capacity_checked"] is False
        assert snapshot["catalog_revision"] == revision and snapshot["task_event_id"] > 0
        assert snapshot["task_updated_at"] == task.updated_at
        assert [row["registration"] for row in snapshot["candidates"]] == ["docs"]
        assert snapshot["candidates"][0]["task_types"] == sorted(types)
        assert "private task body" not in response.text
        unavailable = api.get(
            f"/pool-catalog/fit/{coordination.id}", params=params, headers=CONTROL,
        ).json()
        assert unavailable["unavailable"] == "task_not_available"
        assert unavailable["candidates"] == []
    assert q.get(task.id) == task and q.get(coordination.id) == coordination
    assert q.list_reservations(task_id=task.id) == []


def test_pool_fit_refuses_an_oversized_catalog_instead_of_truncating(q: TaskQueue) -> None:
    publish(q, *(pool(f"pool-{index}") for index in range(10)))
    task = q.create("Candidate", repo="example/tools")
    assert isinstance(task, Task)
    with app(q) as api:
        response = api.get(
            f"/pool-catalog/fit/{task.id}", params={"repo": "example/tools"}, headers=CONTROL,
        )
        assert response.status_code == 200, response.text
        assert response.json()["unavailable"] == "candidate_set_too_large"
        assert response.json()["candidates"] == []


def test_pool_fit_bounds_task_selectors_and_all_loaded_catalog_text(q: TaskQueue) -> None:
    publish(q, pool("docs"))
    task = q.create("Candidate", repo="example/tools")
    large_task = q.create("Oversized", repo="example/tools", labels=["x" * 40_000])
    many_selectors = q.create(
        "Too many selectors", repo="example/tools", labels=[f"type-{i}" for i in range(33)],
    )
    assert isinstance(task, Task) and isinstance(large_task, Task)
    assert isinstance(many_selectors, Task)
    params = {"repo": "example/tools"}
    with app(q) as api:
        response = api.get(f"/pool-catalog/fit/{large_task.id}", params=params, headers=CONTROL)
        assert response.status_code == 409, response.text
        assert "routing metadata exceeds" in response.text
        response = api.get(
            f"/pool-catalog/fit/{many_selectors.id}", params=params, headers=CONTROL,
        )
        assert response.status_code == 409, response.text
        assert "routing selectors exceed" in response.text
        with q._connect() as conn:
            conn.execute(
                "UPDATE pool_publication_scopes SET publisher_id = ?",
                ("x" * (MAX_METADATA_BYTES + 1),),
            )
        response = api.get(f"/pool-catalog/fit/{task.id}", params=params, headers=CONTROL)
        assert response.json()["unavailable"] == "catalog_scope_too_large"
        with q._connect() as conn:
            conn.execute("UPDATE pool_publication_scopes SET publisher_id = 'publisher-0'")
            conn.execute(
                "UPDATE pool_catalog_clock SET cohort_last_complete = ?",
                ("x" * (MAX_METADATA_BYTES + 1),),
            )
        response = api.get(f"/pool-catalog/fit/{task.id}", params=params, headers=CONTROL)
        assert response.json()["unavailable"] == "catalog_scope_too_large"
