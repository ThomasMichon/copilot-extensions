"""Tests for spoke bridge_inventory upload and Hub projected GET /api/v1/bridges."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.federation_bridge_projection import (
    BridgeInventoryPublication,
    normalize_semantic_report,
)
from agent_bridge.federation_config import FederationHubConfig, FederationSpokeConfig
from agent_bridge.federation_hub_app import create_hub_app
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.federation_store import FederationHubStore
from agent_bridge.federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS,
    BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
    COLLECTION_SNAPSHOTS,
    COLLECTION_SNAPSHOTS_VERSION,
    HelloFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)


def _fresh_local_report(
    *,
    host: str,
    machine: str,
    bridges: list[dict[str, Any]],
    age_s: float = 0.2,
    budget_s: float = 30.0,
    activity_complete: bool = True,
    complete: bool = True,
) -> dict[str, Any]:
    return {
        "version": 1,
        "identity_version": 2,
        "activity_version": 1,
        "activity_complete": activity_complete,
        "host": host,
        "source_freshness_version": 1,
        "freshness_sample_offset_s": 0.0,
        "complete": complete,
        "complete_strict": complete,
        "complete_authoritative": complete,
        "bridges": bridges,
        "sources": {
            "managed": {
                "availability": "available",
                "age_seconds": age_s,
                "budget_s": budget_s,
                "state": "within_budget",
                "health": "healthy",
            },
            "session_host": {
                "availability": "available",
                "age_seconds": age_s,
                "budget_s": budget_s,
                "state": "within_budget",
                "health": "healthy",
            },
            "standalone_session_host": {
                "availability": "available",
                "age_seconds": age_s,
                "budget_s": budget_s,
                "state": "within_budget",
                "health": "healthy",
            },
            "extension": {
                "availability": "available",
                "age_seconds": age_s,
                "budget_s": budget_s,
                "state": "within_budget",
                "health": "healthy",
            },
            "worktrees": {
                "freshness": "fresh",
                "completeness": "complete",
                "generation": 1,
                "sources": {
                    f"{machine}-proj": {
                        "authoritative": True,
                        "age_seconds": age_s,
                        "budget_s": budget_s,
                        "state": "within_budget",
                        "health": "healthy",
                    }
                },
            },
        },
    }


def _bridge_row(
    *,
    handle: str,
    machine: str,
    project: str = "demo",
    status: str = "running",
    live: bool = True,
    active: bool = True,
    turn_state: str = "idle",
    disposition: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sid = f"sid-{handle}"
    return {
        "handle": handle,
        "worktree_id": handle,
        "session_id": sid,
        "registered_session_id": sid,
        "machine": machine,
        "project": project,
        "namespace": "local",
        "directory": f"/work/{handle}",
        "status": status,
        "control": "registered",
        "live": live,
        "active": active,
        "turn_state": turn_state,
        "turn_state_source": "registry",
        "last_activity_at": "2026-12-31T08:00:00Z",
        "liveness": "live",
        "registered_at": "2026-12-31T07:55:00Z",
        "updated_at": "2026-12-31T08:00:00Z",
        "undelivered_inbox_depth": 0,
        "disposition": disposition or {"activity": "ready", "follow_up": False},
        "route": {"host": machine, "handle": handle, "kind": "live"},
    }


def _register_capable_spoke(
    store: FederationHubStore,
    *,
    spoke_id: str,
    epoch: str = "ep-1",
    machine: str | None = None,
    environment: str | None = None,
    route_host: str | None = None,
    now: float | None = None,
) -> None:
    ack = store.register_spoke(
        HelloFrame(
            spoke_id=spoke_id,
            machine=machine,
            environment=environment,
            route_host=route_host,
            epoch=epoch,
            capabilities={
                COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION,
                BRIDGE_INVENTORY_SNAPSHOTS: BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
            },
        ),
        now=now,
    )
    assert ack.capabilities is not None
    assert ack.capabilities[BRIDGE_INVENTORY_SNAPSHOTS] == BRIDGE_INVENTORY_SNAPSHOTS_VERSION


def _push_inventory(
    store: FederationHubStore,
    *,
    spoke_id: str,
    epoch: str,
    revision: int,
    report: dict[str, Any] | None = None,
    lease_renew: bool = False,
    source_ages: dict[str, float] | None = None,
    action: str = "upsert",
    reason: str | None = None,
    sample_elapsed_s: float = 0.0,
    now: float | None = None,
) -> bool:
    pub = BridgeInventoryPublication(
        revision=revision,
        report=report,
        lease_renew=lease_renew,
        source_ages=source_ages,
        reason=reason,
        sample_elapsed_s=sample_elapsed_s,
    )
    return store.apply_delta(
        StateDeltaFrame(
            spoke_id=spoke_id,
            epoch=epoch,
            kind="bridge_inventory",
            action="remove" if action == "remove" else "upsert",
            key=spoke_id,
            item=pub.model_dump(mode="json", exclude_none=True),
        ),
        now=now,
    )


def test_same_machine_multi_env_spokes_and_ambiguous_route_detection() -> None:
    store = FederationHubStore(hub_id="hub-test")
    _register_capable_spoke(
        store, spoke_id="spoke-win", machine="devbox-1", environment="windows", route_host="devbox-1"
    )
    _register_capable_spoke(
        store, spoke_id="spoke-wsl", machine="devbox-1", environment="wsl", route_host="devbox-1-wsl"
    )
    assert _push_inventory(
        store,
        spoke_id="spoke-win",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(
            host="devbox-1",
            machine="devbox-1",
            bridges=[_bridge_row(handle="wt-win", machine="devbox-1")],
        ),
    )
    assert _push_inventory(
        store,
        spoke_id="spoke-wsl",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(
            host="devbox-1-wsl",
            machine="devbox-1",
            bridges=[_bridge_row(handle="wt-wsl", machine="devbox-1")],
        ),
    )

    projected = store.project_bridges_fleet()
    assert projected["complete"] is True
    assert projected["complete_strict"] is True
    assert sorted(projected["sources"]["hosts"]) == ["devbox-1", "devbox-1-wsl"]
    routes = {row["handle"]: row["route"]["host"] for row in projected["bridges"]}
    assert routes == {"wt-win": "devbox-1", "wt-wsl": "devbox-1-wsl"}
    assert projected["federation_feed"]["coverage_scope"] == "enrolled_spokes"
    assert projected["federation_feed"]["cursor"] == store.fleet_event_log.latest_id

    # Excluding one spoke by exact spoke_id preserves the same-machine sibling.
    without_win = store.project_bridges_fleet(exclude_spoke_id="spoke-win")
    assert list(without_win["sources"]["hosts"]) == ["devbox-1-wsl"]
    assert [row["handle"] for row in without_win["bridges"]] == ["wt-wsl"]

    # A second connected spoke claiming the same route_host surfaces ambiguity instead of choosing one.
    _register_capable_spoke(
        store, spoke_id="spoke-dup", machine="devbox-1", environment="windows", route_host="devbox-1"
    )
    ambiguous = store.project_bridges_fleet()
    assert ambiguous["complete"] is False
    assert ambiguous["complete_strict"] is False
    assert ambiguous["fleet_summary"]["discovery_complete"] is False
    assert ambiguous["sources"]["hosts"]["devbox-1"]["reason"] == "ambiguous_spoke_route"
    assert sorted(ambiguous["sources"]["hosts"]["devbox-1"]["conflicting_spokes"]) == [
        "spoke-dup",
        "spoke-win",
    ]


def test_aging_lease_renewal_heartbeat_separation_and_invalidation() -> None:
    store = FederationHubStore(hub_id="hub-age", heartbeat_timeout_s=10.0)
    _register_capable_spoke(store, spoke_id="spoke-a", machine="box-a", route_host="box-a", now=100.0)
    report = _fresh_local_report(
        host="box-a",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-1", machine="box-a", turn_state="idle")],
        age_s=0.5,
        budget_s=10.0,
    )
    assert _push_inventory(store, spoke_id="spoke-a", epoch="ep-1", revision=1, report=report, now=100.0)
    recv_mono = store._spokes["spoke-a"].bridge_inventory.received_mono
    assert recv_mono is not None

    # Within budget immediately after upload.
    fresh = store.project_bridges_fleet(now_mono=recv_mono + 2.0, now_wall=102.0)
    assert fresh["complete"] is True
    assert fresh["sources"]["hosts"]["box-a"]["freshness_coverage"] == "within_budget"

    # A plain heartbeat NEVER renews bridge_inventory observation freshness.
    assert store.record_heartbeat("spoke-a", epoch="ep-1", now=109.0)
    expired = store.project_bridges_fleet(now_mono=recv_mono + 12.0, now_wall=112.0)
    assert expired["complete"] is False
    assert expired["sources"]["hosts"]["box-a"]["freshness_coverage"] == "incomplete"
    assert expired["sources"]["hosts"]["box-a"]["sources"]["managed"]["state"] == "exceeded"

    # Explicit lease renewal with fresh source_ages restores within_budget without resending bridges.
    assert _push_inventory(
        store,
        spoke_id="spoke-a",
        epoch="ep-1",
        revision=2,
        lease_renew=True,
        source_ages={
            "managed": 0.1,
            "session_host": 0.1,
            "standalone_session_host": 0.1,
            "extension": 0.1,
            "worktrees.box-a-proj": 0.1,
        },
        now=113.0,
    )
    renewed_mono = store._spokes["spoke-a"].bridge_inventory.received_mono
    assert renewed_mono is not None
    renewed = store.project_bridges_fleet(now_mono=renewed_mono + 1.0, now_wall=114.0)
    assert renewed["complete"] is True
    assert [row["handle"] for row in renewed["bridges"]] == ["wt-1"]

    # Stale revision is rejected.
    assert not _push_inventory(store, spoke_id="spoke-a", epoch="ep-1", revision=2, report=report, now=115.0)

    # Empty valid report replaces rows cleanly and stays complete.
    empty_report = _fresh_local_report(host="box-a", machine="box-a", bridges=[], age_s=0.1, budget_s=10.0)
    assert _push_inventory(store, spoke_id="spoke-a", epoch="ep-1", revision=3, report=empty_report, now=116.0)
    empty_proj = store.project_bridges_fleet()
    assert empty_proj["complete"] is True
    assert empty_proj["bridges"] == []

    # Failed sample invalidates retained report immediately with explicit reason.
    assert _push_inventory(
        store,
        spoke_id="spoke-a",
        epoch="ep-1",
        revision=4,
        action="remove",
        reason="local_timeout",
        now=117.0,
    )
    invalidated = store.project_bridges_fleet()
    assert invalidated["complete"] is False
    assert invalidated["sources"]["hosts"]["box-a"]["reason"] == "local_timeout"


def test_disconnected_and_stale_spokes_partition_and_expected_hosts_coverage() -> None:
    store = FederationHubStore(hub_id="hub-part", heartbeat_timeout_s=5.0)
    _register_capable_spoke(store, spoke_id="spoke-ok", machine="box-ok", route_host="box-ok", now=100.0)
    _register_capable_spoke(store, spoke_id="spoke-drop", machine="box-drop", route_host="box-drop", now=100.0)
    _register_capable_spoke(store, spoke_id="spoke-stale", machine="box-stale", route_host="box-stale", now=100.0)

    for sid, host in (("spoke-ok", "box-ok"), ("spoke-drop", "box-drop"), ("spoke-stale", "box-stale")):
        assert _push_inventory(
            store,
            spoke_id=sid,
            epoch="ep-1",
            revision=1,
            report=_fresh_local_report(
                host=host,
                machine=host,
                bridges=[_bridge_row(handle=f"wt-{host}", machine=host)],
            ),
            now=100.0,
        )

    assert store.mark_disconnected("spoke-drop", epoch="ep-1", now=102.0)
    assert store.record_heartbeat("spoke-ok", epoch="ep-1", now=107.0)
    reaped = store.reap_liveness(now=107.0)
    assert reaped["staled"] == 1

    # Reachable complete stays True for box-ok while unreachable hosts stay strictly separated.
    proj = store.project_bridges_fleet(expected_hosts=["box-ok", "box-drop", "box-stale", "box-missing"])
    assert proj["complete"] is True
    assert proj["complete_strict"] is False
    assert proj["federation_feed"]["coverage_scope"] == "expected_hosts"
    assert list(proj["sources"]["hosts"]) == ["box-ok"]
    assert proj["unreachable_hosts"]["box-drop"]["reason"] == "spoke_disconnected"
    assert proj["unreachable_hosts"]["box-drop"]["last_seen"] is not None
    assert proj["unreachable_hosts"]["box-stale"]["reason"] == "spoke_stale"
    assert proj["unreachable_hosts"]["box-missing"]["reason"] == "spoke_not_enrolled"

    # Heartbeat-only recovery from stale -> connected does NOT restore old cached bridge_inventory.
    assert store.record_heartbeat("spoke-stale", epoch="ep-1", now=108.0)
    after_hb = store.project_bridges_fleet()
    assert after_hb["complete"] is False
    assert after_hb["sources"]["hosts"]["box-stale"]["reason"] == "bridge_inventory_pending"


def test_semantic_normalization_preserves_turn_activity_and_disposition() -> None:
    r1 = _fresh_local_report(
        host="box-a",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-1", machine="box-a", turn_state="idle")],
        age_s=0.1,
    )
    r2 = _fresh_local_report(
        host="box-a",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-1", machine="box-a", turn_state="idle")],
        age_s=4.7,
    )
    r2["freshness_sample_offset_s"] = 0.05
    assert normalize_semantic_report(r1) == normalize_semantic_report(r2)

    r3 = _fresh_local_report(
        host="box-a",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-1", machine="box-a", turn_state="busy")],
        age_s=0.1,
    )
    assert normalize_semantic_report(r1) != normalize_semantic_report(r3)


def test_hub_http_bridges_route_auth_cursor_and_warm_latency() -> None:
    cfg = FederationHubConfig(
        hub_id="hub-http",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
    )
    app = create_hub_app(cfg)
    store: FederationHubStore = app.state.hub_store

    # Populate 10 spokes x 20 bridges = 200 fleet rows.
    for i in range(10):
        sid = f"spoke-{i:02d}"
        host = f"host-{i:02d}"
        _register_capable_spoke(store, spoke_id=sid, machine=host, route_host=host)
        bridges = [_bridge_row(handle=f"wt-{i:02d}-{j:02d}", machine=host) for j in range(20)]
        assert _push_inventory(
            store,
            spoke_id=sid,
            epoch="ep-1",
            revision=1,
            report=_fresh_local_report(host=host, machine=host, bridges=bridges),
        )

    client = TestClient(app)

    # Auth boundary: missing -> 401, spoke token -> 403.
    assert client.get("/api/v1/bridges").status_code == 401
    assert client.get(
        "/api/v1/bridges", headers={"Authorization": "Bear" + "er spoke-secret"}
    ).status_code == 403

    caller_headers = {"Authorization": "Bear" + "er caller-secret"}
    health = client.get("/health").json()
    assert health["capabilities"][BRIDGE_INVENTORY_SNAPSHOTS] == BRIDGE_INVENTORY_SNAPSHOTS_VERSION

    # Measure warm full-fleet read over 200 rows.
    t0 = time.perf_counter()
    resp = client.get("/api/v1/bridges?coverage=true", headers=caller_headers)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["bridges"]) == 200
    assert body["complete"] is True
    assert body["complete_strict"] is True
    assert body["fleet_summary"]["reachable_count"] == 10
    assert body["fleet_summary"]["complete_count"] == 10
    assert resp.headers["X-Agent-Bridge-Hub-Epoch"] == store.hub_epoch
    assert int(resp.headers["X-Agent-Bridge-Fleet-Cursor"]) == body["federation_feed"]["cursor"]
    assert elapsed_ms < 200.0, f"Warm 200-row Hub /api/v1/bridges took {elapsed_ms:.1f} ms"


class _InMemoryWs:
    def __init__(self) -> None:
        self.to_hub: asyncio.Queue[str] = asyncio.Queue()
        self.to_spoke: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, payload: str) -> None:
        await self.to_hub.put(payload)

    async def recv(self) -> str:
        return await self.to_spoke.get()


@pytest.mark.asyncio
async def test_spoke_runtime_uploads_semantic_changes_lease_renewals_and_invalidations() -> None:
    app = FastAPI()
    app.state.auth_token = "local-tok"  # noqa: S105
    app.state.topology_ready = True
    app.state.resolver = None
    app.state.session_manager = None
    app.state.live_event_store = None

    current: dict[str, Any] = {
        "fail": False,
        "report": _fresh_local_report(
            host="box-rt",
            machine="box-rt",
            bridges=[_bridge_row(handle="wt-rt", machine="box-rt", turn_state="idle")],
            age_s=0.1,
            budget_s=10.0,
        ),
    }

    @app.get("/api/v1/sessions")
    async def _sessions() -> dict[str, Any]:
        return {"sessions": []}

    @app.get("/api/v1/live-sessions")
    async def _live_sessions() -> dict[str, Any]:
        return {"live_sessions": []}

    @app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        if current["fail"]:
            raise RuntimeError("local inventory boom")
        return dict(current["report"])

    ws = _InMemoryWs()

    @asynccontextmanager
    async def _connector(_url: str, _headers: dict[str, str]) -> Any:
        yield ws

    cfg = FederationSpokeConfig(
        endpoint="https://hub.example/agent-bridge-hub",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-rt",
        machine="box-rt",
        route_host="box-rt",
        snapshot_interval_s=0.0,
    )
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-rt-1",
        ws_connector=_connector,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    runtime._bridge_inventory.renew_interval_s = 0.05
    store = FederationHubStore(hub_id="hub-rt")

    runtime.start()
    try:
        raw_hello = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        assert hello.route_host == "box-rt"
        assert hello.capabilities[BRIDGE_INVENTORY_SNAPSHOTS] == BRIDGE_INVENTORY_SNAPSHOTS_VERSION
        ack = store.register_spoke(hello)
        await ws.to_spoke.put(ack.model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)

        async def drain_until_bridge_inventory() -> StateDeltaFrame:
            deadline = asyncio.get_running_loop().time() + 3.0
            while True:
                raw = await asyncio.wait_for(ws.to_hub.get(), deadline - asyncio.get_running_loop().time())
                frame = parse_wire_frame(json.loads(raw))
                if isinstance(frame, SnapshotFrame):
                    assert store.apply_snapshot(frame)
                    continue
                if isinstance(frame, StateDeltaFrame):
                    assert store.apply_delta(frame)
                    if frame.kind == "bridge_inventory":
                        return frame

        # 1. Initial upload pushes full report.
        f1 = await drain_until_bridge_inventory()
        assert f1.action == "upsert"
        assert f1.item["revision"] == 1
        assert f1.item["report"]["bridges"][0]["turn_state"] == "idle"
        assert store.project_bridges_fleet()["complete"] is True

        # 2. Unchanged semantic report after renew interval sends lightweight lease_renew.
        f2 = await drain_until_bridge_inventory()
        assert f2.action == "upsert"
        assert f2.item["revision"] == 2
        assert f2.item["lease_renew"] is True
        assert "report" not in f2.item

        # 3. Semantic turn_state change immediately sends full report.
        runtime._bridge_inventory.renew_interval_s = 60.0
        current["report"] = _fresh_local_report(
            host="box-rt",
            machine="box-rt",
            bridges=[_bridge_row(handle="wt-rt", machine="box-rt", turn_state="running")],
            age_s=0.1,
            budget_s=10.0,
        )
        runtime.trigger_sync()
        while True:
            f3 = await drain_until_bridge_inventory()
            if "report" in f3.item:
                break
        assert f3.action == "upsert"
        assert f3.item["report"]["bridges"][0]["turn_state"] == "running"
        assert store.project_bridges_fleet()["bridges"][0]["turn_state"] == "running"

        # 4. Local sampling failure immediately invalidates retained Hub report.
        current["fail"] = True
        runtime.trigger_sync()
        while True:
            f4 = await drain_until_bridge_inventory()
            if f4.action == "remove":
                break
        proj_failed = store.project_bridges_fleet()
        assert proj_failed["complete"] is False
        assert proj_failed["sources"]["hosts"]["box-rt"]["availability"] == "unavailable"
    finally:
        await runtime.stop()


def test_http_fallback_upload_and_sse_cursor_zero_gap_detection() -> None:
    cfg = FederationHubConfig(
        hub_id="hub-gap",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
        max_fleet_events=3,
    )
    app = create_hub_app(cfg)
    client = TestClient(app)
    spoke_headers = {"Authorization": "Bear" + "er spoke-secret"}
    caller_headers = {"Authorization": "Bear" + "er caller-secret"}

    # Capture initial empty snapshot at cursor=0 and hub_epoch.
    snap0 = client.get("/api/v1/bridges", headers=caller_headers).json()
    assert snap0["federation_feed"]["cursor"] == 0
    hub_epoch = snap0["federation_feed"]["hub_epoch"]

    # Register and upload via HTTP fallback endpoints (not WS).
    hello_resp = client.post(
        "/api/v1/federation/spokes/spoke-http/hello",
        headers=spoke_headers,
        json=HelloFrame(
            spoke_id="spoke-http",
            machine="box-http",
            route_host="box-http",
            epoch="ep-http-1",
            capabilities={
                COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION,
                BRIDGE_INVENTORY_SNAPSHOTS: BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
            },
        ).model_dump(mode="json"),
    )
    assert hello_resp.status_code == 200
    assert hello_resp.json()["capabilities"][BRIDGE_INVENTORY_SNAPSHOTS] == BRIDGE_INVENTORY_SNAPSHOTS_VERSION

    for rev in range(1, 5):
        delta = StateDeltaFrame(
            spoke_id="spoke-http",
            epoch="ep-http-1",
            kind="bridge_inventory",
            action="upsert",
            key="spoke-http",
            item=BridgeInventoryPublication(
                revision=rev,
                report=_fresh_local_report(
                    host="box-http",
                    machine="box-http",
                    bridges=[_bridge_row(handle=f"wt-http-{rev}", machine="box-http")],
                ),
            ).model_dump(mode="json", exclude_none=True),
        )
        resp = client.post(
            "/api/v1/federation/spokes/spoke-http/delta",
            headers=spoke_headers,
            json=delta.model_dump(mode="json"),
        )
        assert resp.status_code == 200

    snap_after = client.get("/api/v1/bridges", headers=caller_headers).json()
    assert snap_after["complete"] is True
    assert [row["handle"] for row in snap_after["bridges"]] == ["wt-http-4"]

    # Streaming from cursor=0 with hub_epoch after log rollover must emit a replay_gap control event.
    sse_resp = client.get(
        f"/api/v1/federation/events?after=0&hub_epoch={hub_epoch}",
        headers=caller_headers,
    )
    assert sse_resp.status_code == 200
    assert "event: bridge_control" in sse_resp.text
    assert '"code":"replay_gap"' in sse_resp.text


def test_review_regressions_validation_partial_lease_exclusion_and_production_app() -> None:
    from contextlib import asynccontextmanager as _acm

    from agent_bridge.app_routes import configure_serving_app
    from agent_bridge.models import ServiceConfig

    # 1. Production configure_serving_app exposes /api/v1/bridges and advertises capability.
    @_acm
    async def _noop_lifespan(_app: FastAPI) -> Any:
        yield

    prod_app = configure_serving_app(
        ServiceConfig(), "prod-token", lifespan=_noop_lifespan,  # noqa: S106
    )
    prod_rt = FederationSpokeRuntime(
        prod_app,
        FederationSpokeConfig(
            endpoint="https://hub.example/agent-bridge-hub",
            token="spoke-secret",  # noqa: S106
            spoke_id="spoke-prod",
        ),
    )
    hello = prod_rt.client._build_hello()
    assert hello.capabilities[BRIDGE_INVENTORY_SNAPSHOTS] == BRIDGE_INVENTORY_SNAPSHOTS_VERSION

    # 2. Malformed row fields are rejected at upload AND isolated during projection.
    store = FederationHubStore(hub_id="hub-regress")
    _register_capable_spoke(store, spoke_id="spoke-good", machine="box-good", route_host="box-good")
    _register_capable_spoke(store, spoke_id="spoke-bad", machine="box-bad", route_host="box-bad")
    good_report = _fresh_local_report(
        host="box-good",
        machine="box-good",
        bridges=[_bridge_row(handle="wt-good", machine="box-good")],
    )
    assert _push_inventory(store, spoke_id="spoke-good", epoch="ep-1", revision=1, report=good_report)

    bad_row = _bridge_row(handle="wt-bad", machine="box-bad")
    bad_row["sources"] = {"not": "a-list"}
    bad_report = _fresh_local_report(host="box-bad", machine="box-bad", bridges=[bad_row])
    assert not _push_inventory(store, spoke_id="spoke-bad", epoch="ep-1", revision=1, report=bad_report)

    # Even if a bad report were mutated in memory, projection isolates the bad spoke (no 500).
    store._spokes["spoke-bad"].bridge_inventory.report = bad_report
    store._spokes["spoke-bad"].bridge_inventory.received_mono = time.monotonic()
    isolated = store.project_bridges_fleet()
    assert [row["handle"] for row in isolated["bridges"]] == ["wt-good"]
    assert isolated["sources"]["hosts"]["box-bad"]["reason"] == "invalid_bridge_inventory"
    assert isolated["complete"] is False

    # 3. Partial lease_renew omitting required source_ages must be rejected (no age rewind).
    assert not _push_inventory(
        store,
        spoke_id="spoke-good",
        epoch="ep-1",
        revision=2,
        lease_renew=True,
        source_ages={"managed": 0.1},
    )

    # 4. Excluding by spoke_id reconciles against expected_hosts (not both excluded & not_enrolled).
    excl = store.project_bridges_fleet(
        excluded_hosts=["spoke-bad"],
        expected_hosts=["box-good", "box-bad"],
    )
    assert "box-bad" in excl["excluded_hosts"]
    assert "box-bad" not in excl["unreachable_hosts"]

    # 5. Explicitly present null list fields (sources: null, observed_session_ids: null) are rejected.
    null_sources_row = _bridge_row(handle="wt-null-src", machine="box-bad")
    null_sources_row["sources"] = None
    null_sources_report = _fresh_local_report(
        host="box-bad", machine="box-bad", bridges=[null_sources_row]
    )
    assert not _push_inventory(
        store, spoke_id="spoke-bad", epoch="ep-1", revision=2, report=null_sources_report
    )
    null_obs_row = _bridge_row(handle="wt-null-obs", machine="box-bad")
    null_obs_row["observed_session_ids"] = None
    null_obs_report = _fresh_local_report(
        host="box-bad", machine="box-bad", bridges=[null_obs_row]
    )
    assert not _push_inventory(
        store, spoke_id="spoke-bad", epoch="ep-1", revision=3, report=null_obs_report
    )


def test_remaining_validity_renewal_and_source_timestamps_preserved() -> None:
    from agent_bridge.federation_bridge_publisher import (
        effective_renew_interval,
        min_remaining_validity,
    )

    # A source uploaded at age 10s with a 15s budget has 5s remaining -> renews at 2.5s, not 7.5s.
    near_expiry = _fresh_local_report(
        host="box-rem",
        machine="box-rem",
        bridges=[_bridge_row(handle="wt-rem", machine="box-rem")],
        age_s=10.0,
        budget_s=15.0,
    )
    rem = min_remaining_validity(near_expiry, sample_elapsed_s=0.0)
    assert rem == pytest.approx(5.0)
    assert effective_renew_interval(rem, default_s=15.0) == pytest.approx(2.5)

    # Compact lease_renew preserves and updates last_attempt_at / last_success_at timestamps.
    store = FederationHubStore(hub_id="hub-ts")
    _register_capable_spoke(store, spoke_id="spoke-ts", machine="box-ts", route_host="box-ts")
    initial = _fresh_local_report(
        host="box-ts",
        machine="box-ts",
        bridges=[_bridge_row(handle="wt-ts", machine="box-ts")],
        age_s=1.0,
        budget_s=30.0,
    )
    initial["sources"]["managed"]["last_attempt_at"] = "2026-12-31T08:00:00Z"
    initial["sources"]["managed"]["last_success_at"] = "2026-12-31T08:00:00Z"
    assert _push_inventory(store, spoke_id="spoke-ts", epoch="ep-1", revision=1, report=initial)

    pub = BridgeInventoryPublication(
        revision=2,
        lease_renew=True,
        sample_elapsed_s=0.05,
        source_ages={
            "managed": 0.2,
            "session_host": 0.2,
            "standalone_session_host": 0.2,
            "extension": 0.2,
            "worktrees.box-ts-proj": 0.2,
        },
        source_timestamps={
            "managed": {
                "last_attempt_at": "2026-12-31T08:00:15Z",
                "last_success_at": "2026-12-31T08:00:15Z",
            }
        },
    )
    assert store.apply_delta(
        StateDeltaFrame(
            spoke_id="spoke-ts",
            epoch="ep-1",
            kind="bridge_inventory",
            action="upsert",
            key="spoke-ts",
            item=pub.model_dump(mode="json", exclude_none=True),
        )
    )
    projected = store.project_bridges_fleet()
    managed_src = projected["sources"]["hosts"]["box-ts"]["sources"]["managed"]
    assert managed_src["last_attempt_at"] == "2026-12-31T08:00:15Z"
    assert managed_src["last_success_at"] == "2026-12-31T08:00:15Z"


@pytest.mark.asyncio
async def test_same_epoch_stale_recovery_triggers_immediate_full_republish() -> None:
    from agent_bridge.federation_wire import PongFrame

    app = FastAPI()
    app.state.auth_token = "local-tok"  # noqa: S105
    app.state.topology_ready = True
    app.state.resolver = None
    app.state.session_manager = None
    app.state.live_event_store = None

    report = _fresh_local_report(
        host="box-rec",
        machine="box-rec",
        bridges=[_bridge_row(handle="wt-rec", machine="box-rec")],
        age_s=0.1,
        budget_s=30.0,
    )

    @app.get("/api/v1/sessions")
    async def _sessions() -> dict[str, Any]:
        return {"sessions": []}

    @app.get("/api/v1/live-sessions")
    async def _live_sessions() -> dict[str, Any]:
        return {"live_sessions": []}

    @app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        return dict(report)

    ws = _InMemoryWs()

    @asynccontextmanager
    async def _connector(_url: str, _headers: dict[str, str]) -> Any:
        yield ws

    cfg = FederationSpokeConfig(
        endpoint="https://hub.example/agent-bridge-hub",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-rec",
        machine="box-rec",
        route_host="box-rec",
        snapshot_interval_s=0.0,
    )
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-rec-1",
        ws_connector=_connector,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    runtime._bridge_inventory.full_refresh_interval_s = 600.0
    store = FederationHubStore(hub_id="hub-rec", heartbeat_timeout_s=5.0)

    runtime.start()
    try:
        raw_hello = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        ack = store.register_spoke(hello, now=100.0)
        await ws.to_spoke.put(ack.model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)

        async def drain_bi() -> StateDeltaFrame:
            deadline = asyncio.get_running_loop().time() + 3.0
            while True:
                raw = await asyncio.wait_for(
                    ws.to_hub.get(), deadline - asyncio.get_running_loop().time()
                )
                frame = parse_wire_frame(json.loads(raw))
                if isinstance(frame, SnapshotFrame):
                    assert store.apply_snapshot(frame, now=100.0)
                    continue
                if isinstance(frame, StateDeltaFrame):
                    assert store.apply_delta(frame, now=100.0)
                    if frame.kind == "bridge_inventory":
                        return frame

        f1 = await drain_bi()
        assert f1.item["revision"] == 1
        assert store.project_bridges_fleet()["complete"] is True

        # Hub reaps spoke as stale -> clears retained report; heartbeat heals spoke on same WS.
        assert store.reap_liveness(now=110.0)["staled"] == 1
        assert store.record_heartbeat("spoke-rec", epoch="ep-rec-1", now=111.0)
        assert store.needs_bridge_inventory_baseline("spoke-rec", epoch="ep-rec-1") is True

        # Hub signals resync_bridge_inventory via PongFrame -> publisher immediately republishes full report.
        await ws.to_spoke.put(
            PongFrame(spoke_id="spoke-rec", resync_bridge_inventory=True).model_dump_json()
        )
        f2 = await drain_bi()
        assert f2.action == "upsert"
        assert f2.item["revision"] == 2
        assert "report" in f2.item
        assert store.project_bridges_fleet()["complete"] is True
    finally:
        await runtime.stop()


def test_colliding_workspaces_across_spokes_exclude_spoke_and_legacy_spoke() -> None:
    store = FederationHubStore(hub_id="hub-env")
    _register_capable_spoke(
        store, spoke_id="spoke-c1", machine="host-1", environment="container", route_host="host-1-c1"
    )
    _register_capable_spoke(
        store, spoke_id="spoke-c2", machine="host-1", environment="container", route_host="host-1-c2"
    )
    # Legacy spoke that did NOT negotiate bridge_inventory_snapshots.
    store.register_spoke(
        HelloFrame(
            spoke_id="spoke-legacy",
            machine="host-legacy",
            route_host="host-legacy",
            epoch="ep-leg",
            capabilities={COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION},
        )
    )
    # Capable spoke connected but has not yet pushed its first report.
    _register_capable_spoke(
        store, spoke_id="spoke-pending", machine="host-pend", route_host="host-pend"
    )

    row1 = _bridge_row(handle="wt-demo", machine="host-1")
    row1["session_id"] = "sid-c1"
    row1["registered_session_id"] = "sid-c1"
    row2 = _bridge_row(handle="wt-demo", machine="host-1")
    row2["session_id"] = "sid-c2"
    row2["registered_session_id"] = "sid-c2"

    assert _push_inventory(
        store,
        spoke_id="spoke-c1",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(host="host-1-c1", machine="host-1", bridges=[row1]),
    )
    assert _push_inventory(
        store,
        spoke_id="spoke-c2",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(host="host-1-c2", machine="host-1", bridges=[row2]),
    )

    proj = store.project_bridges_fleet()
    # Both container spokes stay independently routable, NOT collapsed into identity_ambiguous.
    by_route = {b["route"]["host"]: b for b in proj["bridges"]}
    assert sorted(by_route) == ["host-1-c1", "host-1-c2"]
    assert by_route["host-1-c1"]["session_id"] == "sid-c1"
    assert by_route["host-1-c2"]["session_id"] == "sid-c2"
    assert by_route["host-1-c1"].get("control_reason") != "identity_ambiguous"
    assert by_route["host-1-c2"].get("control_reason") != "identity_ambiguous"

    # Legacy spoke reports bridge_inventory_unsupported with peer_mismatch; capable reports pending.
    assert proj["sources"]["hosts"]["host-legacy"]["reason"] == "bridge_inventory_unsupported"
    assert proj["sources"]["hosts"]["host-legacy"]["peer_mismatch"] == {
        "kind": "capability",
        "missing_capabilities": [BRIDGE_INVENTORY_SNAPSHOTS],
    }
    assert proj["sources"]["hosts"]["host-pend"]["reason"] == "bridge_inventory_pending"

    # exclude_spoke_id reconciles against expected_hosts (excluded, not spoke_not_enrolled).
    excl = store.project_bridges_fleet(
        exclude_spoke_id="spoke-c1",
        expected_hosts=["host-1-c1", "host-1-c2"],
    )
    assert "host-1-c1" in excl["excluded_hosts"]
    assert "host-1-c1" not in excl["unreachable_hosts"]


def test_bridge_client_capability_negotiated_read_against_hub() -> None:
    import socket
    import threading
    import uvicorn
    from agent_bridge.client import BridgeClient, BridgeClientError

    cfg = FederationHubConfig(
        hub_id="hub-client",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
    )
    app = create_hub_app(cfg)
    store: FederationHubStore = app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-1", machine="box-1", route_host="box-1")
    assert _push_inventory(
        store,
        spoke_id="spoke-1",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(
            host="box-1",
            machine="box-1",
            bridges=[_bridge_row(handle="wt-1", machine="box-1", active=True)],
        ),
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started

    try:
        client = BridgeClient(f"http://127.0.0.1:{port}", token="caller-secret")  # noqa: S106

        report_all = client.list_bridges(all_projects=True)
        assert [row["handle"] for row in report_all["bridges"]] == ["wt-1"]

        report_fleet = client.list_bridges(fleet=True, active=True)
        assert report_fleet["complete"] is True
        assert [row["handle"] for row in report_fleet["bridges"]] == ["wt-1"]

        # Unsupported archived read fails cleanly at capability floor (426).
        with pytest.raises(BridgeClientError) as exc_info:
            client.list_bridges(all_projects=True, archived=True)
        assert exc_info.value.status == 426
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_expired_and_advisory_sources_backoff_and_deadline_loop_renews_early() -> None:
    from agent_bridge.federation_bridge_publisher import (
        effective_renew_interval,
        min_remaining_validity,
    )

    # Expired authoritative source falls back to normal default interval (never 0.0 tight spin).
    assert effective_renew_interval(0.0, default_s=15.0) == pytest.approx(15.0)

    # Expired advisory worktree source does not shorten authoritative remaining validity.
    report_adv = _fresh_local_report(
        host="box-adv",
        machine="box-adv",
        bridges=[],
        age_s=1.0,
        budget_s=20.0,
    )
    report_adv["sources"]["worktrees"]["sources"]["advisory-peer"] = {
        "authoritative": False,
        "age_seconds": 999.0,
        "budget_s": 5.0,
        "state": "exceeded",
        "health": "healthy",
    }
    assert min_remaining_validity(report_adv, sample_elapsed_s=0.0) == pytest.approx(19.0)

    # Running loop schedules renewal before 0.2s remaining validity despite 60s sync_poll_interval.
    app = FastAPI()
    app.state.auth_token = "local-tok"  # noqa: S105
    app.state.topology_ready = True
    app.state.resolver = None
    app.state.session_manager = None
    app.state.live_event_store = None

    sample_count = {"n": 0}

    @app.get("/api/v1/sessions")
    async def _sessions() -> dict[str, Any]:
        return {"sessions": []}

    @app.get("/api/v1/live-sessions")
    async def _live_sessions() -> dict[str, Any]:
        return {"live_sessions": []}

    @app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        sample_count["n"] += 1
        # First sample has only 0.2s remaining validity (age=9.8s, budget=10.0s).
        age = 9.8 if sample_count["n"] == 1 else 0.1
        return _fresh_local_report(
            host="box-fast",
            machine="box-fast",
            bridges=[_bridge_row(handle="wt-fast", machine="box-fast")],
            age_s=age,
            budget_s=10.0,
        )

    ws = _InMemoryWs()

    @asynccontextmanager
    async def _connector(_url: str, _headers: dict[str, str]) -> Any:
        yield ws

    cfg = FederationSpokeConfig(
        endpoint="https://hub.example/agent-bridge-hub",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-fast",
        machine="box-fast",
        route_host="box-fast",
        snapshot_interval_s=0.0,
    )
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-fast-1",
        ws_connector=_connector,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    store = FederationHubStore(hub_id="hub-fast")

    runtime.start()
    try:
        raw_hello = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        ack = store.register_spoke(hello)
        await ws.to_spoke.put(ack.model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)

        async def next_bi(timeout_s: float) -> StateDeltaFrame:
            deadline = asyncio.get_running_loop().time() + timeout_s
            while True:
                raw = await asyncio.wait_for(
                    ws.to_hub.get(), deadline - asyncio.get_running_loop().time()
                )
                frame = parse_wire_frame(json.loads(raw))
                if isinstance(frame, SnapshotFrame):
                    assert store.apply_snapshot(frame)
                    continue
                if isinstance(frame, StateDeltaFrame):
                    assert store.apply_delta(frame)
                    if frame.kind == "bridge_inventory":
                        return frame

        f1 = await next_bi(3.0)
        assert f1.item["revision"] == 1
        # The independent deadline loop must renew well before 0.5s despite 60s sync_poll_interval.
        t0 = time.monotonic()
        f2 = await next_bi(1.0)
        dt = time.monotonic() - t0
        assert f2.item["revision"] == 2
        assert f2.item["lease_renew"] is True
        assert dt < 0.8
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_hosts_query_normalizes_spoke_id_and_queue_saturation_backs_off() -> None:
    import httpx
    from agent_bridge.federation_bridge_publisher import BridgeInventoryPublisher
    from agent_bridge.federation_spoke_client import FederationSpokeClient

    # 1. HTTP GET /api/v1/bridges?hosts=spoke-a with route_host=box-a stays complete_strict=True.
    cfg = FederationHubConfig(
        hub_id="hub-hosts-norm",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
    )
    hub_app = create_hub_app(cfg)
    store: FederationHubStore = hub_app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-a", machine="box-a", route_host="box-a")
    assert _push_inventory(
        store,
        spoke_id="spoke-a",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(
            host="box-a",
            machine="box-a",
            bridges=[_bridge_row(handle="wt-a", machine="box-a")],
        ),
    )
    http_client = TestClient(hub_app)
    resp = http_client.get(
        "/api/v1/bridges?hosts=spoke-a&coverage=true",
        headers={"Authorization": "Bear" + "er caller-secret"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["complete"] is True
    assert body["complete_strict"] is True
    assert body["unreachable_hosts"] == {}
    assert [row["handle"] for row in body["bridges"]] == ["wt-a"]

    # 2. Full outbound queue backs off without advancing baseline or returning zero delay.
    local_app = FastAPI()
    sample_mode = {"fail": False}

    @local_app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        if sample_mode["fail"]:
            raise RuntimeError("boom")
        return _fresh_local_report(
            host="box-q",
            machine="box-q",
            bridges=[_bridge_row(handle="wt-q", machine="box-q")],
        )

    async def _noop_rpc(_req: Any) -> Any:
        raise AssertionError("unexpected rpc")

    spoke_client = FederationSpokeClient(
        FederationSpokeConfig(
            endpoint="https://hub.example/agent-bridge-hub",
            token="spoke-secret",  # noqa: S106
            spoke_id="spoke-q",
        ),
        spoke_id="spoke-q",
        epoch="ep-q",
        rpc_handler=_noop_rpc,
        max_queue_size=16,
    )
    spoke_client._connected_event.set()
    for i in range(16):
        assert spoke_client.enqueue_frame({"type": "ping", "spoke_id": f"fill-{i}"})

    pub = BridgeInventoryPublisher(spoke_client, enqueue_retry_backoff_s=0.4)
    pub.attach(enabled=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://local"
    ) as asgi:
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        assert pub._prev_semantic is None
        assert pub._rev == 0
        delay_after_reject = pub.next_deadline_delay(time.monotonic(), max_wait_s=60.0)
        assert 0.1 < delay_after_reject <= 0.45

        # Rejected invalidation also sets retry backoff without marking _last_error.
        sample_mode["fail"] = True
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        assert pub._last_error is None
        assert pub._rev == 0
        delay_after_inv_reject = pub.next_deadline_delay(time.monotonic(), max_wait_s=60.0)
        assert 0.1 < delay_after_inv_reject <= 0.45

        # Drain queue -> establish baseline -> fail with full queue -> recover unchanged (no-op).
        spoke_client._clear_outbound()
        sample_mode["fail"] = False
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        assert pub._rev == 1
        assert pub._prev_semantic is not None
        spoke_client._clear_outbound()
        for i in range(16):
            assert spoke_client.enqueue_frame({"type": "ping", "spoke_id": f"fill2-{i}"})
        sample_mode["fail"] = True
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        assert pub._retry_after_mono is not None
        sample_mode["fail"] = False
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        assert pub._retry_after_mono is None
        assert pub.next_deadline_delay(time.monotonic(), max_wait_s=60.0) > 1.0


@pytest.mark.asyncio
async def test_hosts_selector_detects_ambiguous_route_and_http_fallback_resyncs() -> None:
    import httpx

    # 1. Both hosts=spoke-a and hosts=box-a must detect ambiguous_spoke_route across claimants.
    cfg = FederationHubConfig(
        hub_id="hub-ambig-http",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
        heartbeat_timeout_s=5.0,
    )
    hub_app = create_hub_app(cfg)
    store: FederationHubStore = hub_app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-a", machine="box-a", route_host="box-a")
    _register_capable_spoke(store, spoke_id="spoke-b", machine="box-a", route_host="box-a")
    http_client = TestClient(hub_app)
    caller_headers = {"Authorization": "Bear" + "er caller-secret"}
    for query in ("hosts=spoke-a&coverage=true", "hosts=box-a&coverage=true"):
        resp = http_client.get(f"/api/v1/bridges?{query}", headers=caller_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["complete"] is False
        assert body["complete_strict"] is False
        assert body["sources"]["hosts"]["box-a"]["reason"] == "ambiguous_spoke_route"
        assert sorted(body["sources"]["hosts"]["box-a"]["conflicting_spokes"]) == [
            "spoke-a",
            "spoke-b",
        ]

    # 2. HTTP fallback propagates resync_bridge_inventory via heartbeat and delta without 409.
    hub_cfg2 = FederationHubConfig(
        hub_id="hub-http-resync",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
        heartbeat_timeout_s=5.0,
    )
    hub_app2 = create_hub_app(hub_cfg2)
    store2: FederationHubStore = hub_app2.state.hub_store

    local_app = FastAPI()
    local_app.state.auth_token = "local-tok"  # noqa: S105
    local_app.state.topology_ready = True
    local_app.state.resolver = None
    local_app.state.session_manager = None
    local_app.state.live_event_store = None

    @local_app.get("/api/v1/sessions")
    async def _sessions() -> dict[str, Any]:
        return {"sessions": []}

    @local_app.get("/api/v1/live-sessions")
    async def _live_sessions() -> dict[str, Any]:
        return {"live_sessions": []}

    @local_app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        return _fresh_local_report(
            host="box-fb",
            machine="box-fb",
            bridges=[_bridge_row(handle="wt-fb", machine="box-fb")],
        )

    @asynccontextmanager
    async def _reject_ws(_url: str, _headers: dict[str, str]) -> Any:
        err = RuntimeError("no ws")
        setattr(err, "status_code", 426)
        raise err
        yield  # pragma: no cover

    def _http_factory(headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_app2),
            base_url="http://hub.local",
            headers=headers,
        )

    spoke_cfg = FederationSpokeConfig(
        endpoint="http://hub.local",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-fb",
        machine="box-fb",
        route_host="box-fb",
        heartbeat_interval_s=1.0,
        snapshot_interval_s=0.0,
    )
    runtime = FederationSpokeRuntime(
        local_app,
        spoke_cfg,
        epoch="ep-fb-1",
        ws_connector=_reject_ws,
        http_client_factory=_http_factory,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    runtime._bridge_inventory.full_refresh_interval_s = 600.0
    runtime.start()
    try:
        assert await runtime.client.wait_connected(timeout=3.0)
        assert runtime.client.transport_mode == "http_sse"
        # Wait for initial HTTP bridge_inventory upload.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if store2.project_bridges_fleet()["complete"] is True:
                break
            await asyncio.sleep(0.05)
        assert store2.project_bridges_fleet()["complete"] is True

        # Reap stale -> heal via HTTP heartbeat (must return resync_bridge_inventory=True) -> republish.
        spoke_rec = store2._spokes["spoke-fb"]
        assert store2.reap_liveness(now=spoke_rec.last_heartbeat_at + 10.0)["staled"] == 1
        assert store2.project_bridges_fleet()["complete"] is False

        # Send a lease_renew via HTTP fallback -> must return 200 resync_bridge_inventory=True (not 409)
        # and trigger immediate full republish while keeping transport_mode == "http_sse".
        assert store2.record_heartbeat("spoke-fb", epoch="ep-fb-1")
        assert runtime.client.enqueue_bridge_inventory(
            BridgeInventoryPublication(
                revision=runtime._bridge_inventory._rev + 1,
                lease_renew=True,
                source_ages={"managed": 0.1},
            ),
            action="upsert",
        )
        runtime._bridge_inventory._rev += 1
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if store2.project_bridges_fleet()["complete"] is True:
                break
            await asyncio.sleep(0.05)
        assert store2.project_bridges_fleet()["complete"] is True
        assert runtime.client.connected is True
        assert runtime.client.transport_mode == "http_sse"
    finally:
        await runtime.stop()


def test_non_finite_timestamps_and_budgets_rejected_and_isolated() -> None:
    # 1. Non-finite source_timestamps in compact renewal are rejected by model validation.
    with pytest.raises(ValueError, match="finite"):
        BridgeInventoryPublication(
            revision=2,
            lease_renew=True,
            source_ages={"managed": 0.1},
            source_timestamps={"managed": {"last_success_at": float("inf")}},
        )
    with pytest.raises(ValueError, match="finite"):
        BridgeInventoryPublication(
            revision=2,
            lease_renew=True,
            source_ages={"managed": 0.1},
            source_timestamps={"managed": {"last_attempt_at": float("nan")}},
        )

    # 2. Full report with NaN budget_s is rejected at ingress AND isolated if present in memory.
    cfg = FederationHubConfig(
        hub_id="hub-nan",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
    )
    app = create_hub_app(cfg)
    store: FederationHubStore = app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-ok", machine="box-ok", route_host="box-ok")
    _register_capable_spoke(store, spoke_id="spoke-nan", machine="box-nan", route_host="box-nan")
    ok_report = _fresh_local_report(
        host="box-ok",
        machine="box-ok",
        bridges=[_bridge_row(handle="wt-ok", machine="box-ok")],
    )
    assert _push_inventory(store, spoke_id="spoke-ok", epoch="ep-1", revision=1, report=ok_report)

    nan_report = _fresh_local_report(
        host="box-nan",
        machine="box-nan",
        bridges=[_bridge_row(handle="wt-nan", machine="box-nan")],
    )
    nan_report["sources"]["managed"]["budget_s"] = float("nan")
    assert not store.apply_delta(
        StateDeltaFrame(
            spoke_id="spoke-nan",
            epoch="ep-1",
            kind="bridge_inventory",
            action="upsert",
            key="spoke-nan",
            item={"revision": 1, "report": nan_report},
        )
    )

    # Even if mutated directly in memory, Hub HTTP /api/v1/bridges isolates spoke-nan & returns 200.
    store._spokes["spoke-nan"].bridge_inventory.report = nan_report
    store._spokes["spoke-nan"].bridge_inventory.received_mono = time.monotonic()
    client = TestClient(app)
    resp = client.get(
        "/api/v1/bridges", headers={"Authorization": "Bear" + "er caller-secret"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [row["handle"] for row in body["bridges"]] == ["wt-ok"]
    assert body["sources"]["hosts"]["box-nan"]["reason"] == "invalid_bridge_inventory"
    assert body["complete"] is False


def test_heartbeat_only_budget_expiry_emits_deduplicated_sse_event() -> None:
    cfg = FederationHubConfig(
        hub_id="hub-exp-sse",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
        heartbeat_timeout_s=30.0,
    )
    app = create_hub_app(cfg)
    store: FederationHubStore = app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-hb", machine="box-hb", route_host="box-hb", now=100.0)
    staggered_report = _fresh_local_report(
        host="box-hb",
        machine="box-hb",
        bridges=[_bridge_row(handle="wt-hb", machine="box-hb")],
        age_s=0.5,
        budget_s=10.0,
    )
    staggered_report["sources"]["managed"]["budget_s"] = 5.0
    assert _push_inventory(
        store,
        spoke_id="spoke-hb",
        epoch="ep-1",
        revision=1,
        report=staggered_report,
        now=100.0,
    )

    # Snapshot captures atomic cursor while report is fresh.
    client = TestClient(app)
    caller_headers = {"Authorization": "Bear" + "er caller-secret"}
    snap = client.get("/api/v1/bridges", headers=caller_headers).json()
    assert snap["complete"] is True
    cursor = snap["federation_feed"]["cursor"]

    # Spoke keeps heartbeating while sampling stalls -> staggered expiries at 5s and 10s each emit once.
    recv_mono = store._spokes["spoke-hb"].bridge_inventory.received_mono
    assert recv_mono is not None
    assert store.record_heartbeat("spoke-hb", epoch="ep-1", now=106.0)
    store.reap_liveness(now=106.0, now_mono=recv_mono + 6.0)
    store.reap_liveness(now=107.0, now_mono=recv_mono + 7.0)  # deduplicated for 5s source

    after_first = [
        ev
        for ev in store.fleet_event_log.get_events(after=cursor)
        if ev.event == "bridge_inventory" and ev.data.get("action") == "expired"
    ]
    assert len(after_first) == 1
    assert after_first[0].data["expired_sources"] == ["managed"]
    assert store.project_bridges_fleet(now_mono=recv_mono + 6.0)["complete"] is False

    # Later 10s sources expire -> emit a second deduplicated event for the newly expired sources.
    assert store.record_heartbeat("spoke-hb", epoch="ep-1", now=111.0)
    store.reap_liveness(now=111.0, now_mono=recv_mono + 11.0)
    store.reap_liveness(now=112.0, now_mono=recv_mono + 12.0)  # deduplicated

    after_second = [
        ev
        for ev in store.fleet_event_log.get_events(after=cursor)
        if ev.event == "bridge_inventory" and ev.data.get("action") == "expired"
    ]
    assert len(after_second) == 2
    assert "session_host" in after_second[1].data["expired_sources"]
    assert "managed" not in after_second[1].data["expired_sources"]


def test_huge_int_age_does_not_abort_reap_and_legacy_vs_coverage_http_modes() -> None:
    cfg = FederationHubConfig(
        hub_id="hub-cov-modes",
        caller_token="caller-secret",  # noqa: S106
        spoke_token="spoke-secret",  # noqa: S106
        heartbeat_timeout_s=5.0,
    )
    app = create_hub_app(cfg)
    store: FederationHubStore = app.state.hub_store
    _register_capable_spoke(store, spoke_id="spoke-huge", machine="box-huge", route_host="box-huge", now=100.0)
    _register_capable_spoke(store, spoke_id="spoke-drop", machine="box-drop", route_host="box-drop", now=100.0)
    _register_capable_spoke(store, spoke_id="spoke-stale", machine="box-stale", route_host="box-stale", now=100.0)

    huge_report = _fresh_local_report(
        host="box-huge",
        machine="box-huge",
        bridges=[_bridge_row(handle="wt-huge", machine="box-huge")],
    )
    huge_report["sources"]["managed"]["age_seconds"] = 10**400
    assert _push_inventory(store, spoke_id="spoke-huge", epoch="ep-1", revision=1, report=huge_report, now=100.0)
    assert _push_inventory(
        store,
        spoke_id="spoke-drop",
        epoch="ep-1",
        revision=1,
        report=_fresh_local_report(
            host="box-drop",
            machine="box-drop",
            bridges=[_bridge_row(handle="wt-drop", machine="box-drop")],
        ),
        now=100.0,
    )
    assert store.mark_disconnected("spoke-drop", epoch="ep-1", now=102.0)

    # reap_liveness must NOT abort with OverflowError on 10**400; spoke-stale still transitions to stale.
    assert store.record_heartbeat("spoke-huge", epoch="ep-1", now=107.0)
    reaped = store.reap_liveness(now=107.0)
    assert reaped["staled"] == 1

    # Now push a valid fresh report for spoke-huge and test coverage=false vs coverage=true HTTP modes.
    assert _push_inventory(
        store,
        spoke_id="spoke-huge",
        epoch="ep-1",
        revision=2,
        report=_fresh_local_report(
            host="box-huge",
            machine="box-huge",
            bridges=[_bridge_row(handle="wt-huge", machine="box-huge")],
        ),
        now=108.0,
    )
    client = TestClient(app)
    caller_headers = {"Authorization": "Bear" + "er caller-secret"}

    legacy = client.get("/api/v1/bridges", headers=caller_headers).json()
    assert legacy["complete"] is False
    assert "complete_strict" not in legacy
    assert "unreachable_hosts" not in legacy
    assert "fleet_summary" not in legacy
    assert legacy["sources"]["hosts"]["box-drop"]["availability"] == "unavailable"

    cov = client.get("/api/v1/bridges?coverage=true", headers=caller_headers).json()
    assert cov["complete"] is True
    assert cov["complete_strict"] is False
    assert "box-drop" in cov["unreachable_hosts"]
    assert cov["fleet_summary"]["reachable_count"] == 1
    assert cov["fleet_summary"]["unreachable_count"] == 2


@pytest.mark.asyncio
async def test_malformed_local_change_triggers_invalidation_instead_of_advancing_baseline() -> None:
    import httpx
    from agent_bridge.federation_bridge_publisher import BridgeInventoryPublisher
    from agent_bridge.federation_spoke_client import FederationSpokeClient

    local_app = FastAPI()
    malformed_row = _bridge_row(handle="wt-bad-local", machine="box-loc")
    malformed_row["sources"] = None
    state_holder: dict[str, Any] = {
        "report": _fresh_local_report(
            host="box-loc",
            machine="box-loc",
            bridges=[_bridge_row(handle="wt-ok-local", machine="box-loc")],
        )
    }

    @local_app.get("/api/v1/bridges")
    async def _bridges(local_only: bool = False) -> dict[str, Any]:
        assert local_only is True
        return dict(state_holder["report"])

    async def _noop_rpc(_req: Any) -> Any:
        raise AssertionError("unexpected rpc")

    spoke_client = FederationSpokeClient(
        FederationSpokeConfig(
            endpoint="https://hub.example/agent-bridge-hub",
            token="spoke-secret",  # noqa: S106
            spoke_id="spoke-loc",
        ),
        spoke_id="spoke-loc",
        epoch="ep-loc",
        rpc_handler=_noop_rpc,
    )
    spoke_client._connected_event.set()
    store = FederationHubStore(hub_id="hub-loc")
    _register_capable_spoke(store, spoke_id="spoke-loc", epoch="ep-loc", machine="box-loc", route_host="box-loc")

    pub = BridgeInventoryPublisher(spoke_client, renew_interval_s=0.01)
    pub.attach(enabled=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://local"
    ) as asgi:
        # 1. Valid baseline uploaded and retained on Hub.
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        f1 = parse_wire_frame(spoke_client._prepare_outbound(spoke_client._outbound.get_nowait()))
        assert isinstance(f1, StateDeltaFrame) and f1.action == "upsert"
        assert store.apply_delta(f1)
        assert store.project_bridges_fleet()["complete"] is True

        # 2. Malformed change (sources: null) must invalidate on Hub instead of advancing baseline.
        state_holder["report"] = _fresh_local_report(
            host="box-loc",
            machine="box-loc",
            bridges=[malformed_row],
        )
        await pub.sync(asgi, generation=1, current_generation=lambda: 1, force_full=False)
        f2 = parse_wire_frame(spoke_client._prepare_outbound(spoke_client._outbound.get_nowait()))
        assert isinstance(f2, StateDeltaFrame) and f2.action == "remove"
        assert store.apply_delta(f2)
        assert pub._prev_semantic is None
        assert store.project_bridges_fleet()["complete"] is False










