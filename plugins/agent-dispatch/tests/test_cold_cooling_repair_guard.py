"""Strict-typed regression guards for COLD reservation cooling repair."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from agent_dispatch import tracking
from agent_dispatch.client import DispatchClient
from agent_dispatch.queue_records import SpawnState
from agent_dispatch.supervisor import Supervisor
from tests._helpers import TEST_REPO
from tests.test_supervisor import OwnerResultQueue, QueueBackedClient


def test_cold_repair_excludes_second_cooler_skips_newly_cooled_and_bounds_task_lookups(
    tmp_path: Path,
) -> None:
    """COLD repair never adopts another supervisor's active cooling_token, excludes reservations
    cooled in the same cycle's SPAWNED pass, and charges every client.get() to the probe budget."""
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    task = queue.create("Dormant review", labels=["review"])
    res_raw, _ = queue.reserve_spawn(task.id)
    reservation = queue.record_spawn(
        res_raw.key,
        session_handle="local-body:original",
        startup_complete=True,
        startup_revision=res_raw.startup_revision,
    )
    queue.claim_one("original-owner", task_id=task.id)
    queue.start(task.id, "original-owner")
    queue.suspend(task.id, "original-owner", reason="turn ended")
    client = cast(DispatchClient, QueueBackedClient(queue))

    # 1. Newly cooled SPAWNED reservation whose verdict stays LIVE is stopped only ONCE per cycle.
    spawned_stops: list[str] = []

    def _stop_spawned(sid: str) -> bool:
        spawned_stops.append(sid)
        return True

    sup_once = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no replacement"),
        repo=TEST_REPO,
        local_body_verdict_fn=lambda _: tracking.LIVE,
        local_cold_fn=_stop_spawned,
    )
    assert sup_once.cool_dormant_bodies() == 1
    assert spawned_stops == ["original"]
    after_spawn = queue.get_reservation(reservation.key)
    assert after_spawn is not None and after_spawn.state == SpawnState.COLD

    # 2. On an already-COLD reservation, a second supervisor must NOT adopt the active
    #    cooling_token or clear resume exclusion while the first supervisor is inside stop().
    cold_stops: list[str] = []
    concurrent = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no replacement"),
        repo=TEST_REPO,
        local_body_verdict_fn=lambda _: tracking.LIVE,
        local_cold_fn=lambda _: pytest.fail("second cooler must not stop or steal COLD cooling_token"),
    )

    def _stop_cold(sid: str) -> bool:
        cold_stops.append(sid)
        cur = queue.get_reservation(reservation.key)
        assert cur is not None and cur.cooling_token
        assert concurrent.cool_dormant_bodies() == 0
        after_conc = queue.get_reservation(reservation.key)
        assert after_conc is not None and after_conc.cooling_token == cur.cooling_token
        return True

    sup_cold = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no replacement"),
        repo=TEST_REPO,
        local_body_verdict_fn=lambda _: tracking.LIVE,
        local_cold_fn=_stop_cold,
    )
    assert sup_cold.cool_dormant_bodies() == 1
    assert cold_stops == ["original"]
    after_cold = queue.get_reservation(reservation.key)
    assert after_cold is not None and after_cold.cooling_token is None

    # 3. Every client.get() in the COLD repair pass is charged to the 3-probe sweep budget,
    #    even for non-matching/non-suspended tasks, and advances the rotating cursor.
    for idx in range(6):
        extra = queue.create(f"Other task {idx}", repo=TEST_REPO, labels=["review"])
        res_x, _ = queue.reserve_spawn(extra.id)
        queue.record_spawn(
            res_x.key,
            session_handle=f"local-body:extra-{idx}",
            startup_complete=True,
            startup_revision=res_x.startup_revision,
        )
        queue.record_cold(res_x.key, startup_revision=res_x.startup_revision)

    lookups: list[str] = []
    raw_client = cast(Any, client)
    orig_get = raw_client.get

    def _counting_get(tid: str) -> Any:
        lookups.append(tid)
        return orig_get(tid)

    raw_client.get = _counting_get
    sup_budget = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no replacement"),
        repo=TEST_REPO,
        local_body_verdict_fn=lambda _: tracking.GONE,
    )
    sup_budget.cool_dormant_bodies()
    assert len(lookups) == 3
    first_cursor = str(getattr(sup_budget, "_cold_probe_cursor", ""))
    assert first_cursor
    lookups.clear()
    sup_budget.cool_dormant_bodies()
    assert len(lookups) == 3
    assert str(getattr(sup_budget, "_cold_probe_cursor", "")) != first_cursor


def test_cold_repair_recovers_orphaned_cooling_claim_after_supervisor_crash_or_lost_response(
    tmp_path: Path,
) -> None:
    """After a supervisor dies or loses its claim response, a replacement supervisor leaves
    the claim undisturbed within the grace window, then recovers it once orphaned."""
    queue = OwnerResultQueue(tmp_path / "orphan.db")
    task = queue.create("Orphaned cold review", labels=["review"])
    res_raw, _ = queue.reserve_spawn(task.id)
    res = queue.record_spawn(
        res_raw.key,
        session_handle="local-body:orphan",
        startup_complete=True,
        startup_revision=res_raw.startup_revision,
    )
    queue.claim_one("orig-owner", task_id=task.id)
    queue.start(task.id, "orig-owner")
    queue.suspend(task.id, "orig-owner", reason="turn ended")
    cold = queue.record_cold(res.key, startup_revision=res.startup_revision)
    # Simulate a crashed supervisor / lost HTTP claim response: token persisted in DB,
    # never recorded in the replacement supervisor's in-memory _owned_cooling_tokens.
    assert cold.session_handle is not None
    claimed = queue.claim_spawn_cooling(
        cold.key,
        state=SpawnState.COLD,
        session_handle=cold.session_handle,
        startup_revision=cold.startup_revision,
    )
    assert claimed.cooling_token

    client = cast(DispatchClient, QueueBackedClient(queue))
    replacement = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no replacement"),
        repo=TEST_REPO,
        local_body_verdict_fn=lambda _: tracking.GONE,
    )
    # Within the orphan grace window: replacement must NOT steal the token (could be a live cooler).
    assert replacement.cool_dormant_bodies() == 0
    still_claimed = queue.get_reservation(cold.key)
    assert still_claimed is not None and still_claimed.cooling_token == claimed.cooling_token

    # Once the same token has remained orphaned past the grace window, replacement recovers it!
    setattr(replacement, "_orphan_cooling_grace_seconds", 0.0)
    replacement._cold_retry_after.clear()
    assert replacement.cool_dormant_bodies() == 1
    recovered = queue.get_reservation(cold.key)
    assert recovered is not None and recovered.cooling_token is None
    # Task restart is unblocked once the orphaned guard is cleared!
    resumed = queue.resume(task.id, "orig-owner", reuse_session=True)
    assert resumed.status == "started"
