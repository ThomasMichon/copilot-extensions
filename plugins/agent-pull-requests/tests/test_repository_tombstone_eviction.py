"""Regression tests for bounded departed-tombstone eviction in RepositoryProjection."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_pull_requests.repository_contract import (
    MAX_PULLS,
    RepositoryBackpressure,
    RepositoryIdentity,
)
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_provider import decode_snapshot
from agent_pull_requests.watch_replay_store import ReplayStore


def _snapshot(
    identity: RepositoryIdentity,
    number: int,
    *,
    pr_state: str = "open",
    merged: bool = False,
) -> PRSnapshot:
    return decode_snapshot(
        {
            "schema": "agent-worktrees.pr-snapshot",
            "version": 1,
            "provider": identity.provider,
            "api_base": identity.endpoint,
            "repo": identity.repo,
            "pr": number,
            "pr_state": pr_state,
            "merged": merged,
            "head_sha": f"{number:040x}",
            "base_ref": "dev",
            "base_sha": "b" * 40,
            "mergeable": True,
            "checks_state": "success",
            "checks_complete": True,
            "title": f"PR {number}",
            "draft": False,
            "reviews": [],
            "reviews_complete": True,
            "updated_at": "2026-12-11T08:00:00Z",
        },
        identity.repo,
        number,
    )


def _setup(
    tmp_path: Path,
) -> tuple[ReplayStore, RepositoryIdentity, RepositoryProjection, list[int]]:
    now = [int(time.time())]
    store = ReplayStore(
        tmp_path,
        "ns-evict",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-evict", "github", "https://api.github.com", "reviewer-a", "owner/repo",
    )
    return store, identity, RepositoryProjection(store, (identity,)), now


def test_evicts_oldest_confirmed_terminal_departed_pull_at_capacity(tmp_path: Path) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    # Fill capacity across two batches of 200 PRs where the first 200 depart and close.
    batch1 = list(range(1, MAX_PULLS + 1))
    snaps1: dict[tuple[str, str, int], PRSnapshot | None] = {
        (identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        snaps1,
        expires_at=now[0] + 60,
    )
    # Mark batch1 departed (batch2 replaces them) and confirm terminal closed/merged facts.
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    snaps2: dict[tuple[str, str, int], PRSnapshot | None] = {
        **{
            (identity.key, identity.repo, n): _snapshot(
                identity, n, pr_state="closed", merged=True,
            )
            for n in batch1
        },
        **{(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        snaps2,
        expires_at=now[0] + 60,
    )
    # Now at exact capacity (400). Admitting 3 new PRs evicts oldest departed tombstones 1, 2, 3.
    now[0] += 10
    new_numbers = [cap + 1, cap + 2, cap + 3]
    snaps3: dict[tuple[str, str, int], PRSnapshot | None] = {
        (identity.key, identity.repo, n): _snapshot(identity, n) for n in new_numbers
    }
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*batch2[3:], *new_numbers],
                "pages": 1,
                "error": "",
            }
        },
        snaps3,
        expires_at=now[0] + 60,
    )
    # Confirm new PRs are queryable and oldest tombstones (1, 2, 3) were evicted.
    for n in new_numbers:
        res = projection.query(identity.key, number=n, expires_at=now[0] + 60)
        assert [p["number"] for p in res["pulls"]] == [n]
    for evicted in (1, 2, 3):
        res = projection.query(identity.key, number=evicted, expires_at=now[0] + 60)
        assert res["pulls"] == []
    # Departed tombstone 4 (newer tiebreak) is still retained.
    res4 = projection.query(identity.key, number=4, expires_at=now[0] + 60)
    assert [p["number"] for p in res4["pulls"]] == [4]


def test_never_evicts_unresolved_departures_when_at_capacity(tmp_path: Path) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    snaps1: dict[tuple[str, str, int], PRSnapshot | None] = {
        (identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        snaps1,
        expires_at=now[0] + 60,
    )
    # Depart batch1 WITHOUT confirming terminal facts (facts still pr_state="open").
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    snaps2: dict[tuple[str, str, int], PRSnapshot | None] = {
        (identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        snaps2,
        expires_at=now[0] + 60,
    )
    # All 400 slots are either active or unresolved open departures -> must raise backpressure.
    now[0] += 10
    with pytest.raises(RepositoryBackpressure, match="retained repository summary capacity"):
        projection.apply(
            {
                identity.key: {
                    "outcome": "complete",
                    "numbers": [*batch2[1:], cap + 1],
                    "pages": 1,
                    "error": "",
                }
            },
            {},
            expires_at=now[0] + 60,
        )


@pytest.mark.parametrize("new_first", [True, False])
def test_returning_pr_is_never_evicted_before_reentry_regardless_of_scan_order(
    tmp_path: Path, new_first: bool,
) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    snaps1: dict[tuple[str, str, int], PRSnapshot | None] = {
        (identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        snaps1,
        expires_at=now[0] + 60,
    )
    # Mark batch1 departed and confirmed-terminal closed (oldest tombstone is PR #1).
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    snaps2: dict[tuple[str, str, int], PRSnapshot | None] = {
        **{
            (identity.key, identity.repo, n): _snapshot(
                identity, n, pr_state="closed", merged=False,
            )
            for n in batch1
        },
        **{(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
    }
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        snaps2,
        expires_at=now[0] + 60,
    )
    # PR #1 (oldest tombstone) re-enters alongside brand-new PR #401 in both scan orders.
    now[0] += 10
    pair = [cap + 1, 1] if new_first else [1, cap + 1]
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*pair, *batch2[2:]],
                "pages": 1,
                "error": "",
            }
        },
        {},
        expires_at=now[0] + 60,
    )
    # PR #1 must retain its prior facts/activity and selection_reentry_unconfirmed marker,
    # while PR #2 (the next-oldest non-returning tombstone) was evicted instead.
    res1 = projection.query(identity.key, number=1, expires_at=now[0] + 60)
    assert len(res1["pulls"]) == 1
    pull1 = res1["pulls"][0]
    assert pull1["member"] is True
    assert pull1["error"] == "selection_reentry_unconfirmed"
    assert pull1["facts"] is not None
    assert pull1["activity"] is not None
    assert projection.query(identity.key, number=2, expires_at=now[0] + 60)["pulls"] == []
    assert [
        p["number"]
        for p in projection.query(identity.key, number=cap + 1, expires_at=now[0] + 60)["pulls"]
    ] == [cap + 1]


def test_unconfirmed_reentry_after_failed_refresh_and_departure_is_never_evicted(
    tmp_path: Path,
) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 60,
    )
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        {
            **{
                (identity.key, identity.repo, n): _snapshot(
                    identity, n, pr_state="closed", merged=False,
                )
                for n in batch1
            },
            **{(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        },
        expires_at=now[0] + 60,
    )
    # PR #1 re-enters with a failed snapshot refresh (None), then departs again unresolved.
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [1, *batch2[1:]], "pages": 1, "error": "",
            }
        },
        {(identity.key, identity.repo, 1): None},
        expires_at=now[0] + 60,
    )
    now[0] += 10
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        {},
        expires_at=now[0] + 60,
    )
    # At capacity, admitting PR #401 must NOT evict PR #1 (still selection_reentry_unconfirmed);
    # it must evict confirmed-terminal PR #2 instead, and plans() must keep PR #1 eligible.
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*batch2[1:], cap + 1],
                "pages": 1,
                "error": "",
            }
        },
        {},
        expires_at=now[0] + 60,
    )
    pull1 = projection.query(identity.key, number=1, expires_at=now[0] + 60)["pulls"][0]
    assert pull1["error"] == "selection_reentry_unconfirmed"
    assert projection.query(identity.key, number=2, expires_at=now[0] + 60)["pulls"] == []
    planned = projection.plans(
        {identity.key: {"outcome": "complete", "numbers": [*batch2[1:], cap + 1]}},
        expires_at=now[0] + 60,
    )
    assert (identity.key, identity.repo, 1) in planned


def test_capacity_eviction_preserves_pending_reopening_snapshot_outside_inventory(
    tmp_path: Path,
) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        {(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch1},
        expires_at=now[0] + 60,
    )
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        {
            **{
                (identity.key, identity.repo, n): _snapshot(
                    identity, n, pr_state="closed", merged=False,
                )
                for n in batch1
            },
            **{(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        },
        expires_at=now[0] + 60,
    )
    # At capacity: inventory omits PR #1 and admits PR #401, while snapshots carries fresh
    # reopened facts for PR #1. PR #1 must NOT be evicted and must receive its fresh facts.
    now[0] += 10
    reopened = _snapshot(identity, 1, pr_state="open", merged=False)
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*batch2[1:], cap + 1],
                "pages": 1,
                "error": "",
            }
        },
        {(identity.key, identity.repo, 1): reopened},
        expires_at=now[0] + 60,
    )
    pull1 = projection.query(identity.key, number=1, expires_at=now[0] + 60)["pulls"][0]
    assert pull1["facts"]["pr_state"] == "open"
    assert projection.query(identity.key, number=2, expires_at=now[0] + 60)["pulls"] == []


def test_evicts_confirmed_terminal_tombstone_even_after_failed_departure_refresh(
    tmp_path: Path,
) -> None:
    _store, identity, projection, now = _setup(tmp_path)
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch1, "pages": 1, "error": ""}},
        {
            (identity.key, identity.repo, n): _snapshot(
                identity, n, pr_state="closed", merged=True,
            )
            for n in batch1
        },
        expires_at=now[0] + 60,
    )
    # Batch1 departs with confirmed terminal facts while a departure-cycle refresh fails (None),
    # setting error='snapshot_unavailable' on PR #1.
    now[0] += 10
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": batch2, "pages": 1, "error": ""}},
        {
            (identity.key, identity.repo, 1): None,
            **{(identity.key, identity.repo, n): _snapshot(identity, n) for n in batch2},
        },
        expires_at=now[0] + 60,
    )
    pull1 = projection.query(identity.key, number=1, expires_at=now[0] + 60)["pulls"][0]
    assert pull1["error"] == "snapshot_unavailable"
    # Admitting PR #401 must still evict oldest confirmed-terminal PR #1.
    now[0] += 10
    projection.apply(
        {
            identity.key: {
                "outcome": "complete",
                "numbers": [*batch2[1:], cap + 1],
                "pages": 1,
                "error": "",
            }
        },
        {},
        expires_at=now[0] + 60,
    )
    assert projection.query(identity.key, number=1, expires_at=now[0] + 60)["pulls"] == []
    assert [
        p["number"]
        for p in projection.query(identity.key, number=cap + 1, expires_at=now[0] + 60)["pulls"]
    ] == [cap + 1]



