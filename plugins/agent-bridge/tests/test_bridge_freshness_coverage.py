from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from test_bridge_fleet_inventory import report
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary

from agent_bridge.bridge_fleet_inventory import fleet_inventory
from agent_bridge.bridge_inventory import BridgeSelectionError, inventory, select_bridge
from agent_bridge.bridge_observations import cached_local_worktrees
from agent_bridge.remote_errors import RemoteBridgeError
from agent_bridge.routes import worktree_refresh as refresh


def test_source_budget_and_in_flight_are_independent_of_completeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(refresh, "utc_now", lambda: datetime.fromtimestamp(now, timezone.utc).isoformat())
    owner = refresh.WorktreeRefreshOwner()
    owner.bind(("fixture",), ["short", "long"], available=True)
    for source in ("short", "long"):
        assert owner.admit_source(source, epoch=owner.epoch)
        owner.complete_source(source, epoch=owner.epoch, timed_out=False, native_success=True)
    owner.published(owner.epoch, {"short": None, "long": None}, valid_until={"long": 190.0})

    now += 31.0
    initial = owner.metadata()
    assert initial["completeness"] == "complete" and initial["freshness"] == "stale"
    assert initial["last_refresh"]["explicit_refresh_wait_limit_seconds"] == 10.0
    short, long = initial["sources"]["short"], initial["sources"]["long"]
    assert (short["state"], short["health"], short["in_flight"]) == ("exceeded", "healthy", False)
    assert (long["state"], long["budget_s"]) == ("within_budget", 90.0)

    assert owner.admit_source("short", epoch=owner.epoch)
    checking = owner.metadata()["sources"]
    assert checking["short"]["state"] == "refreshing_exceeded"
    assert checking["short"]["in_flight"] and not checking["long"]["in_flight"]
    assert checking["short"]["last_attempt_at"] != short["last_attempt_at"]
    assert owner.admit_source("short", epoch=owner.epoch)
    owner.complete_source("short", epoch=owner.epoch, timed_out=False, native_success=True)
    assert owner.metadata()["sources"]["short"]["in_flight"]
    owner.complete_source("short", epoch=owner.epoch, timed_out=True, native_success=False)
    owner.published(owner.epoch, {"short": "source-read-failed"})
    after = owner.metadata()["sources"]["short"]
    assert (after["state"], after["health"], after["in_flight"]) == ("exceeded", "degraded", False)
    assert after["last_success_at"] == short["last_success_at"]


