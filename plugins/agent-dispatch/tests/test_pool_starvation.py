"""Lane starvation: a full pool held only by tasks that stopped progressing."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_dispatch.coordinator import create_app
from agent_dispatch.queue import TaskQueue
from tests import test_pool_placement as placement_controls
from tests.test_pool_placement import current_task, place, pool, publish, record_native, task

q = placement_controls.q


def held(q: TaskQueue, *, suspend: bool, others: tuple[str, ...] = ()) -> str:
    publish(q, pool(), *(pool(name) for name in others))
    t = task(q)
    reservation, _ = place(q, t)
    record_native(q, reservation)
    q.record_spawn(reservation.key, session_handle="native", startup_complete=True, startup_revision=1)
    started = q.start(
        t.id, "host-a/worktree", owner_session_id="native",
        expected_generation=current_task(q, t.id).generation, now=101,
    )
    assert started.owner is not None
    if suspend:
        q.suspend(t.id, started.owner, reason="intentional wait", cooldown_seconds=None, now=102)
    return t.id


def test_a_full_pool_held_by_a_suspended_task_starves_queued_work(q: TaskQueue) -> None:
    holder = held(q, suspend=True)
    waiting = task(q)
    (starved,) = q.pool_starvation(now=1000)
    assert (starved["registration_id"], starved["machine"], starved["env"]) == ("worker", "host-a", "linux")
    assert (starved["max_concurrent"], starved["load"], starved["queued"]) == (1, 1, 1)
    assert starved["oldest_queued_age"] == 1000 - current_task(q, waiting.id).created_at
    assert [(h["task_id"], h["task_status"]) for h in starved["holders"]] == [(holder, "suspended")]


def test_a_progressing_holder_is_not_starvation(q: TaskQueue) -> None:
    held(q, suspend=False)
    task(q)
    assert q.pool_starvation(now=1000) == []


def test_a_suspended_holder_with_nothing_waiting_is_not_starvation(q: TaskQueue) -> None:
    held(q, suspend=True)
    assert q.pool_starvation(now=1000) == []


def test_the_coordinator_advertises_and_serves_pool_starvation(q: TaskQueue) -> None:
    holder = held(q, suspend=True)
    task(q)
    client = TestClient(create_app(q, token=None, enable_mcp=False, verification_interval=0))
    assert client.get("/health").json()["pool_starvation"] == 1
    (starved,) = client.get("/pool-starvation").json()["pools"]
    assert [h["task_id"] for h in starved["holders"]] == [holder]


def test_scoped_read_only_counts_the_exact_waiting_task(q: TaskQueue) -> None:
    holder = held(q, suspend=True)
    task(q)
    waiting = task(q)
    elsewhere = task(q, target_machine="host-b")
    client = TestClient(create_app(q, token=None, enable_mcp=False, verification_interval=0))

    assert client.get("/health").json()["pool_starvation_exact_task"] == 1
    unfiltered = client.get("/pool-starvation").json()
    assert set(unfiltered) == {"pools"}
    assert unfiltered["pools"][0]["queued"] == 2
    scoped = client.get("/pool-starvation", params={"task_id": waiting.id}).json()
    assert scoped == {
        "task_id": waiting.id,
        "pools": [{**unfiltered["pools"][0], "queued": 1}],
    }

    for ineligible in (elsewhere.id, holder, waiting.id[:-1]):
        assert client.get("/pool-starvation", params={"task_id": ineligible}).json() == {
            "task_id": ineligible, "pools": [],
        }
    assert client.get("/pool-starvation?task_id=").status_code == 422


def test_work_not_yet_due_is_not_waiting(q: TaskQueue) -> None:
    held(q, suspend=True)
    task(q, not_before=5000)
    assert q.pool_starvation(now=1000) == []
    assert len(q.pool_starvation(now=5000)) == 1


def test_work_retained_by_another_pool_does_not_wait_on_this_one(q: TaskQueue) -> None:
    holder = held(q, suspend=True, others=("other",))
    full = q.task_pool_assignment(holder)
    assert full is not None
    retry = task(q)
    assert len(q.pool_starvation(now=1000)) == 1
    elsewhere = "other" if full.registration_id == "worker" else "worker"
    with q._connect() as conn:
        conn.execute(
            "INSERT INTO task_pool_assignments (task_id, registration_id, machine, env,"
            " reservation_key, task_generation, catalog_revision) VALUES (?, ?, 'host-a', 'linux', 'r-retry', 0, 1)",
            (retry.id, elsewhere),
        )
    assert q.pool_starvation(now=1000) == []
    unrelated = task(q)
    assert len(q.pool_starvation(now=1000)) == 1
    assert q.pool_starvation(now=1000, task_id=retry.id) == []
    assert len(q.pool_starvation(now=1000, task_id=unrelated.id)) == 1
