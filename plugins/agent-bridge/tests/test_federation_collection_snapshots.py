"""Verify that independent owner observations survive partial discovery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI, HTTPException

from agent_bridge.agent_registry import AgentConfig, AgentResolver
from agent_bridge.events import EventLog
from agent_bridge.federation_config import FederationSpokeConfig
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.federation_store import FederationHubStore
from agent_bridge.federation_wire import (
    COLLECTION_SNAPSHOTS,
    HelloAckFrame,
    LiveSessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from agent_bridge.routes import worktrees
from agent_bridge.routes.worktree_refresh import DiscoveryReadError


@pytest.fixture
def snapshot_app(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FastAPI, dict[str, Any]]:
    app = FastAPI()
    data: dict[str, Any] = {
        "worktrees_complete": True, "sessions_available": True, "live_available": True,
        "rows": [], "loopback_rows": [], "loopback_cold": False, "warm_calls": [],
        "live_count": 5, "inventory_rows": [], "inventory_complete": True,
        "expected_owners": {"local-0", "local-1"},
        "live_registered_at": 100.0,
    }
    candidates = {
        f"local-{i}": SimpleNamespace(
            name=f"local-{i}", host="local" if i == 1 else None, provider=None,
            spawnable_as_target=True, project="example", worktree_discovery=i <= 1,
            spawn_command=None,
        )
        for i in range(8)
    }
    candidates["remote"] = SimpleNamespace(
        name="remote", host="other.example.test", provider=None, spawnable_as_target=True,
        project="foreign", worktree_discovery=True, spawn_command=None,
    )
    candidates["carrier"] = SimpleNamespace(
        name="carrier", host="carrier.example.test", provider=None, spawnable_as_target=False,
        project="example", worktree_discovery=True, spawn_command=["fixture-carrier"],
    )
    app.state.resolver = SimpleNamespace(
        agents=candidates,
        inventory_sources={},
        _local_machine=SimpleNamespace(key="local"),
        _agent_to_dict=lambda config: {"name": config.name, "env": {"FIXTURE": "unused"}},
        _is_local_loopback_agent=lambda cfg: cfg.host in {"local", "carrier.example.test"},
        resolve=lambda _name: pytest.fail("an inventory observation must not prepare a spawn"),
    )

    class LocalCache:
        def warm_local_if_stale(
            self, owners: set[str], *, transport_free: bool,
        ) -> asyncio.Task[None] | None:
            assert transport_free and owners == data["expected_owners"]
            data["warm_calls"].append(set(owners))
            if not data["loopback_cold"]:
                return None

            async def warm() -> None:
                data["loopback_cold"] = False

            return asyncio.create_task(warm())

        def get_all(self) -> dict[str, Any]:
            foreign = {
                f"remote-{group}": [{"id": f"wt-{i}"} for i in range(group, 319, 6)]
                for group in range(6)
            }
            return {
                owner: [
                    SimpleNamespace(
                        id=row["id"],
                        machine="local" if owner in data["expected_owners"] else "remote",
                        to_dict=lambda row=row: dict(row),
                    )
                    for row in rows
                ]
                for owner, rows in {
                    **foreign, "local-0": data["rows"], "local-1": data["loopback_rows"],
                    "inventory-only": data["inventory_rows"],
                }.items()
            }

    def metadata() -> dict[str, Any]:
        fresh = {"completeness": "complete", "freshness": "fresh"}
        missing = {"completeness": "incomplete", "freshness": "stale"}
        return {"sources": {
            **{f"remote-{n}": missing for n in range(6)},
            "carrier": missing,
            "local-0": fresh if data["worktrees_complete"] else missing,
            "local-1": missing if data["loopback_cold"] else fresh,
            "inventory-only": fresh if data["inventory_complete"] else missing,
        }}

    cache = LocalCache()
    monkeypatch.setattr(cache, "_refresh", SimpleNamespace(metadata=metadata), raising=False)
    monkeypatch.setattr(worktrees, "cache_for_app", lambda _app: cache)

    @app.get("/api/v1/sessions")
    async def managed() -> dict[str, Any]:
        if not data["sessions_available"]:
            raise HTTPException(503)
        return {"sessions": [{"session_id": "managed-1"}]}

    @app.get("/api/v1/live-sessions")
    async def live() -> dict[str, Any]:
        if not data["live_available"]:
            raise HTTPException(503)
        return {"live_sessions": [
            {"session_id": f"live-{i}", "registered_at": data["live_registered_at"]}
            for i in range(data["live_count"])
        ]}

    @app.get("/api/v1/worktrees")
    @app.get("/api/v1/agents")
    async def broad() -> None:
        pytest.fail("federation must not enter the broad discovery routes")

    return app, data


def _runtime(app: FastAPI) -> FederationSpokeRuntime:
    config = FederationSpokeConfig(endpoint="https://hub.example.test", spoke_id="spoke")
    return FederationSpokeRuntime(app, config)


@pytest.mark.asyncio
async def test_partial_worktrees_dont_suppress_local_agents_or_registrations(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data["worktrees_complete"] = False
    runtime = _runtime(app)
    store = FederationHubStore()
    ack = store.register_spoke(runtime.client._build_hello())
    assert ack.capabilities and COLLECTION_SNAPSHOTS in ack.capabilities
    # Drive just the initial snapshot, without the periodic freshness publisher.
    await runtime._handle_connected(ack.model_copy(update={
        "capabilities": {COLLECTION_SNAPSHOTS: 1},
    }))
    frame = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(frame, SnapshotFrame)
    assert store.apply_snapshot(frame)
    summary = store.list_spokes()[0]
    assert summary["counts"] == {"agents": 8, "worktrees": 0, "sessions": 1, "live_sessions": 5}
    assert summary["collection_completeness"] == {
        "agents": "complete", "worktrees": "incomplete",
        "sessions": "complete", "live_sessions": "complete",
    }
    assert all("env" not in row for row in frame.agents)
    assert "local-1" in {row["name"] for row in frame.agents}


@pytest.mark.asyncio
async def test_unavailable_buckets_keep_last_good_state_until_authoritative_recovery(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data["rows"] = [{"id": "owned-1"}]
    runtime = _runtime(app)
    store = FederationHubStore()
    store.register_spoke(runtime.client._build_hello())
    first = await runtime.collect_snapshot()
    assert store.apply_snapshot(first)
    assert {row["id"] for row in store.list_worktrees()} == {"owned-1"}

    data.update(worktrees_complete=False, sessions_available=False)
    partial = await runtime.collect_snapshot()
    assert store.apply_snapshot(partial)
    summary = store.list_spokes()[0]
    assert summary["counts"]["worktrees"] == summary["counts"]["sessions"] == 1
    assert summary["collection_completeness"]["worktrees"] == "incomplete"
    assert summary["collection_completeness"]["sessions"] == "incomplete"
    assert summary["counts"]["live_sessions"] == 5

    data.update(worktrees_complete=True, sessions_available=True, rows=[])
    assert store.apply_snapshot(await runtime.collect_snapshot())
    assert not store.list_worktrees()
    assert store.list_spokes()[0]["collection_completeness"]["worktrees"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("loopback,cold", [(True, False), (True, True), (False, False)])
async def test_loopback_warming_projects_and_deduplicates_only_native_owners(
    snapshot_app: tuple[FastAPI, dict[str, Any]], loopback: bool, cold: bool,
) -> None:
    app, data = snapshot_app
    if not loopback:
        app.state.resolver.agents["local-1"].host = None
    data.update(
        loopback_cold=cold,
        rows=[{"id": "same", "path": "/repo/same"}],
        loopback_rows=[
            {"id": "same", "path": "/repo/same"},
            {"id": "loopback-only", "path": "/repo/loopback"},
        ],
    )
    frame = await _runtime(app).collect_snapshot()
    assert frame.completeness and frame.completeness.worktrees == "complete"
    assert data["warm_calls"] == [{"local-0", "local-1"}]
    assert not data["loopback_cold"]
    assert {row["id"]: row["agent"] for row in frame.worktrees} == {
        "same": "local-0", "loopback-only": "local-1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled_roster", [False, True])
async def test_registered_inventory_without_a_spawn_agent_remains_authoritative(
    snapshot_app: tuple[FastAPI, dict[str, Any]], enabled_roster: bool,
) -> None:
    app, data = snapshot_app
    app.state.resolver.inventory_sources["inventory-only"] = SimpleNamespace(
        name="inventory-only", host=None, provider=None, project="inventory",
        worktree_discovery=True, spawn_command=None,
    )
    if not enabled_roster:
        app.state.resolver.agents.clear()
        data["expected_owners"] = set()
    data["expected_owners"].add("inventory-only")
    data["inventory_rows"] = [{"id": "inventory-row"}]
    frame = await _runtime(app).collect_snapshot()
    assert frame.completeness and frame.completeness.worktrees == "complete"
    assert {row["id"] for row in frame.worktrees} == {"inventory-row"}
    assert len(frame.agents) == (8 if enabled_roster else 0)
    assert all(row["name"] != "inventory-only" for row in frame.agents)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_partial_local_worktrees_reach_cold_hub_and_preserve_unobserved_rows(
    snapshot_app: tuple[FastAPI, dict[str, Any]], legacy: bool,
) -> None:
    app, data = snapshot_app
    app.state.resolver.inventory_sources["inventory-only"] = AgentConfig(
        name="inventory-only", project="inventory", worktree_discovery=True,
    )
    data["expected_owners"].add("inventory-only")
    data.update(
        rows=[{"id": "owned-1", "path": "/first"}],
        inventory_rows=[{"id": "unconfirmed"}],
        inventory_complete=False,
    )
    runtime = _runtime(app)
    runtime.client._connected_event.set()
    store = FederationHubStore()
    capabilities = {} if legacy else {COLLECTION_SNAPSHOTS: 1}
    hello = runtime.client._build_hello().model_copy(update={"capabilities": capabilities})
    ack = store.register_spoke(hello).model_copy(update={"capabilities": capabilities})

    def apply_delivered() -> None:
        while not runtime.client._outbound.empty():
            frame = parse_wire_frame(runtime.client._outbound.get_nowait())
            if isinstance(frame, SnapshotFrame):
                assert not legacy
                assert store.apply_snapshot(frame)
            else:
                assert isinstance(frame, StateDeltaFrame)
                assert store.apply_delta(frame)

    await runtime._handle_connected(ack)
    apply_delivered()
    assert {row["id"] for row in store.list_worktrees()} == {"owned-1"}
    if not legacy:
        assert store.list_spokes()[0]["collection_completeness"]["worktrees"] == "incomplete"

    data.update(rows=[{"id": "owned-1", "path": "/elsewhere"}, {"id": "owned-2"}])
    await runtime._sync_once()
    apply_delivered()
    assert {row["id"]: row.get("path") for row in store.list_worktrees()} == {
        "owned-1": "/first", "owned-2": None,
    }

    data.update(
        rows=[{"id": "owned-2"}],
        inventory_complete=True,
        inventory_rows=[{"id": "confirmed"}],
    )
    await runtime._sync_once()
    apply_delivered()
    assert {row["id"] for row in store.list_worktrees()} == {"owned-2", "confirmed"}
    if not legacy:
        assert store.list_spokes()[0]["collection_completeness"]["worktrees"] == "complete"


@pytest.mark.asyncio
async def test_conflicting_native_paths_are_not_coalesced_as_authoritative(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data.update(
        rows=[{"id": "collision", "path": "/repo/first"}],
        loopback_rows=[{"id": "collision", "path": "/repo/second"}],
    )
    frame = await _runtime(app).collect_snapshot()
    assert frame.completeness and frame.completeness.worktrees == "incomplete"
    assert not frame.worktrees and len(frame.live_sessions) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["agents", "worktrees", "sessions", "live_sessions"])
async def test_each_local_source_can_fail_without_suppressing_the_others(
    snapshot_app: tuple[FastAPI, dict[str, Any]], unavailable: str,
) -> None:
    app, data = snapshot_app
    data["rows"] = [{"id": "owned-1"}]
    if unavailable == "agents":
        app.state.topology_ready = False
    elif unavailable == "worktrees":
        data["worktrees_complete"] = False
    elif unavailable == "sessions":
        data["sessions_available"] = False
    else:
        data["live_available"] = False
    runtime = _runtime(app)
    frame = await runtime.collect_snapshot()
    assert frame.completeness is not None
    expected_counts = {"agents": 8, "worktrees": 1, "sessions": 1, "live_sessions": 5}
    for collection, status in frame.completeness.model_dump().items():
        assert status == ("incomplete" if collection == unavailable else "complete")
        assert len(getattr(frame, collection)) == (
            0 if collection == unavailable else expected_counts[collection]
        )


@pytest.mark.asyncio
async def test_legacy_hub_gets_safe_deltas_not_destructive_partial_snapshots(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data["worktrees_complete"] = False
    runtime = _runtime(app)
    ack = HelloAckFrame(hub_id="legacy", hub_epoch="generation")
    await runtime._handle_connected(ack)
    sent: list[StateDeltaFrame] = []
    while not runtime.client._outbound.empty():
        frame = parse_wire_frame(runtime.client._outbound.get_nowait())
        assert isinstance(frame, StateDeltaFrame)
        sent.append(frame)
    assert {frame.kind for frame in sent} == {"agent", "session", "live_session"}
    assert all(frame.action == "upsert" for frame in sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["queue_overflow", "disconnect"])
async def test_legacy_replays_unconfirmed_removal_with_a_different_collection_incomplete(
    snapshot_app: tuple[FastAPI, dict[str, Any]], interruption: str,
) -> None:
    app, data = snapshot_app
    data["worktrees_complete"] = False
    runtime = _runtime(app)
    store = FederationHubStore()
    hello = runtime.client._build_hello().model_copy(update={"capabilities": {}})
    ack = store.register_spoke(hello)

    def apply_delivered() -> None:
        while not runtime.client._outbound.empty():
            frame = parse_wire_frame(runtime.client._outbound.get_nowait())
            assert isinstance(frame, StateDeltaFrame)
            assert store.apply_delta(frame)

    await runtime._handle_connected(ack)
    apply_delivered()
    assert store.list_spokes()[0]["counts"]["live_sessions"] == 5

    data["live_count"] = 4
    original_queue = runtime.client._outbound
    if interruption == "queue_overflow":
        runtime.client._outbound = asyncio.Queue(maxsize=1)
        runtime.client._outbound.put_nowait({"type": "sentinel"})
    runtime._publish_collection_deltas(await runtime.collect_snapshot())
    if interruption == "queue_overflow":
        assert runtime.client.consume_overflow_flag()
        runtime.client._outbound = original_queue
    else:
        runtime.client._clear_outbound()
    assert store.list_spokes()[0]["counts"]["live_sessions"] == 5

    await runtime._handle_connected(ack)
    apply_delivered()
    assert store.list_spokes()[0]["counts"]["live_sessions"] == 4


@pytest.mark.asyncio
async def test_large_legacy_replay_resumes_after_queue_capacity_drains(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data.update(worktrees_complete=False, live_count=2200)
    runtime = _runtime(app)
    assert runtime.client._outbound.maxsize < data["live_count"]
    runtime.client._connected_event.set()
    await runtime._handle_connected(HelloAckFrame(hub_id="legacy", hub_epoch="generation"))
    assert runtime.client._outbound.qsize() < data["live_count"]
    seen: list[str] = []
    for _ in range(20):
        while not runtime.client._outbound.empty():
            frame = parse_wire_frame(runtime.client._outbound.get_nowait())
            assert isinstance(frame, StateDeltaFrame) and frame.action == "upsert"
            if frame.kind == "live_session":
                seen.append(frame.key)
        if not runtime._snapshot_pending:
            break
        await runtime._sync_once()
    assert not runtime._snapshot_pending
    assert seen == [f"live-{i}" for i in range(data["live_count"])]


@pytest.mark.asyncio
async def test_shutdown_between_replay_batches_does_not_restore_live_registration(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data.update(worktrees_complete=False, live_count=300)
    runtime = _runtime(app)
    store = FederationHubStore()
    hello = runtime.client._build_hello().model_copy(update={"capabilities": {}})
    runtime.client._connected_event.set()
    await runtime._handle_connected(store.register_spoke(hello))
    terminal_id = "live-299"
    assert any(frame.key == terminal_id for frame in runtime._legacy_replay.pending)
    data["live_count"] = 299
    runtime.notify_live_session_ended(terminal_id)

    ended = False
    for _ in range(5):
        while not runtime.client._outbound.empty():
            frame = parse_wire_frame(runtime.client._outbound.get_nowait())
            if isinstance(frame, StateDeltaFrame):
                assert not (frame.key == terminal_id and frame.action == "upsert")
                assert store.apply_delta(frame)
            else:
                assert isinstance(frame, LiveSessionEventFrame)
                assert frame.session_id == terminal_id and frame.event == "session_ended"
                ended = True
        if not runtime._snapshot_pending:
            break
        await runtime._sync_once()
    assert ended and not runtime._snapshot_pending
    assert store.list_spokes()[0]["counts"]["live_sessions"] == 299


@pytest.mark.asyncio
async def test_same_id_can_register_again_after_terminal_delivery_without_reconnect(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    data.update(worktrees_complete=False, live_count=1)
    runtime = _runtime(app)
    store = FederationHubStore()
    ack = store.register_spoke(runtime.client._build_hello())
    runtime.client._connected_event.set()
    await runtime._handle_connected(ack.model_copy(update={
        "capabilities": {COLLECTION_SNAPSHOTS: 1},
    }))
    frame = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(frame, SnapshotFrame) and store.apply_snapshot(frame)

    runtime.notify_live_session_ended("live-0", registered_at=100.0)
    ended = parse_wire_frame(runtime.client._outbound.get_nowait())
    removed = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(ended, LiveSessionEventFrame) and ended.event == "session_ended"
    assert isinstance(removed, StateDeltaFrame) and store.apply_delta(removed)
    assert (await runtime.collect_snapshot()).live_sessions == []

    data["live_registered_at"] = 101.0
    await runtime._sync_once()
    restored = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(restored, StateDeltaFrame) and restored.action == "upsert"
    assert store.apply_delta(restored) and restored.epoch == frame.epoch
    assert [row["registered_at"] for row in store.list_live_sessions()] == [101.0]


@pytest.mark.asyncio
async def test_same_id_new_continuity_does_not_replay_the_old_terminal_cursor(
    snapshot_app: tuple[FastAPI, dict[str, Any]],
) -> None:
    app, data = snapshot_app
    session_id = "live-0"
    data.update(worktrees_complete=False, live_count=1)
    log = EventLog(session_id=session_id)
    app.state.live_event_store = SimpleNamespace(get=lambda _sid: log)
    runtime = _runtime(app)
    store = FederationHubStore()
    acknowledged = {"capabilities": {COLLECTION_SNAPSHOTS: 1}}
    ack = store.register_spoke(runtime.client._build_hello())
    runtime.client._connected_event.set()
    await runtime._handle_connected(ack.model_copy(update=acknowledged))
    frame = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(frame, SnapshotFrame) and store.apply_snapshot(frame)

    for i in range(5):
        log.append("agent_message", {"content": f"old-{i}"})
    await runtime._pump_events_once()
    while not runtime.client._outbound.empty():
        event = parse_wire_frame(runtime.client._outbound.get_nowait())
        assert isinstance(event, LiveSessionEventFrame)
        assert store.ingest_live_event(event) is not None
    runtime.notify_live_session_ended(session_id, registered_at=100.0)
    while not runtime.client._outbound.empty():
        event = parse_wire_frame(runtime.client._outbound.get_nowait())
        if isinstance(event, StateDeltaFrame):
            assert store.apply_delta(event)
        else:
            assert isinstance(event, LiveSessionEventFrame) and event.seq == 6
            assert store.ingest_live_event(event) is not None

    data["live_registered_at"] = 101.0
    log = EventLog(session_id=session_id)
    for i in range(6):
        log.append("agent_message", {"content": f"new-{i}"})
    await runtime._sync_once()
    accepted = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(accepted, StateDeltaFrame) and store.apply_delta(accepted)
    await runtime._pump_events_once()
    assert runtime.epoch != frame.epoch and runtime.client._reconnect_event.is_set()

    runtime.client._connected_event.clear()
    runtime.client._reconnect_event.clear()
    runtime.client._clear_outbound()
    ack = store.register_spoke(runtime.client._build_hello())
    assert not ack.live_cursors
    runtime.client._connected_event.set()
    await runtime._handle_connected(ack.model_copy(update=acknowledged))
    restored = parse_wire_frame(runtime.client._outbound.get_nowait())
    assert isinstance(restored, SnapshotFrame) and store.apply_snapshot(restored)
    await runtime._pump_events_once()
    received = []
    while not runtime.client._outbound.empty():
        event = parse_wire_frame(runtime.client._outbound.get_nowait())
        assert isinstance(event, LiveSessionEventFrame)
        assert store.ingest_live_event(event) is not None
        received.append((event.seq, event.event, event.data["content"]))
    assert received == [(i + 1, "agent_message", f"new-{i}") for i in range(6)]
    assert [row["registered_at"] for row in store.list_live_sessions()] == [101.0]


@pytest.mark.asyncio
async def test_transport_free_crawl_refuses_ssh_if_owner_changes_after_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ssh(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("transport-free worktree observation attempted SSH")

    monkeypatch.setattr(worktrees, "_run_ssh_ex", ssh)
    cache = worktrees.WorktreeDiscoveryCache()
    config = AgentConfig(name="formerly-local", project="example", host="other.example.test")
    resolver = cast(AgentResolver, SimpleNamespace(
        _is_local_loopback_agent=lambda cfg: False,
        resolve=lambda _name: pytest.fail("a transport-free crawl must not prepare a spawn"),
    ))
    with pytest.raises(DiscoveryReadError, match="source-unavailable"):
        await cache._crawl_agent("formerly-local", config, resolver, transport_free=True)
