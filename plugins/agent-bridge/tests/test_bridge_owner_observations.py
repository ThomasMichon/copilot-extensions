"""Use owner-produced shapes for identity, presence and current routing."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.bridge_inventory import inventory, project_bridges
from agent_bridge.routes.worktree_entry import parse_worktree_list
from test_bridge_inventory import registration, sources, workspace
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary


def managed_record(
    bound: Any,
    target: Any,
    native: str,
    *,
    status: str = "stopped",
) -> Any:
    """Model existing owner data without invoking launch or native-import policy."""
    from agent_bridge.session_manager import Session
    from agent_bridge.session_status import SessionStatus

    session = Session("control-" + native, "Retained conversation", target, agent_name="example")
    session.acp_session_id = native
    session.status = SessionStatus(status)
    bound.db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=None,
        target_dir=target.cwd,
        target_type=target.type,
        status=session.status.value,
        now=session.created_at,
        target_json=target.to_json(),
        acp_session_id=session.acp_session_id,
    )
    bound.manager._sessions[session.session_id] = session
    return session


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("hint", ["session_bound_live", "session_lock_live"])
def test_actual_owner_hint_survives_parsing_but_not_its_expired_window(
    fresh: bool,
    hint: str,
) -> None:
    raw = {
        "version": 1,
        "worktrees": [
            {
                "id": "workspace-a",
                "machine": "host-a",
                "path": "/work/host-a/workspace-a",
                "session_count": 1,
                hint: True,
                "kind": "managed",
                "activity": "Checking results",
                "last_session_id": "native-owner",
            }
        ],
    }
    (entry,) = parse_worktree_list(json.dumps(raw), "demo@host-a")
    evidence = sources()
    evidence["worktrees"]["freshness"] = "fresh" if fresh else "stale"
    (row,) = project_bridges(
        [
            {
                "kind": "worktree",
                "handle": entry.id,
                "project": "demo",
                "worktree": entry.to_dict(),
            }
        ],
        evidence,
        project="demo",
    )["bridges"]
    assert row["live"] is (True if fresh else None)
    assert row["status"] == ("running" if fresh else "retained")
    assert row["session_id"] == "native-owner"
    assert row["disposition"]["activity"] == "Checking results"


def test_native_process_binding_survives_owner_parsing() -> None:
    item = workspace(live=True)
    item["worktree"].update(
        last_session_id="native-a",
        session_lock_live=True,
        live_session_ids=["native-current"],
    )
    (entry,) = parse_worktree_list(
        json.dumps({"worktrees": [item["worktree"]]}), "demo@host-a",
    )
    item["worktree"] = entry.to_dict()
    (row,) = project_bridges([item, registration(item)], sources(), project="demo")["bridges"]
    assert row["session_id"] == "native-current"
    assert row["live"] is True
    assert row["registered_session_id"] is None


@pytest.mark.parametrize("identities", [[None], "native-current"])
def test_malformed_native_process_binding_cannot_become_empty_history(
    identities: object,
) -> None:
    from agent_bridge.routes.worktree_refresh import DiscoveryReadError

    raw = {"worktrees": [{"id": "workspace-a", "live_session_ids": identities}]}
    with pytest.raises(DiscoveryReadError, match="source-native-identities-malformed"):
        parse_worktree_list(json.dumps(raw), "demo@host-a")


def test_attached_host_observation_keeps_an_idle_managed_anchor_visible() -> None:
    managed = {
        "kind": "managed",
        "handle": "control-a",
        "sources": ["managed", "session_host"],
        "session": {
            "session_id": "control-a",
            "acp_session_id": "native-a",
            "durable_session_id": "native-a",
            "project": "demo",
            "target_type": "local",
            "target_dir": "/work/demo",
            "status": "idle",
            "liveness": None,
            "mode": "acp",
        },
        "registration": {
            "session_id": "control-a",
            "boundary": "local",
            "liveness": "observed",
        },
    }
    (row,) = project_bridges([managed], sources(), project="demo", live=True)["bridges"]
    assert row["hosting"] == "acp"
    assert row["status"] == "running"
    assert row["managed_session_id"] == "control-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_native", [False, True])
async def test_interactive_resume_routes_to_registration_not_terminal_control(
    monkeypatch: pytest.MonkeyPatch,
    same_native: bool,
) -> None:
    from agent_bridge import target_inventory

    item = workspace()
    native = registration(item)
    old = {
        "kind": "managed",
        "handle": "old-control",
        "sources": ["managed"],
        "session": {
            "session_id": "old-control",
            "acp_session_id": "native-a" if same_native else "previous-native",
            "project": "demo",
            "worktree_id": "workspace-a",
            "target_type": "local",
            "target_dir": item["worktree"]["path"],
            "status": "stopped",
            "mode": "acp",
        },
    }

    async def current(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"version": 1, "targets": [item, old, native], "sources": sources()}

    monkeypatch.setattr(target_inventory, "inventory", current)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                session_manager=SimpleNamespace(list_sessions=lambda: []),
                resolver=SimpleNamespace(_local_machine=SimpleNamespace(key="host-a")),
            )
        )
    )
    (row,) = (await inventory(request, project="demo"))["bridges"]
    assert row["route"] == {"host": "host-a", "handle": "native-a", "kind": "live"}
    assert row["managed_session_id"] is None
    assert row["hosting"] == ("acp" if same_native else "mux")
    assert row["session_id"] == "native-a"


def test_sequential_ended_conversations_do_not_claim_simultaneous_ownership() -> None:
    item = workspace(count=2, live=False)
    item["worktree"]["last_session_id"] = "native-latest"
    ended = [
        {
            "kind": "managed",
            "handle": native,
            "sources": ["managed"],
            "session": {
                "session_id": "control-" + native,
                "acp_session_id": native,
                "project": "demo",
                "worktree_id": "workspace-a",
                "target_type": "local",
                "target_dir": item["worktree"]["path"],
                "status": "ended",
            },
        }
        for native in ("native-earlier", "native-latest")
    ]
    for history in (ended, list(reversed(ended))):
        result = project_bridges([item, *history], sources(), project="demo")
        (row,) = result["bridges"]
        assert row["session_id"] == "native-latest"
        assert row["control_reason"] != "identity_ambiguous"
        assert result["complete"] is True


@pytest.mark.asyncio
async def test_alias_is_normalized_before_join_and_machine_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory

    item = workspace(machine="execution-b")
    managed = {
        "kind": "managed",
        "handle": "control-a",
        "sources": ["managed"],
        "session": {
            "session_id": "control-a",
            "acp_session_id": "native-a",
            "project": "demo",
            "worktree_id": "workspace-a",
            "target_type": "ssh",
            "target_host": "transport-alias",
            "target_dir": item["worktree"]["path"],
            "status": "running",
            "liveness": "active",
        },
    }
    original = deepcopy(managed)

    async def current(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"version": 1, "targets": [item, managed], "sources": sources()}

    monkeypatch.setattr(target_inventory, "inventory", current)
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="observer-a"),
        resolve_ssh_environment=lambda _address: (SimpleNamespace(key="execution-b"), None),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=resolver,
                session_manager=SimpleNamespace(list_sessions=lambda: []),
            )
        )
    )
    (row,) = (await inventory(request, project="demo", machine="execution-b"))["bridges"]
    assert row["managed_session_id"] == "control-a"
    assert row["transport_host"] == "transport-alias"
    assert managed == original


@pytest.mark.asyncio
async def test_local_only_reads_completed_cache_without_warming_unselected_hosts(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    state = bound.request.app.state
    state.resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    config = state.resolver.agents["example"]
    config.worktree_discovery, config.host, config.provider = True, None, None
    cache = state.worktree_discovery_cache
    local = replace(
        bound.entry, session_count=1, session_bound_live=True, last_session_id="native-a"
    )
    remote = replace(local, id="remote-workspace", machine="unselected-machine")
    cache._cache = {"example": [local], "unselected": [remote]}
    monkeypatch.setattr(cache, "crawl_if_empty", lambda: pytest.fail("unscoped crawl"))
    monkeypatch.setattr(cache, "render_snapshot", lambda: pytest.fail("unscoped warm"))
    monkeypatch.setattr(cache, "_ensure_warm", lambda: pytest.fail("unselected source warm"))
    (row,) = (
        await inventory(
            bound.request,
            local_only=True,
            project="example-project",
            live=True,
        )
    )["bridges"]
    assert row["session_id"] == "native-a"
    assert not bound.calls
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_real_failed_serializer_fallback_does_not_create_native_history(
    metadata_boundary: Any,
) -> None:
    from agent_bridge.routes.sessions import _session_info
    from agent_bridge.session_status import SessionStatus

    bound = metadata_boundary
    state = bound.request.app.state
    target = replace(state.resolver.resolve("example"), worktree_id=bound.entry.id)
    failed = bound.manager.import_native_session(
        target, "discarded-fixture-id", agent_name="example"
    )
    failed.acp_session_id = None
    failed.status = SessionStatus.FAILED
    serialized = _session_info(failed, bound.manager).model_dump(mode="json")
    assert serialized["durable_session_id"] == failed.session_id
    state.worktree_discovery_cache._cache = {"example": [replace(bound.entry, session_count=0)]}
    assert (await inventory(bound.request, project="example-project"))["bridges"] == []


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("unavailable", [False, True])
def test_local_catalog_availability_is_independent_of_cached_row_count(
    metadata_boundary: Any,
    empty: bool,
    unavailable: bool,
) -> None:
    from agent_bridge.bridge_observations import cached_local_worktrees

    state = metadata_boundary.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=metadata_boundary.entry.machine)
    resolver.repository_inventory_unavailable = unavailable
    if empty:
        resolver.agents = {}
        state.worktree_discovery_cache._cache = {}
    else:
        config = resolver.agents["example"]
        config.worktree_discovery, config.host, config.provider = True, None, None
    result = cached_local_worktrees(metadata_boundary.request)
    assert result["discovery"]["completeness"] == ("incomplete" if unavailable else "complete")
    assert result["discovery"]["repository_inventory"]["availability"] == (
        "unavailable" if unavailable else "available"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [None, False, True])
async def test_idle_ssh_presence_uses_attached_client_through_real_serialization(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
    connected: bool | None,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.routes import worktrees
    from agent_bridge.session_host.host_index import HostRecord

    bound = metadata_boundary
    state = bound.request.app.state
    state.resolver._local_machine = SimpleNamespace(key="observer-a")
    state.resolver.resolve_ssh_environment = lambda _address: (
        SimpleNamespace(key="execution-b"),
        None,
    )
    target = replace(
        state.resolver.resolve("example"),
        type="ssh",
        host="transport-alias",
        worktree_id=None,
    )
    session = managed_record(bound, target, "native-idle", status="idle")
    session.client = (
        None if connected is None else SimpleNamespace(is_running=connected, pid=12345)
    )
    bound.manager._host_index.register(
        HostRecord(session.session_id, 12345, 1, 2, boundary="ssh", extra={"cwd": target.cwd})
    )
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda _record: True)

    async def cached(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"groups": {}, "discovery": sources()["worktrees"]}

    monkeypatch.setattr(worktrees, "list_worktrees", cached)
    catalog = await target_inventory.inventory(bound.request)
    (item,) = [item for item in catalog["targets"] if item.get("kind") == "managed"]
    assert item["session"]["session_live"] is connected
    result = await inventory(bound.request, project="example-project", live=True)
    assert len(result["bridges"]) == int(connected is True)
    if connected:
        (row,) = result["bridges"]
        assert row["machine"] == "execution-b"
        assert row["managed_session_id"] == session.session_id
        assert row["session_id"] == "native-idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_workspace_status_hint_cannot_override_a_disconnected_client(
    metadata_boundary: Any,
    remote: bool,
) -> None:
    from agent_bridge import target_inventory

    bound = metadata_boundary
    state = bound.request.app.state
    state.resolver._local_machine = SimpleNamespace(
        key="observer-a" if remote else bound.entry.machine,
    )
    config = state.resolver.agents["example"]
    config.worktree_discovery, config.provider = True, None
    config.ssh_environment = None
    config.host = bound.entry.machine if remote else None
    state.resolver._is_local_loopback_agent = lambda _config: False
    state.resolver.resolve_ssh_environment = lambda *_args: (
        SimpleNamespace(key=bound.entry.machine, ssh_ready=True),
        SimpleNamespace(alias="transport-alias"),
    )
    target = replace(
        state.resolver.resolve("example"),
        worktree_id=bound.entry.id,
        type="ssh" if remote else "local",
        host="transport-alias" if remote else None,
    )
    session = managed_record(bound, target, "native-idle", status="idle")
    session.client = SimpleNamespace(is_running=False, pid=None)
    state.worktree_discovery_cache._cache = {
        "example": [replace(bound.entry, session_count=1, session_bound_live=None)],
    }
    catalog = await target_inventory.inventory(bound.request)
    (workspace,) = [item["worktree"] for item in catalog["targets"] if item["kind"] == "worktree"]
    assert workspace["session_live"] is True
    assert (await inventory(bound.request, project="example-project", live=True))["bridges"] == []
    (row,) = (await inventory(bound.request, project="example-project"))["bridges"]
    assert row["status"] == "dormant"
    assert row["live"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["same", "other-project", "other-machine"])
@pytest.mark.parametrize("observation", ["complete", "stale", "incomplete"])
async def test_only_complete_same_scope_omission_excludes_managed_history(
    metadata_boundary: Any,
    scope: str,
    observation: str,
) -> None:
    bound = metadata_boundary
    state = bound.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=bound.entry.machine)
    config = resolver.agents["example"]
    config.worktree_discovery, config.provider = True, None
    target = replace(resolver.resolve("example"), worktree_id=bound.entry.id)
    if scope == "other-machine":
        target = replace(target, type="ssh", host="transport-alias")
        resolver.resolve_ssh_environment = lambda *_args: (
            SimpleNamespace(key="other-machine"),
            None,
        )
    session = managed_record(bound, target, "native-retained")
    if scope == "other-project":
        config.project = "unrelated-project"
    cache = state.worktree_discovery_cache
    cache._cache = {}
    source = cache._refresh.sources["example"]
    if observation == "stale":
        source.updated = 0.0
    elif observation == "incomplete":
        source.diagnostic = "fixture source unavailable"
    result = await inventory(bound.request, local_only=True, project="example-project")
    if scope == "same" and observation == "complete":
        assert result["bridges"] == []
    else:
        (row,) = result["bridges"]
        assert row["session_id"] == session.acp_session_id
        assert row["status"] == "dormant"


@pytest.mark.asyncio
async def test_local_only_warms_cold_local_sources_and_confirms_native_activity_without_remote_crawl(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "local-win-host"
    local_machine = MachineConfig(
        key=host, display_name="Local", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="local-win", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-host", display_name="Remote", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="remote-win", shell="pwsh")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    local_cfg = AgentConfig(name="local-demo", project="demo-project")
    remote_cfg = AgentConfig(name="remote-demo", project="demo-project", host="remote-host")
    resolver = AgentResolver(
        {"local-demo": local_cfg, "remote-demo": remote_cfg},
        {host: local_machine, "remote-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    # Simulate a long periodic discovery interval (> FRESH_SECONDS) to verify proactive
    # local refresh still triggers at FRESH_SECONDS before owner deadlines expire.
    cache._interval = 120.0
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    worktree_path = bound.entry.path
    bound.db.register_live_session(
        "native-live-1",
        machine=host,
        cwd=worktree_path,
        worktree_id=bound.entry.id,
        repo="demo-project",
        branch="main",
        pid=4242,
        role=None,
        now=time.time(),
    )

    local_calls: list[tuple[str, list[str] | None]] = []

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        local_calls.append((project, args))
        payload = {
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1,
                "status": "resolved",
                "hostname": "LOCAL-WIN",
                "machine": host,
                "environment": "windows",
                "execution_machine": host,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time() - 5.0,
                "freshness": {"refreshed_age_s": 5.0, "bound_s": 90.0},
            },
            "worktrees": [
                {
                    "id": bound.entry.id,
                    "path": worktree_path,
                    "branch": "worktree/demo",
                    "status": "active",
                    "session_count": 1,
                    "last_session_id": "native-live-1",
                    "session_lock_live": True,
                    "live_session_ids": ["native-live-1"],
                }
            ],
        }
        return json.dumps(payload), ""

    async def fail_ssh(*_args: Any, **_kwargs: Any) -> tuple[str | None, str]:
        raise AssertionError("local_only inventory must never crawl remote SSH sources")

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fail_ssh)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)

    try:
        # Cold daemon (generation=0) warms local sources and confirms native activity on first read.
        first = await inventory(bound.request, local_only=True, project="demo-project")
        assert len(local_calls) == 1
        assert local_calls[0][0] == "demo-project"
        wt_source = first["sources"]["worktrees"]
        assert wt_source["generation"] >= 1
        assert wt_source["freshness"] == "fresh"
        assert wt_source["completeness"] == "complete"
        assert wt_source["diagnostic"] is None
        assert "remote-demo" not in wt_source["sources"]
        assert first["activity_complete"] is True
        (row,) = first["bridges"]
        assert row["worktree_id"] == bound.entry.id
        assert row["session_id"] == "native-live-1"
        assert row["live"] is True
        assert row["active"] is True
        assert row["activity_reason"] is None

        # Warm repeat inside FRESH_SECONDS performs zero extra crawls.
        second = await inventory(bound.request, local_only=True, project="demo-project")
        assert len(local_calls) == 1
        assert second["activity_complete"] is True

        # Aging past FRESH_SECONDS while still within valid_until serves fresh immediately
        # and starts a non-blocking local-only background refresh.
        source_ev = cache._refresh.sources["local-demo"]
        assert source_ev.updated is not None
        source_ev.updated -= worktree_refresh.FRESH_SECONDS + 1.0
        source_ev.valid_until = time.monotonic() + 45.0
        third = await inventory(bound.request, local_only=True, project="demo-project")
        assert third["sources"]["worktrees"]["freshness"] == "fresh"
        assert third["activity_complete"] is True
        for _ in range(100):
            if len(local_calls) >= 2:
                break
            await asyncio.sleep(0.01)
        assert len(local_calls) == 2
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_local_only_cold_wait_timeout_keeps_background_refresh_alive(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import bridge_observations
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktrees

    bound = metadata_boundary
    state = bound.request.app.state
    host = "local-slow-host"
    resolver: Any = SimpleNamespace(
        agents={"local-demo": AgentConfig(name="local-demo", project="demo-project")},
        inventory_sources={},
        _local_machine=SimpleNamespace(key=host),
        repository_inventory_unavailable=False,
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        started.set()
        await release.wait()
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": "LOCAL-SLOW",
                "machine": host, "environment": "windows", "execution_machine": host,
            },
            "projection": {
                "quality": "current", "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.5, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": bound.entry.id, "path": bound.entry.path,
                "status": "active", "session_count": 0,
            }],
        }), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", slow_local_ex)
    monkeypatch.setattr(bridge_observations, "LOCAL_COLD_WARM_WAIT_SECONDS", 0.02)
    try:
        first = await bridge_observations.local_worktrees(bound.request)
        assert first["discovery"]["refresh_pending"] is True
        await asyncio.wait_for(started.wait(), timeout=2.0)
        release.set()
        for _ in range(100):
            if cache._refresh.generation >= 1:
                break
            await asyncio.sleep(0.01)
        second = await bridge_observations.local_worktrees(bound.request)
        assert second["discovery"]["generation"] >= 1
        assert second["discovery"]["freshness"] == "fresh"
        assert second["discovery"]["completeness"] == "complete"
    finally:
        release.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_frozen_worktrees_warm_local_if_stale_never_crawls(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.loop_governance import LoopGovernance
    from agent_bridge.routes import worktrees
    from agent_bridge.worktree_runtime import capture_worktrees, restore_worktrees

    bound = metadata_boundary
    resolver = AgentResolver({"example": AgentConfig(name="example", project="demo-project")}, {})
    governance = LoopGovernance(helper=lambda _checkpoint: {"status": "ready"})
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver, governance=governance)
    payload = capture_worktrees(cache, resolver, governance)
    frozen = restore_worktrees(payload, resolver)

    async def forbidden(*_args: Any, **_kwargs: Any) -> tuple[str | None, str]:
        raise AssertionError("frozen cache must not run local discovery")

    monkeypatch.setattr(worktrees, "_run_local_ex", forbidden)
    try:
        assert frozen.warm_local_if_stale({"example"}) is None
        bound.request.app.state.resolver = resolver
        bound.request.app.state.worktree_discovery_cache = frozen
        assert frozen.private_payload() == payload
    finally:
        await frozen.stop()
        await cache.stop()


@pytest.mark.asyncio
async def test_full_crawl_queues_behind_in_flight_local_only_refresh_and_observes_remote_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    host = "local-overlap-host"
    local_machine = MachineConfig(
        key=host, display_name="Local", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="local-win", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-host", display_name="Remote", ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="remote-win", shell="pwsh")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {
            "local-demo": AgentConfig(name="local-demo", project="demo-project"),
            "remote-demo": AgentConfig(name="remote-demo", project="demo-project", host="remote-host"),
        },
        {host: local_machine, "remote-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)

    local_started = asyncio.Event()
    release_local = asyncio.Event()
    local_reads = 0
    remote_reads = 0

    def payload(machine_key: str, worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current", "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.5, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"/work/{worktree_id}",
                "status": "active", "session_count": 0,
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        nonlocal local_reads
        local_reads += 1
        local_started.set()
        await release_local.wait()
        return payload(host, "local-wt"), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        nonlocal remote_reads
        remote_reads += 1
        return payload("remote-host", "remote-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        local_task = cache.warm_local_if_stale({"local-demo"})
        assert local_task is not None
        await asyncio.wait_for(local_started.wait(), timeout=2.0)
        assert remote_reads == 0
        # Full crawl arriving mid-local-refresh must queue behind it rather than returning it.
        full_task = asyncio.create_task(cache.crawl(resolver))
        await asyncio.sleep(0.02)
        assert not full_task.done()
        release_local.set()
        await asyncio.wait_for(full_task, timeout=5.0)
        assert local_reads >= 2
        assert remote_reads == 1
        all_rows = cache.get_all()
        assert [row.id for row in all_rows["local-demo"]] == ["local-wt"]
        assert [row.id for row in all_rows["remote-demo"]] == ["remote-wt"]
    finally:
        release_local.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_local_inventory_accepts_uncustomized_raw_hostname_repo_and_rejects_foreign_spaces(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "dev-box-1"
    local_machine = MachineConfig(
        key=host,
        display_name="Dev Box 1",
        hostname="WORKSTATION-01",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="dev-box-1", shell="pwsh")],
    )
    foreign_wsl = MachineConfig(
        key="dev-box-1-wsl",
        display_name="Dev Box 1 WSL",
        hostname="WORKSTATION-01",
        execution_platform="wsl",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="wsl", alias="dev-box-1-wsl", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {"local-main": AgentConfig(name="local-main", project="main-project")},
        {host: local_machine, "dev-box-1-wsl": foreign_wsl},
        inventory_sources={
            "inventory:helper-repo": AgentConfig(
                name="inventory:helper-repo", project="helper-repo",
            ),
        },
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    helper_context: dict[str, Any] = {
        "version": 1,
        "status": "resolved",
        "hostname": "WORKSTATION-01",
        "machine": "workstation-01",
        "environment": "windows",
        "execution_machine": "workstation-01",
    }

    def envelope(ctx: dict[str, Any], worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": ctx,
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.5, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id,
                "path": f"C:\\work\\{worktree_id}",
                "status": "active",
                "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        return envelope(
            {
                "version": 1,
                "status": "resolved",
                "hostname": "WORKSTATION-01",
                "machine": host,
                "environment": "windows",
                "execution_machine": host,
            },
            "main-wt",
        ), ""

    async def fake_inventory_read(
        project: str, args: list[str], *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        return envelope(helper_context, "helper-wt"), ""

    from agent_bridge.routes import worktree_inventory

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktree_inventory, "read", fake_inventory_read)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        report = await inventory(bound.request, local_only=True)
        wt_source = report["sources"]["worktrees"]
        assert wt_source["completeness"] == "complete"
        assert wt_source["freshness"] == "fresh"
        assert wt_source["diagnostic"] is None
        assert report["complete"] is True
        by_id = {row["worktree_id"]: row for row in report["bridges"]}
        assert set(by_id) == {"main-wt", "helper-wt"}
        assert by_id["main-wt"]["machine"] == host
        assert by_id["helper-wt"]["machine"] == host

        with pytest.raises(BridgeSelectionError) as missing:
            select_bridge(report, "nonexistent-worktree")
        assert (missing.value.status, missing.value.reason) == (404, "bridge_not_found")

        # Foreign contributions still prevent strict absence, without changing
        # what the direct local owner has established.
        for bad_context in (
            {
                "version": 1, "status": "resolved", "hostname": "WORKSTATION-01",
                "machine": "dev-box-1-wsl", "environment": "wsl",
                "execution_machine": "dev-box-1-wsl",
            },
            {
                "version": 1, "status": "resolved", "hostname": "WORKSTATION-01",
                "machine": "workstation-01", "environment": "wsl",
                "execution_machine": "workstation-01",
            },
            {
                "version": 1, "status": "resolved", "hostname": "OTHER-HOST",
                "machine": "other-host", "environment": "windows",
                "execution_machine": "other-host",
            },
            {"version": 1, "status": "unavailable"},
        ):
            helper_context = bad_context
            await cache.crawl(resolver)
            bad_report = await inventory(bound.request, local_only=True)
            assert bad_report["sources"]["worktrees"]["completeness"] == "complete"
            assert bad_report["sources"]["worktrees"]["legacy_diagnostic"] == "execution_identity_mismatch"
            assert bad_report["complete_authoritative"] is True
            assert bad_report["complete"] is False
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_local_worktrees_waits_for_refresh_when_warm_cache_expired(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.bridge_inventory import BridgeSelectionError, select_bridge
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "expired-warm-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Expired Warm",
        hostname="EXPIRED-WARM",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="expired-warm", shell="pwsh")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {"local-demo": AgentConfig(name="local-demo", project="demo-project")},
        {host: local_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    calls = 0

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        nonlocal calls
        calls += 1
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": "EXPIRED-WARM",
                "machine": host, "environment": "windows", "execution_machine": host,
            },
            "projection": {
                "quality": "current", "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.2, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": f"wt-gen-{calls}", "path": f"C:\\work\\wt-gen-{calls}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-wt-gen-{calls}",
            }],
        }), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        first = await inventory(bound.request, local_only=True, project="demo-project")
        assert first["complete"] is True
        assert calls == 1

        # Expire the warm cache past valid_until; next local_only read must wait
        # briefly for the local refresh instead of returning stale 503.
        source_ev = cache._refresh.sources["local-demo"]
        assert source_ev.updated is not None
        source_ev.updated -= 120.0
        source_ev.valid_until = time.monotonic() - 1.0

        refreshed = await inventory(bound.request, local_only=True, project="demo-project")
        assert calls == 2
        assert refreshed["sources"]["worktrees"]["freshness"] == "fresh"
        assert refreshed["sources"]["worktrees"]["completeness"] == "complete"
        assert refreshed["complete"] is True
        assert [row["worktree_id"] for row in refreshed["bridges"]] == ["wt-gen-2"]

        with pytest.raises(BridgeSelectionError) as missing:
            select_bridge(refreshed, "missing-handle")
        assert (missing.value.status, missing.value.reason) == (404, "bridge_not_found")
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_local_only_refresh_runs_during_slow_remote_fleet_crawl_without_clobber(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "local-fast-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Local Fast",
        hostname="LOCAL-FAST",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="local-fast", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-slow-host",
        display_name="Remote Slow",
        hostname="REMOTE-SLOW",
        execution_platform="linux",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-slow", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {
            "local-demo": AgentConfig(name="local-demo", project="demo-project"),
            "remote-slow": AgentConfig(
                name="remote-slow", project="demo-project", host="remote-slow-host",
            ),
        },
        {host: local_machine, "remote-slow-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    remote_started = asyncio.Event()
    release_remote = asyncio.Event()
    local_calls = 0

    def payload(machine_key: str, worktree_id: str, observed_offset_s: float = 0.0) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time() - observed_offset_s,
                "freshness": {"refreshed_age_s": observed_offset_s, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"C:\\work\\{worktree_id}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        nonlocal local_calls
        local_calls += 1
        # First call (part of slow full crawl) is older than the second call (local-only).
        offset = 10.0 if local_calls == 1 else 0.1
        return payload(host, f"local-wt-v{local_calls}", observed_offset_s=offset), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        remote_started.set()
        await release_remote.wait()
        return payload("remote-slow-host", "remote-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        full_task = asyncio.create_task(cache.crawl(resolver))
        await asyncio.wait_for(remote_started.wait(), timeout=2.0)
        assert not full_task.done()

        # Local-only inventory must refresh immediately without waiting on remote-slow.
        local_report = await asyncio.wait_for(
            inventory(bound.request, local_only=True, project="demo-project"),
            timeout=2.0,
        )
        assert not full_task.done()
        assert local_report["complete"] is True
        assert local_report["sources"]["worktrees"]["freshness"] == "fresh"
        assert [row["worktree_id"] for row in local_report["bridges"]] == ["local-wt-v2"]

        # When the slower full crawl finishes later with an older local observation,
        # it must not clobber the fresher local-only rows.
        release_remote.set()
        await asyncio.wait_for(full_task, timeout=2.0)
        after = cache.get_all()
        assert [row.id for row in after["local-demo"]] == ["local-wt-v2"]
        assert [row.id for row in after["remote-slow"]] == ["remote-wt"]
    finally:
        release_remote.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_local_inventory_rejects_conflicting_qualified_hostnames_and_accepts_wsl_fallback(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_inventory, worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    wsl_host = "dev-box-1-wsl"
    local_wsl = MachineConfig(
        key=wsl_host,
        display_name="Dev Box 1 WSL",
        hostname="worker.site-a.example",
        execution_platform="wsl",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="wsl", alias="dev-box-1-wsl", shell="bash")],
    )
    windows_peer = MachineConfig(
        key="dev-box-1",
        display_name="Dev Box 1",
        hostname="worker.site-a.example",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="dev-box-1", shell="pwsh")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_wsl, "wsl"),
    )
    resolver = AgentResolver(
        {"local-main": AgentConfig(name="local-main", project="main-project")},
        {wsl_host: local_wsl, "dev-box-1": windows_peer},
        inventory_sources={
            "inventory:helper-repo": AgentConfig(
                name="inventory:helper-repo", project="helper-repo",
            ),
        },
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    helper_context: dict[str, Any] = {
        "version": 1,
        "status": "resolved",
        "hostname": "worker.site-a.example",
        "machine": "worker.site-a.example",
        "environment": "wsl",
        "execution_machine": "worker.site-a.example-wsl",
    }

    def envelope(ctx: dict[str, Any], worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": ctx,
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.5, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id,
                "path": f"/work/{worktree_id}",
                "status": "active",
                "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        return envelope(
            {
                "version": 1,
                "status": "resolved",
                "hostname": "worker.site-a.example",
                "machine": wsl_host,
                "environment": "wsl",
                "execution_machine": wsl_host,
            },
            "main-wsl-wt",
        ), ""

    async def fake_inventory_read(
        project: str, args: list[str], *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        return envelope(helper_context, "helper-wsl-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktree_inventory, "read", fake_inventory_read)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        # Uncustomized WSL repo reporting <hostname>-wsl matches local WSL daemon.
        ok_report = await inventory(bound.request, local_only=True)
        assert ok_report["complete"] is True
        assert ok_report["sources"]["worktrees"]["diagnostic"] is None
        by_id = {row["worktree_id"]: row for row in ok_report["bridges"]}
        assert set(by_id) == {"main-wsl-wt", "helper-wsl-wt"}
        assert by_id["helper-wsl-wt"]["machine"] == wsl_host

        # Distinct qualified FQDN sharing the same short label must be rejected.
        helper_context = {
            "version": 1,
            "status": "resolved",
            "hostname": "worker.site-b.example",
            "machine": "worker.site-b.example",
            "environment": "wsl",
            "execution_machine": "worker.site-b.example-wsl",
        }
        await cache.crawl(resolver)
        bad_report = await inventory(bound.request, local_only=True)
        assert bad_report["complete"] is False
        assert bad_report["complete_authoritative"] is True
        assert bad_report["sources"]["worktrees"]["legacy_diagnostic"] == "execution_identity_mismatch"
    finally:
        await cache.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["read_failed", "degraded_stale", "circuit_open"])
async def test_superseded_failed_or_degraded_fleet_crawl_cannot_clobber_newer_local_refresh(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "local-resilient-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Local Resilient",
        hostname="LOCAL-RESILIENT",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="local-resilient", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-slow-host",
        display_name="Remote Slow",
        hostname="REMOTE-SLOW",
        execution_platform="linux",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-slow", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {
            "local-demo": AgentConfig(name="local-demo", project="demo-project"),
            "remote-slow": AgentConfig(
                name="remote-slow", project="demo-project", host="remote-slow-host",
            ),
        },
        {host: local_machine, "remote-slow-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    remote_started = asyncio.Event()
    release_remote = asyncio.Event()
    local_attempt = 0

    def payload(machine_key: str, worktree_id: str, *, stale: bool = False) -> str:
        age = 120.0 if stale else 0.1
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time() - age,
                "freshness": {"refreshed_age_s": age, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"C:\\work\\{worktree_id}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        nonlocal local_attempt
        local_attempt += 1
        # The first call belongs to the older full crawl and fails/degrades;
        # later calls belong to the newer local-only refresh and succeed.
        if failure_mode != "circuit_open" and (
            local_attempt == 1 or (failure_mode == "read_failed" and local_attempt == 2)
        ):
            if failure_mode == "read_failed":
                return None, "transient read error"
            return payload(host, "stale-wt", stale=True), ""
        return payload(host, "fresh-local-wt", stale=False), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        remote_started.set()
        await release_remote.wait()
        return payload("remote-slow-host", "remote-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        if failure_mode == "circuit_open":
            # Open circuit for local-demo so the full crawl gets early source-circuit-open.
            admission = cache._refresh._admission("local-demo")
            admission.retry_at = time.monotonic() + 60.0
        full_task = asyncio.create_task(cache.crawl(resolver))
        await asyncio.wait_for(remote_started.wait(), timeout=2.0)
        if failure_mode == "circuit_open":
            # Cooldown expires before the newer local-only refresh runs.
            cache._refresh._admission("local-demo").retry_at = None

        # Run a newer local-only refresh while the older full crawl is blocked on remote SSH.
        local_report = await asyncio.wait_for(
            inventory(bound.request, local_only=True, project="demo-project"),
            timeout=2.0,
        )
        assert local_report["complete"] is True
        assert local_report["sources"]["worktrees"]["freshness"] == "fresh"
        assert [row["worktree_id"] for row in local_report["bridges"]] == ["fresh-local-wt"]

        # Releasing the older full crawl must not clobber local-demo with its buffered error/stale read.
        release_remote.set()
        await asyncio.wait_for(full_task, timeout=2.0)
        after = await inventory(bound.request, local_only=True, project="demo-project")
        assert after["complete"] is True
        assert after["sources"]["worktrees"]["freshness"] == "fresh"
        assert after["sources"]["worktrees"]["completeness"] == "complete"
        assert [row["worktree_id"] for row in after["bridges"]] == ["fresh-local-wt"]
    finally:
        release_remote.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_live_refresh_unsupported_reports_partial_even_when_newer_local_refresh_succeeds(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "live-outcome-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Live Outcome",
        hostname="LIVE-OUTCOME",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="live-outcome", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-live-host",
        display_name="Remote Live",
        hostname="REMOTE-LIVE",
        execution_platform="linux",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-live", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {
            "local-demo": AgentConfig(name="local-demo", project="demo-project"),
            "remote-slow": AgentConfig(
                name="remote-slow", project="demo-project", host="remote-live-host",
            ),
        },
        {host: local_machine, "remote-live-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    remote_started = asyncio.Event()
    release_remote = asyncio.Event()

    def payload(machine_key: str, worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.1, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"C:\\work\\{worktree_id}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        if args and "--fresh" in args:
            return None, "error: unrecognized arguments: --fresh"
        return payload(host, "passive-local-wt"), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        remote_started.set()
        await release_remote.wait()
        return payload("remote-live-host", "remote-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        live_task = asyncio.create_task(cache.refresh_live())
        await asyncio.wait_for(remote_started.wait(), timeout=2.0)

        # A newer passive local-only refresh succeeds while refresh_live() waits on remote.
        local_report = await asyncio.wait_for(
            inventory(bound.request, local_only=True, project="demo-project"),
            timeout=2.0,
        )
        assert local_report["complete"] is True
        assert [row["worktree_id"] for row in local_report["bridges"]] == ["passive-local-wt"]

        release_remote.set()
        live_result = await asyncio.wait_for(live_task, timeout=2.0)
        # The explicit live refresh was rejected on local-demo and must report partial,
        # while the newer passive local cache stays complete and uncorrupted.
        assert live_result["outcome"] == "partial"
        after = await inventory(bound.request, local_only=True, project="demo-project")
        assert after["complete"] is True
        assert after["sources"]["worktrees"]["completeness"] == "complete"
        assert [row["worktree_id"] for row in after["bridges"]] == ["passive-local-wt"]
    finally:
        release_remote.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_queued_full_crawl_local_read_after_semaphore_admission_wins_over_earlier_local_refresh(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "queued-local-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Queued Local",
        hostname="QUEUED-LOCAL",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="queued-local", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-first-host",
        display_name="Remote First",
        hostname="REMOTE-FIRST",
        execution_platform="linux",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-first", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    # Order remote-first ahead of local-second with concurrency=1 so local-second
    # waits on the semaphore until remote-first finishes.
    resolver = AgentResolver(
        {
            "remote-first": AgentConfig(
                name="remote-first", project="demo-project", host="remote-first-host",
            ),
            "local-second": AgentConfig(name="local-second", project="demo-project"),
        },
        {host: local_machine, "remote-first-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0, max_crawl_concurrency=1)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    remote_started = asyncio.Event()
    release_remote = asyncio.Event()
    local_reads = 0

    def payload(machine_key: str, worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.1, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"C:\\work\\{worktree_id}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        nonlocal local_reads
        local_reads += 1
        if local_reads == 1:
            return payload(host, "earlier-local-wt"), ""
        return payload(host, "later-queued-full-wt"), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        remote_started.set()
        await release_remote.wait()
        return payload("remote-first-host", "remote-wt"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        full_task = asyncio.create_task(cache.crawl(resolver))
        await asyncio.wait_for(remote_started.wait(), timeout=2.0)

        # Earlier local-only refresh runs while local-second in full_task is still queued.
        earlier = await asyncio.wait_for(
            inventory(bound.request, local_only=True, project="demo-project"),
            timeout=2.0,
        )
        assert [row["worktree_id"] for row in earlier["bridges"]] == ["earlier-local-wt"]

        # Now release remote-first so local-second enters the semaphore and reads AFTER earlier.
        release_remote.set()
        await asyncio.wait_for(full_task, timeout=2.0)
        assert local_reads == 2
        after = cache.get_all()
        assert [row.id for row in after["local-second"]] == ["later-queued-full-wt"]
    finally:
        release_remote.set()
        await cache.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("fleet_publishes_first", [False, True])
async def test_in_flight_recovery_probe_refusal_does_not_overwrite_recovered_local_evidence(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
    fleet_publishes_first: bool,
) -> None:
    import asyncio
    import time
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.routes import worktree_refresh, worktrees
    from agent_bridge.topology import MachineConfig, SshEnvironment

    bound = metadata_boundary
    state = bound.request.app.state
    host = "probe-recovery-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Probe Recovery",
        hostname="PROBE-RECOVERY",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="probe-recovery", shell="pwsh")],
    )
    remote_machine = MachineConfig(
        key="remote-probe-host",
        display_name="Remote Probe",
        hostname="REMOTE-PROBE",
        execution_platform="linux",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="linux", alias="remote-probe", shell="bash")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {
            "remote-first": AgentConfig(
                name="remote-first", project="demo-project", host="remote-probe-host",
            ),
            "local-demo": AgentConfig(name="local-demo", project="demo-project"),
            "remote-second": AgentConfig(
                name="remote-second", project="demo-project", host="remote-probe-host",
            ),
        },
        {host: local_machine, "remote-probe-host": remote_machine},
    )
    cache = worktrees.WorktreeDiscoveryCache(interval=0, max_crawl_concurrency=1)
    cache.start(resolver)
    state.resolver = resolver
    state.worktree_discovery_cache = cache

    local_probing = asyncio.Event()
    release_local = asyncio.Event()
    remote1_started = asyncio.Event()
    release_remote1 = asyncio.Event()
    remote2_started = asyncio.Event()
    release_remote2 = asyncio.Event()
    ssh_calls = 0

    def payload(machine_key: str, worktree_id: str) -> str:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1, "status": "resolved", "hostname": machine_key.upper(),
                "machine": machine_key, "environment": "windows", "execution_machine": machine_key,
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.1, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": worktree_id, "path": f"C:\\work\\{worktree_id}",
                "status": "active", "session_count": 1,
                "last_session_id": f"native-{worktree_id}",
            }],
        })

    async def fake_local_ex(
        project: str, args: list[str] | None = None, *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        local_probing.set()
        await release_local.wait()
        return payload(host, "recovered-wt"), ""

    async def fake_ssh_ex(
        host: str | None = None,
        user: str | None = None,
        project: str = "",
        args: list[str] | None = None,
        *,
        timeout: float | None = None,
        ssh_shell: str | None = None,
    ) -> tuple[str | None, str]:
        nonlocal ssh_calls
        ssh_calls += 1
        if ssh_calls == 1:
            remote1_started.set()
            await release_remote1.wait()
            return payload("remote-probe-host", "remote-wt-1"), ""
        remote2_started.set()
        await release_remote2.wait()
        return payload("remote-probe-host", "remote-wt-2"), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", fake_local_ex)
    monkeypatch.setattr(worktrees, "_run_ssh_ex", fake_ssh_ex)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        # Put local-demo in a probe-due cooldown state (retry_at elapsed).
        admission = cache._refresh._admission("local-demo")
        admission.retry_at = time.monotonic() - 1.0

        # Start fleet crawl first; remote-first holds the single semaphore slot so
        # local-demo has NOT claimed probing=True yet.
        full_task = asyncio.create_task(cache.crawl(resolver))
        await asyncio.wait_for(remote1_started.wait(), timeout=2.0)
        assert admission.probing is False

        # Local-only refresh runs its recovery probe immediately (probing=True at T1).
        local_task = cache.warm_local_if_stale({"local-demo"})
        assert local_task is not None
        await asyncio.wait_for(local_probing.wait(), timeout=2.0)
        assert admission.probing is True

        # Release remote-first: full_task's local-demo hits probing=True refusal
        # (source-circuit-open at T2 > T1), then remote-second pauses full_task.
        release_remote1.set()
        await asyncio.wait_for(remote2_started.wait(), timeout=2.0)

        if fleet_publishes_first:
            # Fleet batch publishes its probing=True refusal BEFORE the local probe finishes;
            # the refusal must not advance read ordering or cause the probe to be discarded.
            release_remote2.set()
            await asyncio.wait_for(full_task, timeout=2.0)
            release_local.set()
            await asyncio.wait_for(local_task, timeout=2.0)
            assert not cache._refresh.source_suppressed("local-demo")
        else:
            # Complete the local recovery probe first (closes the circuit & publishes fresh rows).
            release_local.set()
            await asyncio.wait_for(local_task, timeout=2.0)
            assert not cache._refresh.source_suppressed("local-demo")

            # Now release remote-second; full_task's buffered source-circuit-open refusal (T2 > T1)
            # must NOT overwrite the recovered healthy local evidence.
            release_remote2.set()
            await asyncio.wait_for(full_task, timeout=2.0)
        after = await inventory(bound.request, local_only=True, project="demo-project")
        assert after["complete"] is True
        assert after["sources"]["worktrees"]["freshness"] == "fresh"
        assert after["sources"]["worktrees"]["completeness"] == "complete"
        assert after["sources"]["worktrees"]["sources"]["local-demo"]["diagnostic"] is None
        assert [row["worktree_id"] for row in after["bridges"]] == ["recovered-wt"]
    finally:
        release_local.set()
        release_remote1.set()
        release_remote2.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_schema1_worktree_snapshot_preserves_legacy_entry_fields_after_canonicalization(
    metadata_boundary: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from dataclasses import fields as dc_fields
    from agent_bridge import agent_registry
    from agent_bridge.agent_registry import AgentConfig, AgentResolver
    from agent_bridge.bridge_observations import cached_local_worktrees
    from agent_bridge.loop_governance import LoopGovernance
    from agent_bridge.routes import worktree_inventory, worktrees
    from agent_bridge.routes.worktree_entry import WorktreeEntry
    from agent_bridge.topology import MachineConfig, SshEnvironment
    from agent_bridge.worktree_runtime import capture_worktrees, restore_worktrees

    bound = metadata_boundary
    host = "snapshot-host"
    local_machine = MachineConfig(
        key=host,
        display_name="Snapshot Host",
        hostname="WORKSTATION-SNAP",
        execution_platform="windows",
        ssh_ready=True,
        ssh_environments=[SshEnvironment(name="windows", alias="snapshot-host", shell="pwsh")],
    )
    monkeypatch.setattr(
        agent_registry, "_detect_local_machine", lambda *_args: (local_machine, "windows"),
    )
    resolver = AgentResolver(
        {},
        {host: local_machine},
        inventory_sources={
            "inventory:helper-repo": AgentConfig(
                name="inventory:helper-repo", project="helper-repo",
            ),
        },
    )
    governance = LoopGovernance(helper=lambda _checkpoint: {"status": "ready"})
    cache = worktrees.WorktreeDiscoveryCache(interval=0)
    cache.start(resolver, governance=governance)

    async def fake_inventory_read(
        project: str, args: list[str], *, timeout: float | None = None,
    ) -> tuple[str | None, str]:
        return json.dumps({
            "version": 1,
            "ok": True,
            "contract_version": 1,
            "reporting_context": {
                "version": 1,
                "status": "resolved",
                "hostname": "WORKSTATION-SNAP",
                "machine": "workstation-snap",
                "environment": "windows",
                "execution_machine": "workstation-snap",
            },
            "projection": {
                "quality": "current",
                "observed_at": time.time(),
                "freshness": {"refreshed_age_s": 0.2, "bound_s": 90.0},
            },
            "worktrees": [{
                "id": "snap-wt",
                "path": "C:\\work\\snap-wt",
                "status": "active",
                "session_count": 1,
                "last_session_id": "native-snap-wt",
            }],
        }), ""

    monkeypatch.setattr(worktree_inventory, "read", fake_inventory_read)
    try:
        await cache.crawl(resolver)
        snapshot = capture_worktrees(cache, resolver, governance)
        entries_map = snapshot["entries"]
        assert isinstance(entries_map, dict)
        entry_dict = entries_map["inventory:helper-repo"][0]
        assert entry_dict["machine"] == host
        assert "reported_hostname" not in entry_dict
        assert "reported_environment" not in entry_dict
        assert set(entry_dict) == {f.name for f in dc_fields(WorktreeEntry)}

        frozen = restore_worktrees(snapshot, resolver)
        bound.request.app.state.resolver = resolver
        bound.request.app.state.worktree_discovery_cache = frozen
        result = cached_local_worktrees(bound.request, warm=False)
        assert result["discovery"]["completeness"] == "complete"
        assert result["discovery"]["diagnostic"] is None
        assert result["groups"]["inventory:helper-repo"][0]["machine"] == host
        await frozen.stop()
    finally:
        await cache.stop()
