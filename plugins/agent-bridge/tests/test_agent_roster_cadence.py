"""Tests for the demand-aware roster sweep cadence (``agent_roster_cadence``).

The background roster loop ticks at the active interval. Namespace sweeps
(one ``namespace-list`` reader per namespace) back off to the idle interval
once no reader has asked for the roster for ``idle_after`` seconds, and
discovery is reconciled on its own age bound rather than forced on every
tick. The published freshness deadline keeps its active-cadence derivation.
The virtual-clock simulations drive the loop's own tick and delay with
scripted sweep and discovery durations.
"""

from __future__ import annotations

import asyncio
import itertools
import time
import types
from collections.abc import Iterable, Sequence

import pytest

from agent_bridge import agent_registry_cache, agent_roster_cadence, agent_roster_discovery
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
async def test_discovery_reconciles_before_crossing_the_freshness_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT", raising=False)
    h = _Harness(idle_refresh_interval=300.0)
    await h.tick()
    # A sweep's bounded scan (8s resolver timeout + 2s margin) and a
    # discovery pass's own bound (the 60s watchdog) are reserved.
    assert h.cache._discovery_reconcile_age == 110.0
    h.age_discovery(109.0)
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


# -- virtual-clock loop simulation -----------------------------------------


class _VirtualClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _VirtualClock:
    monkeypatch.delenv("AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT", raising=False)
    virtual = _VirtualClock()
    fake_time = types.SimpleNamespace(monotonic=virtual.monotonic)
    for module in (agent_registry_cache, agent_roster_cadence, agent_roster_discovery):
        monkeypatch.setattr(module, "time", fake_time)
    return virtual


class _TimedNamespace(_CountingNamespace):
    def __init__(self, clock: _VirtualClock, durations: Iterable[float]) -> None:
        super().__init__()
        self._clock = clock
        self._durations = itertools.cycle(durations)
        self.started: list[float] = []
        self.finished: list[float] = []

    async def list(self) -> list[NamespaceAgentInfo]:
        self.started.append(self._clock.now)
        self._clock.now += next(self._durations)
        self.finished.append(self._clock.now)
        return await super().list()


class _Simulation:
    """Drive :meth:`AgentRosterCache._refresh_cycle` and the loop's
    :meth:`_next_tick_delay` on a virtual clock, with every sweep and
    discovery pass taking its scripted duration."""

    def __init__(
        self,
        clock: _VirtualClock,
        *,
        refresh_interval: float,
        sweep_seconds: Iterable[float],
        discovery_seconds: float,
        idle_refresh_interval: float | None = None,
        watchdog_timeout: float | None = None,
    ) -> None:
        self.clock = clock
        resolver = AgentResolver({}, {})
        self.namespace = _TimedNamespace(clock, sweep_seconds)
        resolver.register_namespace_resolver(self.namespace)
        self.discovery_calls = 0
        #: Discovery age just before each pass publishes its new stamp --
        #: the oldest the published discovery state ever gets.
        self.ages: list[float] = []
        self.delays: list[float] = []

        def scan(*, force: bool = False) -> DiscoveryResult:
            self.discovery_calls += 1
            clock.now += discovery_seconds
            ok_at = self.cache._discovery_ok_at
            if ok_at is not None:
                self.ages.append(clock.now - ok_at)
            return DiscoveryResult(ok=True)

        setattr(resolver, "_scan_provider_report", scan)
        self.cache = AgentRosterCache(
            resolver, refresh_interval=refresh_interval,
            idle_refresh_interval=idle_refresh_interval,
            watchdog_timeout=watchdog_timeout,
        )

    async def run(self, seconds: float, *, demand: bool = True) -> None:
        end = self.clock.now + seconds
        ran = await self.cache._refresh_cycle()
        while self.clock.now < end:
            if demand:
                self.cache.note_demand()
            delay = self.cache._next_tick_delay(self.clock.now, discovery_ran=ran)
            self.delays.append(delay)
            self.clock.now += delay
            ran = await self.cache._refresh_cycle()


