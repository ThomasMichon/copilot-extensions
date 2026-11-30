"""The target projection is a union, never a managed-record inner join."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import worktree_native_resume
from agent_bridge.session_status import SessionStatus
from agent_bridge.routes import worktrees
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import Session, SessionManager
from test_worktree_metadata import metadata_boundary as metadata_boundary  # noqa: F401
from test_worktree_native_resume import boundary as boundary  # noqa: F401

pytestmark = pytest.mark.contract("agent_bridge.target_inventory")


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded", ["stale", "unavailable"])
@pytest.mark.parametrize("inventory_only", [True, False])
@pytest.mark.parametrize("classify", [True, False])
async def test_cold_passive_owner_retains_scoped_native_identity_without_live_hints(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch, degraded: str,
    inventory_only: bool, classify: bool,
) -> None:
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import select_bridge
    from agent_bridge.routes import worktree_inventory
    from fastapi import FastAPI
    import httpx

    bound = metadata_boundary
    source = {"passive": AgentConfig(name="passive", project="example-project")}
    resolver: Any = SimpleNamespace(
        agents={} if inventory_only else source,
        inventory_sources=source if inventory_only else {},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )
    cache = worktrees.WorktreeDiscoveryCache()
    cache._resolver = resolver
    bound.request.app.state.resolver = resolver
    bound.request.app.state.worktree_discovery_cache = cache
    row = {
        **bound.entry.to_dict(), "machine": "fixture-machine",
        "last_session_id": "native-original", "session_count": 1,
        "session_bound_live": True, "session_lock_live": True,
        "mux_session": True, "mux_clients": 1, "mux_attached": True,
    }
    document: dict[str, Any] = {
        "contract_version": 1,
        "projection": {
            "quality": "current", "observed_at": time.time() - 120,
            "freshness": {"bound_s": 90, "refreshed_age_s": 120},
        },
        "worktrees": [row],
    }
    if degraded == "unavailable":
        document["availability"] = {"status": "stale", "reason": "cleanup pending"}
    reads: list[tuple[str, list[str]]] = []

    async def read(project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        reads.append((project, args))
        expected = ["list", "--json", "--passive" if inventory_only else "--mux-details"]
        if classify and not inventory_only:
            expected.append("--classify")
        assert project == "example-project" and args == expected
        return json.dumps(document), ""

    monkeypatch.setattr(worktree_inventory, "read", read)
    monkeypatch.setattr(worktrees, "_run_local_ex", read)
    bound.db.register_live_session(
        "native-original", machine=None, cwd=bound.entry.path, worktree_id=None,
        repo=None, branch=None, pid=None, role=None, now=time.time(),
    )
    try:
        cache._sync_sources(resolver)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=classify)
        app = FastAPI()
        app.state.session_manager = bound.manager
        app.state.resolver = resolver
        app.state.worktree_discovery_cache = cache
        app.include_router(worktree_native_resume.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            response = await api.get("/api/v1/bridges", params={"project": "example-project"})
        assert response.status_code == 200
        report = response.json()
        for selector in (bound.entry.id, "native-original"):
            selected = select_bridge(report, selector)
            assert selected["bridge"]["registered_session_id"] == "native-original"
            assert selected["bridge"]["worktree_id"] == bound.entry.id
            assert selected["bridge"]["machine"] == "fixture-machine"
            assert selected["bridge"]["route"]["handle"] == "native-original"
            assert selected["bridge"]["hosting"] == "mux"
            assert selected["complete"] is False
        evidence = report["sources"]["worktrees"]["sources"]["passive"]
        assert evidence["completeness"] == "incomplete"
        assert evidence["freshness"] != "fresh"
        assert len(reads) == 1
        document["worktrees"] = [{
            **row, "id": "later-workspace", "path": row["path"] + "-later",
            "last_session_id": "later-native",
        }]
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=classify)
        retained = await worktree_native_resume.list_bridges(
            bound.request, project="example-project",
        )
        later = select_bridge(retained, "later-workspace")["bridge"]
        assert later["session_id"] == "later-native"
        assert later["live"] is None
        assert later["status"] == "retained"
        assert later["control"] == "unavailable"
        assert later["control_reason"] == "liveness_unknown"
        later_evidence = retained["sources"]["worktrees"]["sources"]["passive"]
        assert later_evidence["generation"] == 0
        assert later_evidence["completeness"] == "incomplete"
        assert not bound.calls
        bound.manager.start_session.assert_not_called()
        bound.manager.resume_session.assert_not_called()
    finally:
        await cache.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory_only", [True, False])
async def test_passive_degraded_rows_do_not_replace_a_good_snapshot_or_complete_a_refresh(
    monkeypatch: pytest.MonkeyPatch, inventory_only: bool,
) -> None:
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_inventory

    cache = worktrees.WorktreeDiscoveryCache()
    sources = {"passive": AgentConfig(name="passive", project="sample")}
    resolver: Any = SimpleNamespace(
        agents={} if inventory_only else sources,
        inventory_sources=sources if inventory_only else {},
    )
    cache._resolver = resolver
    body: dict[str, Any] = {
        "contract_version": 1,
        "projection": {"quality": "current", "observed_at": time.time() - 12},
        "worktrees": [{"id": "good"}],
    }

    async def source(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        return json.dumps(body), ""

    monkeypatch.setattr(worktree_inventory, "read", source)
    monkeypatch.setattr(worktrees, "_run_local_ex", source)
    try:
        await cache.crawl(resolver)
        before = cache._refresh.metadata()["sources"]["passive"]
        body["worktrees"] = [{"id": "stale-replacement"}]
        body["availability"] = {"status": "stale", "reason": "cleanup pending"}
        await cache.crawl(resolver)
        after = cache._refresh.metadata()["sources"]["passive"]
        assert cache.get_all()["passive"][0].id == "good"
        assert after["generation"] == before["generation"]
        assert after["age_seconds"] >= before["age_seconds"]
        assert after["completeness"] == "incomplete"
        assert after["freshness"] == "stale"
        assert after["diagnostic"] == "source-degraded"
        assert (await cache.refresh_live())["outcome"] == "partial"
        assert cache.get_all()["passive"][0].id == "good"
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_first_target_lookup_and_restart_after_index_loss(metadata_boundary: Any, tmp_path: Any) -> None:
    from agent_bridge.client import BridgeClientError
    from agent_bridge.target_resolution_cli import resolve_workspace

    root = tmp_path / "new-hosts"
    state = metadata_boundary.request.app.state
    for restarting in (False, True):
        state.session_manager = SessionManager(metadata_boundary.db, session_host_state_dir=str(root))
        observed = await worktree_native_resume.list_targets(metadata_boundary.request)
        client = SimpleNamespace(list_targets=lambda: observed)
        if restarting:
            assert observed["sources"]["session_host"]["reason"] == "inventory_missing"
            with pytest.raises(BridgeClientError) as refused:
                resolve_workspace(client, "new-project")
            assert refused.value.status == 503
            assert not (root / "index.json").exists()
        else:
            assert observed["sources"]["session_host"]["availability"] == "available"
            assert resolve_workspace(client, "new-project") is None
            (root / "index.json").unlink()


@pytest.mark.asyncio
async def test_union_keeps_registration_only_and_every_workspace_without_hydrating(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    second = replace(bound.entry, machine="other-machine", path=bound.entry.path + "-other")
    cache._cache = {"example": [bound.entry], "other": [second]}
    bound.request.app.state.worktree_discovery_cache = cache
    bound.request.app.state.resolver.agents["other"] = SimpleNamespace(project="other-project")
    bound.db.register_live_session(
        "extension-only", machine="registered-machine", cwd=None, worktree_id=None,
        repo=None, branch=None, pid=None, role=None, now=time.time(),
    )
    bound.manager._host_index.register(HostRecord("host-only", 12345, 1, 2, extra={"cwd": "/other"}))
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda _record: True)
    before = len(bound.manager.list_sessions())
    result = await worktree_native_resume.list_targets(bound.request)
    assert {(item["kind"], item["handle"]) for item in result["targets"]} == {
        ("live", "extension-only"), ("session_host", "host-only"), ("worktree", bound.entry.id),
    }
    workspaces = [item for item in result["targets"] if item["kind"] == "worktree"]
    assert len(workspaces) == 2
    assert {item["project"] for item in workspaces} == {"example-project", "other-project"}
    assert all(item["worktree"]["session_id"] is None for item in workspaces)
    assert len(bound.manager.list_sessions()) == before == 0
    assert not bound.calls
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_same_control_host_and_managed_registration_share_one_representation(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    target = replace(
        bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id,
    )
    session = bound.manager.import_native_session(target, "native-original", agent_name="example")
    session.status = SessionStatus.IDLE
    bound.manager._host_index.register(HostRecord(
        session.session_id, 12345, 1, 2, extra={"cwd": target.cwd},
    ))
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda _record: True)
    result = await worktree_native_resume.list_targets(bound.request)
    represented = [item for item in result["targets"] if item["handle"] == session.session_id]
    assert len(represented) == 1
    assert represented[0]["sources"] == ["managed", "session_host"]
    assert any(item["kind"] == "worktree" for item in result["targets"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "owner", "project", "path", "transport"])
async def test_duplicate_handle_linkage_requires_the_complete_workspace_scope(
    metadata_boundary: Any, mismatch: str | None,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    other = replace(
        bound.entry, agent_name="other", machine="other-machine", path=bound.entry.path + "-other",
    )
    cache._cache = {"example": [bound.entry], "other": [other]}
    bound.request.app.state.worktree_discovery_cache = cache
    resolver = bound.request.app.state.resolver
    resolver.agents["other"] = SimpleNamespace(project="other-project", host="other-host")
    target = replace(resolver.resolve("example"), worktree_id=bound.entry.id)
    if mismatch == "project":
        target = replace(target, project="different-project")
    elif mismatch == "path":
        target = replace(target, cwd=bound.entry.path + "-different")
    elif mismatch == "transport":
        target = replace(target, type="ssh", host="different-host")
    agent = "foreign-owner" if mismatch == "owner" else "example"
    session = Session("managed-linkage", "existing controller", target, agent_name=agent)
    session.acp_session_id = "native-original"
    session.status = SessionStatus.IDLE
    bound.db.create_session(
        session_id=session.session_id, name=session.name, agent_name=agent, caller_id=None,
        target_dir=target.cwd, target_type=target.type, status=session.status.value,
        now=time.time(), target_json=target.to_json(), acp_session_id=session.acp_session_id,
    )
    bound.manager._sessions[session.session_id] = session
    result = await worktree_native_resume.list_targets(bound.request)
    rows = {item["owner"]: item["worktree"] for item in result["targets"] if item["kind"] == "worktree"}
    assert rows["other"]["session_id"] is None
    assert rows["other"]["acp_session_id"] is None and rows["other"]["session_live"] is False
    assert rows["example"]["session_id"] == (session.session_id if mismatch is None else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor_status", [SessionStatus.STOPPED, SessionStatus.IDLE])
async def test_real_handoff_projection_prefers_live_successor_and_honors_exclusion(
    metadata_boundary: Any, predecessor_status: SessionStatus,
) -> None:
    from agent_bridge.client import BridgeClientError
    from agent_bridge.routes.sessions import _session_info
    from agent_bridge.session_start_cli import _resolve_read_worktree_session
    from agent_bridge.session_targeting_cli import _resolve_target

    bound = metadata_boundary
    target = replace(bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id)
    now = time.time()
    for sid, status, age, selected in [
        ("predecessor", predecessor_status, 1, target),
        ("successor", SessionStatus.IDLE, 0, target),
        ("foreign", SessionStatus.IDLE, 2, replace(target, type="ssh", host="foreign-host")),
    ]:
        session = Session(sid, sid, selected, agent_name="example")
        session.status, session.acp_session_id, session.updated_at = status, "native-" + sid, now + age
        bound.db.create_session(
            session_id=sid, name=sid, agent_name="example", caller_id=None,
            target_dir=selected.cwd, target_type=selected.type, status=status.value,
            now=now + age, target_json=selected.to_json(), acp_session_id=session.acp_session_id,
        )
        bound.manager._sessions[sid] = session
    inventory = await worktree_native_resume.list_targets(bound.request)
    workspace = next(item for item in inventory["targets"] if item["kind"] == "worktree")
    if predecessor_status == SessionStatus.STOPPED:
        assert workspace["worktree"]["session_id"] == "successor"

    def get_session(sid: str) -> dict[str, Any]:
        existing = bound.manager.get_session(sid)
        if existing is None:
            raise BridgeClientError(404, "missing")
        return _session_info(existing, bound.manager).model_dump(mode="json")

    def no_head_probe(_target: str) -> Any:
        raise AssertionError("a qualified successor must not require metadata/head hydration")

    client = SimpleNamespace(
        list_targets=lambda: inventory, get_session=get_session,
        list_sessions=lambda: [get_session(session.session_id) for session in bound.manager.list_sessions()],
        hydrate_worktree=no_head_probe,
    )
    assert _resolve_read_worktree_session(
        client, bound.entry.id, exclude_session_id="predecessor",
    ) == "successor"
    if predecessor_status == SessionStatus.STOPPED:
        assert _resolve_target(client, bound.entry.id) == "successor"
    assert not bound.calls
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_failed_inventory_is_visible_without_losing_other_sources(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    monkeypatch.setattr(cache._refresh, "metadata", lambda: {
        "state": "stale", "error": "owner_unavailable",
    })
    monkeypatch.setattr(bound.manager._host_index, "locked_inventory", lambda: (_ for _ in ()).throw(
        ValueError("controlled incomplete host inventory"),
    ))
    result = await worktree_native_resume.list_targets(bound.request)
    assert result["sources"]["session_host"]["availability"] == "unavailable"
    assert result["sources"]["worktrees"]["error"] == "owner_unavailable"
    assert len(result["targets"]) == 1 and result["targets"][0]["kind"] == "worktree"
    assert not bound.manager.list_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_launch_produced_host_record_without_cwd_is_counted_once(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch, managed: bool,
) -> None:
    from agent_bridge.session_host import registered_inventory

    bound = metadata_boundary
    if managed:
        target = replace(bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id)
        session = bound.manager.import_native_session(target, "native-original", agent_name="example")
        session.status = SessionStatus.IDLE
        sid = session.session_id
    else:
        sid = "indexed-host"
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: f"birth-{pid}")
    spawned = SimpleNamespace(
        local_port=9000, host_pid=123, child_pid=124, protocol_version=1,
        state_file=bound.entry.path + "-host.json", nonce="a" * 64, boundary="local",
    )
    record = bound.manager._register_host_launch(spawned, sid)
    assert "cwd" not in record.extra
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda record: True)
    monkeypatch.setattr(registered_inventory, "registered_hosts", lambda: ([{
        "kind": "session_host", "handle": sid, "sources": ["daemon-instance"],
        "registration": {
            "session_id": sid, "host_pid": 123, "host_process_start_time": "birth-123",
            "cwd": bound.entry.path, "boundary": "local",
        },
    }], {"availability": "available"}))
    result = await worktree_native_resume.list_targets(bound.request)
    hosts = [item for item in result["targets"] if item["kind"] != "worktree"]
    assert len(hosts) == 1
    assert hosts[0]["kind"] == ("managed" if managed else "session_host")
    assert "session_host" in hosts[0]["sources"] and "daemon-instance" in hosts[0]["sources"]


@pytest.mark.asyncio
async def test_blocked_standalone_read_preserves_health_and_coalesces_cancelled_observers(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    import httpx

    from agent_bridge.routes import health
    from agent_bridge.session_host import registered_inventory

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    reads: list[None] = []
    host = {
        "kind": "session_host", "handle": "standalone-native", "sources": ["daemon-instance"],
        "registration": {
            "session_id": "standalone-native", "host_pid": 123,
            "host_process_start_time": "birth-123", "boundary": "local",
            "cwd": "/standalone", "liveness": "observed",
        },
    }

    def blocked() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        reads.append(None)
        entered.set()
        try:
            if not release.wait(10):
                return [], {"availability": "unavailable", "reason": "fixture_deadline"}
            return [host], {"availability": "available"}
        finally:
            finished.set()

    monkeypatch.setattr(registered_inventory, "_READ_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(health, "observe_worktree_writer", lambda: {})
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    app = FastAPI()
    app.state.session_manager = bound.manager
    app.state.resolver = bound.request.app.state.resolver
    app.state.worktree_discovery_cache = cache
    app.include_router(worktree_native_resume.router)
    app.include_router(health.router)
    bound.db.register_live_session(
        "extension-only", machine="fixture-machine", cwd=None, worktree_id=None,
        repo="example-project", branch=None, pid=None, role=None, now=time.time(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture",
    ) as api:
        monkeypatch.setattr(
            registered_inventory, "registered_hosts", lambda: ([], {"availability": "available"}),
        )
        assert (await api.get("/api/v1/targets")).status_code == 200
        assert (await api.get("/health")).status_code == 200
        monkeypatch.setattr(registered_inventory, "registered_hosts", blocked)
        original = asyncio.create_task(api.get("/api/v1/targets"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await api.get("/health")).status_code == 200
            assert not finished.is_set(), "the registry read blocked HTTP handling"
            original.cancel()
            with pytest.raises(asyncio.CancelledError):
                await original
            monkeypatch.setattr(registered_inventory, "_READ_WAIT_SECONDS", .02)
            responses = await asyncio.gather(
                api.get("/api/v1/targets"), api.get("/api/v1/targets"),
            )
            for response in responses:
                report = response.json()
                assert report["sources"]["standalone_session_host"] == {
                    "availability": "unavailable", "reason": "host_observation_pending",
                }
                assert any(item["handle"] == "extension-only" for item in report["targets"])
            assert len(reads) == 1
            release.set()
            assert await asyncio.to_thread(finished.wait, 5)
            recovered = (await api.get("/api/v1/targets")).json()
            assert recovered["sources"]["standalone_session_host"]["availability"] == "available"
            assert any(item["handle"] == "standalone-native" for item in recovered["targets"])
            assert not bound.calls
            bound.manager.start_session.assert_not_called()
            bound.manager.resume_session.assert_not_called()
        finally:
            release.set()
            if not original.done():
                original.cancel()
            await asyncio.gather(original, return_exceptions=True)
            assert await asyncio.to_thread(finished.wait, 5)


@pytest.mark.asyncio
async def test_standalone_observation_error_preserves_other_inventory_sources(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host import registered_inventory

    def unavailable() -> Any:
        raise OSError("controlled registry read failure")

    monkeypatch.setattr(registered_inventory, "registered_hosts", unavailable)
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    report = await worktree_native_resume.list_targets(bound.request)
    assert report["sources"]["standalone_session_host"] == {
        "availability": "unavailable", "reason": "OSError",
    }
    assert any(item["kind"] == "worktree" for item in report["targets"])
    assert not bound.calls
