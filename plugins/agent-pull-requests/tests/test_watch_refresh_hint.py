"""Focused tests for 202 single-PR refresh hints across queue, observer, service, and gateway."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.gateway_service_handler import BoundedServiceResponse, ServiceResponse
from fleet_manager.local_service_handler import LocalCallerContext, LocalServiceRequest

from agent_pull_requests.refresh_hints import (
    MAX_INT32,
    MAX_PENDING_REFRESH_HINTS,
    REFRESH_HINT_PROTOCOL,
    RefreshHintQueue,
    RefreshHintQueueFull,
    validate_refresh_hint_number,
)
from agent_pull_requests.repository_contract import PROTOCOL as REPO_PROTOCOL
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_gateway import WatchGateway, WatchScopeBinding
from agent_pull_requests.watch_observer import NativeObservationBinding, ReplayObserver
from agent_pull_requests.watch_replay import ConsumerScope
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.watch_service import WatchService


def _snapshot(repo: str, number: int, head_sha: str) -> PRSnapshot:
    return PRSnapshot(
        pr_state="open",
        merged=False,
        head_sha=head_sha,
        mergeable="MERGEABLE",
        review_decision="",
        checks_state="SUCCESS",
        updated_at="2026-12-16T00:00:00Z",
        provider="github",
        native_snapshot={
            "schema": "agent-worktrees.pr-snapshot",
            "version": 1,
            "repo": repo,
            "pr": number,
            "provider": "github",
            "api_base": "https://github.com",
            "pr_state": "open",
            "merged": False,
            "head_sha": head_sha,
            "base_ref": "main",
            "base_sha": "b" * 40,
            "mergeable": True,
            "checks_state": "SUCCESS",
            "checks_complete": True,
            "title": f"PR #{number}",
            "draft": False,
            "author": "alice",
            "reviews": [],
            "check_failures": [],
            "reviews_complete": False,
            "updated_at": "2026-12-16T00:00:00Z",
        },
    )


def test_refresh_hint_queue_validation_coalescing_capacity_and_budget() -> None:
    for bad in (True, False, 0, -1, MAX_INT32 + 1, "42", 42.0, None):
        with pytest.raises(ValueError):
            validate_refresh_hint_number(bad)
    assert validate_refresh_hint_number(1) == 1
    assert validate_refresh_hint_number(MAX_INT32) == MAX_INT32

    queue = RefreshHintQueue(max_pending=3)
    r1 = queue.enqueue("repo-a", 10)
    assert r1 == {"accepted": True, "coalesced": False, "number": 10, "pending": 1}
    r2 = queue.enqueue("repo-a", 20)
    r3 = queue.enqueue("repo-a", 30)
    assert r2["pending"] == 2 and r3["pending"] == 3

    # Coalescing an already-queued PR succeeds even when at capacity and bumps generation.
    snap_before = queue.snapshot()
    r_dup = queue.enqueue("repo-a", 20)
    assert r_dup == {"accepted": True, "coalesced": True, "number": 20, "pending": 3}
    assert queue.snapshot()[("repo-a", 20)] > snap_before[("repo-a", 20)]

    # Overflow rejects a new PR number.
    with pytest.raises(RefreshHintQueueFull):
        queue.enqueue("repo-a", 40)

    # Completing with a stale generation retains the successor hint and rotates it to the tail
    # so repeated mid-read hints cannot starve later queued PRs.
    assert queue.complete("repo-a", 20, snap_before[("repo-a", 20)]) is False
    assert list(queue.snapshot()) == [("repo-a", 10), ("repo-a", 30), ("repo-a", 20)]
    assert queue.complete("repo-a", 20, queue.snapshot()[("repo-a", 20)]) is True
    assert ("repo-a", 20) not in queue.snapshot()

    # Budget split: 25 hinted + 25 periodic out of 32 reserves 16 for periodic and 16 for hints.
    big = RefreshHintQueue()
    available = [("repo-a", "Proj/Repo", n) for n in range(1, 51)]
    for n in range(26, 51):
        big.enqueue("repo-a", n)
    selected, claimed, overflow = big.select_targets(
        available, periodic_runnable_count=25, max_total=32,
    )
    assert len(selected) == 16
    assert [key[2] for key in selected] == list(range(26, 42))
    assert len(claimed) == 25
    assert overflow is True

    # Small runnable periodic pool (e.g. reconcile capped at 4) lets hints use remaining 28 slots.
    selected_small, _, overflow_small = big.select_targets(
        available, periodic_runnable_count=4, max_total=32,
    )
    assert len(selected_small) == 25
    assert overflow_small is False

    # Prune unknown drops only pre-inventory hints absent after a complete scan.
    prune_q = RefreshHintQueue()
    prune_q.enqueue("repo-a", 999)
    prune_q.enqueue("repo-b", 888)
    pre_inv = prune_q.snapshot()
    prune_q.enqueue("repo-a", 777)  # arrived mid-inventory -> must survive
    dropped = prune_q.prune_unknown(
        pre_inv,
        complete_repo_keys={"repo-a"},
        known_pairs={("repo-a", 1)},
    )
    assert dropped == 1
    remaining = prune_q.snapshot()
    assert ("repo-a", 999) not in remaining
    assert ("repo-a", 777) in remaining
    assert ("repo-b", 888) in remaining


def test_replay_observer_refresh_hint_priority_midread_retention_and_no_fabrication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000
    store = ReplayStore(
        tmp_path / "obs", "ns-hint", clock=lambda: now,
        repository_cache=True, repository_continuing=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-hint", "github", "https://github.com", "gh-acct", "owner/repo",
    )
    cfg = tmp_path / "inv.json"
    cfg.write_text("{}", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        credential_command=(sys.executable,),
        repository_identity=identity,
        inventory_config=str(cfg),
    )
    observer = ReplayObserver(store, bindings=(binding,), native_read_concurrency=1)

    # 50 open PRs so periodic budget (32) cannot cover all in one cycle.
    open_numbers = list(range(1, 51))
    read_order: list[int] = []
    midread_hint_sent = False

    monkeypatch.setattr("agent_pull_requests.watch_observer.qualify_native", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_inventory",
        lambda *_a, **_k: {"outcome": "complete", "numbers": list(open_numbers), "pages": 1, "error": ""},
    )

    def fake_fetch(_repo: str, number: int, _command: str, **_kwargs: Any) -> PRSnapshot:
        nonlocal midread_hint_sent
        read_order.append(number)
        if number == 48 and not midread_hint_sent:
            midread_hint_sent = True
            # Hint arrives mid-read for PR #48 -> must retain one successor pass!
            observer.enqueue_refresh_hint(identity.key, 48)
        sha = ("a" if not midread_hint_sent else "c") * 40
        return _snapshot(identity.repo, number, sha)

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", fake_fetch)

    # Queue 20 real hints (#31..#50) plus 1 unknown PR (#99999).
    observer.enqueue_refresh_hint(identity.key, 99999)
    for pr_num in range(31, 51):
        observer.enqueue_refresh_hint(identity.key, pr_num)

    res1 = observer.cycle(expires_at=now + 600)
    assert res1["status"] == "observed"
    # Cycle 1 must read exactly 32 PRs: 16 hinted (#31..#46) interleaved with 16 periodic (#1..#16).
    assert len(read_order) == 32
    assert read_order[0::2] == list(range(31, 47))
    assert read_order[1::2] == list(range(1, 17))
    assert 99999 not in read_order
    # Unknown #99999 was pruned, leaving only #47..#50 pending, and overflow signals follow-up.
    assert observer._refresh_hints.pending_count() == 4
    assert observer.last_cycle_needs_hint_followup is True

    # Cycle 2 reads remaining 4 hints (#47..#50) interleaved with periodic; mid-read hint for #48 retains one successor!
    read_order.clear()
    res2 = observer.cycle(expires_at=now + 600)
    assert res2["status"] == "observed"
    assert read_order[0:8:2] == [47, 48, 49, 50]
    assert observer.has_pending_refresh_hints() is True
    assert observer.last_cycle_needs_hint_followup is True
    assert list(observer._refresh_hints.snapshot()) == [(identity.key, 48)]

    # Cycle 3 runs the retained successor for #48 and drains the hint queue cleanly.
    read_order.clear()
    res3 = observer.cycle(expires_at=now + 600)
    assert res3["status"] == "observed"
    assert read_order[0] == 48
    assert observer.has_pending_refresh_hints() is False
    assert observer.last_cycle_needs_hint_followup is False

    # Verify unknown PR #99999 was never fabricated into repository cache.
    assert observer.repositories is not None
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now + 600)
    cached_nums = {p["number"] for p in state["repositories"][0]["pulls"]}
    assert 99999 not in cached_nums


def test_replay_observer_recurring_overlapping_hints_never_skip_periodic_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000
    store = ReplayStore(
        tmp_path / "ring", "ns-ring", clock=lambda: now,
        repository_cache=True, repository_continuing=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-ring", "github", "https://github.com", "gh-acct", "owner/repo",
    )
    cfg = tmp_path / "inv.json"
    cfg.write_text("{}", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        credential_command=(sys.executable,),
        repository_identity=identity,
        inventory_config=str(cfg),
    )
    observer = ReplayObserver(store, bindings=(binding,), native_read_concurrency=1)
    open_numbers = list(range(1, 51))
    seen_per_cycle: list[list[int]] = []

    monkeypatch.setattr("agent_pull_requests.watch_observer.qualify_native", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_inventory",
        lambda *_a, **_k: {"outcome": "complete", "numbers": list(open_numbers), "pages": 1, "error": ""},
    )

    def fake_fetch(_repo: str, number: int, _command: str, **_kwargs: Any) -> PRSnapshot:
        seen_per_cycle[-1].append(number)
        return _snapshot(identity.repo, number, "a" * 40)

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", fake_fetch)

    # Requeue overlapping hints (#31..#46) every cycle across 4 cycles and verify every member #1..#50 is refreshed.
    all_visited: set[int] = set()
    for _ in range(4):
        seen_per_cycle.append([])
        for pr_num in range(31, 47):
            observer.enqueue_refresh_hint(identity.key, pr_num)
        res = observer.cycle(expires_at=now + 600)
        assert res["status"] == "observed"
        # All 16 hints were serviced in the cycle -> no follow-up wake needed.
        assert observer.last_cycle_needs_hint_followup is False
        all_visited.update(seen_per_cycle[-1])
    assert all_visited == set(range(1, 51))
    # Specifically verify #17 and #18 were NOT skipped after cycle 1.
    assert 17 in seen_per_cycle[1] and 18 in seen_per_cycle[1]


def test_replay_observer_refresh_hint_refreshes_retained_terminal_pr_and_suppresses_backpressure_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.repository_contract import RepositoryBackpressure

    now = 1_700_000_000
    store = ReplayStore(
        tmp_path / "term", "ns-term", clock=lambda: now,
        repository_cache=True, repository_continuing=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-term", "github", "https://github.com", "gh-acct", "owner/repo",
    )
    cfg = tmp_path / "inv.json"
    cfg.write_text("{}", encoding="utf-8")
    binding = NativeObservationBinding(
        identity.key,
        identity.repo,
        sys.executable,
        credential_command=(sys.executable,),
        repository_identity=identity,
        inventory_config=str(cfg),
    )
    observer = ReplayObserver(store, bindings=(binding,), native_read_concurrency=1)
    open_numbers: list[int] = [10]
    titles: dict[int, str] = {10: "Initial"}
    states: dict[int, tuple[str, bool]] = {10: ("open", False)}
    reads: list[int] = []

    monkeypatch.setattr("agent_pull_requests.watch_observer.qualify_native", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_inventory",
        lambda *_a, **_k: {"outcome": "complete", "numbers": list(open_numbers), "pages": 1, "error": ""},
    )

    def fake_fetch(_repo: str, number: int, _command: str, **_kwargs: Any) -> PRSnapshot:
        reads.append(number)
        pr_state, merged = states[number]
        snap = _snapshot(identity.repo, number, "a" * 40)
        assert snap.native_snapshot is not None
        snap.native_snapshot["provider"] = "github"
        snap.native_snapshot["api_base"] = "https://github.com"
        snap.native_snapshot["pr_state"] = pr_state
        snap.native_snapshot["merged"] = merged
        snap.native_snapshot["title"] = titles[number]
        return PRSnapshot(
            pr_state=pr_state, merged=merged, head_sha=snap.head_sha,
            mergeable=snap.mergeable, review_decision=snap.review_decision,
            checks_state=snap.checks_state, updated_at=snap.updated_at,
            provider="github", native_snapshot=snap.native_snapshot,
        )

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", fake_fetch)

    # Cycle 1: #10 is open; Cycle 2: #10 departs inventory and becomes closed/merged (terminal retained row).
    observer.cycle(expires_at=now + 600)
    open_numbers.clear()
    states[10] = ("closed", True)
    observer.cycle(expires_at=now + 600)

    # Cycle 3: #10 is no longer in periodic plans(), yet a refresh-hint for #10 refreshes post-close edits!
    reads.clear()
    titles[10] = "Post-close edited title"
    observer.enqueue_refresh_hint(identity.key, 10)
    observer.cycle(expires_at=now + 600)
    assert reads == [10]
    cached_state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now + 600)
    row_10 = next(p for p in cached_state["repositories"][0]["pulls"] if p["number"] == 10)
    assert row_10["facts"]["title"] == "Post-close edited title"
    assert row_10["member"] is False

    # Failed/unavailable snapshot for a retained terminal PR retains the hint for later retry,
    # rotates it to the tail (so healthy overflow hints are not head-of-line blocked), and does
    # NOT trigger an immediate failure-driven early follow-up wake.
    observer.enqueue_refresh_hint(identity.key, 10)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_snapshot",
        lambda *_a, **_k: None,
    )
    observer.cycle(expires_at=now + 600)
    assert observer.has_pending_refresh_hints() is True
    assert observer.last_cycle_needs_hint_followup is False

    # Verify defer_to_tail rotates a failed prefix behind a healthy overflow hint.
    q = RefreshHintQueue()
    for n in range(1, 34):
        q.enqueue("repo-a", n)
    for n in range(1, 33):
        q.defer_to_tail("repo-a", n)
    assert next(iter(q.snapshot())) == ("repo-a", 33)

    # Backpressure during a hinted cycle must NOT leave last_cycle_needs_hint_followup True.
    observer.enqueue_refresh_hint(identity.key, 10)

    def raise_bp(*_a: Any, **_k: Any) -> Any:
        raise RepositoryBackpressure("full")

    monkeypatch.setattr(observer, "_consume", raise_bp)
    with pytest.raises(RepositoryBackpressure):
        observer.cycle(expires_at=now + 600)
    assert observer.last_cycle_needs_hint_followup is False
    assert observer.has_pending_refresh_hints() is True


def test_repository_gateway_refresh_hint_capabilities_validation_and_errors(tmp_path: Path) -> None:
    async def scenario() -> None:
        now = 1_700_000_000
        store = ReplayStore(
            tmp_path / "repo", "ns-repo", clock=lambda: now,
            repository_cache=True, repository_continuing=True,
        )
        store.provision()
        identity = RepositoryIdentity(
            "ns-repo", "azure-devops", "https://dev.azure.com/org", "ado-acct", "Proj/Repo",
        )
        projection = RepositoryProjection(store, (identity,))
        scope = ConsumerScope("consumer-1", identity.key, identity.repo)
        queue = RefreshHintQueue(max_pending=1)

        def on_hint(target: str, repo_key: str, number: int) -> dict[str, Any]:
            return {**queue.enqueue(repo_key, number), "target": target}

        gw = WatchGateway(
            store,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("local-1000", "proj", scope),),
            local=True,
            repositories=projection,
            on_refresh_hint=on_hint,
        )

        # 1. Capabilities advertises refresh_hint.
        cap_req = LocalServiceRequest(
            LocalCallerContext("ns-repo", "local-1000", now + 60),
            "GET",
            "/v1/repositories/proj/capabilities",
            (),
            b"",
        )
        cap_resp = await gw.handle_local(cap_req)
        assert isinstance(cap_resp, (ServiceResponse, BoundedServiceResponse))
        assert cap_resp.status == 200
        cap_doc = json.loads(cap_resp.body)
        assert cap_doc["refresh_hint"] == {
            "protocol": REFRESH_HINT_PROTOCOL,
            "supported": True,
            "max_pending": MAX_PENDING_REFRESH_HINTS,
        }

        def post_hint(req_obj: dict[str, Any]) -> LocalServiceRequest:
            return LocalServiceRequest(
                LocalCallerContext("ns-repo", "local-1000", now + 60),
                "POST",
                "/v1/repositories/proj/refresh-hint",
                (("content-type", "application/json"),),
                json.dumps(
                    {
                        "protocol": REPO_PROTOCOL,
                        "namespace": "ns-repo",
                        "repository_key": identity.key,
                        "request": req_obj,
                    }
                ).encode("utf-8"),
            )

        # 2. Valid hint -> 202 Accepted.
        ok = await gw.handle_local(post_hint({"number": 42}))
        assert isinstance(ok, (ServiceResponse, BoundedServiceResponse))
        assert ok.status == 202
        ok_doc = json.loads(ok.body)
        assert ok_doc["result"] == {
            "accepted": True, "coalesced": False, "number": 42, "pending": 1, "target": "proj",
        }

        # 3. Overflow -> 429 refresh_hint_queue_full.
        full = await gw.handle_local(post_hint({"number": 43}))
        assert isinstance(full, (ServiceResponse, BoundedServiceResponse))
        assert full.status == 429
        assert json.loads(full.body)["error"] == "refresh_hint_queue_full"

        # 4. Invalid payloads (booleans, non-positive, int32 overflow, extra keys) -> 400.
        for bad_req in (
            {"number": True},
            {"number": False},
            {"number": 0},
            {"number": -5},
            {"number": MAX_INT32 + 1},
            {"number": 42, "extra": 1},
            {},
        ):
            bad_resp = await gw.handle_local(post_hint(bad_req))
            assert isinstance(bad_resp, (ServiceResponse, BoundedServiceResponse))
            assert bad_resp.status == 400
            assert json.loads(bad_resp.body)["error"] == "invalid_repository_request"

        # 5. Gateway without on_refresh_hint omits capability and returns 503.
        gw_off = WatchGateway(
            store,
            fleet=None,
            gateway=None,
            slot=None,
            bindings=(WatchScopeBinding("local-1000", "proj", scope),),
            local=True,
            repositories=projection,
            on_refresh_hint=None,
        )
        cap_off = await gw_off.handle_local(cap_req)
        assert isinstance(cap_off, (ServiceResponse, BoundedServiceResponse))
        assert "refresh_hint" not in json.loads(cap_off.body)
        unavail = await gw_off.handle_local(post_hint({"number": 42}))
        assert isinstance(unavail, (ServiceResponse, BoundedServiceResponse))
        assert unavail.status == 503
        assert json.loads(unavail.body)["error"] == "refresh_hint_unavailable"

    asyncio.run(scenario())


def test_watch_service_notify_refresh_hint_wakes_observer_early(tmp_path: Path) -> None:
    class _FakeConnector:
        def __init__(self) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            self.connected.set()
            await stop.wait()

    async def scenario() -> None:
        now = 1_700_000_000
        store = ReplayStore(
            tmp_path / "svc", "ns-svc", clock=lambda: now,
            repository_cache=True, repository_continuing=True,
        )
        store.provision()
        identity = RepositoryIdentity(
            "ns-svc", "azure-devops", "https://dev.azure.com/org", "ado-acct", "Proj/Repo",
        )
        cfg = tmp_path / "inv.json"
        cfg.write_text("{}", encoding="utf-8")
        scope = ConsumerScope("consumer-1", identity.key, identity.repo)
        binding = WatchScopeBinding("local-1000", "proj", scope)
        obs = NativeObservationBinding(
            identity.key,
            identity.repo,
            sys.executable,
            credential_command=(sys.executable,),
            repository_identity=identity,
            inventory_config=str(cfg),
        )
        async def _token() -> str:
            return "tok"

        svc = WatchService(
            store,
            fleet="fleet-a",
            gateway="gw-a",
            slot="slot-a",
            bindings=(binding,),
            observations=(obs,),
            gateway_origin="https://gateway.example",
            access_token_callback=_token,
            proof_key=object(),
            authority=lambda: now + 3600,
            checkpoint=lambda: None,
            interval=60.0,
            min_wake_interval=0.1,
        )
        svc.connector = _FakeConnector()
        seen_cycles: list[list[tuple[str, int]]] = []

        def fake_cycle(**_kwargs: Any) -> dict[str, Any]:
            snap = svc.observer._refresh_hints.snapshot()
            seen_cycles.append(list(snap.keys()))
            for (rk, num), gen in snap.items():
                svc.observer._refresh_hints.complete(rk, num, gen)
            svc.observer.last_cycle_hints_completed = len(snap)
            return {"status": "observed", "observed": len(snap), "unavailable": 0, "unbound": 0}

        svc.observer.cycle = fake_cycle  # type: ignore[method-assign]
        svc._begin_start()
        svc._tasks = (
            asyncio.create_task(svc.connector.run(svc._stop)),
            asyncio.create_task(svc._observe()),
        )
        try:
            deadline = time.monotonic() + 5.0
            while len(seen_cycles) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(seen_cycles) == 1

            ack = svc.notify_refresh_hint("proj", identity.key, 77)
            assert ack["accepted"] is True
            assert ack["number"] == 77
            assert ack["target"] == "proj"

            deadline = time.monotonic() + 5.0
            while len(seen_cycles) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(seen_cycles) == 2
            assert seen_cycles[1] == [(identity.key, 77)]
        finally:
            await svc.close(timeout=5.0)

    asyncio.run(scenario())