@pytest.mark.asyncio
async def test_advisory_alias_cannot_degrade_a_local_authority_then_it_expires(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_observations, inventory_freshness, target_inventory

    now = 510.0
    clock = SimpleNamespace(monotonic=lambda: now)
    for module in (bridge_observations, inventory_freshness, refresh, target_inventory):
        monkeypatch.setattr(module, "time", clock)
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    authority = resolver.agents["example"]
    authority.worktree_discovery, authority.host, authority.provider = True, None, None
    resolver.agents["redundant"] = SimpleNamespace(
        **{**vars(authority), "host": "local-loopback"},
    )
    resolver._is_local_loopback_agent = lambda config: config.host == "local-loopback"
    resolver.inventory_sources = {
        "inventory:alias": SimpleNamespace(**{**vars(authority), "host": "other-host"}),
    }
    cache = state.worktree_discovery_cache
    owner = cache._refresh
    owner.bind(("three sources",), ["example", "inventory:alias", "redundant"], available=True)
    cache._cache = {"example": [bound.entry], "inventory:alias": [bound.entry]}
    assert owner.admit_source("redundant", epoch=owner.epoch)
    owner.complete_source("redundant", epoch=owner.epoch, timed_out=True, native_success=False)
    owner.published(owner.epoch, {
        "example": None, "inventory:alias": "source-read-failed", "redundant": "source-read-failed",
    })

    discovery = cached_local_worktrees(bound.request, warm=False)["discovery"]
    assert discovery["sources"]["example"]["authoritative"] is True
    assert discovery["sources"]["inventory:alias"]["authoritative"] is False
    assert discovery["sources"]["inventory:alias"]["health"] == "degraded"
    redundant = discovery["sources"]["redundant"]
    assert redundant["authoritative"] is False and redundant["legacy_counted"] is False
    assert redundant["last_attempt_at"] and redundant["health"] == "degraded"
    assert discovery["diagnostic"] is None
    assert discovery["legacy_diagnostic"] == "local_cache_incomplete"
    assert discovery["complete_strict"] is False
    assert discovery["completeness"] == "complete" and discovery["freshness"] == "fresh"
    peer = await inventory(bound.request, local_only=True)
    assert peer["complete_authoritative"] is True
    assert peer["complete"] is False
    with pytest.raises(BridgeSelectionError) as old_consumer_miss:
        select_bridge({k: peer[k] for k in ("bridges", "sources", "complete")}, "missing")
    assert old_consumer_miss.value.status == 503

    async def remote(_host: str) -> dict[str, Any]:
        return peer

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    assert (await fleet_inventory(request, ["host"], coverage=True))["complete"]
    assert not (await fleet_inventory(request, ["host"]))["complete"]

    now += 31.0
    expired = cached_local_worktrees(bound.request, warm=False)["discovery"]
    assert expired["completeness"] == "complete"
    assert expired["diagnostic"] == "local_cache_stale"
    assert expired["legacy_diagnostic"] == "local_cache_incomplete"


@pytest.mark.asyncio
async def test_registered_inventory_only_sources_do_not_gate_negotiated_coverage(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    authority = resolver.agents["example"]
    authority.worktree_discovery, authority.host, authority.provider = True, None, None
    cached_source = "inventory:local-checkout"
    missing_source = "inventory:not-published"
    resolver.inventory_sources = {
        cached_source: SimpleNamespace(**{**vars(authority), "project": "local-checkout"}),
        missing_source: SimpleNamespace(**{**vars(authority), "project": "not-published"}),
    }
    cache = state.worktree_discovery_cache
    owner = cache._refresh
    owner.bind(("registered sources",), ["example", cached_source, missing_source], available=True)
    cache._cache = {
        "example": [bound.entry],
        cached_source: [replace(
            bound.entry, id="cached-advisory", path=bound.entry.path + "-local",
            last_session_id="native-advisory", session_count=1, session_lock_live=False,
        )],
    }
    owner.published(owner.epoch, {
        "example": None, cached_source: None, missing_source: "source-degraded",
    })
    warmed: list[set[str]] = []
    monkeypatch.setattr(cache, "warm_local_if_stale", warmed.append)

    peer = await inventory(bound.request, local_only=True)
    assert "cached-advisory" in {row["worktree_id"] for row in peer["bridges"]}
    evidence = peer["sources"]["worktrees"]
    assert evidence["diagnostic"] is None
    assert evidence["sources"][missing_source]["authoritative"] is False
    assert evidence["sources"][missing_source]["legacy_counted"] is True
    assert peer["complete_authoritative"] is True
    assert peer["complete_strict"] is False
    assert warmed == [{"example", cached_source, missing_source}]
    with pytest.raises(BridgeSelectionError) as refused:
        select_bridge(peer, "not-observed")
    assert refused.value.status == 503

    async def remote(_host: str) -> dict[str, Any]:
        return peer

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    assert (await fleet_inventory(request, ["host"], coverage=True))["complete"]
    assert not (await fleet_inventory(request, ["host"]))["complete"]


@pytest.mark.parametrize("old_result", [
    refresh.ObservedRows(["old"], 90.0),
    refresh.DiscoveryReadError("source-read-failed"),
])
def test_equal_clock_ticks_do_not_overwrite_newer_worktree_evidence(
    monkeypatch: pytest.MonkeyPatch,
    old_result: list[str] | BaseException,
) -> None:
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: 100.0))
    owner = refresh.WorktreeRefreshOwner()
    owner.bind(("fixture",), ["local"], available=True)
    buffered = {"local": owner.next_read_order()}
    current = {"local": owner.next_read_order()}
    latest = owner.update_results(
        owner.epoch, {}, ["local"], [refresh.ObservedRows(["new"], 99.0)], read_order=current,
    )
    after = owner.update_results(owner.epoch, latest, ["local"], [old_result], read_order=buffered)
    assert after["local"] == ["new"]
    assert owner.metadata()["sources"]["local"]["age_seconds"] == 1.0
    assert owner.metadata()["sources"]["local"]["health"] == "healthy"


