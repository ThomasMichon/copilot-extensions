"""Source projection provenance must survive Bridge cache publication."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent_procutil._interpreter import physical_executable

from agent_bridge.agent_registry import AgentConfig, AgentResolver
from agent_bridge.routes import worktree_refresh as refresh
from agent_bridge.routes import worktrees as wt
from agent_bridge.routes.worktree_entry import parse_worktree_list

pytestmark = [pytest.mark.guard, pytest.mark.asyncio]


def envelope(**extra: object) -> dict[str, Any]:
    return {
        "ok": True,
        "contract_version": 1,
        "projection": {"quality": "current", "observed_at": time.time() - 12},
        "worktrees": [{"id": "good"}],
        **extra,
    }


def reporter(name: str = "current", environment: str = "wsl") -> dict[str, Any]:
    return {
        "version": 1, "status": "resolved", "hostname": "reporter-host",
        "machine": name, "environment": environment, "execution_machine": name + "-slot",
    }


def resolver_for(*names: str, project: str | None = None) -> AgentResolver:
    # The crawl reads only the configured agents; a full resolver adds unrelated state.
    return cast(AgentResolver, SimpleNamespace(agents={
        name: AgentConfig(name=name, project=project or name) for name in names
    }))


@pytest.mark.parametrize("environment", ["windows", "wsl", "linux"])
@pytest.mark.asyncio
async def test_reporter_naming_overrides_stored_names_without_retargeting_agent(
    environment: str,
) -> None:
    body = envelope(
        reporting_context=reporter(environment=environment),
        worktrees=[{"id": "legacy-worktree", "machine": "old-host"}],
    )
    row = parse_worktree_list(json.dumps(body), "configured-agent")[0]
    assert row.machine == "current-slot"
    assert row.agent_name == "configured-agent"
    assert row.id == "legacy-worktree"
    assert body["worktrees"][0]["machine"] == "old-host"
    body["reporting_context"] = {"version": 1, "status": "unavailable"}
    row = parse_worktree_list(json.dumps(body), "configured-agent")[0]
    assert row.machine == "" and row.agent_name == "configured-agent"
    del body["reporting_context"]
    assert parse_worktree_list(json.dumps(body), "configured-agent")[0].machine == "old-host"
    del body["worktrees"][0]["machine"]
    assert parse_worktree_list(json.dumps(body), "configured-agent")[0].machine == "configured-agent"


@pytest.mark.parametrize("context", [
    None, [], {}, {"version": True, "status": "unavailable"},
    {"version": 2, "status": "unavailable"},
    {"version": 1, "status": "unavailable", "machine": "retained"},
    {**reporter(), "environment": []}, {**reporter(), "environment": "future"},
    {**reporter(), "hostname": "x\nbad"}, {**reporter(), "machine": ""},
    {**reporter(), "execution_machine": "x" * 257},
])
@pytest.mark.asyncio
async def test_invalid_reporting_context_does_not_replace_last_good_inventory(
    monkeypatch: pytest.MonkeyPatch, context: object,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = resolver_for("route", project="sample")
    body = envelope(reporting_context=reporter())

    async def source(*args: object, **kwargs: object) -> tuple[str, str]:
        return json.dumps(body), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        await cache.crawl(resolver)
        before = cache._refresh.metadata()["sources"]["route"]
        body = envelope(reporting_context=context, worktrees=[{"id": "replacement"}])
        await cache.crawl(resolver)
        assert cache.get_all()["route"][0].machine == "current-slot"
        assert cache.get_all()["route"][0].id == "good"
        after = cache._refresh.metadata()["sources"]["route"]
        assert after["diagnostic"] == "source-reporting-malformed"
        assert after["generation"] == before["generation"]
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_real_source_stdout_refresh_renames_and_withdraws_without_row_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = resolver_for("route", project="sample")
    body = envelope(reporting_context=reporter("first"), worktrees=[{
        "id": "legacy-worktree", "machine": "old-host", "path": "unchanged-checkout",
    }])
    original_rows = json.dumps(body["worktrees"], sort_keys=True)
    calls: list[tuple[str, list[str]]] = []
    interpreter = physical_executable(getattr(sys, "_base_executable", sys.executable))
    assert interpreter is not None

    async def source(project: str, args: list[str], **kwargs: object) -> tuple[str | None, str]:
        calls.append((project, args))
        script = Path(__file__).parent / "fixtures" / "worktree_list_source.py"
        return await wt._exec_ex([interpreter, str(script), json.dumps(body)])

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        for context, expected in (
            (reporter("first"), "first-slot"), (reporter("renamed"), "renamed-slot"),
            ({"version": 1, "status": "unavailable"}, ""),
        ):
            body["reporting_context"] = context
            await cache.crawl(resolver)
            row = cache.get_all()["route"][0]
            assert row.machine == expected
            assert row.agent_name == "route" and row.id == "legacy-worktree"
            assert row.path == "unchanged-checkout"
            assert json.dumps(body["worktrees"], sort_keys=True) == original_rows
        assert len(calls) == 3
    finally:
        await cache.stop()


@pytest.mark.parametrize("degraded", [
    {"availability": {"status": "advisory", "reason": "resident unavailable"}},
    {"availability": {"status": "stale", "reason": "publication failed"}},
    {"projection": {"quality": "advisory", "observed_at": time.time()}},
    {"projection": {"quality": "current", "observed_at": 1}},
    {"projection": {"quality": "current", "observed_at": True}},
])
async def test_degraded_empty_projection_preserves_last_good_rows(
    monkeypatch: pytest.MonkeyPatch, degraded: dict[str, object],
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("local", project="sample")
    body = envelope()

    async def source(*args: object, **kwargs: object) -> tuple[str, str]:
        return json.dumps(body), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    await cache.crawl(resolver)
    before = cache._refresh.metadata()["sources"]["local"]
    assert 11 <= before["age_seconds"] < 15
    body = envelope(worktrees=[], **degraded)
    await cache.crawl(resolver)
    after = cache._refresh.metadata()["sources"]["local"]
    assert cache.get_all()["local"][0].id == "good"
    assert after["generation"] == before["generation"]
    assert after["age_seconds"] >= before["age_seconds"]
    assert after["freshness"] == "stale"
    assert after["completeness"] == "incomplete"
    await cache.stop()


async def test_current_roster_read_is_not_acknowledged_live_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("local", project="sample")

    async def source(*args: object, **kwargs: object) -> tuple[str, str]:
        return json.dumps(envelope()), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    await cache.crawl(resolver)
    generation = cache._refresh.generation
    result = await cache.refresh_live()
    assert result["outcome"] == "partial"
    evidence = cache._refresh.metadata()
    assert evidence["sources"]["local"]["diagnostic"] == "source-refresh-unsupported"
    assert evidence["sources"]["local"]["generation"] == generation
    assert evidence["last_refresh"]["goal_met"] is False
    assert cache.get_all()["local"][0].id == "good"
    await cache.stop()


async def test_projection_age_is_not_renewed_by_repeated_reads() -> None:
    raw = json.dumps(envelope())
    first = refresh.validate_inventory(raw)
    second = refresh.validate_inventory(raw)
    assert first is not None and second is not None
    assert abs(first - second) < 0.1


async def test_failed_source_logs_its_reason_token_not_a_type_placeholder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = refresh.WorktreeRefreshOwner()
    owner.bind(("source",), ["stale", "broken"], available=True)
    with caplog.at_level("WARNING", logger="agent-bridge"):
        rows: dict[str, list[object]] = {}
        results: list[list[object] | BaseException] = [
            refresh.DiscoveryReadError("source-stale"), OSError("private detail"),
        ]
        owner.update_results(owner.epoch, rows, ["stale", "broken"], results)
    records = [
        record for record in caplog.records
        if record.getMessage().startswith("Worktree discovery failed")
    ]
    assert [record.getMessage() for record in records] == [
        "Worktree discovery failed for stale: source-stale (DiscoveryReadError)",
        "Worktree discovery failed for broken: source-read-failed (OSError)",
    ]
    # The shared buffered log keeps primitive arguments; objects become placeholders.
    assert all(
        isinstance(record.args, tuple) and all(type(arg) is str for arg in record.args)
        for record in records
    )
    sources = owner.metadata()["sources"]
    assert sources["stale"]["diagnostic"] == "source-stale"
    assert sources["broken"]["diagnostic"] == "source-read-failed"


async def test_python310_async_timeout_preserves_pending_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LegacyAsyncTimeout(Exception):
        pass

    owner = refresh.WorktreeRefreshOwner()
    owner.bind(("source",), ["local"], available=True)
    release = asyncio.Event()

    async def read(epoch: int) -> None:
        await release.wait()

    async def expire(*args: object, **kwargs: object) -> None:
        raise LegacyAsyncTimeout

    task = owner.ensure(read)
    assert task is not None
    monkeypatch.setattr(asyncio, "TimeoutError", LegacyAsyncTimeout)
    monkeypatch.setattr(asyncio, "wait_for", expire)
    try:
        assert (await owner.wait(task))["outcome"] == "timed-out"
        assert owner.pending
        assert owner.ensure(read) is task
    finally:
        release.set()
        await task


@pytest.mark.parametrize("version", [None, True, "1", 2, 1])
@pytest.mark.parametrize("fresh", [False, True])
async def test_declared_roster_contract_requires_valid_version_and_projection(
    version: object, fresh: bool,
) -> None:
    raw = json.dumps({"ok": True, "contract_version": version, "worktrees": []})
    with pytest.raises(refresh.DiscoveryReadError):
        refresh.validate_inventory(raw, fresh=fresh)


async def test_fast_legacy_source_ages_while_a_peer_remains_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(refresh, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time,
    ))
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("fast", "slow")
    fast_read = asyncio.Event()

    async def source(project: str, *args: object, **kwargs: object) -> tuple[str, str]:
        if project == "fast":
            fast_read.set()
        else:
            await fast_read.wait()
            clock.now += 45
        return json.dumps({"worktrees": [{"id": project}]}), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    await cache.crawl(resolver)
    evidence = cache._refresh.metadata()["sources"]
    assert evidence["fast"]["age_seconds"] == 45
    assert evidence["fast"]["freshness"] == "stale"
    assert evidence["slow"]["age_seconds"] == 0
    assert evidence["slow"]["freshness"] == "fresh"
    assert cache.get_all()["fast"][0].id == "fast"
    await cache.stop()


@pytest.mark.parametrize("classify", [False, True])
async def test_failed_mux_list_falls_back_to_passive_without_certifying_stale_rows(
    monkeypatch: pytest.MonkeyPatch, classify: bool,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("local", project="sample")
    calls: list[list[str]] = []
    stale_doc = envelope(
        availability={"status": "stale", "reason": "project cleanup pending"},
        worktrees=[{"id": "wt-local", "last_session_id": "native-1", "session_lock_live": True}],
    )

    async def source(project: str, args: list[str], **_kwargs: object) -> tuple[str | None, str]:
        calls.append(list(args))
        if "--passive" in args:
            return json.dumps(stale_doc), ""
        return None, "timed out waiting for current roster: project cleanup pending"

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        cache._sync_sources(resolver)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=classify)
        rows = cache.get_all()["local"]
        assert [row.id for row in rows] == ["wt-local"]
        assert rows[0].last_session_id == "native-1"
        evidence = cache._refresh.metadata()["sources"]["local"]
        assert evidence["diagnostic"] == "source-degraded"
        assert evidence["freshness"] == "unknown"
        assert evidence["completeness"] == "incomplete"
        assert calls[-1] == ["list", "--json", "--passive"]
    finally:
        await cache.stop()


async def test_passive_fallback_caches_unsupported_option_and_skips_fresh_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("local", project="sample")
    calls: list[list[str]] = []

    async def source(project: str, args: list[str], **_kwargs: object) -> tuple[str | None, str]:
        calls.append(list(args))
        if "--passive" in args:
            return None, "usage: sample list\nerror: unrecognized arguments: --passive"
        return None, "timed out waiting for current roster"

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        cache._sync_sources(resolver)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=False)
        assert "local" in cache._passive_unsupported
        assert cache._refresh.metadata()["sources"]["local"]["diagnostic"] == "source-read-failed"
        assert calls == [["list", "--json", "--mux-details"], ["list", "--json", "--passive"]]

        calls.clear()
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=False)
        assert calls == [["list", "--json", "--mux-details"]]

        cache._passive_unsupported.clear()
        calls.clear()
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=False, fresh=True)
        assert calls == [["list", "--json", "--mux-details", "--fresh"]]
    finally:
        await cache.stop()


async def test_passive_unsupported_cache_clears_on_source_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    original = resolver_for("local", project="old-project")
    replaced = resolver_for("local", project="new-project")
    calls: list[tuple[str, list[str]]] = []
    stale_doc = envelope(
        availability={"status": "stale", "reason": "project cleanup pending"},
        worktrees=[{"id": "wt-replaced"}],
    )

    async def source(project: str, args: list[str], **_kwargs: object) -> tuple[str | None, str]:
        calls.append((project, list(args)))
        if project == "old-project" and "--passive" in args:
            return None, "usage: sample list\nerror: unrecognized arguments: --passive"
        if project == "new-project" and "--passive" in args:
            return json.dumps(stale_doc), ""
        return None, "timed out waiting for current roster"

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        cache._sync_sources(original)
        await cache._do_crawl(original, epoch=cache._refresh.epoch, classify=False)
        assert "local" in cache._passive_unsupported

        calls.clear()
        cache._sync_sources(replaced)
        assert "local" not in cache._passive_unsupported
        await cache._do_crawl(replaced, epoch=cache._refresh.epoch, classify=False)
        assert [row.id for row in cache.get_all()["local"]] == ["wt-replaced"]
        assert calls == [
            ("new-project", ["list", "--json", "--mux-details"]),
            ("new-project", ["list", "--json", "--passive"]),
        ]
    finally:
        await cache.stop()


async def test_first_paint_passive_fallback_respects_single_base_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(wt, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    cache = wt.WorktreeDiscoveryCache()
    resolver = cache._resolver = resolver_for("local", project="sample")
    seen: list[tuple[list[str], float | None]] = []

    async def slow_source(
        project: str, args: list[str], *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        seen.append((list(args), timeout))
        if "--passive" not in args:
            clock.now += wt._CMD_TIMEOUT
            return None, "timed out waiting for current roster"
        return json.dumps(envelope(worktrees=[{"id": "wt-bg"}])), ""

    monkeypatch.setattr(wt, "_run_local_ex", slow_source)
    try:
        cache._sync_sources(resolver)
        # Cold first paint (classify=False): first attempt used the full base budget,
        # so passive fallback must not add another 30s wait.
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=False)
        assert seen == [(["list", "--json", "--mux-details"], None)]
        assert cache._refresh.metadata()["sources"]["local"]["diagnostic"] == "source-read-failed"

        # Fast failure during first paint passes only the remaining base budget.
        seen.clear()
        async def fast_fail_then_passive(
            project: str, args: list[str], *, timeout: float | None = None,
        ) -> tuple[str | None, str]:
            seen.append((list(args), timeout))
            if "--passive" not in args:
                clock.now += 6.0
                return None, "resident unavailable"
            return json.dumps(envelope(
                availability={"status": "stale", "reason": "cleanup pending"},
                worktrees=[{"id": "wt-fast"}],
            )), ""

        monkeypatch.setattr(wt, "_run_local_ex", fast_fail_then_passive)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=False)
        assert seen == [
            (["list", "--json", "--mux-details"], None),
            (["list", "--json", "--passive"], wt._CMD_TIMEOUT - 6.0),
        ]
        assert [row.id for row in cache.get_all()["local"]] == ["wt-fast"]

        # Background recovery (classify=True) still retries passive with full base timeout.
        seen.clear()
        monkeypatch.setattr(wt, "_run_local_ex", slow_source)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=True)
        assert seen[-1] == (["list", "--json", "--passive"], None)
        assert [row.id for row in cache.get_all()["local"]] == ["wt-bg"]
    finally:
        await cache.stop()

