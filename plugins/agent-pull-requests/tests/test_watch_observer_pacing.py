"""Focused tests for ReplayObserver burst limits, pacing, and exponential read backoff."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.watch_observer import NativeObservationBinding, ReplayObserver
from agent_pull_requests.watch_replay import ObservationTarget
from agent_pull_requests.watch_replay_store import ReplayStore


def _make_binding(tmp_path: Path) -> NativeObservationBinding:
    cmd = tmp_path / "fake-worktrees"
    cmd.write_text("#!/bin/sh\n", encoding="utf-8")
    cfg = tmp_path / "ado.yaml"
    cfg.write_text("repos: {}\n", encoding="utf-8")
    ident = RepositoryIdentity(
        namespace="ns",
        provider="azure-devops",
        endpoint="https://contoso.visualstudio.com",
        account="observer",
        repo="Contoso/sample-repo",
    )
    return NativeObservationBinding(
        account=ident.key,
        repo=ident.repo,
        command=str(cmd),
        prefix=(str(cmd),),
        credential_command=(str(cmd),),
        repository_identity=ident,
        inventory_config=str(cfg),
    )


def _make_store(tmp_path: Path) -> ReplayStore:
    root = tmp_path / "state"
    root.mkdir()
    store = ReplayStore(root, "ns", repository_cache=True, repository_continuing=True)
    store.provision()
    return store


def test_replay_observer_validates_burst_limit_and_pacing(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)

    obs = ReplayObserver(
        store,
        bindings=(binding,),
        native_read_concurrency=1,
        native_read_burst_limit=8,
        native_read_pacing_seconds=0.25,
    )
    assert obs.native_read_burst_limit == 8
    assert obs.native_read_pacing_seconds == 0.25

    with pytest.raises(ValueError, match="native_read_burst_limit"):
        ReplayObserver(store, bindings=(binding,), native_read_burst_limit=0)
    with pytest.raises(ValueError, match="native_read_burst_limit"):
        ReplayObserver(store, bindings=(binding,), native_read_burst_limit=33)
    with pytest.raises(ValueError, match="native_read_pacing_seconds"):
        ReplayObserver(store, bindings=(binding,), native_read_pacing_seconds=-0.1)
    with pytest.raises(ValueError, match="native_read_pacing_seconds"):
        ReplayObserver(store, bindings=(binding,), native_read_pacing_seconds=10.5)
    with pytest.raises(ValueError, match="native_read_pacing_seconds"):
        ReplayObserver(store, bindings=(binding,), native_read_pacing_seconds=True)


def test_replay_observer_pacing_spaces_consecutive_reads(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    obs = ReplayObserver(
        store, bindings=(binding,), native_read_concurrency=1, native_read_pacing_seconds=0.06,
    )
    stopped = threading.Event()
    expires_at = int(time.time()) + 60
    t0 = time.monotonic()
    assert obs._pace_native_read(binding, stopped=stopped, expires_at=expires_at, checkpoint=None)
    assert obs._pace_native_read(binding, stopped=stopped, expires_at=expires_at, checkpoint=None)
    assert obs._pace_native_read(binding, stopped=stopped, expires_at=expires_at, checkpoint=None)
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.10


def test_replay_observer_exponential_backoff_defers_after_consecutive_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    obs = ReplayObserver(store, bindings=(binding,), native_read_concurrency=1)
    ident = binding.repository_identity
    assert ident is not None

    attempts: list[int] = []

    def fail_snapshot(_repo: str, number: int, *_args: object, **_kwargs: object) -> None:
        attempts.append(number)
        raise ValueError("transient 429")

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", fail_snapshot)

    targets = [
        ObservationTarget(ident.key, ident.repo, n, frozenset())
        for n in (101, 102, 103, 104)
    ]
    deferred: set[tuple[str, str, int]] = set()
    res = obs._consume(
        targets,
        expires_at=int(time.time()) + 60,
        checkpoint=None,
        cache_keys={(t.account, t.repo, t.number) for t in targets},
        deferred_keys=deferred,
    )
    assert res["status"] == "observed"
    # First two failures trigger exponential backoff; remaining PRs are deferred without being called.
    assert attempts == [101, 102]
    assert (ident.key, ident.repo, 103) in deferred
    assert (ident.key, ident.repo, 104) in deferred
    assert obs._is_read_backed_off(binding)

    # A successful read resets consecutive failure count and clears backoff.
    obs._record_read_outcome(binding, succeeded=True)
    assert not obs._is_read_backed_off(binding)


def test_single_missing_pr_does_not_poison_provider_bucket(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    obs = ReplayObserver(store, bindings=(binding,), native_read_concurrency=1)

    # Repeated failures on the same single PR must not trip bucket-wide backoff.
    for _ in range(5):
        obs._record_read_outcome(binding, succeeded=False, pr_keys=((binding.repo, 404),))
    assert not obs._is_read_backed_off(binding)

    # A second distinct PR failing trips bucket-wide backoff.
    obs._record_read_outcome(binding, succeeded=False, pr_keys=((binding.repo, 405),))
    assert obs._is_read_backed_off(binding)


def test_pacing_worker_rechecks_backoff_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    obs = ReplayObserver(
        store,
        bindings=(binding,),
        native_read_concurrency=2,
        native_read_pacing_seconds=0.12,
    )
    ident = binding.repository_identity
    assert ident is not None

    launched: list[int] = []

    def fail_first_and_trip_cooldown(
        _repo: str, pr_num: int, *_args: object, **_kwargs: object,
    ) -> None:
        launched.append(pr_num)
        # Simulate another peer / provider Retry-After tripping cooldown while worker B waits in pacing.
        obs._record_ado_cooldown(ident, 30)
        raise ValueError("429")

    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_snapshot", fail_first_and_trip_cooldown,
    )

    targets = [
        ObservationTarget(ident.key, ident.repo, 201, frozenset()),
        ObservationTarget(ident.key, ident.repo, 202, frozenset()),
    ]
    deferred: set[tuple[str, str, int]] = set()
    res = obs._consume(
        targets,
        expires_at=int(time.time()) + 60,
        checkpoint=None,
        cache_keys={(t.account, t.repo, t.number) for t in targets},
        deferred_keys=deferred,
    )
    assert res["status"] == "observed"
    assert launched == [201]
    assert (ident.key, ident.repo, 202) in deferred
    assert res["unavailable"] == 1


def test_burst_limit_caps_waiting_and_periodic_reads_in_one_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    ident = binding.repository_identity
    assert ident is not None
    obs = ReplayObserver(
        store,
        bindings=(binding,),
        native_read_concurrency=1,
        native_read_burst_limit=2,
    )
    expires_at = int(time.time()) + 60
    waiting_targets = [
        ObservationTarget(ident.key, ident.repo, pr_num, frozenset({f"reg-{pr_num}"}))
        for pr_num in (1, 2, 3, 4)
    ]
    monkeypatch.setattr(store, "observation_targets", lambda **_k: list(waiting_targets))
    monkeypatch.setattr(store, "waiting_target", lambda t, **_k: t)

    fetched: list[int] = []
    monkeypatch.setattr("agent_pull_requests.watch_observer.qualify_native", lambda *a, **k: None)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_inventory",
        lambda *a, **k: {
            "outcome": "complete",
            "numbers": [1, 2, 3, 4, 5, 6],
            "pages": 1,
            "error": "",
        },
    )

    def fake_snapshot(
        _repo: str, pr_num: int, *_args: object, **_kwargs: object,
    ) -> object:
        from agent_pull_requests.watch_contract import PRSnapshot

        fetched.append(pr_num)
        return PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha="a" * 40,
            mergeable="MERGEABLE",
            checks_state="SUCCESS",
            provider="azure-devops",
            native_snapshot={
                "schema": "agent-worktrees.pr-snapshot",
                "version": 1,
                "repo": ident.repo,
                "pr": pr_num,
                "provider": "azure-devops",
                "api_base": ident.endpoint,
                "pr_state": "open",
                "merged": False,
                "head_sha": "a" * 40,
                "base_ref": "main",
                "mergeable": True,
                "checks_state": "SUCCESS",
                "title": f"PR {pr_num}",
                "draft": False,
            },
        )

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", fake_snapshot)
    result = obs.cycle(expires_at=expires_at, checkpoint=None)
    assert result["status"] == "observed"
    assert not obs._is_read_backed_off(binding)
    assert len(fetched) == 2
    # Second cycle rotates waiting cursor so waiting targets beyond index 0 are not starved.
    fetched.clear()
    result2 = obs.cycle(expires_at=expires_at, checkpoint=None)
    assert result2["status"] == "observed"
    assert len(fetched) == 2
    assert fetched[0] == 2


def test_burst_limit_one_alternates_waiting_and_periodic_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests.watch_contract import PRSnapshot

    store = _make_store(tmp_path)
    binding = _make_binding(tmp_path)
    ident = binding.repository_identity
    assert ident is not None
    obs = ReplayObserver(
        store,
        bindings=(binding,),
        native_read_concurrency=1,
        native_read_burst_limit=1,
    )
    expires_at = int(time.time()) + 60
    persistent_waiter = [ObservationTarget(ident.key, ident.repo, 1, frozenset({"reg-1"}))]
    monkeypatch.setattr(store, "observation_targets", lambda **_k: list(persistent_waiter))
    monkeypatch.setattr(store, "waiting_target", lambda t, **_k: t)
    monkeypatch.setattr("agent_pull_requests.watch_observer.qualify_native", lambda *a, **k: None)
    monkeypatch.setattr(
        "agent_pull_requests.watch_observer.fetch_inventory",
        lambda *a, **k: {"outcome": "complete", "numbers": [2, 3], "pages": 1, "error": ""},
    )

    fetched: list[int] = []

    def ok_snapshot(_repo: str, pr_num: int, *_args: object, **_kwargs: object) -> PRSnapshot:
        fetched.append(pr_num)
        return PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha="b" * 40,
            mergeable="MERGEABLE",
            checks_state="SUCCESS",
            provider="azure-devops",
            native_snapshot={
                "schema": "agent-worktrees.pr-snapshot",
                "version": 1,
                "repo": ident.repo,
                "pr": pr_num,
                "provider": "azure-devops",
                "api_base": ident.endpoint,
                "pr_state": "open",
                "merged": False,
                "head_sha": "b" * 40,
                "base_ref": "main",
                "mergeable": True,
                "checks_state": "SUCCESS",
                "title": f"PR {pr_num}",
                "draft": False,
            },
        )

    monkeypatch.setattr("agent_pull_requests.watch_observer.fetch_snapshot", ok_snapshot)
    obs.cycle(expires_at=expires_at, checkpoint=None)
    obs.cycle(expires_at=expires_at, checkpoint=None)
    # Cycle 1 services waiting PR #1; cycle 2 yields the single slot to a non-waiting PR.
    assert fetched[0] == 1
    assert len(fetched) == 2
    assert fetched[1] in (2, 3)