def fresh_report(host: str) -> dict[str, Any]:
    fresh = {
        "state": "within_budget", "health": "healthy",
        "age_seconds": 0.1, "budget_s": 15.0, "in_flight": False,
    }
    return {
        **report(host),
        "source_freshness_version": 1,
        "complete_authoritative": True,
        "sources": {
            **{name: dict(fresh) for name in (
                "managed", "session_host", "standalone_session_host", "extension",
            )},
            "worktrees": {"completeness": "complete", "freshness": "fresh", "sources": {
                "a": {**fresh, "authoritative": True, "budget_s": 30.0},
            }},
        },
    }


@pytest.mark.asyncio
async def test_fleet_separates_unreachable_and_legacy_but_preserves_strict_absence() -> None:
    absent: set[str] = set()

    async def remote(host: str) -> dict[str, Any]:
        if host in absent:
            raise RemoteBridgeError(503, "carrier_unavailable", "unreachable")
        if host == "legacy":
            raise RemoteBridgeError(501, "unsupported_operation", "older carrier")
        if host == "answered-error":
            raise RemoteBridgeError(502, "remote_bridge_error", "malformed inventory")
        return fresh_report(host)

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    await fleet_inventory(request, ["recoverable"], coverage=True)
    absent.update(("recoverable", "never-seen"))
    hosts = ["ready", "recoverable", "never-seen"]

    result = await fleet_inventory(request, hosts, coverage=True)
    assert result["complete"] is True and result["complete_strict"] is False
    assert set(result["sources"]["hosts"]) == {"ready"}
    assert [row["route"]["host"] for row in result["bridges"]] == ["ready"]
    assert result["unreachable_hosts"]["recoverable"]["last_seen"] is not None
    assert result["unreachable_hosts"]["never-seen"] == {
        "reason": "carrier_unavailable", "last_seen": None,
    }
    assert result["fleet_summary"]["complete_count"] == 1
    with pytest.raises(BridgeSelectionError) as miss:
        select_bridge(result, "no-such-session")
    assert miss.value.status == 503

    mixed = await fleet_inventory(request, [*hosts, "legacy", "answered-error"], coverage=True)
    assert mixed["complete"] is False
    assert set(mixed["sources"]["hosts"]) == {"ready", "legacy", "answered-error"}
    assert set(mixed["unreachable_hosts"]) == set(hosts) - {"ready"}
    assert mixed["sources"]["hosts"]["legacy"]["freshness_coverage"] == "unconfirmed"
    strict = await fleet_inventory(request, hosts)
    assert strict["complete"] is False and "recoverable" in strict["sources"]["hosts"]

    offline = await fleet_inventory(request, ["never-seen", "recoverable"], coverage=True)
    assert offline["complete"] is False and offline["sources"]["hosts"] == {}
    assert offline["fleet_summary"]["reachable_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("sample_offset", [0.0, 8.0])
async def test_fleet_age_at_return_can_expire_one_source_without_expiring_another(
    monkeypatch: pytest.MonkeyPatch, sample_offset: float,
) -> None:
    from agent_bridge import bridge_fleet_coverage, bridge_fleet_inventory

    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(bridge_fleet_coverage, "time", clock)
    monkeypatch.setattr(bridge_fleet_inventory, "time", clock)

    async def remote(host: str) -> dict[str, Any]:
        nonlocal now
        read = fresh_report(host)
        read["freshness_sample_offset_s"] = sample_offset
        now += 16.0
        return read

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    result = await fleet_inventory(request, ["slow"], coverage=True)
    host = result["sources"]["hosts"]["slow"]
    assert host["sources"]["extension"]["state"] == (
        "within_budget" if sample_offset else "exceeded"
    )
    assert host["sources"]["worktrees"]["sources"]["a"]["state"] == "within_budget"
    assert result["complete"] is bool(sample_offset)
    assert result["complete_strict"] is bool(sample_offset)
    assert not result["unreachable_hosts"]
    if not sample_offset:
        with pytest.raises(BridgeSelectionError) as miss:
            select_bridge(result, "no-such-session")
        assert miss.value.status == 503


@pytest.mark.asyncio
async def test_cold_local_read_samples_worktree_and_live_evidence_at_the_same_instant(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import (
        bridge_fleet_coverage, bridge_fleet_inventory, bridge_observations,
        inventory_freshness, target_inventory,
    )

    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    for module in (
        bridge_fleet_coverage, bridge_fleet_inventory, bridge_observations,
        inventory_freshness, refresh, target_inventory,
    ):
        monkeypatch.setattr(module, "time", clock)
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine, ssh_environments=[])
    config = resolver.agents["example"]
    config.worktree_discovery, config.host, config.provider = True, None, None
    cache = state.worktree_discovery_cache
    cache._refresh.bind(("cold",), ["example"], available=True)
    cache._cache = {}

    async def warm() -> None:
        nonlocal now
        now += 10.0
        cache._refresh.published(cache._refresh.epoch, {"example": None})

    monkeypatch.setattr(cache, "warm_local_if_stale", lambda _sources: asyncio.create_task(warm()))
    result = await fleet_inventory(bound.request, [bound.entry.machine], coverage=True)
    host = result["sources"]["hosts"][bound.entry.machine]
    assert host["freshness_sample_offset_s"] == 10.0
    assert host["sources"]["extension"]["age_seconds"] == 10.0
    assert host["sources"]["worktrees"]["sources"]["example"]["age_seconds"] == 0.0
    worktrees = host["sources"]["worktrees"]
    assert worktrees["wait_limit_seconds"] == 5.0
    assert worktrees["last_refresh"]["explicit_refresh_wait_limit_seconds"] == 10.0
    assert result["complete"] and result["complete_strict"]


@pytest.mark.asyncio
async def test_advisory_expiry_preserves_reachable_coverage_but_not_strict_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_fleet_coverage, bridge_fleet_inventory

    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(bridge_fleet_coverage, "time", clock)
    monkeypatch.setattr(bridge_fleet_inventory, "time", clock)

    async def remote(host: str) -> dict[str, Any]:
        nonlocal now
        read = fresh_report(host)
        sources = read["sources"]["worktrees"]["sources"]
        sources["advisory"] = {**sources["a"], "authoritative": False, "budget_s": 1.0}
        now += 2.0
        return read

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    result = await fleet_inventory(request, ["host"], coverage=True)
    assert result["complete"] and not result["complete_strict"]
    with pytest.raises(BridgeSelectionError) as miss:
        select_bridge(result, "no-such-session")
    assert miss.value.status == 503
    assert not (await fleet_inventory(request, ["host"]))["complete"]


@pytest.mark.asyncio
async def test_late_joiner_keeps_the_shared_host_observation_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable

    from agent_bridge import inventory_freshness
    from agent_bridge.session_host import registered_inventory

    now = 100.0
    monkeypatch.setattr(inventory_freshness, "time", SimpleNamespace(monotonic=lambda: now))
    callbacks: list[Callable[[], None]] = []
    monkeypatch.setattr(registered_inventory, "threading", SimpleNamespace(
        Thread=lambda *, target, **_kwargs: SimpleNamespace(start=lambda: callbacks.append(target)),
    ))
    monkeypatch.setattr(registered_inventory, "registered_hosts", lambda: (
        [], {"availability": "available"},
    ))
    state = SimpleNamespace()
    tasks = [asyncio.create_task(registered_inventory.observe_registered_hosts(state))]
    try:
        await asyncio.sleep(0)
        now += 31.0
        tasks.append(asyncio.create_task(registered_inventory.observe_registered_hosts(state)))
        await asyncio.sleep(0)
        (publish,) = callbacks
        publish()
        joined = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    reports = [
        timing.report(evidence, sampled_at=now)
        for _, evidence, timing in joined
    ]
    assert reports[0] == reports[1]
    assert reports[1]["age_seconds"] == 31.0
    assert reports[1]["state"] == "exceeded"


@pytest.mark.asyncio
async def test_answered_reprobe_clears_the_previous_unreachable_cooldown() -> None:
    offline = True
    reads = []

    async def remote(host: str) -> dict[str, Any]:
        reads.append(host)
        if host == "reprobed":
            if offline:
                raise RemoteBridgeError(503, "carrier_unavailable", "unreachable")
            raise RemoteBridgeError(502, "remote_bridge_error", "malformed inventory")
        return fresh_report(host)

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        resolver=SimpleNamespace(_local_machine=None),
        remote_operations=SimpleNamespace(bridge_inventory=remote),
    )))
    fleet = ["ready", "reprobed"]
    first = await fleet_inventory(request, fleet, coverage=True)
    assert first["complete"] and "reprobed" in first["unreachable_hosts"]
    offline = False
    await fleet_inventory(request, ["reprobed"], coverage=True)
    again = await fleet_inventory(request, fleet, coverage=True)
    assert reads.count("reprobed") == 3
    assert not again["complete"] and not again["unreachable_hosts"]
    assert again["sources"]["hosts"]["reprobed"]["reason"] == "remote_bridge_error"


