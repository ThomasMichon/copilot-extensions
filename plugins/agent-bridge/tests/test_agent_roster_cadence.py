"""Tests for the demand-aware roster sweep cadence (``agent_roster_cadence``).

The background roster loop ticks at the active interval. Namespace sweeps
(one ``namespace-list`` reader per namespace) back off to the idle interval
once no reader has asked for the roster for ``idle_after`` seconds, and
discovery is reconciled on its own age bound rather than forced on every
tick. The published freshness deadline keeps its active-cadence derivation.
"""

from __future__ import annotations

import time
from collections.abc import Sequence

import pytest

from agent_bridge.agent_registry import NamespaceAgentInfo
from agent_bridge.agent_registry_cache import AgentRosterCache
from agent_bridge.agent_registry_discovery import DiscoveryResult
from agent_bridge.agent_registry_namespace import NamespaceResolver
from agent_bridge.agent_registry_resolver import AgentResolver
from agent_bridge.transport import PluginRef, SpawnTarget


class _CountingNamespace(NamespaceResolver):
    def __init__(self) -> None:
        self.list_calls = 0

    @property
    def prefix(self) -> str:
        return "ns"

    async def resolve(
        self,
        name: str,
        *,
        extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:  # pragma: no cover - unused
        raise NotImplementedError

    async def list(self) -> list[NamespaceAgentInfo]:
        self.list_calls += 1
        return [
            NamespaceAgentInfo(name="a", display_name="a", description="", state="available"),
        ]


class _Harness:
    def __init__(
        self, *, idle_refresh_interval: float | None, refresh_interval: float = 60.0,
    ) -> None:
        self.resolver = AgentResolver({}, {})
        self.namespace = _CountingNamespace()
        self.resolver.register_namespace_resolver(self.namespace)
        self.discovery_calls = 0

        def scan(*, force: bool = False) -> DiscoveryResult:
            self.discovery_calls += 1
            return DiscoveryResult(ok=True)

        setattr(self.resolver, "_scan_provider_report", scan)
        self.cache = AgentRosterCache(
            self.resolver, refresh_interval=refresh_interval,
            idle_refresh_interval=idle_refresh_interval,
        )

    async def tick(self) -> None:
        await self.cache._refresh_cycle()

    def age_sweep(self, seconds: float) -> None:
        last = self.cache._last_sweep_at
        started = self.cache._last_sweep_started_at
        assert last is not None and started is not None
        self.cache._last_sweep_at = last - seconds
        self.cache._last_sweep_started_at = started - seconds

    def age_discovery(self, seconds: float) -> None:
        ok_at = self.cache._discovery_ok_at
        assert ok_at is not None
        self.cache._discovery_ok_at = ok_at - seconds

    def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass for every recorded timestamp."""
        self.age_sweep(seconds)
        self.age_discovery(seconds)
        demand = self.cache._last_demand_at
        if demand is not None:
            self.cache._last_demand_at = demand - seconds


def test_defaults_keep_the_active_freshness_and_watchdog_bounds() -> None:
    cache = AgentRosterCache(AgentResolver({}, {}), idle_refresh_interval=300.0)
    assert cache._refresh_interval == 60.0
    assert cache._idle_refresh_interval == 300.0
    # The deadline is never widened by the idle cadence.
    assert cache._freshness_deadline == 180.0
    # Hang detection keeps its historical bound despite the longer cadence.
    assert cache._watchdog_timeout == 60.0


@pytest.mark.parametrize("idle", [None, 30.0, 60.0])
def test_idle_interval_not_longer_than_active_disables_backoff(idle: float | None) -> None:
    cache = AgentRosterCache(AgentResolver({}, {}), idle_refresh_interval=idle)
    assert cache._idle_refresh_interval is None
    assert cache._sweep_interval(time.monotonic()) == 60.0


@pytest.mark.asyncio
async def test_only_the_first_tick_forces_discovery() -> None:
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    assert (h.discovery_calls, h.namespace.list_calls) == (1, 1)
    # A routine tick one active interval later sweeps (startup counts as
    # demand-free, but the idle backoff only starts after ``idle_after``)
    # without rescanning discovery.
    h.cache._last_demand_at = time.monotonic()
    h.age_sweep(60.0)
    h.age_discovery(30.0)
    await h.tick()
    assert (h.discovery_calls, h.namespace.list_calls) == (1, 2)


@pytest.mark.asyncio
async def test_discovery_reconciles_before_crossing_the_freshness_deadline() -> None:
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    assert h.cache._discovery_reconcile_age == 90.0
    h.age_discovery(89.0)
    await h.tick()
    assert h.discovery_calls == 1
    h.age_discovery(2.0)
    await h.tick()
    assert h.discovery_calls == 2
    ok_at = h.cache._discovery_ok_at
    assert ok_at is not None
    assert time.monotonic() - ok_at < h.cache._freshness_deadline
    # No sweep was due, so no namespace readers ran.
    assert h.namespace.list_calls == 1


@pytest.mark.asyncio
async def test_sweeps_back_off_without_demand_and_resume_on_demand() -> None:
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    h.cache._last_demand_at = None
    h.age_sweep(60.0)
    await h.tick()
    assert h.namespace.list_calls == 1, "idle cadence must skip the active-interval sweep"

    h.cache.note_demand()
    await h.tick()
    assert h.namespace.list_calls == 2, "a reader restores the active cadence"

    h.cache._last_demand_at = time.monotonic() - 301.0
    h.age_sweep(240.0)
    await h.tick()
    assert h.namespace.list_calls == 2
    h.age_sweep(60.0)
    await h.tick()
    assert h.namespace.list_calls == 3, "an idle sweep still runs every idle interval"


@pytest.mark.asyncio
async def test_disabled_backoff_sweeps_every_active_interval() -> None:
    h = _Harness(idle_refresh_interval=None)
    await h.tick()
    h.cache._last_demand_at = None
    h.age_sweep(60.0)
    await h.tick()
    assert h.namespace.list_calls == 2


@pytest.mark.asyncio
async def test_snapshot_reader_records_demand() -> None:
    h = _Harness(idle_refresh_interval=300.0)
    assert h.cache._last_demand_at is None
    await h.cache.get_snapshot()
    last = h.cache._last_demand_at
    assert last is not None
    assert time.monotonic() - last < 5.0


@pytest.mark.asyncio
@pytest.mark.parametrize("sweep_seconds", [0.0, 5.0, 25.0])
async def test_discovery_skips_alternate_ticks_despite_sweep_duration(
    sweep_seconds: float,
) -> None:
    # Ticks are one loop sleep plus the previous tick's work apart; a
    # nonzero sweep must not push every tick past the reconcile bound.
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    ages: list[float] = []
    for _ in range(10):
        h.cache.note_demand()
        h.advance(60.0 + sweep_seconds)
        ok_at = h.cache._discovery_ok_at
        assert ok_at is not None
        ages.append(time.monotonic() - ok_at)
        await h.tick()
    assert h.namespace.list_calls == 11
    assert h.discovery_calls == 1 + 5
    assert max(ages) < h.cache._freshness_deadline


@pytest.mark.asyncio
async def test_slow_sweeps_reconcile_discovery_every_tick_within_the_deadline() -> None:
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    for _ in range(4):
        h.cache.note_demand()
        h.advance(60.0 + 40.0)
        await h.tick()
    assert h.discovery_calls == 1 + 4


@pytest.mark.asyncio
async def test_unserviced_demand_keeps_active_cadence_past_idle_after() -> None:
    # A tick interval longer than ``idle_after``: a reader just after a
    # tick is older than ``idle_after`` by the next tick, which must still
    # run the overdue active sweep rather than wait for the idle one.
    h = _Harness(idle_refresh_interval=3600.0, refresh_interval=600.0)
    await h.tick()
    h.cache.note_demand()
    h.advance(600.0)
    await h.tick()
    assert h.namespace.list_calls == 2
    h.advance(600.0)
    await h.tick()
    assert h.namespace.list_calls == 2, "serviced demand ages into the idle cadence"
