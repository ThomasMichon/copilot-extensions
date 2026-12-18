"""Verify that independent owner observations survive partial discovery."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException

from agent_bridge import bridge_observations
from agent_bridge.federation_config import FederationSpokeConfig
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.federation_store import FederationHubStore
from agent_bridge.federation_wire import (
    COLLECTION_SNAPSHOTS,
    HelloAckFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from agent_bridge.routes import worktree_refresh


@pytest.fixture
def snapshot_app(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FastAPI, dict[str, Any]]:
    app = FastAPI()
    data: dict[str, Any] = {
        "worktrees_complete": True, "sessions_available": True, "live_available": True, "rows": [],
    }
    candidates = {
        f"local-{i}": SimpleNamespace(
            name=f"local-{i}", host=None, provider=None, spawnable_as_target=True,
        )
        for i in range(8)
    }
    candidates["remote"] = SimpleNamespace(
        name="remote", host="other.example.test", provider=None, spawnable_as_target=True,
    )
    app.state.resolver = SimpleNamespace(
        agents=candidates,
        _agent_to_dict=lambda config: {"name": config.name, "env": {"FIXTURE": "unused"}},
    )
    monkeypatch.setattr(worktree_refresh, "worktree_sources", lambda resolver: candidates)

    async def scoped(_request: Any, *, transport_free: bool) -> dict[str, Any]:
        assert transport_free
        if not data["worktrees_complete"]:
            return {
                "groups": {
                    f"remote-{group}": [
                        {"id": f"wt-{i}"} for i in range(group, 319, 6)
                    ]
                    for group in range(6)
                },
                "discovery": {
                    "completeness": "incomplete", "freshness": "stale",
                    "sources": {f"remote-{n}": {"completeness": "incomplete"} for n in range(6)},
                },
            }
        return {
            "groups": {"local-0": data["rows"], "remote": [{"id": "not-owned"}]},
            "discovery": {
                "completeness": "complete", "freshness": "fresh",
                "sources": {
                    "local-0": {"authoritative": True}, "remote": {"authoritative": False},
                },
            },
        }

    monkeypatch.setattr(bridge_observations, "local_worktrees", scoped)

    @app.get("/api/v1/sessions")
    async def managed() -> dict[str, Any]:
        if not data["sessions_available"]:
            raise HTTPException(503)
        return {"sessions": [{"session_id": "managed-1"}]}

    @app.get("/api/v1/live-sessions")
    async def live() -> dict[str, Any]:
        if not data["live_available"]:
            raise HTTPException(503)
        return {"live_sessions": [{"session_id": f"live-{i}"} for i in range(5)]}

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