@pytest.mark.asyncio
async def test_cached_redundant_loopback_alias_does_not_poison_local_strict_completeness(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_observations, inventory_freshness, target_inventory

    now = 510.0
    clock = SimpleNamespace(monotonic=lambda: now)
    for module in (bridge_observations, inventory_freshness, refresh, target_inventory):
        monkeypatch.setattr(module, "time", clock)
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    authority = resolver.agents["example"]
    authority.worktree_discovery, authority.host, authority.provider = True, None, None
    resolver.agents["redundant-loopback"] = SimpleNamespace(
        **{**vars(authority), "host": "local-loopback"},
    )
    resolver._is_local_loopback_agent = lambda config: config.host == "local-loopback"
    resolver.inventory_sources = {}
    cache = state.worktree_discovery_cache
    owner = cache._refresh
    owner.bind(("two sources",), ["example", "redundant-loopback"], available=True)
    # A prior fleet crawl populated cached rows for the redundant loopback alias,
    # and later only the authoritative local source was refreshed.
    cache._cache = {"example": [bound.entry], "redundant-loopback": [bound.entry]}
    owner.published(owner.epoch, {"example": None, "redundant-loopback": None})
    now += 120.0
    owner.published(owner.epoch, {"example": None, "redundant-loopback": "source-stale"})

    local = cached_local_worktrees(bound.request, warm=False)
    assert "redundant-loopback" not in local["groups"]
    discovery = local["discovery"]
    assert discovery["sources"]["example"]["authoritative"] is True
    redundant = discovery["sources"]["redundant-loopback"]
    assert redundant["authoritative"] is False and redundant["legacy_counted"] is False
    assert discovery["completeness"] == "complete" and discovery["freshness"] == "fresh"
    assert discovery["complete_strict"] is True

    peer = await inventory(bound.request, local_only=True)
    assert peer["complete_authoritative"] is True
    assert peer["complete"] is True
    assert peer["complete_strict"] is True
    with pytest.raises(BridgeSelectionError) as miss:
        select_bridge(peer, "missing")
    assert miss.value.status == 404
    assert miss.value.reason == "bridge_not_found"
