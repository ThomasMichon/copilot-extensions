"""Tests for Bridge consumer support of producer-acknowledged project refresh."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.agent_registry import AgentConfig
from agent_bridge.routes import worktree_inventory
from agent_bridge.routes import worktree_project_refresh as proj_refresh
from agent_bridge.routes import worktree_refresh as refresh
from agent_bridge.routes import worktrees as wt
from agent_bridge.target_resolution_cli import _require_complete


def _envelope(
    *,
    worktree_id: str = "good",
    age: float = 2.0,
    generation: str = "a" * 32,
    revision: int = 5,
    include_receipt: bool = True,
    receipt: Any = None,
    ok: Any = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ok": ok,
        "contract_version": 1,
        "projection": {
            "quality": "current",
            "generation": generation,
            "revision": revision,
            "observed_at": time.time() - age,
        },
        "worktrees": [{"id": worktree_id, "path": f"/tmp/{worktree_id}", "status": "active"}],
    }
    if include_receipt:
        body["project_refresh"] = (
            {"request_id": "b" * 32, "generation": generation, "revision": revision}
            if receipt is None
            else receipt
        )
    return body


def test_inventory_window_accepts_valid_project_refresh_receipt() -> None:
    raw = json.dumps(_envelope(age=3.0))
    observed, valid_until = refresh.inventory_window(raw, fresh=True)
    assert observed is not None
    assert valid_until is not None
    assert valid_until - observed == pytest.approx(refresh.FRESH_SECONDS)


def test_inventory_window_rejects_missing_receipt_as_unsupported() -> None:
    raw = json.dumps(_envelope(include_receipt=False))
    with pytest.raises(refresh.DiscoveryReadError, match="^source-refresh-unsupported$"):
        refresh.inventory_window(raw, fresh=True)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"receipt": "bad"},
        {"receipt": {}},
        {"receipt": {"request_id": "short", "generation": "a" * 32, "revision": 5}},
        {"receipt": {"request_id": "b" * 32, "generation": "c" * 32, "revision": 5}},
        {"receipt": {"request_id": "b" * 32, "generation": "a" * 32, "revision": 6}},
        {"receipt": {"request_id": "b" * 32, "generation": "a" * 32, "revision": 0}},
        {"receipt": {"request_id": "b" * 32, "generation": "a" * 32, "revision": True}},
        {"ok": None},
    ],
)
def test_inventory_window_rejects_malformed_or_mismatched_receipt(kwargs: dict[str, Any]) -> None:
    env = _envelope(**kwargs)
    if kwargs.get("ok") is None:
        env.pop("ok", None)
    with pytest.raises(refresh.DiscoveryReadError, match="^source-malformed$"):
        refresh.inventory_window(json.dumps(env), fresh=True)


def test_inventory_window_rejects_null_project_refresh_as_malformed() -> None:
    env = _envelope(include_receipt=False)
    env["project_refresh"] = None
    with pytest.raises(refresh.DiscoveryReadError, match="^source-malformed$"):
        refresh.inventory_window(json.dumps(env), fresh=True)


@pytest.mark.asyncio
async def test_refresh_live_uses_current_refresh_and_unblocks_launch_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver
    seen_args: list[list[str]] = []

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        seen_args.append(list(args))
        # Current-roster --fresh returns unacknowledged read; --current --refresh returns receipt.
        is_proj_refresh = "--current" in args and "--refresh" in args
        return json.dumps(_envelope(worktree_id="fresh-wt", include_receipt=is_proj_refresh)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        result = await cache.refresh_live()
        assert result["outcome"] == "complete"
        evidence = cache._refresh.metadata()
        assert evidence["completeness"] == "complete"
        assert evidence["freshness"] == "fresh"
        assert evidence["sources"]["local"]["diagnostic"] is None
        assert evidence["last_refresh"]["goal_met"] is True
        assert cache.get_all()["local"][0].id == "fresh-wt"
        assert seen_args[-1] == ["list", "--json", "--mux-details", "--current", "--refresh"]
        # Launch admission check must pass without raising target_inventory_incomplete.
        _require_complete(evidence, project="sample", owner="local")
        # Subsequent refresh_live goes straight to --mux-details --current --refresh in one call.
        before = len(seen_args)
        assert (await cache.refresh_live())["outcome"] == "complete"
        assert seen_args[before:] == [["list", "--json", "--mux-details", "--current", "--refresh"]]
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_inventory_only_source_stays_on_passive_lane_during_refresh_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"active": AgentConfig(name="active", project="alpha")},
        inventory_sources={"passive": AgentConfig(name="passive", project="beta")},
    )
    cache._resolver = resolver
    passive_args: list[list[str]] = []
    active_args: list[list[str]] = []

    async def passive_read(_project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        passive_args.append(list(args))
        return json.dumps(_envelope(worktree_id="passive-wt", include_receipt=False)), ""

    async def active_read(_project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        active_args.append(list(args))
        return json.dumps(_envelope(worktree_id="active-wt", include_receipt=True)), ""

    monkeypatch.setattr(worktree_inventory, "read", passive_read)
    monkeypatch.setattr(wt, "_run_local_ex", active_read)
    try:
        result = await cache.refresh_live()
        assert result["outcome"] == "complete"
        assert passive_args == [["list", "--json", "--passive"]]
        assert all("--fresh" not in call for call in passive_args)
        assert any("--fresh" in call for call in active_args)
        evidence = cache._refresh.metadata()
        assert evidence["completeness"] == "complete"
        assert evidence["sources"]["passive"]["diagnostic"] is None
        assert evidence["sources"]["active"]["diagnostic"] is None
        _require_complete(evidence)
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_fresh_classify_timeout_does_not_spawn_duplicate_unclassified_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver
    calls: list[list[str]] = []

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str | None, str]:
        calls.append(list(args))
        return None, refresh.WORKTREE_TIMEOUT_SENTINEL

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        result = await cache.refresh_live()
        assert result["outcome"] == "partial"
        assert len(calls) == 1
        assert "--fresh" in calls[0] and "--classify" in calls[0]
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_stale_unacknowledged_current_roster_still_attempts_project_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver
    seen_args: list[list[str]] = []

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        seen_args.append(list(args))
        if "--current" in args and "--refresh" in args:
            return json.dumps(_envelope(worktree_id="recovered", age=1.0, include_receipt=True)), ""
        # Stale unacknowledged current-roster envelope (age > FRESH_SECONDS).
        return json.dumps(_envelope(worktree_id="stale", age=90.0, include_receipt=False)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        result = await cache.refresh_live()
        assert result["outcome"] == "complete"
        evidence = cache._refresh.metadata()
        assert evidence["completeness"] == "complete"
        assert evidence["sources"]["local"]["diagnostic"] is None
        assert cache.get_all()["local"][0].id == "recovered"
        assert seen_args[-1] == ["list", "--json", "--mux-details", "--current", "--refresh"]
        _require_complete(evidence, project="sample", owner="local")
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_failed_command_json_error_classifies_and_caches_unsupported_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout_err = json.dumps({"error": "--refresh requires --worktree-id"}).encode("utf-8")
    extracted = proj_refresh.failed_command_error_text(stdout_err, "")
    assert extracted == "--refresh requires --worktree-id"
    assert proj_refresh.is_project_refresh_unsupported(
        extracted, is_option_unsupported=refresh.is_option_unsupported,
    )

    cap_err = json.dumps(
        {"error": "selected resident lacks worktrees-project-refresh-v1; update the engine and retry"}
    ).encode("utf-8")
    assert proj_refresh.is_project_refresh_unsupported(
        proj_refresh.failed_command_error_text(cap_err, ""),
        is_option_unsupported=refresh.is_option_unsupported,
    )

    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver
    seen_args: list[list[str]] = []

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str | None, str]:
        seen_args.append(list(args))
        if "--current" in args and "--refresh" in args:
            return None, proj_refresh.failed_command_error_text(cap_err, "")
        return json.dumps(_envelope(worktree_id="cached", age=1.0, include_receipt=False)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        first = await cache.refresh_live()
        assert first["outcome"] == "partial"
        assert cache._refresh.metadata()["sources"]["local"]["diagnostic"] == "source-refresh-unsupported"
        assert "local" in cache._project_refresh_unsupported
        count_after_first = len(seen_args)
        # Second live refresh does not re-probe --current --refresh.
        second = await cache.refresh_live()
        assert second["outcome"] == "partial"
        assert all("--refresh" not in call for call in seen_args[count_after_first:])
    finally:
        await cache.stop()


def test_delayed_project_refresh_sweep_does_not_double_count_wait_time() -> None:
    now_mono = time.monotonic()
    # 25s sweep + 0.5s transport against a 45s freshness bound must stay fresh.
    env = _envelope(worktree_id="delayed-wt", age=25.5, include_receipt=True)
    env["projection"]["freshness"] = {"refreshed_age_s": 25.0, "bound_s": 45.0}
    env["project_refresh"]["wait_s"] = 25.0
    observed, valid_until = refresh.inventory_window(
        json.dumps(env), fresh=True, read_started=now_mono - 25.5,
    )
    assert observed is not None and valid_until is not None
    assert valid_until - observed == pytest.approx(45.0)

    # Stalled transport (22s after the 25s sweep -> 47s total) still fails closed as source-stale.
    with pytest.raises(refresh.DiscoveryReadError, match="^source-stale$"):
        refresh.inventory_window(json.dumps(env), fresh=True, read_started=now_mono - 47.0)

    # Malformed wait_s fails closed as source-malformed.
    bad_wait = _envelope(worktree_id="bad-wait", age=1.0, include_receipt=True)
    bad_wait["project_refresh"]["wait_s"] = -1.0
    with pytest.raises(refresh.DiscoveryReadError, match="^source-malformed$"):
        refresh.inventory_window(json.dumps(bad_wait), fresh=True)


@pytest.mark.asyncio
async def test_in_place_resident_upgrade_clears_cached_unsupported_verdict_with_unchanged_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver
    old_gen = "1" * 32
    new_gen = "2" * 32
    upgraded = False

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str | None, str]:
        if not upgraded:
            if "--current" in args and "--refresh" in args:
                return None, "selected resident lacks worktrees-project-refresh-v1; update the engine and retry"
            return json.dumps(_envelope(worktree_id="old-wt", generation=old_gen, include_receipt=False)), ""
        if "--current" in args and "--refresh" in args:
            return json.dumps(_envelope(worktree_id="new-wt", generation=new_gen, include_receipt=True)), ""
        return json.dumps(_envelope(worktree_id="new-wt", generation=new_gen, include_receipt=False)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        first = await cache.refresh_live()
        assert first["outcome"] == "partial"
        assert "local" in cache._project_refresh_unsupported
        # Upgrade resident in place (new projection.generation) without changing resolver.
        upgraded = True
        second = await cache.refresh_live()
        assert second["outcome"] == "complete"
        assert "local" not in cache._project_refresh_unsupported
        assert "local" in cache._project_refresh_sources
        assert cache.get_all()["local"][0].id == "new-wt"
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_exec_ex_preserves_stdout_json_error_with_stderr_warnings() -> None:
    import sys

    script = (
        "import json, sys; "
        "sys.stderr.write('warning: benign notice\\n'); "
        "sys.stdout.write(json.dumps({'error': '--refresh requires --worktree-id'}) + '\\n'); "
        "raise SystemExit(1)"
    )
    out, err = await wt._exec_ex([sys.executable, "-c", script], timeout=10.0)
    assert out is None
    assert "--refresh requires --worktree-id" in err
    assert proj_refresh.is_project_refresh_unsupported(
        err, is_option_unsupported=refresh.is_option_unsupported,
    )


@pytest.mark.asyncio
async def test_source_binding_change_clears_negative_project_refresh_verdict_within_same_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    same_gen = "3" * 32
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample", cwd="/old-cli")},
        inventory_sources={},
    )
    cache._resolver = resolver
    upgraded_cli = False

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str | None, str]:
        if not upgraded_cli:
            if "--current" in args and "--refresh" in args:
                return None, "--refresh requires --worktree-id"
            return json.dumps(_envelope(worktree_id="old-cli-wt", generation=same_gen, include_receipt=False)), ""
        if "--current" in args and "--refresh" in args:
            return json.dumps(_envelope(worktree_id="new-cli-wt", generation=same_gen, include_receipt=True)), ""
        return json.dumps(_envelope(worktree_id="new-cli-wt", generation=same_gen, include_receipt=False)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        first = await cache.refresh_live()
        assert first["outcome"] == "partial"
        assert "local" in cache._project_refresh_unsupported
        # Switch binding (cwd changed) on same source name against same resident generation.
        upgraded_cli = True
        resolver.agents["local"] = AgentConfig(name="local", project="sample", cwd="/new-cli")
        second = await cache.refresh_live()
        assert second["outcome"] == "complete"
        assert "local" not in cache._project_refresh_unsupported
        assert "local" in cache._project_refresh_sources
        assert cache.get_all()["local"][0].id == "new-cli-wt"
    finally:
        await cache.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_payload",
    [
        json.dumps({"worktrees": [{"id": "legacy-wt"}]}),
        json.dumps([{"id": "bare-wt"}]),
    ],
)
async def test_project_refresh_retry_rejects_non_projection_legacy_responses(
    monkeypatch: pytest.MonkeyPatch, legacy_payload: str,
) -> None:
    cache = wt.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")},
        inventory_sources={},
    )
    cache._resolver = resolver

    async def source(_project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        if "--current" in args and "--refresh" in args:
            return legacy_payload, ""
        return json.dumps(_envelope(worktree_id="cached", age=1.0, include_receipt=False)), ""

    monkeypatch.setattr(wt, "_run_local_ex", source)
    try:
        result = await cache.refresh_live()
        assert result["outcome"] == "partial"
        assert cache._refresh.metadata()["sources"]["local"]["diagnostic"] == "source-refresh-unsupported"
        assert "local" not in cache._project_refresh_sources
        assert "local" in cache._project_refresh_unsupported
    finally:
        await cache.stop()