@pytest.mark.asyncio
async def test_variable_sweeps_never_push_discovery_past_the_deadline(
    clock: _VirtualClock,
) -> None:
    # A 10s interval with sweeps of 4s and 7.5s used to skip discovery at
    # age 14s and next check it at 31.5s, past the 30s deadline.
    sim = _Simulation(
        clock, refresh_interval=10.0, sweep_seconds=[4.0, 7.5, 10.0, 0.5],
        discovery_seconds=2.0, watchdog_timeout=10.0,
    )
    deadline = sim.cache._freshness_deadline
    assert (deadline, sim.cache._discovery_reconcile_age) == (30.0, 10.0)
    await sim.run(600.0)
    assert len(sim.ages) > 30
    assert max(sim.ages) <= deadline
    # Elapsed sweep work shortens the wait: each sweep starts one active
    # interval after the previous one ended (later only by a discovery
    # pass the same tick ran first), never one interval plus the sweep.
    gaps = [b - a for a, b in zip(sim.namespace.finished, sim.namespace.started[1:])]
    assert min(gaps) >= 10.0 - 1.0
    assert max(gaps) <= 10.0 + 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("demand", [True, False])
async def test_default_cadence_reserves_time_for_sweep_and_discovery(
    clock: _VirtualClock, demand: bool,
) -> None:
    sim = _Simulation(
        clock, refresh_interval=60.0, idle_refresh_interval=300.0,
        sweep_seconds=[0.0, 5.0, 10.0, 2.5], discovery_seconds=3.0,
    )
    await sim.run(3600.0, demand=demand)
    assert max(sim.ages) <= sim.cache._freshness_deadline
    # About one pass per reconcile age (110s), not one per tick.
    assert 3600.0 / 180.0 <= sim.discovery_calls <= 3600.0 / 110.0 + 1
    # Sweeps keep their end-to-start cadence (plus at most one sweep and
    # one discovery pass of work per period).
    cadence = 60.0 if demand else 300.0
    assert 3600.0 / (cadence + 13.0) <= sim.namespace.list_calls <= 3600.0 / (cadence - 1.0) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery_seconds", [25.0, 59.0])
async def test_slow_successful_discovery_finishes_before_the_deadline(
    clock: _VirtualClock, discovery_seconds: float,
) -> None:
    # Discovery is bounded by the 60s watchdog, not the resolver timeout:
    # a 25s pass starting at age 160s used to publish at age 185s.
    sim = _Simulation(
        clock, refresh_interval=60.0, idle_refresh_interval=300.0,
        sweep_seconds=[10.0, 0.5, 7.0], discovery_seconds=discovery_seconds,
    )
    await sim.run(3600.0)
    assert len(sim.ages) > 10
    assert max(sim.ages) <= sim.cache._freshness_deadline


@pytest.mark.asyncio
async def test_deadline_shorter_than_the_reserve_reconciles_every_tick_without_spinning(
    clock: _VirtualClock,
) -> None:
    sim = _Simulation(
        clock, refresh_interval=5.0, sweep_seconds=[1.0], discovery_seconds=1.0,
    )
    assert sim.cache._discovery_reconcile_age == 0.0
    await sim.run(300.0)
    assert min(sim.delays) > 0.0
    ticks = len(sim.delays) + 1
    assert sim.discovery_calls == ticks


@pytest.mark.asyncio
async def test_loop_sleeps_for_the_computed_delay_and_a_full_interval_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Stop(BaseException):
        pass

    cache = AgentRosterCache(AgentResolver({}, {}), refresh_interval=60.0)
    delays: list[float] = []
    outcomes: list[bool | Exception] = [True, RuntimeError("boom")]

    async def cycle() -> bool:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 2:
            raise _Stop

    setattr(cache, "_refresh_cycle", cycle)
    setattr(cache, "_next_tick_delay", lambda now, *, discovery_ran: 3.25)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(_Stop):
        await cache._loop()
    assert delays == [3.25, 60.0]
