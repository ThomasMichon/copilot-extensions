from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from test_bridge_fleet_inventory import report
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary

from agent_bridge.bridge_fleet_inventory import fleet_inventory
from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge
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
    assert initial["last_refresh"]["wait_limit_seconds"] != initial["sources"]["short"]["budget_s"]
    short, long = initial["sources"]["short"], initial["sources"]["long"]
    assert (short["state"], short["health"], short["in_flight"]) == ("exceeded", "healthy", False)
    assert (long["state"], long["budget_s"]) == ("within_budget", 90.0)

    assert owner.admit_source("short", epoch=owner.epoch)
    checking = owner.metadata()["sources"]
    assert checking["short"]["state"] == "refreshing_exceeded"
    assert checking["short"]["in_flight"] and not checking["long"]["in_flight"]
    assert checking["short"]["last_attempt_at"] != short["last_attempt_at"]
    owner.complete_source("short", epoch=owner.epoch, timed_out=True, native_success=False)
    owner.published(owner.epoch, {"short": "source-read-failed"})
    after = owner.metadata()["sources"]["short"]
    assert (after["state"], after["health"], after["in_flight"]) == ("exceeded", "degraded", False)
    assert after["last_success_at"] == short["last_success_at"]


def test_advisory_alias_cannot_degrade_a_local_authority_then_it_expires(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 510.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: now))
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    authority = resolver.agents["example"]
    authority.worktree_discovery, authority.host, authority.provider = True, None, None
    resolver.inventory_sources = {
        "inventory:alias": SimpleNamespace(**{**vars(authority), "host": "other-host"}),
    }
    cache = state.worktree_discovery_cache
    owner = cache._refresh
    owner.bind(("two sources",), ["example", "inventory:alias"], available=True)
    cache._cache = {"example": [bound.entry], "inventory:alias": [bound.entry]}
    owner.published(owner.epoch, {"example": None, "inventory:alias": "source-read-failed"})

    discovery = cached_local_worktrees(bound.request, warm=False)["discovery"]
    assert discovery["sources"]["example"]["authoritative"] is True
    assert discovery["sources"]["inventory:alias"]["authoritative"] is False
    assert discovery["sources"]["inventory:alias"]["health"] == "degraded"
    assert discovery["diagnostic"] is None
    assert discovery["legacy_diagnostic"] == "local_cache_incomplete"
    assert discovery["complete_strict"] is False
    assert discovery["completeness"] == "complete" and discovery["freshness"] == "fresh"

    now += 31.0
    expired = cached_local_worktrees(bound.request, warm=False)["discovery"]
    assert expired["completeness"] == "complete"
    assert expired["diagnostic"] == "local_cache_stale"
    assert expired["legacy_diagnostic"] == "local_cache_incomplete"


def fresh_report(host: str) -> dict[str, Any]:
    fresh = {
        "state": "within_budget", "health": "healthy",
        "age_seconds": 0.1, "budget_s": 15.0, "in_flight": False,
    }
    return {
        **report(host),
        "source_freshness_version": 1,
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

    mixed = await fleet_inventory(request, [*hosts, "legacy"], coverage=True)
    assert mixed["complete"] is False
    assert "legacy" in mixed["sources"]["hosts"] and "legacy" not in mixed["unreachable_hosts"]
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
    assert not result["unreachable_hosts"]
