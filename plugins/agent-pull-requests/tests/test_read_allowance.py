"""Cold inventory, local deferral and restart through the observer."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from test_snapshot_batch_observer import binding, envelope, setup
from test_snapshot_batch_observer import native as native

from agent_pull_requests import (
    inventory_query_native,
    population_inventory_observer,
    read_allowance,
    repository_native,
    watch_observer,
    watch_provider,
)
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_passive import PassiveRepositoryView
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.snapshot_batch_state import BatchAdmission, scope
from agent_pull_requests.watch_replay import ObservationTarget


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))


def test_cold_rebuild_yields_with_durable_cursor_and_two_inventory_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _, _, batches, control = setup(tmp_path, monkeypatch, native)
    control["missing"] = 1
    run_native = cast(
        Callable[..., subprocess.CompletedProcess[str]], vars(repository_native)["run_command"],
    )

    def qualified_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        result = run_native(argv, **kwargs)
        if "--contract" in argv:
            declaration = json.loads(result.stdout)
            declaration["read_admission"] = "agent-worktrees.pr-read-admission/v1"
            result.stdout = json.dumps(declaration)
        return result

    monkeypatch.setattr(repository_native, "run_command", qualified_run)
    config = read_allowance.ReadAllowanceConfig(2)
    github = replace(binding(tmp_path), read_allowance=config)
    gitea_identity = RepositoryIdentity(
        "test", "gitea", "https://forge.invalid", "reader", "fixture/repo",
    )
    gitea = replace(
        github, account=gitea_identity.key, repo=gitea_identity.repo,
        repository_identity=gitea_identity, snapshot_batch=None,
    )
    providers = {github.account: "github", gitea.account: "gitea"}
    assert github.credential_command is not None and gitea.credential_command is not None
    github = replace(github, credential_command=(*github.credential_command, "github"))
    gitea = replace(gitea, credential_command=(*gitea.credential_command, "gitea"))
    now = int(store.clock())
    retry_at = now + 600
    inventory_calls: list[tuple[str, int]] = []
    probes: list[tuple[str, str, int]] = []

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        provider, lane = argv[1], argv[3]
        assert argv[2] == "--read-class" and argv[4] == "--preview"
        probes.append((provider, lane, now))
        denied = lane == "rebuild" and now < retry_at and len(batches) > 0
        value = {
            "protocol": read_allowance.PROTOCOL, "allowed": not denied,
            "reason": "allowance_partition" if denied else "",
            "retry_at": retry_at if denied else None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def inventory(
        bound: watch_observer.NativeObservationBinding, **_kwargs: object,
    ) -> dict[str, Any]:
        provider = providers[bound.account]
        assert bound.credential_command is not None
        assert bound.credential_command[-2:] == ("--read-class", "inventory")
        inventory_calls.append((provider, now))
        return {
            "outcome": "complete", "numbers": control["numbers"] if provider == "github" else [],
            "pages": 1, "error": "",
        }

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    monkeypatch.setattr(watch_observer, "fetch_inventory", inventory)
    monkeypatch.setattr(store, "clock", lambda: now)

    def observer() -> watch_observer.ReplayObserver:
        return watch_observer.ReplayObserver(
            store, bindings=(github, gitea), native_read_concurrency=1,
        )

    owner = observer()
    initial = now
    for cycle in range(6):
        now = initial + 300 * cycle
        if cycle == 3:
            owner = observer()
        result = owner.cycle(expires_at=now + 60)
        assert inventory_calls[-2:] == [("github", now), ("gitea", now)]
        if cycle == 1:
            assert result["read_deferrals"] == [{
                "provider": "github", "class": "rebuild", "reason": "allowance_partition",
                "retry_at": retry_at, "repository_key": github.account,
            }]
            assert batches == [(1, 2), (2,)]
            assert github.repository_identity is not None
            assert BatchAdmission(store).allowed_with_stale_check(
                scope(github.repository_identity), query=False,
                expires_at=now + 60, checkpoint=None,
            )[0]
            for wake_offset in (5, 20):
                now = initial + 300 + wake_offset
                owner.cycle(expires_at=now + 60)
                assert inventory_calls[-2:] == [("github", now), ("gitea", now)]
                assert ("github", "rebuild", now) not in probes
                assert all(len(batch) == 1 for batch in batches[1:])
        if cycle == 2:
            assert (3, 4) in batches
        if cycle == 3:
            assert (5, 6) in batches
    assert len(inventory_calls) == 16
    assert probes.count(("github", "rebuild", initial + 300)) == 1
    assert json.loads((tmp_path / "read-rebuild-cursor.json").read_bytes())["key"][2] >= 4


def test_scalar_partial_read_cannot_turn_a_local_hold_into_provider_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _, _, _, _ = setup(tmp_path, monkeypatch, native)
    identity = RepositoryIdentity(
        "test", "gitea", "https://forge.invalid", "reader", "fixture/repo",
    )
    selected = replace(
        binding(tmp_path), account=identity.key, repo=identity.repo, repository_identity=identity,
        snapshot_batch=None, read_allowance=read_allowance.ReadAllowanceConfig(2),
    )
    owner = watch_observer.ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    expiry = int(store.clock()) + 60
    reads = 0

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = {
            "protocol": read_allowance.PROTOCOL, "allowed": True, "reason": "", "retry_at": None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def fail(*_args: object, **_kwargs: object) -> None:
        nonlocal reads
        reads += 1
        raise read_allowance.NativeAdmissionDeferred(
            read_allowance.Deferral("allowance_burst", expiry),
        )

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    monkeypatch.setattr(watch_observer, "fetch_snapshot", fail)
    for number in (1, 2):
        target = ObservationTarget(identity.key, identity.repo, number, frozenset())
        owner._allowance.cold.add((identity.key, identity.repo, number))
        assert owner._read_with_defer(
            target, selected, stopped=threading.Event(), expires_at=expiry, checkpoint=None,
        ) is read_allowance.LOCAL_READ_DEFERRED
    assert reads == 1 and not owner._is_read_backed_off(selected)
    assert owner._allowance.deferrals()[0]["retry_at"] == expiry


def test_untimed_hold_does_not_spread_to_an_independent_credential_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = read_allowance.ReadAllowanceConfig(2)
    first = replace(
        binding(tmp_path), read_allowance=config, credential_command=(sys.executable, "first"),
    )
    second = replace(first, credential_command=(sys.executable, "second"))
    now = 100.0
    allowance = read_allowance.ReadAllowance(tmp_path, (first, second), clock=lambda: now)
    calls: list[str] = []

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv[1])
        allowed = argv[1] == "second"
        document = {
            "protocol": read_allowance.PROTOCOL, "allowed": allowed,
            "reason": "" if allowed else "accounting_unavailable", "retry_at": None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(document), "")

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    assert allowance.authorize(first, "inventory", checkpoint=lambda: None)[0] is None
    allowance.begin_cycle()
    now += 1
    assert allowance.authorize(first, "inventory", checkpoint=lambda: None)[0] is None
    assert allowance.authorize(second, "inventory", checkpoint=lambda: None)[0] is not None
    assert calls == ["first", "second"]
    assert allowance.deferrals()[0]["retry_at"] is None
    now += 30
    assert allowance.authorize(first, "inventory", checkpoint=lambda: None)[0] is None
    assert calls == ["first", "second", "first"]


@pytest.mark.parametrize("directory", [True, False])
def test_cursor_does_not_replace_an_unowned_target(tmp_path: Path, directory: bool) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(2))
    allowance = read_allowance.ReadAllowance(tmp_path, (selected,), clock=lambda: 0.0)
    if directory:
        allowance.path.mkdir()
    else:
        allowance.path.write_text("{}", encoding="utf-8")
    key = (selected.account, selected.repo, 1)
    reason = "regular storage path" if directory else "unowned rebuild cursor"
    with pytest.raises(ValueError, match=reason):
        allowance.select_rebuild([key], limit=1)
    with pytest.raises(ValueError, match=reason):
        allowance.checkpoint_rebuild(key, checkpoint=lambda: None)
    if directory:
        assert allowance.path.is_dir()
    else:
        assert allowance.path.read_text(encoding="utf-8") == "{}"


def test_single_read_budget_alternates_between_watch_and_cold_work(tmp_path: Path) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(2))
    owner = read_allowance.ReadAllowance(tmp_path, (selected,), clock=lambda: 0.0)
    turns = [owner.rebuild_budget(1, 3, protect_watch=True) for _ in range(4)]
    assert turns in ([1, 0, 1, 0], [0, 1, 0, 1])
    assert [owner.periodic_reservation(1, 1, has_hint=True) for _ in range(4)] == [0, 1, 0, 1]


def test_stalled_rebuild_attempt_rotates_without_committing_the_cursor(tmp_path: Path) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(1))
    owner = read_allowance.ReadAllowance(tmp_path, (selected,), clock=lambda: 0.0)
    keys = [(selected.account, selected.repo, n) for n in (1, 2)]
    assert owner.select_rebuild(keys, limit=1) == keys[:1]
    assert owner.select_rebuild(keys, limit=1) == keys[1:]
    assert not owner.path.exists()
    owner.checkpoint_rebuild(keys[1], checkpoint=lambda: None)
    assert owner.select_rebuild(keys, limit=1) == keys[:1]


@pytest.mark.parametrize("invalid_frame", [False, True])
def test_preview_failure_cannot_stop_inventory_or_spend_the_cycle_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_frame: bool,
) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(1))
    owner = read_allowance.ReadAllowance(tmp_path, (selected,), clock=lambda: 100.0)

    def preview(argv: list[str], *, timeout: float, **_kwargs: object) -> None:
        assert 0 < timeout < 2
        if invalid_frame:
            raise RuntimeError("invalid native completion frame")
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    bound, denial = owner.authorize(selected, "inventory", checkpoint=lambda: None, expires_at=102)
    assert bound is None and denial == read_allowance.Deferral("accounting_unavailable")


def test_ambiguous_decision_cannot_allow_preview_or_install_scalar_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(1))
    owner = read_allowance.ReadAllowance(tmp_path, (selected,), clock=lambda: 100.0)
    protocol = json.dumps(read_allowance.PROTOCOL)
    allow = (
        f'{{"protocol": {protocol}, "allowed": false, "allowed": true, '
        '"reason": "", "retry_at": null}'
    )
    refuse = (
        f'{{"protocol": {protocol}, "allowed": true, "allowed": false, '
        '"reason": "allowance_burst", "retry_at": 200}'
    )

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, allow, "")

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    bound, denial = owner.authorize(selected, "inventory", checkpoint=lambda: None)
    assert bound is None and denial == read_allowance.Deferral("accounting_unavailable")
    with pytest.raises(ValueError, match="duplicate JSON member") as error:
        watch_provider.fetch_snapshot(
            selected.repo, 1, sys.executable, read_admission=True,
            runner=lambda argv: subprocess.CompletedProcess(argv, 3, refuse, ""),
        )
    assert not isinstance(error.value, read_allowance.NativeAdmissionDeferred)


@pytest.mark.parametrize(("recovery", "waiters"), [(0, 2), (3, 1), (4, 0)])
def test_paced_waiters_use_only_their_post_recovery_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any, recovery: int, waiters: int,
) -> None:
    store, _, _, _, control = setup(tmp_path, monkeypatch, native)
    control["numbers"] = []
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(2))
    owner = watch_observer.ReplayObserver(
        store, bindings=(selected,), native_read_concurrency=1, native_read_burst_limit=4,
    )
    targets = [
        ObservationTarget(selected.account, selected.repo, number, frozenset())
        for number in range(1, 21)
    ]
    monkeypatch.setattr(store, "observation_targets", lambda **_kwargs: targets)
    monkeypatch.setattr(watch_observer, "qualify_native", lambda *_a, **_kw: None)
    phases: list[int] = []

    def publish(*_args: object, **_kwargs: object) -> tuple[int, set[object], None]:
        phases.append(0)
        return recovery, set(), None

    def consume(selected_targets: list[ObservationTarget], **_kwargs: object) -> dict[str, Any]:
        if selected_targets:
            phases.extend(target.number for target in selected_targets)
        return {
            "status": "observed", "observed": len(selected_targets),
            "unavailable": 0, "unbound": 0,
        }

    def allow(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = {
            "protocol": read_allowance.PROTOCOL, "allowed": True, "reason": "", "retry_at": None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(population_inventory_observer, "publish_or_drain_inventory", publish)
    monkeypatch.setattr(owner, "_consume", consume)
    monkeypatch.setattr(read_allowance, "run_observation_command", allow)
    owner.cycle(expires_at=int(store.clock()) + 60)
    assert phases == list(range(waiters + 1))


@pytest.mark.parametrize("extra_unresolved_attempt", [False, True])
def test_native_deferral_settles_only_a_proven_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
    extra_unresolved_attempt: bool,
) -> None:
    store, _, _, _, _ = setup(tmp_path, monkeypatch, native)
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(2))
    owner = watch_observer.ReplayObserver(store, bindings=(selected,), native_read_concurrency=1)
    identity = selected.repository_identity
    assert identity is not None
    expiry = int(store.clock()) + 60
    refusal = {
        "protocol": read_allowance.PROTOCOL, "allowed": False,
        "reason": "allowance_burst", "retry_at": expiry,
    }

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = dict(refusal, allowed=True, reason="", retry_at=None)
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    def native_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert "--read-admission" in argv
        value = envelope(native[0], (1,), missing=1)
        value.update(
            quota=None, validated_primary_points=0, stop_reason="local-admission-deferred",
            query_attempts=2 if extra_unresolved_attempt else 1, read_deferral=refusal,
        )
        value["results"][0]["reason"] = "local-admission-deferred"
        return subprocess.CompletedProcess(argv, 0, json.dumps(value), "")

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    monkeypatch.setattr(repository_native, "run_command", native_run)
    key = (identity.key, identity.repo, 1)
    result = owner._consume(
        [ObservationTarget(*key, frozenset())], cache_keys={key}, member_keys={key},
        expires_at=expiry, checkpoint=None, deferred_keys=set(),
    )
    assert BatchAdmission(store).allowed_with_stale_check(
        scope(identity), query=False, expires_at=expiry, checkpoint=None,
    )[0] is not extra_unresolved_attempt
    if extra_unresolved_attempt:
        assert result["unavailable"] == 1
        assert owner._allowance.deferrals() == []
    else:
        assert result["deferred_keys"] == {key}
        assert owner._allowance.deferrals()[0]["retry_at"] == expiry


def test_compact_inventory_only_settles_if_all_earlier_pages_are_validated(tmp_path: Path) -> None:
    selected = replace(binding(tmp_path), read_allowance=read_allowance.ReadAllowanceConfig(2))
    payload = {
        "schema": "agent-worktrees.pr-inventory-query", "version": 1, "profile": "compact-v1",
        "provider": "github", "api_base": "https://api.github.com",
        "endpoint": "https://api.github.com/graphql", "repo": selected.repo,
        "outcome": "partial", "numbers": [1], "pages": 1, "error": "local-admission-deferred",
        "total_count": 2, "max_pages": 4, "max_pulls": 200, "page_size": 50,
        "quota": {"cost": 1, "remaining": 99, "reset_at": "2099-01-01T00:00:00Z"},
        "backoff": None, "credential_acquisitions": 2, "query_attempts": 2,
        "validated_primary_points": 1,
        "read_deferral": {
            "protocol": read_allowance.PROTOCOL, "allowed": False,
            "reason": "allowance_burst", "retry_at": 2000000000,
        },
    }
    inventory, _, resolved = inventory_query_native.decode(json.dumps(payload), selected)
    assert resolved and inventory["outcome"] == "partial" and inventory["numbers"] == [1]
    with pytest.raises(ValueError, match="lacks settled query evidence"):
        inventory_query_native.decode(json.dumps(dict(payload, query_attempts=3)), selected)


def test_passive_coverage_uses_the_committed_inventory_binding_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: Any,
) -> None:
    store, _, _, _, _ = setup(tmp_path, monkeypatch, native)
    selected = binding(tmp_path)
    assert selected.credential_command is not None
    config = read_allowance.ReadAllowanceConfig(2)
    bindings = []
    now = int(store.clock())
    for index in (1, 2):
        identity = RepositoryIdentity(
            "test", "gitea", "https://forge.invalid", "reader", f"fixture/repo-{index}",
        )
        bindings.append(replace(
            selected, account=identity.key, repo=identity.repo, repository_identity=identity,
            snapshot_batch=None, read_allowance=config,
            credential_command=(*selected.credential_command, str(index)),
        ))
    owner = watch_observer.ReplayObserver(
        store, bindings=tuple(bindings), native_read_concurrency=1,
    )
    assert isinstance(owner.repositories, RepositoryProjection)
    owner.passive_view = PassiveRepositoryView(
        owner.repositories, interval=300, batch_keys=frozenset(),
    )
    monkeypatch.setattr(watch_observer, "qualify_native", lambda *_a, **_kw: None)

    def preview(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        denial = {
            "protocol": read_allowance.PROTOCOL, "allowed": False, "reason": "allowance_burst",
            "retry_at": now + 60 * int(argv[1]) + 0.1,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(denial), "")

    monkeypatch.setattr(read_allowance, "run_observation_command", preview)
    result = owner.cycle(expires_at=now + 30)
    assert result["unavailable"] == 2
    assert {
        row["repository_key"]: row["retry_at"] for row in result["read_deferrals"]
    } == {binding.account: now + 60 * index + 0.1 for index, binding in enumerate(bindings, 1)}
    coverage = owner.passive_view.coverage(expires_at=now + 30, checkpoint=None)
    assert [(row["limiting_reason"], row["next_eligible_at"]) for row in coverage] == [
        ("local_admission", now + 61), ("local_admission", now + 121),
    ]
