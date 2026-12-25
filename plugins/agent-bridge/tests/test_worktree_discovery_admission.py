"""Per-source wall-overrun admission and bounded crawl fan-out regressions."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace
from typing import cast

import pytest
from agent_procutil._interpreter import physical_executable

from agent_bridge.agent_registry import AgentConfig, AgentResolver
from agent_bridge.routes import worktree_refresh as refresh
from agent_bridge.routes import worktrees as wt
from agent_bridge.routes.worktree_entry import WorktreeEntry
from agent_bridge.worktree_refresh_runtime import FrozenRefresh, capture_refresh

pytestmark = [pytest.mark.guard, pytest.mark.asyncio]


def _resolver(*names: str, project_map: dict[str, str] | None = None) -> AgentResolver:
    return cast(AgentResolver, SimpleNamespace(agents={
        name: AgentConfig(name=name, project=(project_map or {}).get(name, name))
        for name in names
    }))


def _valid_payload(worktree_id: str = "w1") -> str:
    return json.dumps({
        "version": 1,
        "worktrees": [{
            "id": worktree_id,
            "path": f"/tmp/{worktree_id}",
            "branch": "topic",
            "status": "active",
        }],
    })


@pytest.mark.parametrize("shutdown", [False, True])
async def test_local_refresh_waits_for_same_source_but_not_other_fleet_reads(
    monkeypatch: pytest.MonkeyPatch, shutdown: bool,
) -> None:
    resolver = _resolver("local", "peer")
    cache = wt.WorktreeDiscoveryCache()
    cache.start(resolver)
    starts = {name: asyncio.Event() for name in resolver.agents}
    releases = {name: asyncio.Event() for name in resolver.agents}
    local_calls: list[bool] = []
    second_entered = asyncio.Event()
    original = cache._crawl_agent

    async def read(
        project: str, args: list[str], *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        classified = "--classify" in args
        if project == "local":
            local_calls.append(classified)
        if classified:
            starts[project].set()
            await releases[project].wait()
        return _valid_payload("local-classified" if classified else "local-only"), ""

    async def crawl_agent(
        name: str, config: AgentConfig, resolver: AgentResolver, *,
        epoch: int | None = None, classify: bool = True,
    ) -> list[WorktreeEntry]:
        if name == "local" and not classify:
            second_entered.set()
        return await original(name, config, resolver, epoch=epoch, classify=classify)

    monkeypatch.setattr(wt, "_run_local_ex", read)
    monkeypatch.setattr(cache, "_crawl_agent", crawl_agent)
    fleet = asyncio.create_task(cache.crawl(resolver))
    try:
        await asyncio.wait_for(starts["local"].wait(), timeout=2)
        await asyncio.wait_for(starts["peer"].wait(), timeout=2)
        local = cache.warm_local_if_stale({"local"})
        assert local is not None
        await asyncio.wait_for(second_entered.wait(), timeout=2)
        assert local_calls == [True]
        assert not local.done()

        if shutdown:
            await cache.stop()
            assert not local.done()

        releases["local"].set()
        await asyncio.wait_for(asyncio.shield(local), timeout=2)
        assert local_calls == ([True] if shutdown else [True, False])
        assert not fleet.done()
        releases["peer"].set()
        await asyncio.wait_for(asyncio.shield(fleet), timeout=2)
        if not shutdown:
            assert [row.id for row in cache.get_all()["local"]] == ["local-only"]
    finally:
        for event in releases.values():
            event.set()
        await fleet
        await cache.stop()


async def test_two_native_timeouts_open_circuit_preserve_rows_and_suppress_during_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 1000.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("healthy", "slow")
    calls: dict[str, int] = {"healthy": 0, "slow": 0}
    slow_mode = "ok"

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        calls[project] += 1
        if project == "healthy":
            return _valid_payload(f"h-{calls[project]}"), ""
        if slow_mode == "ok":
            return _valid_payload("s-good"), ""
        if "--passive" in args:
            return None, "passive unavailable"
        return None, refresh.WORKTREE_TIMEOUT_SENTINEL

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        # Initial good crawl populates last-good rows for both sources.
        await cache.crawl(res)
        assert [row.id for row in cache.get_all()["slow"]] == ["s-good"]
        assert cache._refresh.metadata()["completeness"] == "complete"

        # Two consecutive native execution timeouts open slow's circuit.
        slow_mode = "timeout"
        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.metadata()["sources"]["slow"]["diagnostic"] == "source-read-failed"
        assert [row.id for row in cache.get_all()["slow"]] == ["s-good"]

        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.metadata()["sources"]["slow"]["diagnostic"] == "source-read-failed"
        assert cache._refresh.source_suppressed("slow", now=clock)

        # Third crawl inside 60s cooldown suppresses slow without launching it,
        # preserves its last-good rows, and continues refreshing healthy peers.
        slow_calls_before = calls["slow"]
        healthy_calls_before = calls["healthy"]
        clock += 20.0
        await cache.crawl(res)
        assert calls["slow"] == slow_calls_before
        assert calls["healthy"] == healthy_calls_before + 1
        assert [row.id for row in cache.get_all()["slow"]] == ["s-good"]
        meta = cache._refresh.metadata()
        assert meta["sources"]["slow"]["diagnostic"] == "source-circuit-open"
        assert meta["sources"]["slow"]["completeness"] == "incomplete"
        assert meta["sources"]["healthy"]["diagnostic"] is None
        assert meta["completeness"] == "incomplete"
        assert meta["last_refresh"]["outcome"] == "partial"

        # Cutover snapshot wire schema remains strictly valid with open circuits.
        captured = capture_refresh(cache._refresh)
        FrozenRefresh(captured).verify()
    finally:
        await cache.stop()


async def test_non_timeout_and_cancellation_do_not_open_circuit_or_strand_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 2000.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("flaky")
    mode = "timeout"
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        if "--passive" in args:
            return None, "no passive"
        if mode == "timeout":
            return None, refresh.WORKTREE_TIMEOUT_SENTINEL
        if mode == "error":
            return None, "exit 1 generic failure"
        if mode == "block":
            probe_started.set()
            await release_probe.wait()
            return _valid_payload("recovered"), ""
        return _valid_payload("ok"), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        # timeout -> generic non-timeout -> timeout must NOT open the circuit.
        await cache.crawl(res)
        clock += 5.0
        mode = "error"
        await cache.crawl(res)
        clock += 5.0
        mode = "timeout"
        await cache.crawl(res)
        assert not cache._refresh.source_suppressed("flaky", now=clock)

        # Second consecutive timeout opens the circuit.
        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.source_suppressed("flaky", now=clock)

        # Advance past 60s cooldown; cancelling the single recovery probe must
        # NOT strand probing=True or open a fresh cooldown.
        clock += 61.0
        mode = "block"
        probe_task = asyncio.create_task(
            cache._crawl_agent("flaky", res.agents["flaky"], res, classify=False),
        )
        await probe_started.wait()
        probe_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe_task

        # Next attempt at the same timestamp is still admitted and recovers cleanly.
        mode = "ok"
        await cache.crawl(res)
        assert not cache._refresh.source_suppressed("flaky", now=clock)
        assert cache._refresh.metadata()["sources"]["flaky"]["diagnostic"] is None
    finally:
        await cache.stop()


async def test_cooldown_single_probe_fallback_does_not_recover_and_native_success_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 3000.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("target")
    mode = "timeout-with-passive"
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()
    native_calls = 0

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        nonlocal native_calls
        if "--passive" in args:
            return _valid_payload("passive-row"), ""
        native_calls += 1
        if mode == "timeout-with-passive":
            return None, refresh.WORKTREE_TIMEOUT_SENTINEL
        if mode == "probe-error":
            probe_started.set()
            await release_probe.wait()
            return None, "generic error"
        return _valid_payload("native-row"), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        # Two timeouts with passive fallback still open the circuit (fallback != native).
        await cache.crawl(res)
        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.source_suppressed("target", now=clock)

        # After 60s, only one probe is admitted; concurrent caller is suppressed.
        clock += 60.0
        mode = "probe-error"
        first = asyncio.create_task(
            cache._crawl_agent("target", res.agents["target"], res, classify=False),
        )
        await probe_started.wait()
        calls_during_probe = native_calls
        with pytest.raises(refresh.DiscoveryReadError, match="source-circuit-open"):
            await cache._crawl_agent("target", res.agents["target"], res, classify=False)
        assert native_calls == calls_during_probe

        # Completing the probe with passive-only fallback reopens the full 60s cooldown.
        release_probe.set()
        rows = await first
        assert [row.id for row in rows] == ["passive-row"]
        assert cache._refresh.source_suppressed("target", now=clock + 59.0)

        # After the reopened 60s cooldown, native success closes the circuit.
        clock += 60.0
        mode = "ok"
        await cache.crawl(res)
        assert not cache._refresh.source_suppressed("target", now=clock)
        assert [row.id for row in cache.get_all()["target"]] == ["native-row"]
        assert cache._refresh.metadata()["sources"]["target"]["diagnostic"] is None
    finally:
        await cache.stop()


async def test_needs_refresh_respects_cooldown_and_sync_sources_fences_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 4000.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("healthy", "broken")
    cache._resolver = res

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        if project == "healthy":
            return _valid_payload("h1"), ""
        if "--passive" in args:
            return None, "no passive"
        return None, refresh.WORKTREE_TIMEOUT_SENTINEL

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        await cache.crawl(res)
        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.source_suppressed("broken", now=clock)

        # Past RETRY_SECONDS (10s) while healthy is still fresh (<30s) and broken
        # is suppressed inside its 60s cooldown: needs_refresh() must stay False.
        clock += 15.0
        assert not cache._refresh.needs_refresh()

        # Once cooldown expires (60s total), needs_refresh() becomes True for recovery.
        clock += 45.0
        assert cache._refresh.needs_refresh()

        # Unchanged kept source retains its admission state across an unrelated peer
        # change on the same resolver (with probing cleared), while a replaced
        # source identity starts with fresh admission.
        clock -= 30.0  # back inside cooldown
        cache._refresh._admission("broken").probing = True
        res.agents["extra"] = AgentConfig(name="extra", project="extra")
        cache._sync_sources(res)
        assert cache._refresh.source_suppressed("broken", now=clock)
        assert cache._refresh._admission("broken").probing is False

        res.agents["broken"] = AgentConfig(name="broken", project="broken-v2")
        cache._sync_sources(res)
        assert not cache._refresh.source_suppressed("broken", now=clock)
    finally:
        await cache.stop()


async def test_needs_refresh_triggers_probe_at_cooldown_expiry_even_with_long_lived_passive_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 4500.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("passive-backed")
    cache._resolver = res

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        if "--passive" in args:
            return json.dumps({
                "ok": True,
                "contract_version": 1,
                "projection": {
                    "quality": "current",
                    "observed_at": time.time(),
                    "freshness": {"bound_s": 180.0, "refreshed_age_s": 0.0},
                },
                "worktrees": [{"id": "passive-long"}],
            }), ""
        return None, refresh.WORKTREE_TIMEOUT_SENTINEL

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        # Two native timeouts with valid passive fallback rows valid for 180s (>60s cooldown).
        await cache.crawl(res)
        clock += 5.0
        await cache.crawl(res)
        assert cache._refresh.metadata()["sources"]["passive-backed"]["diagnostic"] is None
        assert cache._refresh.source_suppressed("passive-backed", now=clock)

        # Inside cooldown: suppressed, no refresh scheduled.
        clock += 59.0
        assert not cache._refresh.needs_refresh(max_age=180.0)

        # At cooldown expiry (60s), rows still have ~120s of validity left, but
        # expired admission deadline must still trigger on-demand recovery.
        clock += 1.0
        assert cache._refresh.source_probe_due("passive-backed", now=clock)
        assert cache._refresh.needs_refresh(max_age=180.0)
    finally:
        await cache.stop()


async def test_bounded_crawl_fanout_and_open_circuits_do_not_consume_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 5000.0
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))

    with pytest.raises(ValueError, match="max_crawl_concurrency"):
        wt.WorktreeDiscoveryCache(max_crawl_concurrency=0)

    names = [f"agent-{i}" for i in range(8)]
    cache = wt.WorktreeDiscoveryCache(max_crawl_concurrency=3)
    res = _resolver(*names)
    in_flight = 0
    peak_in_flight = 0

    async def source(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            return _valid_payload(project), ""
        finally:
            in_flight -= 1

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        await cache.crawl(res)
        assert peak_in_flight <= 3
        assert peak_in_flight == 3
        assert len(cache.get_all()) == 8

        # Open circuits on 4 sources; remaining 4 healthy sources still run up to cap.
        for name in names[:4]:
            admission = cache._refresh._admission(name)
            admission.consecutive_overruns = 2
            admission.retry_at = clock + 60.0

        peak_in_flight = 0
        ran: list[str] = []

        async def source_after_open(
            project: str, args: list[str], *, timeout: float | None = None,
        ) -> tuple[str | None, str]:
            nonlocal in_flight, peak_in_flight
            ran.append(project)
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                await asyncio.sleep(0.02)
                return _valid_payload(project), ""
            finally:
                in_flight -= 1

        monkeypatch.setattr(wt, "_run_local_ex", source_after_open)
        await cache.crawl(res)
        assert set(ran) == set(names[4:])
        assert peak_in_flight == 3
        sources_meta = cache._refresh.metadata()["sources"]
        for name in names[:4]:
            assert sources_meta[name]["diagnostic"] == "source-circuit-open"
        for name in names[4:]:
            assert sources_meta[name]["diagnostic"] is None
    finally:
        await cache.stop()


async def test_real_subprocess_timeout_returns_sentinel_and_opens_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interpreter = physical_executable(getattr(sys, "_base_executable", sys.executable))
    assert interpreter is not None

    stdout, stderr = await wt._exec_ex(
        [interpreter, "-c", "import time; time.sleep(5)"], timeout=0.05,
    )
    assert stdout is None
    assert stderr == refresh.WORKTREE_TIMEOUT_SENTINEL

    cache = wt.WorktreeDiscoveryCache()
    res = _resolver("hung")
    calls = 0

    async def slow_local(project: str, args: list[str], *, timeout: float | None = None) -> tuple[str | None, str]:
        nonlocal calls
        if "--passive" in args:
            return None, "no passive"
        calls += 1
        return await wt._exec_ex(
            [interpreter, "-c", "import time; time.sleep(5)"], timeout=0.05,
        )

    monkeypatch.setattr(wt, "_run_local_ex", slow_local)
    monkeypatch.setattr(wt, "_CMD_TIMEOUT", 0.05)
    monkeypatch.setattr(wt, "_CLASSIFY_CMD_TIMEOUT", 0.05)
    try:
        # Classify falls back to legacy within one crawl; one crawl counts as 1 overrun.
        await cache.crawl(res)
        assert not cache._refresh.source_suppressed("hung")

        await cache.crawl(res)
        assert cache._refresh.source_suppressed("hung")

        before = calls
        await cache.crawl(res)
        assert calls == before
        assert cache._refresh.metadata()["sources"]["hung"]["diagnostic"] == "source-circuit-open"
    finally:
        await cache.stop()
