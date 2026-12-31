"""Tests for authorized Hub->Spoke WS fleet reflection and zero-SSH fleet discovery."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.bridge_fleet_inventory import declared_fleet_inventory, fleet_inventory
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.federation_bridge_projection import BridgeInventoryPublication
from agent_bridge.federation_config import FederationHubConfig, FederationSpokeConfig
from agent_bridge.federation_hub_app import create_hub_app
from agent_bridge.federation_hub_reflection import FederationHubReflectionBroker
from agent_bridge.federation_reflection import FederationReflectionCache
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.federation_store import FederationHubStore
from agent_bridge.federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS,
    BRIDGE_INVENTORY_SNAPSHOTS_VERSION,
    COLLECTION_SNAPSHOTS,
    COLLECTION_SNAPSHOTS_VERSION,
    FLEET_BRIDGE_REFLECTION,
    FLEET_BRIDGE_REFLECTION_VERSION,
    FleetReflectionDeltaFrame,
    FleetReflectionSnapshotFrame,
    HelloAckFrame,
    HelloFrame,
    ReflectedSpokeEntry,
    StateDeltaFrame,
    supports_fleet_bridge_reflection,
)
from agent_bridge.worktree_native_resume import router as bridges_router


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _fresh_local_report(
    *,
    host: str,
    machine: str,
    bridges: list[dict[str, Any]],
    age_s: float = 0.1,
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
    directory: str | None = None,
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
        "directory": directory or f"/work/{handle}",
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
        "disposition": {"activity": "ready", "follow_up": False},
        "route": {"host": machine, "handle": handle, "kind": "live"},
    }


def _make_machine(
    key: str,
    *,
    ssh_ready: bool = True,
    environments: tuple[tuple[str, str], ...] = (),
) -> Any:
    envs = tuple(
        SimpleNamespace(name=env_name, alias=alias)
        for env_name, alias in environments
    )
    return SimpleNamespace(key=key, ssh_ready=ssh_ready, ssh_environments=envs)


def _make_resolver(
    *,
    local_key: str,
    local_platform: str = "windows",
    machines: dict[str, Any],
) -> Any:
    def _resolve_ssh_env(host: str) -> tuple[Any, Any]:
        for target in machines.values():
            for env in getattr(target, "ssh_environments", ()):
                if getattr(env, "alias", "").casefold() == host.casefold():
                    return target, env
        raise ValueError(f"unknown alias {host}")

    return SimpleNamespace(
        _local_machine=machines.get(local_key),
        _local_platform=local_platform,
        machines=machines,
        topology_errors=(),
        namespace_resolvers={},
        resolve_ssh_environment=_resolve_ssh_env,
    )


def _make_request(
    *,
    resolver: Any,
    reflection: FederationReflectionCache | None = None,
    federation_config: FederationSpokeConfig | None = None,
    remote_operations: Any = None,
) -> Any:
    state = SimpleNamespace(
        resolver=resolver,
        federation_reflection=reflection,
        config=SimpleNamespace(federation=federation_config),
        remote_operations=remote_operations,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _register_spoke(
    store: FederationHubStore,
    *,
    spoke_id: str,
    epoch: str = "ep-1",
    route_host: str | None = None,
    supports_bi: bool = True,
    wants_reflection: bool = False,
    allow_reflection: bool = False,
    now: float | None = None,
) -> HelloAckFrame:
    caps: dict[str, Any] = {
        COLLECTION_SNAPSHOTS: COLLECTION_SNAPSHOTS_VERSION,
    }
    if supports_bi:
        caps[BRIDGE_INVENTORY_SNAPSHOTS] = BRIDGE_INVENTORY_SNAPSHOTS_VERSION
    if wants_reflection:
        caps[FLEET_BRIDGE_REFLECTION] = FLEET_BRIDGE_REFLECTION_VERSION
    return store.register_spoke(
        HelloFrame(
            spoke_id=spoke_id,
            route_host=route_host,
            epoch=epoch,
            capabilities=caps,
        ),
        now=now,
        allow_reflection=allow_reflection,
    )


def _push_report(
    store: FederationHubStore,
    *,
    spoke_id: str,
    epoch: str,
    revision: int,
    report: dict[str, Any],
    sample_elapsed_s: float = 0.0,
    now: float | None = None,
) -> bool:
    pub = BridgeInventoryPublication(
        revision=revision,
        sample_elapsed_s=sample_elapsed_s,
        report=report,
    )
    return bool(
        store.apply_delta(
            StateDeltaFrame(
                spoke_id=spoke_id,
                epoch=epoch,
                kind="bridge_inventory",
                action="upsert",
                key=spoke_id,
                item=pub.model_dump(mode="json", exclude_none=True),
            ),
            now=now,
        )
    )


# ---------------------------------------------------------------------------
# 1. Authorization & Config Parsing
# ---------------------------------------------------------------------------


def test_hub_reflection_auth_fails_closed_by_default() -> None:
    cfg = FederationHubConfig(allow_insecure_no_auth=True)
    assert cfg.authorize_spoke_reflection("spoke-a") is False
    assert cfg.authorize_spoke_reflection("") is False

    # Insecure-no-auth mode still enforces explicit reflection_spokes allowlist.
    allowlisted = FederationHubConfig(
        allow_insecure_no_auth=True,
        reflection_spokes=["spoke-a", " spoke-b "],
    )
    assert allowlisted.authorize_spoke_reflection("spoke-a") is True
    assert allowlisted.authorize_spoke_reflection("spoke-b") is True
    assert allowlisted.authorize_spoke_reflection("spoke-c") is False

    # Authenticated mode: shared token CANNOT bypass per-spoke reflection allowlist!
    tok_caller = "caller-" + "tok-1"
    tok_shared = "shared-" + "tok-1"
    tok_a = "dedicated-" + "a-1"
    tok_b = "dedicated-" + "b-1"
    strict_cfg = FederationHubConfig(
        caller_token=tok_caller,
        spoke_token=tok_shared,
        spoke_tokens={"spoke-a": tok_a, "spoke-b": tok_b},
        reflection_spokes=["spoke-a"],
    )
    assert strict_cfg.authorize_spoke_reflection("spoke-a", provided_token=tok_a) is True
    assert strict_cfg.authorize_spoke_reflection("spoke-a", provided_token=tok_shared) is False
    assert strict_cfg.authorize_spoke_reflection("spoke-a", provided_token=tok_b) is False
    assert strict_cfg.authorize_spoke_reflection("spoke-b", provided_token=tok_b) is False

    # Explicit allow-all policy authorizes authenticated spokes using shared credentials.
    allow_all = FederationHubConfig(
        caller_token=tok_caller,
        spoke_token=tok_shared,
        reflection_allow_all_spokes=True,
    )
    assert allow_all.authorize_spoke_reflection("any-spoke", provided_token=tok_shared) is True

    from_env = FederationHubConfig.from_env(
        env={
            "AGENT_BRIDGE_HUB_REFLECTION_SPOKES": "spoke-x, spoke-y",
            "AGENT_BRIDGE_HUB_REFLECTION_ALLOW_ALL": "false",
        },
        overrides={"allow_insecure_no_auth": True},
    )
    assert from_env.reflection_spokes == ["spoke-x", "spoke-y"]
    assert from_env.reflection_allow_all_spokes is False
    assert from_env.authorize_spoke_reflection("spoke-x") is True
    assert from_env.authorize_spoke_reflection("spoke-z") is False


def test_register_spoke_negotiates_reflection_only_when_authorized_and_requested() -> None:
    store = FederationHubStore(hub_id="hub-auth")
    ack_denied = _register_spoke(
        store, spoke_id="spoke-unauth", wants_reflection=True, allow_reflection=False,
    )
    assert not supports_fleet_bridge_reflection(ack_denied.capabilities)

    ack_not_requested = _register_spoke(
        store, spoke_id="spoke-ingest-only", wants_reflection=False, allow_reflection=True,
    )
    assert not supports_fleet_bridge_reflection(ack_not_requested.capabilities)

    ack_allowed = _register_spoke(
        store, spoke_id="spoke-reader", wants_reflection=True, allow_reflection=True,
    )
    assert supports_fleet_bridge_reflection(ack_allowed.capabilities)


# ---------------------------------------------------------------------------
# 2. Hub Reflection Broker: Conn Identity, Transitions, Overflow & Stalled Writer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broker_connection_identity_transitions_overflow_and_stalled_writer() -> None:
    store = FederationHubStore(
        hub_id="hub-broker", heartbeat_timeout_s=5.0, disconnect_evict_s=10.0,
    )
    broker = FederationHubReflectionBroker(store, max_pending_deltas=2, send_timeout_s=0.05)
    store.set_reflection_broker(broker)

    _register_spoke(
        store, spoke_id="spoke-a", route_host="box-a",
        wants_reflection=True, allow_reflection=True, now=100.0,
    )
    _register_spoke(
        store, spoke_id="spoke-b", route_host="box-b",
        wants_reflection=False, allow_reflection=False, now=100.0,
    )

    received_a: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send_a(payload: dict[str, Any]) -> None:
        await received_a.put(payload)

    conn_a1 = object()
    broker.subscribe("spoke-a", conn=conn_a1, send_json=send_a)
    snap1 = await asyncio.wait_for(received_a.get(), timeout=2.0)
    assert snap1["type"] == "fleet_reflection_snapshot"
    assert snap1["seq"] == 1
    assert [s["spoke_id"] for s in snap1["spokes"]] == ["spoke-b"]

    # Same-epoch reconnect on a new connection object: unregistering old conn must NOT evict new!
    received_a2: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send_a2(payload: dict[str, Any]) -> None:
        await received_a2.put(payload)

    conn_a2 = object()
    broker.subscribe("spoke-a", conn=conn_a2, send_json=send_a2)
    snap2 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert snap2["type"] == "fleet_reflection_snapshot"
    assert broker.unsubscribe("spoke-a", conn=conn_a1) is False
    assert broker.is_subscribed("spoke-a", conn=conn_a2) is True

    # Self-updates on spoke-a must NOT be sent to spoke-a (and must not create seq gaps).
    report_a = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a1", machine="box-a")],
    )
    assert _push_report(
        store, spoke_id="spoke-a", epoch="ep-1", revision=1, report=report_a, now=101.0,
    )

    # Full bridge_inventory upsert on spoke-b -> delta seq=2 on spoke-a.
    report_b = _fresh_local_report(
        host="box-b", machine="box-b", bridges=[_bridge_row(handle="wt-b1", machine="box-b")],
        budget_s=1.0, age_s=0.1,
    )
    assert _push_report(
        store, spoke_id="spoke-b", epoch="ep-1", revision=1, report=report_b, now=101.0,
    )
    d2 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d2["type"] == "fleet_reflection_delta"
    assert d2["seq"] == 2
    assert d2["action"] == "upsert"
    assert d2["entry"]["spoke_id"] == "spoke-b"

    # Per-source expiry broadcast on reap_liveness -> delta seq=3.
    store.reap_liveness(now=102.0, now_mono=time.monotonic() + 5.0)
    d3 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d3["seq"] == 3
    assert d3["action"] == "source_expired"
    assert "managed" in d3["expired_sources"]

    # Stale transition -> delta seq=4, then stale -> connected recovery -> delta seq=5!
    store.reap_liveness(now=120.0)
    d4 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d4["seq"] == 4
    assert d4["action"] == "upsert"
    assert d4["entry"]["status"] == "stale"

    assert store.record_heartbeat("spoke-b", epoch="ep-1", now=121.0) is True
    d5 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d5["seq"] == 5
    assert d5["action"] == "upsert"
    assert d5["entry"]["status"] == "connected"

    # Disconnect -> delta seq=6, then eviction -> remove delta seq=7!
    assert store.mark_disconnected("spoke-b", epoch="ep-1", now=122.0) is True
    d6 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d6["seq"] == 6
    assert d6["entry"]["status"] == "disconnected"

    store.reap_liveness(now=140.0)
    d7 = await asyncio.wait_for(received_a2.get(), timeout=2.0)
    assert d7["seq"] == 7
    assert d7["action"] == "remove"
    assert d7["spoke_id"] == "spoke-b"

    # Stalled writer isolation: stalled subscriber is dropped without blocking spoke-a!
    stalled_called = asyncio.Event()
    _register_spoke(
        store, spoke_id="spoke-slow", route_host="box-slow",
        wants_reflection=True, allow_reflection=True, now=141.0,
    )

    async def send_stalled(_payload: dict[str, Any]) -> None:
        await asyncio.sleep(5.0)

    conn_slow = object()
    broker.subscribe(
        "spoke-slow",
        conn=conn_slow,
        send_json=send_stalled,
        on_stalled=stalled_called.set,
    )
    await asyncio.wait_for(stalled_called.wait(), timeout=2.0)
    assert broker.is_subscribed("spoke-slow", conn=conn_slow) is False
    # Healthy spoke-a is still subscribed and receives new frames immediately!
    assert broker.is_subscribed("spoke-a", conn=conn_a2) is True

    # Bounded queue overflow on a healthy subscriber triggers atomic snapshot resync!
    broker._send_timeout_s = 2.0
    gate = asyncio.Event()
    entered_gate = asyncio.Event()
    received_ovf: list[dict[str, Any]] = []
    ovf_done = asyncio.Event()

    async def send_gated(payload: dict[str, Any]) -> None:
        if payload["type"] == "fleet_reflection_snapshot" and not received_ovf:
            received_ovf.append(payload)
            entered_gate.set()
            await gate.wait()
            return
        received_ovf.append(payload)
        if payload["type"] == "fleet_reflection_snapshot" and len(received_ovf) >= 2:
            ovf_done.set()

    _register_spoke(
        store, spoke_id="spoke-ovf", route_host="box-ovf",
        wants_reflection=True, allow_reflection=True, now=142.0,
    )
    conn_ovf = object()
    broker.subscribe("spoke-ovf", conn=conn_ovf, send_json=send_gated)
    await asyncio.wait_for(entered_gate.wait(), timeout=2.0)
    # Flood 5 updates (> max_pending_deltas=2) while writer is busy on first snapshot.
    for idx in range(5):
        _register_spoke(
            store, spoke_id=f"spoke-flood-{idx}", route_host=f"box-flood-{idx}",
            now=143.0 + idx,
        )
    gate.set()
    await asyncio.wait_for(ovf_done.wait(), timeout=2.0)
    last_snap = [f for f in received_ovf if f["type"] == "fleet_reflection_snapshot"][-1]
    assert "spoke-flood-4" in {s["spoke_id"] for s in last_snap["spokes"]}

    broker.shutdown()


# ---------------------------------------------------------------------------
# 3. Spoke Cache: Sequence Gap Resync, Lease Renew, Invalid Isolation & Aging
# ---------------------------------------------------------------------------


def test_spoke_reflection_cache_gap_resync_lease_renew_and_invalid_isolation() -> None:
    resync_calls: list[tuple[str | None, int]] = []
    cache = FederationReflectionCache(
        local_spoke_id="spoke-a",
        on_resync_needed=lambda hub_epoch, last_seq: resync_calls.append((hub_epoch, last_seq)),
    )
    ack = HelloAckFrame(
        hub_id="hub-1",
        hub_epoch="he-1",
        capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
    )
    cache.on_connected(ack, transport_mode="ws")
    assert cache.snapshot().state == "pending"

    good_report = _fresh_local_report(
        host="box-b", machine="box-b", bridges=[_bridge_row(handle="wt-b1", machine="box-b")],
        age_s=0.5, budget_s=10.0,
    )
    bad_report = {**good_report, "bridges": [{"handle": "broken", "sources": None}]}
    snap = FleetReflectionSnapshotFrame(
        hub_id="hub-1",
        hub_epoch="he-1",
        seq=1,
        spokes=[
            ReflectedSpokeEntry(
                spoke_id="spoke-b",
                route_host="box-b",
                epoch="ep-b",
                status="connected",
                bridge_inventory_supported=True,
                revision=1,
                elapsed_s=0.5,
                report=good_report,
            ),
            ReflectedSpokeEntry(
                spoke_id="spoke-bad",
                route_host="box-bad",
                epoch="ep-bad",
                status="connected",
                bridge_inventory_supported=True,
                revision=1,
                elapsed_s=0.1,
                report=bad_report,
            ),
        ],
    )
    assert cache.apply_snapshot(snap, now_mono=1000.0) is True
    view = cache.snapshot(now_mono=1001.0)
    assert view.state == "ready"
    by_id = {s.spoke_id: s for s in view.spokes}
    assert by_id["spoke-b"].report is not None
    assert by_id["spoke-bad"].report is None
    assert by_id["spoke-bad"].error_reason == "invalid_bridge_inventory"

    # Compact lease renewal updates revision & resets local received_mono.
    renew = FleetReflectionDeltaFrame(
        hub_id="hub-1",
        hub_epoch="he-1",
        seq=2,
        action="lease_renew",
        spoke_id="spoke-b",
        epoch="ep-b",
        revision=2,
        elapsed_s=0.2,
        source_ages={
            "managed": 0.1,
            "session_host": 0.1,
            "standalone_session_host": 0.1,
            "extension": 0.1,
            "worktrees.box-b-proj": 0.1,
        },
    )
    assert cache.apply_delta(renew, now_mono=1005.0) is True
    after_renew = {s.spoke_id: s for s in cache.snapshot(now_mono=1005.5).spokes}["spoke-b"]
    assert after_renew.revision == 2
    assert after_renew.base_elapsed_s == pytest.approx(0.2)

    # Compact lease renewal for an invalid_bridge_inventory spoke keeps it isolated (no resync!).
    bad_renew = FleetReflectionDeltaFrame(
        hub_id="hub-1",
        hub_epoch="he-1",
        seq=3,
        action="lease_renew",
        spoke_id="spoke-bad",
        epoch="ep-bad",
        revision=2,
        elapsed_s=0.1,
        source_ages={"managed": 0.1},
    )
    assert cache.apply_delta(bad_renew, now_mono=1005.8) is True
    assert resync_calls == []
    after_bad_renew = {s.spoke_id: s for s in cache.snapshot(now_mono=1005.9).spokes}
    assert after_bad_renew["spoke-bad"].revision == 2
    assert after_bad_renew["spoke-bad"].report is None
    assert after_bad_renew["spoke-bad"].error_reason == "invalid_bridge_inventory"
    assert after_bad_renew["spoke-b"].report is not None

    # Sequence gap (seq=5 instead of 4) triggers resync & clears cache.
    gap = FleetReflectionDeltaFrame(
        hub_id="hub-1",
        hub_epoch="he-1",
        seq=5,
        action="remove",
        spoke_id="spoke-bad",
    )
    assert cache.apply_delta(gap, now_mono=1006.0) is False
    assert cache.snapshot().state == "resyncing"
    assert resync_calls == [("he-1", 3)]

    # Disconnect wipes state immediately.
    cache.on_disconnected()
    assert cache.snapshot().state == "disconnected"
    assert cache.snapshot().reason == "hub_disconnected"
    assert cache.snapshot().spokes == ()


# ---------------------------------------------------------------------------
# 4. Zero-SSH Fleet Discovery: Windows+WSL, Duplicates, Skew, Aging, No Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reflected_fleet_zero_ssh_same_machine_wsl_and_ssh_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box_a = _make_machine(
        "box-a",
        ssh_ready=True,
        environments=(("windows", "box-a-win"), ("wsl", "box-a-wsl")),
    )
    # box-b has ssh_ready=False, yet MUST be discovered via reflection!
    box_b = _make_machine("box-b", ssh_ready=False)
    resolver = _make_resolver(
        local_key="box-a",
        local_platform="windows",
        machines={"box-a": box_a, "box-b": box_b},
    )

    local_report = _fresh_local_report(
        host="box-a-win",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-shared", machine="box-a", directory="/work/shared")],
    )
    wsl_report = _fresh_local_report(
        host="box-a-wsl",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-shared", machine="box-a", directory="/work/shared")],
    )
    box_b_report = _fresh_local_report(
        host="box-b",
        machine="box-b",
        bridges=[_bridge_row(handle="wt-b1", machine="box-b")],
    )

    async def _fake_local_inventory(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _fake_local_inventory)

    class _ForbiddenSshService:
        async def bridge_inventory(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise AssertionError("SSH carrier must NEVER be called when reflection is active")

    cache = FederationReflectionCache(local_spoke_id="box-a-win")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="box-a-wsl",
                    route_host="box-a-wsl",
                    epoch="ep-wsl",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=wsl_report,
                ),
                ReflectedSpokeEntry(
                    spoke_id="box-b",
                    route_host="box-b",
                    epoch="ep-b",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=box_b_report,
                ),
            ],
        )
    )
    req = _make_request(
        resolver=resolver,
        reflection=cache,
        remote_operations=_ForbiddenSshService(),
    )

    report = await declared_fleet_inventory(req, [], coverage=True, transport="auto")
    assert report["complete"] is True
    assert report["complete_strict"] is True
    assert report["unreachable_hosts"] == {}
    assert report["federation_feed"]["mode"] == "spoke_reflection"
    assert report["federation_feed"]["ssh_probes"] == 0
    # Same-machine Windows + WSL siblings with colliding handle remain independently routable!
    hosts_seen = {(row["route"]["host"], row["handle"]) for row in report["bridges"]}
    assert hosts_seen == {
        ("box-a-win", "wt-shared"),
        ("box-a-wsl", "wt-shared"),
        ("box-b", "wt-b1"),
    }
    assert report["sources"]["hosts"]["box-a-win"]["local"] is True
    assert report["sources"]["hosts"]["box-a-wsl"]["transport"] == "federation_reflection"
    assert report["sources"]["hosts"]["box-b"]["transport"] == "federation_reflection"

    # coverage=False omits fleet_summary / unreachable_hosts / complete_strict.
    compact = await declared_fleet_inventory(req, [], coverage=False, transport="auto")
    assert compact["complete"] is True
    assert "fleet_summary" not in compact
    assert "unreachable_hosts" not in compact
    assert "complete_strict" not in compact

    # Disconnect / HTTP fallback / unsupported Hub: auto NEVER falls back to SSH!
    cache.on_disconnected()
    disc_report = await declared_fleet_inventory(req, [], coverage=True, transport="auto")
    assert disc_report["sources"]["hosts"]["box-a-win"]["local"] is True
    assert disc_report["unreachable_hosts"]["box-b"]["reason"] == "hub_disconnected"
    assert disc_report["complete_strict"] is False
    assert disc_report["federation_feed"]["ssh_probes"] == 0

    cache.on_connected(
        HelloAckFrame(hub_id="hub-1", hub_epoch="he-2", capabilities={}),
        transport_mode="http_sse",
    )
    http_report = await declared_fleet_inventory(req, [], coverage=True, transport="auto")
    assert (
        http_report["unreachable_hosts"]["box-b"]["reason"]
        == "reflection_transport_unavailable"
    )

    cache.on_connected(
        HelloAckFrame(hub_id="hub-1", hub_epoch="he-3", capabilities={}),
        transport_mode="ws",
    )
    unsup_report = await declared_fleet_inventory(req, [], coverage=True, transport="auto")
    assert unsup_report["unreachable_hosts"]["box-b"]["reason"] == "reflection_unsupported"


@pytest.mark.asyncio
async def test_reflected_fleet_duplicate_route_claims_legacy_spoke_and_monotonic_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box_a = _make_machine("box-a", ssh_ready=True)
    box_b = _make_machine("box-b", ssh_ready=False)
    box_legacy = _make_machine("box-legacy", ssh_ready=False)
    box_aged = _make_machine("box-aged", ssh_ready=False)
    resolver = _make_resolver(
        local_key="box-a",
        machines={
            "box-a": box_a,
            "box-b": box_b,
            "box-legacy": box_legacy,
            "box-aged": box_aged,
        },
    )

    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a", machine="box-a")],
    )
    aged_report = _fresh_local_report(
        host="box-aged", machine="box-aged",
        bridges=[_bridge_row(handle="wt-aged", machine="box-aged")],
        age_s=0.5, budget_s=2.0,
    )

    async def _fake_local_inventory(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _fake_local_inventory)

    cache = FederationReflectionCache(local_spoke_id="box-a")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-b1",
                    route_host="box-b",
                    epoch="ep-1",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=_fresh_local_report(host="box-b", machine="box-b", bridges=[]),
                ),
                ReflectedSpokeEntry(
                    spoke_id="spoke-b2",
                    route_host="box-b",
                    epoch="ep-2",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=_fresh_local_report(host="box-b", machine="box-b", bridges=[]),
                ),
                ReflectedSpokeEntry(
                    spoke_id="box-legacy", route_host="box-legacy", epoch="ep-leg",
                    status="connected", bridge_inventory_supported=False, revision=0,
                    elapsed_s=0.0, report=None,
                ),
                ReflectedSpokeEntry(
                    spoke_id="box-aged", route_host="box-aged", epoch="ep-ag",
                    status="connected", bridge_inventory_supported=True, revision=1,
                    # 3.0s elapsed + 0.5s age >= 2.0s budget -> must expire monotonically!
                    elapsed_s=3.0, report=aged_report,
                ),
            ],
        )
    )
    req = _make_request(resolver=resolver, reflection=cache)
    report = await declared_fleet_inventory(req, [], coverage=True, transport="federation")

    hosts = report["sources"]["hosts"]
    assert hosts["box-b"]["reason"] == "ambiguous_spoke_route"
    assert hosts["box-b"]["conflicting_spokes"] == ["spoke-b1", "spoke-b2"]
    assert hosts["box-legacy"]["reason"] == "bridge_inventory_unsupported"
    assert hosts["box-legacy"]["peer_mismatch"]["missing_capabilities"] == [
        BRIDGE_INVENTORY_SNAPSHOTS
    ]
    assert hosts["box-aged"]["freshness_coverage"] == "incomplete"
    assert hosts["box-aged"]["complete"] is False
    assert report["fleet_summary"]["discovery_complete"] is False
    assert report["complete"] is False
    assert report["complete_strict"] is False

    # Explicit hosts lookup via transport="federation" works cleanly too.
    explicit = await fleet_inventory(
        req, ["box-a", "box-b"], coverage=True, transport="federation",
    )
    assert explicit["sources"]["hosts"]["box-a"]["local"] is True
    assert explicit["sources"]["hosts"]["box-b"]["reason"] == "ambiguous_spoke_route"


@pytest.mark.asyncio
async def test_explicit_transport_ssh_override_and_api_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box_a = _make_machine("box-a", ssh_ready=True)
    box_b = _make_machine("box-b", ssh_ready=True, environments=(("linux", "box-b"),))
    resolver = _make_resolver(local_key="box-a", machines={"box-a": box_a, "box-b": box_b})
    ssh_calls: list[str] = []

    class _RecordingSshService:
        async def bridge_inventory(self, host: str, **_kwargs: Any) -> dict[str, Any]:
            ssh_calls.append(host)
            return _fresh_local_report(host=host, machine=host, bridges=[])

    async def _fake_local_inventory(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return _fresh_local_report(host="box-a", machine="box-a", bridges=[])

    monkeypatch.setattr("agent_bridge.bridge_fleet_inventory.inventory", _fake_local_inventory)

    cache = FederationReflectionCache(local_spoke_id="box-a")
    req = _make_request(
        resolver=resolver, reflection=cache, remote_operations=_RecordingSshService(),
    )
    ssh_report = await declared_fleet_inventory(req, [], coverage=True, transport="ssh")
    assert ssh_calls == ["box-b"]
    assert ssh_report["complete"] is True

    # API route rejects explicit transport without fleet/hosts.
    app = FastAPI()
    app.state.resolver = resolver
    app.include_router(bridges_router)
    with TestClient(app) as client:
        r = client.get("/api/v1/bridges", params={"transport": "federation"})
        assert r.status_code == 400


def test_client_transport_capability_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    from agent_bridge.bridge_listing_cli import register as register_listing

    captured_params: list[dict[str, str]] = []

    def _make_client(caps: dict[str, int]) -> BridgeClient:
        client = BridgeClient("http://bridge.local", "test-" + "tok")

        def _fake_request(
            method: str,
            path: str,
            body: dict[str, Any] | None = None,
            *,
            params: dict[str, str] | None = None,
            **_kwargs: Any,
        ) -> Any:
            if path == "/health":
                return {
                    "protocol_version": 999,
                    "min_protocol_version": 1,
                    "capabilities": caps,
                }
            captured_params.append(dict(params or {}))
            return _fresh_local_report(host="box-a", machine="box-a", bridges=[])

        monkeypatch.setattr(client, "_request", _fake_request)
        return client

    # Default auto transport does NOT require bridge_fleet_transport on older daemons.
    legacy = _make_client({"bridge_inventory": 2, "bridge_fleet": 1})
    legacy.list_bridges(fleet=True)
    assert "transport" not in captured_params[-1]

    # Explicit federation transport fails with 426 against an older daemon lacking capability.
    with pytest.raises(BridgeClientError) as exc_info:
        legacy.list_bridges(fleet=True, transport="federation")
    assert exc_info.value.status == 426

    # Modern daemon advertising bridge_fleet_transport accepts explicit transport=federation.
    modern = _make_client({"bridge_inventory": 2, "bridge_fleet": 1, "bridge_fleet_transport": 1})
    modern.list_bridges(fleet=True, transport="federation")
    assert captured_params[-1]["transport"] == "federation"

    # Explicit transport without fleet or hosts raises ValueError immediately.
    with pytest.raises(ValueError, match="transport requires fleet or explicit hosts"):
        modern.list_bridges(all_projects=True, transport="federation")

    # CLI parser exposes --transport {auto,federation,ssh} on `agent-bridge list`.
    parser = argparse.ArgumentParser()
    register_listing(parser.add_subparsers(dest="cmd"))
    parsed = parser.parse_args(["list", "--fleet", "--transport", "federation"])
    assert parsed.fleet is True
    assert parsed.transport == "federation"


@pytest.mark.asyncio
async def test_local_route_conflict_and_extra_reflected_spoke_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    box_a = _make_machine("box-a", ssh_ready=True)
    resolver = _make_resolver(local_key="box-a", machines={"box-a": box_a})
    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-local", machine="box-a")],
    )

    async def _fake_local_inventory(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _fake_local_inventory)

    cache = FederationReflectionCache(local_spoke_id="spoke-a")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-rogue",
                    route_host="box-a",
                    epoch="ep-r",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=_fresh_local_report(host="box-a", machine="box-a", bridges=[]),
                ),
                ReflectedSpokeEntry(
                    spoke_id="spoke-extra",
                    route_host="box-extra",
                    epoch="ep-e",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=_fresh_local_report(
                        host="box-extra",
                        machine="box-extra",
                        bridges=[_bridge_row(handle="wt-extra", machine="box-extra")],
                    ),
                ),
            ],
        )
    )
    req = _make_request(resolver=resolver, reflection=cache)
    report = await declared_fleet_inventory(
        req, ["box-extra"], coverage=True, transport="federation",
    )
    # Local bridges remain readable while rogue conflict is flagged and box-extra is excluded!
    assert ("box-a", "wt-local") in {
        (row["route"]["host"], row["handle"]) for row in report["bridges"]
    }
    assert "box-extra" in report["excluded_hosts"]
    conflict_hosts = [
        ev for ev in report["sources"]["hosts"].values()
        if ev.get("reason") == "ambiguous_spoke_route"
    ]
    assert len(conflict_hosts) == 1
    assert conflict_hosts[0]["conflicting_spokes"] == ["spoke-a", "spoke-rogue"]
    assert report["fleet_summary"]["discovery_complete"] is False
    assert report["complete_strict"] is False

    # Explicit-host read for local host also detects reflected-host collision!
    explicit = await fleet_inventory(req, ["box-a"], coverage=True, transport="federation")
    assert ("box-a", "wt-local") in {
        (row["route"]["host"], row["handle"]) for row in explicit["bridges"]
    }
    explicit_conflicts = [
        ev for ev in explicit["sources"]["hosts"].values()
        if ev.get("reason") == "ambiguous_spoke_route"
    ]
    assert len(explicit_conflicts) == 1
    assert explicit_conflicts[0]["conflicting_spokes"] == ["spoke-a", "spoke-rogue"]
    assert explicit["fleet_summary"]["discovery_complete"] is False
    assert explicit["complete"] is False
    assert explicit["complete_strict"] is False


@pytest.mark.asyncio
async def test_review_hardening_chunking_disconnect_revalidation_dedup_and_age_saturation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    # 1. Superseded connection cannot evict its replacement in broker.
    store = FederationHubStore(hub_id="hub-chunk")
    broker = FederationHubReflectionBroker(store, max_snapshot_frame_bytes=1200)
    store.set_reflection_broker(broker)
    _register_spoke(
        store, spoke_id="spoke-reader", route_host="box-r",
        wants_reflection=True, allow_reflection=True,
    )
    for idx in range(4):
        sid = f"spoke-p{idx}"
        _register_spoke(store, spoke_id=sid, route_host=f"box-p{idx}")
        _push_report(
            store, spoke_id=sid, epoch="ep-1", revision=1,
            report=_fresh_local_report(
                host=f"box-p{idx}",
                machine=f"box-p{idx}",
                bridges=[_bridge_row(handle=f"wt-p{idx}", machine=f"box-p{idx}")],
            ),
        )

    chunks_received: list[dict[str, Any]] = []
    chunks_done = asyncio.Event()

    async def _recv_chunks(payload: dict[str, Any]) -> None:
        chunks_received.append(payload)
        if (
            payload.get("type") == "fleet_reflection_snapshot"
            and len(chunks_received) >= payload.get("chunk_count", 1)
        ):
            chunks_done.set()

    conn_new = object()
    conn_stale = object()
    assert broker.subscribe("spoke-reader", conn=conn_new, send_json=_recv_chunks) is True
    # Late stale connection failing is_current must NOT replace conn_new!
    assert (
        broker.subscribe(
            "spoke-reader", conn=conn_stale, send_json=_recv_chunks, is_current=lambda: False,
        )
        is False
    )
    assert broker.is_subscribed("spoke-reader", conn=conn_new) is True

    await asyncio.wait_for(chunks_done.wait(), timeout=2.0)
    assert chunks_received[0]["chunk_count"] > 1
    cache_chunk = FederationReflectionCache(local_spoke_id="spoke-reader")
    cache_chunk.on_connected(
        HelloAckFrame(
            hub_id="hub-chunk",
            hub_epoch=store.hub_epoch,
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    for raw_chunk in chunks_received:
        frame = FleetReflectionSnapshotFrame.model_validate(raw_chunk)
        assert cache_chunk.apply_snapshot(frame) is True
    assert cache_chunk.snapshot().state == "ready"
    assert len(cache_chunk.snapshot().spokes) == 4
    broker.shutdown()

    # 2. Disconnect during blocked local inventory I/O is observed + local-only strict check.
    box_a = _make_machine("box-a", ssh_ready=True, environments=(("windows", "box-a"),))
    box_b = _make_machine("box-b", ssh_ready=False)
    resolver = _make_resolver(
        local_key="box-a", local_platform="windows", machines={"box-a": box_a, "box-b": box_b},
    )
    cache = FederationReflectionCache(local_spoke_id="spoke-a")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    huge_age_report = _fresh_local_report(
        host="box-b",
        machine="box-b",
        bridges=[_bridge_row(handle="wt-b", machine="box-b")],
        age_s=1e308,
        budget_s=30.0,
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-b-id",
                    route_host="box-b",
                    epoch="ep-b",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=1e308,
                    report=huge_age_report,
                    expired_sources=["managed"],
                ),
            ],
        )
    )

    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a", machine="box-a")],
    )

    async def _fast_local(_req: Any, **_kw: Any) -> dict[str, Any]:
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _fast_local)
    req = _make_request(resolver=resolver, reflection=cache)

    # Huge finite ages saturate safely (strict JSON allow_nan=False passes!).
    sat_report = await declared_fleet_inventory(req, [], coverage=True, transport="federation")
    json.dumps(sat_report, allow_nan=False)
    assert sat_report["sources"]["hosts"]["box-b"]["complete"] is False

    # Excluding a declared spoke by its spoke_id excludes its route cleanly!
    excl_report = await declared_fleet_inventory(
        req, ["spoke-b-id"], coverage=True, transport="federation",
    )
    assert "box-b" in excl_report["excluded_hosts"]
    assert all(row["route"]["host"] != "box-b" for row in excl_report["bridges"])

    # Equivalent explicit host selectors collapse to one local read (no duplicate rows!).
    dedup_report = await fleet_inventory(
        req, ["box-a", "BOX-A"], coverage=True, transport="federation",
    )
    assert len(dedup_report["bridges"]) == 1
    assert dedup_report["fleet_summary"]["reachable_count"] == 1

    # Disconnect mid-await of local inventory is caught immediately!
    async def _disconnecting_local(_req: Any, **_kw: Any) -> dict[str, Any]:
        cache.on_disconnected()
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _disconnecting_local)
    disc_mid = await declared_fleet_inventory(req, [], coverage=True, transport="federation")
    assert disc_mid["federation_feed"]["state"] == "disconnected"
    assert disc_mid["unreachable_hosts"]["box-b"]["reason"] == "hub_disconnected"
    assert disc_mid["complete_strict"] is False

    # Local-only declared topology with disconnected feed must NOT report complete_strict=True!
    local_only_res = _make_resolver(local_key="box-a", machines={"box-a": box_a})
    req_lo = _make_request(resolver=local_only_res, reflection=cache)
    lo_cov = await declared_fleet_inventory(req_lo, [], coverage=True, transport="federation")
    assert lo_cov["complete_strict"] is False
    assert lo_cov["fleet_summary"]["discovery_complete"] is False
    lo_legacy = await declared_fleet_inventory(req_lo, [], coverage=False, transport="federation")
    assert lo_legacy["complete"] is False


@pytest.mark.asyncio
async def test_oversized_spoke_renewal_route_alias_canonicalization_and_single_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Oversized spoke renewal preserves unavailable status without wiping healthy spoke!
    resync_calls: list[tuple[str | None, int]] = []
    cache = FederationReflectionCache(
        local_spoke_id="spoke-a",
        on_resync_needed=lambda hub_epoch, last_seq: resync_calls.append((hub_epoch, last_seq)),
    )
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    healthy_report = _fresh_local_report(
        host="box-b-linux",
        machine="box-b",
        bridges=[_bridge_row(handle="wt-b1", machine="box-b")],
    )
    assert cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-big",
                    route_host="box-big",
                    epoch="ep-big",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=None,
                    error_reason="bridge_inventory_oversized",
                ),
                ReflectedSpokeEntry(
                    spoke_id="spoke-b",
                    route_host="box-b-linux",
                    epoch="ep-b",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=healthy_report,
                ),
            ],
        ),
        now_mono=500.0,
    ) is True

    # Lease renewal for oversized spoke must NOT wipe cache or trigger resync!
    assert cache.apply_delta(
        FleetReflectionDeltaFrame(
            hub_id="hub-1",
            hub_epoch="he-1",
            seq=2,
            action="lease_renew",
            spoke_id="spoke-big",
            epoch="ep-big",
            revision=2,
            elapsed_s=0.2,
            source_ages={"managed": 0.1},
        ),
        now_mono=505.0,
    ) is True
    assert resync_calls == []
    snap_after = cache.snapshot(now_mono=505.5)
    assert snap_after.state == "ready"
    by_id = {s.spoke_id: s for s in snap_after.spokes}
    assert by_id["spoke-big"].revision == 2
    assert by_id["spoke-big"].report is None
    assert by_id["spoke-big"].error_reason == "bridge_inventory_oversized"
    assert by_id["spoke-b"].report is not None

    # 2. Single-environment machine `box-b` with alias `box-b-linux` canonicalizes cleanly
    #    for enrollment, machine-wide exclusion, and explicit host dedup, and only copies once!
    box_a = _make_machine("box-a", ssh_ready=True, environments=(("windows", "box-a"),))
    box_b = _make_machine("box-b", ssh_ready=False, environments=(("linux", "box-b-linux"),))
    resolver = _make_resolver(
        local_key="box-a",
        local_platform="windows",
        machines={"box-a": box_a, "box-b": box_b},
    )
    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a", machine="box-a")],
    )

    async def _local(_req: Any, **_kw: Any) -> dict[str, Any]:
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _local)

    snapshot_calls = 0
    orig_snapshot = cache.snapshot

    def _counting_snapshot(**kw: Any) -> Any:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return orig_snapshot(**kw)

    monkeypatch.setattr(cache, "snapshot", _counting_snapshot)
    req = _make_request(resolver=resolver, reflection=cache)

    # Without exclusions: box-b-linux resolves to declared box-b (no unenrolled box-b!), 1 copy!
    snapshot_calls = 0
    rep = await declared_fleet_inventory(req, [], coverage=True, transport="federation")
    assert snapshot_calls == 1
    assert "box-b" not in rep["unreachable_hosts"]
    assert "box-b" in rep["sources"]["hosts"]
    assert "box-b-linux" not in rep["sources"]["hosts"]
    assert ("box-b", "wt-b1") in {
        (row["route"]["host"], row["handle"]) for row in rep["bridges"]
    }

    # Excluding machine key `box-b` also excludes its alias `box-b-linux`, still only 1 copy!
    snapshot_calls = 0
    excl = await declared_fleet_inventory(req, ["box-b"], coverage=True, transport="federation")
    assert snapshot_calls == 1
    assert "box-b" in excl["excluded_hosts"]
    assert all(row["handle"] != "wt-b1" for row in excl["bridges"])

    # Explicit host selection `["box-b", "box-b-linux"]` collapses to one remote route!
    explicit = await fleet_inventory(
        req, ["box-b", "box-b-linux"], coverage=True, transport="federation",
    )
    assert len(explicit["bridges"]) == 1
    assert explicit["fleet_summary"]["reachable_count"] == 1


@pytest.mark.asyncio
async def test_blocked_ws_teardown_clears_reflection_cache_immediately() -> None:
    """Reflection cache transitions to disconnected BEFORE awaiting stalled WS teardown."""
    teardown_entered = asyncio.Event()
    release_teardown = asyncio.Event()
    fail_recv = asyncio.Event()

    class _BlockingTeardownWs:
        def __init__(self) -> None:
            self._inbox: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, _raw: str) -> None:
            return None

        async def recv(self) -> str:
            if not self._inbox.empty():
                return self._inbox.get_nowait()
            get_task = asyncio.create_task(self._inbox.get())
            fail_task = asyncio.create_task(fail_recv.wait())
            done, pending = await asyncio.wait(
                (get_task, fail_task), return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if fail_task in done:
                raise ConnectionError("simulated receive failure")
            return get_task.result()

    ws = _BlockingTeardownWs()
    ws._inbox.put_nowait(
        HelloAckFrame(
            hub_id="hub-td",
            hub_epoch="he-td",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ).model_dump_json()
    )
    ws._inbox.put_nowait(
        FleetReflectionSnapshotFrame(
            hub_id="hub-td",
            hub_epoch="he-td",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-peer",
                    route_host="box-peer",
                    epoch="ep-p",
                    status="connected",
                    bridge_inventory_supported=True,
                    revision=1,
                    elapsed_s=0.1,
                    report=_fresh_local_report(host="box-peer", machine="box-peer", bridges=[]),
                ),
            ],
        ).model_dump_json()
    )

    class _BlockingCtx:
        async def __aenter__(self) -> _BlockingTeardownWs:
            return ws

        async def __aexit__(self, *_args: Any) -> None:
            teardown_entered.set()
            await release_teardown.wait()

    app = FastAPI()
    app.state.resolver = _make_resolver(
        local_key="box-a", machines={"box-a": _make_machine("box-a")},
    )
    runtime = FederationSpokeRuntime(
        app,
        FederationSpokeConfig(
            endpoint="http://127.0.0.1:9999",
            spoke_id="spoke-td",
            reflect_fleet_bridges=True,
        ),
        epoch="ep-td",
        ws_connector=lambda _url, _headers: _BlockingCtx(),
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    runtime.start()
    try:
        assert await runtime.client.wait_connected(timeout=3.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if app.state.federation_reflection.snapshot().state == "ready":
                break
            await asyncio.sleep(0.02)
        assert app.state.federation_reflection.snapshot().state == "ready"

        # Trigger receive failure while WS __aexit__ stays blocked on release_teardown!
        fail_recv.set()
        await asyncio.wait_for(teardown_entered.wait(), timeout=3.0)
        assert runtime.client.connected is False
        assert app.state.federation_reflection.snapshot().state == "disconnected"
        assert app.state.federation_reflection.snapshot().reason == "hub_disconnected"
        assert app.state.federation_reflection.snapshot().spokes == ()
    finally:
        release_teardown.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_broker_byte_budget_resync_and_shared_immutable_payload() -> None:
    """Per-subscriber byte cap triggers resync and subscribers share one serialized entry."""
    store = FederationHubStore(hub_id="hub-bytes")
    broker = FederationHubReflectionBroker(
        store,
        max_pending_deltas=64,
        max_pending_bytes=2500,
        max_snapshot_frame_bytes=2400,
        send_timeout_s=2.0,
    )
    store.set_reflection_broker(broker)
    _register_spoke(store, spoke_id="spoke-r1", route_host="box-r1")
    _register_spoke(store, spoke_id="spoke-r2", route_host="box-r2")
    _register_spoke(store, spoke_id="spoke-src", route_host="box-src")

    # 1. Two subscribers receive shallow envelopes referencing the SAME shared entry dict.
    got1: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    got2: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def _send1(payload: dict[str, Any]) -> None:
        await got1.put(payload)

    async def _send2(payload: dict[str, Any]) -> None:
        await got2.put(payload)

    broker.subscribe("spoke-r1", conn=object(), send_json=_send1)
    broker.subscribe("spoke-r2", conn=object(), send_json=_send2)
    await asyncio.wait_for(got1.get(), timeout=2.0)
    await asyncio.wait_for(got2.get(), timeout=2.0)

    rep = _fresh_local_report(
        host="box-src", machine="box-src",
        bridges=[_bridge_row(handle="wt-s1", machine="box-src")],
    )
    assert _push_report(store, spoke_id="spoke-src", epoch="ep-1", revision=1, report=rep)
    d1 = await asyncio.wait_for(got1.get(), timeout=2.0)
    d2 = await asyncio.wait_for(got2.get(), timeout=2.0)
    assert d1["entry"]["report"] is d2["entry"]["report"]

    # 2. Exceeding max_pending_bytes (< max_pending_deltas) collapses queue into snapshot resync!
    gate = asyncio.Event()
    entered = asyncio.Event()
    byte_frames: list[dict[str, Any]] = []
    resynced = asyncio.Event()

    async def _send_gated(payload: dict[str, Any]) -> None:
        byte_frames.append(payload)
        if len(byte_frames) == 1:
            entered.set()
            await gate.wait()
            return
        if payload["type"] == "fleet_reflection_snapshot" and len(byte_frames) >= 2:
            resynced.set()

    _register_spoke(store, spoke_id="spoke-r3", route_host="box-r3")
    broker.subscribe("spoke-r3", conn=object(), send_json=_send_gated)
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    # Push 3 upserts (well under max_pending_deltas=64, but exceeding max_pending_bytes=2500).
    for rev in (2, 3, 4):
        assert _push_report(
            store, spoke_id="spoke-src", epoch="ep-1", revision=rev,
            report=_fresh_local_report(
                host="box-src", machine="box-src",
                bridges=[_bridge_row(handle=f"wt-s{rev}", machine="box-src")],
            ),
        )
    gate.set()
    await asyncio.wait_for(resynced.wait(), timeout=2.0)
    snaps = [f for f in byte_frames if f["type"] == "fleet_reflection_snapshot"]
    assert len(snaps) >= 2
    broker.shutdown()


@pytest.mark.asyncio
async def test_round3_unclamped_budget_metadata_cap_explicit_stop_focus_and_route_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy
    import json

    # 1. Unclamped freshness comparison with large finite budgets (age=1e308 > budget=1e300).
    box_a = _make_machine("box-a", ssh_ready=True, environments=(("windows", "box-a"),))
    box_exp = _make_machine("box-exp", ssh_ready=False)
    box_ok = _make_machine("box-ok", ssh_ready=False)
    resolver = _make_resolver(
        local_key="box-a",
        local_platform="windows",
        machines={"box-a": box_a, "box-exp": box_exp, "box-ok": box_ok},
    )
    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a", machine="box-a")],
    )
    focus_seen: list[str | None] = []

    async def _local_inv(_req: Any, **kw: Any) -> dict[str, Any]:
        focus_seen.append(kw.get("activity_focus"))
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _local_inv)

    cache = FederationReflectionCache(local_spoke_id="spoke-a")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-r3",
            hub_epoch="he-r3",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    exp_report = _fresh_local_report(
        host="box-exp", machine="box-exp",
        bridges=[_bridge_row(handle="wt-exp", machine="box-exp")],
        age_s=1e308, budget_s=1e300,
    )
    ok_report = _fresh_local_report(
        host="box-ok", machine="box-ok",
        bridges=[_bridge_row(handle="wt-ok", machine="box-ok")],
        age_s=1e300, budget_s=1e308,
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(
            hub_id="hub-r3",
            hub_epoch="he-r3",
            seq=1,
            spokes=[
                ReflectedSpokeEntry(
                    spoke_id="spoke-exp", route_host="box-exp", epoch="ep-e",
                    status="connected", bridge_inventory_supported=True, revision=1,
                    elapsed_s=1.0, report=exp_report,
                ),
                ReflectedSpokeEntry(
                    spoke_id="spoke-ok", route_host="box-ok", epoch="ep-o",
                    status="connected", bridge_inventory_supported=True, revision=1,
                    elapsed_s=1.0, report=ok_report,
                ),
            ],
        )
    )
    req = _make_request(resolver=resolver, reflection=cache)
    rep = await declared_fleet_inventory(req, [], coverage=True, transport="federation")
    json.dumps(rep, allow_nan=False)
    assert rep["sources"]["hosts"]["box-exp"]["complete"] is False
    assert rep["sources"]["hosts"]["box-exp"]["freshness_coverage"] == "incomplete"
    assert rep["sources"]["hosts"]["box-ok"]["complete"] is True
    assert rep["sources"]["hosts"]["box-ok"]["freshness_coverage"] == "within_budget"

    # 2. Explicit remote activity_focus is rejected; local-only activity_focus succeeds.
    with pytest.raises(ValueError, match="activity_focus"):
        await declared_fleet_inventory(
            req, [], coverage=True, activity_focus="wt-ok", transport="federation",
        )
    with pytest.raises(ValueError, match="activity_focus"):
        await fleet_inventory(
            req, ["box-ok"], coverage=True, activity_focus="wt-ok", transport="federation",
        )
    local_focused = await fleet_inventory(
        req, ["box-a"], coverage=True, activity_focus="wt-a", transport="federation",
    )
    assert local_focused["complete"] is True
    assert focus_seen[-1] == "wt-a"

    # 3. Single-host explicit read only deep-copies the requested route, not unrelated spokes!
    copied_hosts: list[str] = []
    real_deepcopy = copy.deepcopy

    def _spy_deepcopy(obj: Any, memo: Any = None) -> Any:
        if isinstance(obj, dict) and isinstance(obj.get("host"), str) and "bridges" in obj:
            copied_hosts.append(obj["host"])
        return real_deepcopy(obj, memo)

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.copy.deepcopy", _spy_deepcopy)
    monkeypatch.setattr("agent_bridge.federation_reflection.copy.deepcopy", _spy_deepcopy)
    single = await fleet_inventory(req, ["box-ok"], coverage=True, transport="federation")
    assert single["complete"] is True
    assert "box-ok" in copied_hosts
    assert "box-exp" not in copied_hosts

    # 4. Metadata-only roster exceeding max_pending_bytes emits explicit unavailable notice.
    store = FederationHubStore(hub_id="hub-meta-cap")
    broker = FederationHubReflectionBroker(
        store, max_pending_bytes=2048, max_snapshot_frame_bytes=2048, send_timeout_s=2.0,
    )
    store.set_reflection_broker(broker)
    _register_spoke(store, spoke_id="spoke-sub", route_host="box-sub")
    for idx in range(25):
        _register_spoke(
            store, spoke_id=f"spoke-meta-roster-member-{idx:02d}",
            route_host=f"box-meta-roster-member-{idx:02d}",
        )
    got_meta: list[dict[str, Any]] = []
    meta_done = asyncio.Event()

    async def _send_meta(payload: dict[str, Any]) -> None:
        got_meta.append(payload)
        meta_done.set()

    broker.subscribe("spoke-sub", conn=object(), send_json=_send_meta)
    await asyncio.wait_for(meta_done.wait(), timeout=2.0)
    assert len(got_meta) == 1
    assert got_meta[0]["type"] == "fleet_reflection_delta"
    assert got_meta[0]["action"] == "unavailable"
    assert got_meta[0]["reason"] == "reflection_snapshot_budget_exceeded"
    meta_cache = FederationReflectionCache(local_spoke_id="spoke-sub")
    meta_cache.on_connected(
        HelloAckFrame(
            hub_id="hub-meta-cap",
            hub_epoch=store.hub_epoch,
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    assert meta_cache.apply_delta(FleetReflectionDeltaFrame.model_validate(got_meta[0])) is True
    assert meta_cache.snapshot().state == "unsupported"
    assert meta_cache.snapshot().reason == "reflection_snapshot_budget_exceeded"
    broker.shutdown()

    # 5. Explicit runtime.stop() clears reflection cache immediately even if WS teardown blocks!
    teardown_entered = asyncio.Event()
    release_teardown = asyncio.Event()

    class _IdleWs:
        def __init__(self) -> None:
            self._inbox: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, _raw: str) -> None:
            return None

        async def recv(self) -> str:
            return await self._inbox.get()

    ws = _IdleWs()
    ws._inbox.put_nowait(
        HelloAckFrame(
            hub_id="hub-stop",
            hub_epoch="he-stop",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ).model_dump_json()
    )
    ws._inbox.put_nowait(
        FleetReflectionSnapshotFrame(
            hub_id="hub-stop", hub_epoch="he-stop", seq=1, spokes=[],
        ).model_dump_json()
    )

    class _BlockingStopCtx:
        async def __aenter__(self) -> _IdleWs:
            return ws

        async def __aexit__(self, *_args: Any) -> None:
            teardown_entered.set()
            await release_teardown.wait()

    stop_app = FastAPI()
    stop_app.state.resolver = _make_resolver(local_key="box-a", machines={"box-a": box_a})
    stop_rt = FederationSpokeRuntime(
        stop_app,
        FederationSpokeConfig(
            endpoint="http://127.0.0.1:9999",
            spoke_id="spoke-stop",
            reflect_fleet_bridges=True,
        ),
        epoch="ep-stop",
        ws_connector=lambda _u, _h: _BlockingStopCtx(),
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    stop_rt.start()
    assert await stop_rt.client.wait_connected(timeout=3.0)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if stop_app.state.federation_reflection.snapshot().state == "ready":
            break
        await asyncio.sleep(0.02)
    assert stop_app.state.federation_reflection.snapshot().state == "ready"
    stop_task = asyncio.create_task(stop_rt.stop())
    try:
        await asyncio.wait_for(teardown_entered.wait(), timeout=3.0)
        # While stop() is still blocked in WS __aexit__, reflection cache is ALREADY disconnected!
        assert stop_rt.client.connected is False
        assert stop_app.state.federation_reflection.snapshot().state == "disconnected"
        assert stop_app.state.federation_reflection.snapshot().reason == "hub_disconnected"
    finally:
        release_teardown.set()
        await stop_task


@pytest.mark.asyncio
async def test_round4_linear_packing_invalid_overflow_budget_and_local_declared_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.federation_hub_reflection as hub_ref

    # 1. Overflow aging branch rejects missing/zero budget and failed health!
    from agent_bridge.federation_bridge_projection import _age_pushed_source

    no_budget = {"age_seconds": 1e308, "state": "within_budget", "health": "healthy"}
    assert _age_pushed_source(no_budget, 1e308) is False
    zero_budget = {
        "age_seconds": 1e308, "budget_s": 0.0, "state": "within_budget", "health": "healthy",
    }
    assert _age_pushed_source(zero_budget, 1e308) is False
    failed_health = {
        "age_seconds": 1e308, "budget_s": 1e308, "state": "within_budget", "health": "failed",
    }
    assert _age_pushed_source(failed_health, 1e308) is False

    # 2. Local-only declared fleet (or all remotes excluded) allows activity_focus!
    box_a = _make_machine("box-a", ssh_ready=True, environments=(("windows", "box-a"),))
    box_b = _make_machine("box-b", ssh_ready=False)
    local_report = _fresh_local_report(
        host="box-a", machine="box-a", bridges=[_bridge_row(handle="wt-a", machine="box-a")],
    )
    seen_focus: list[str | None] = []

    async def _local_inv(_req: Any, **kw: Any) -> dict[str, Any]:
        seen_focus.append(kw.get("activity_focus"))
        return local_report

    monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _local_inv)
    cache = FederationReflectionCache(local_spoke_id="spoke-a")
    cache.on_connected(
        HelloAckFrame(
            hub_id="hub-f", hub_epoch="he-f",
            capabilities={FLEET_BRIDGE_REFLECTION: FLEET_BRIDGE_REFLECTION_VERSION},
        ),
        transport_mode="ws",
    )
    cache.apply_snapshot(
        FleetReflectionSnapshotFrame(hub_id="hub-f", hub_epoch="he-f", seq=1, spokes=[]),
    )

    lo_res = _make_resolver(local_key="box-a", local_platform="windows", machines={"box-a": box_a})
    lo_rep = await declared_fleet_inventory(
        _make_request(resolver=lo_res, reflection=cache),
        [],
        coverage=True,
        activity_focus="wt-a",
        transport="federation",
    )
    assert lo_rep["complete"] is True
    assert seen_focus[-1] == "wt-a"

    multi_res = _make_resolver(
        local_key="box-a", local_platform="windows", machines={"box-a": box_a, "box-b": box_b},
    )
    excl_rep = await declared_fleet_inventory(
        _make_request(resolver=multi_res, reflection=cache),
        ["box-b"],
        coverage=True,
        activity_focus="wt-a-2",
        transport="federation",
    )
    assert excl_rep["complete"] is True
    assert "box-b" in excl_rep["excluded_hosts"]
    assert seen_focus[-1] == "wt-a-2"

    # 3. Large roster exceeding max_pending_bytes packs linearly (O(N), NOT O(N^2))!
    store = FederationHubStore(hub_id="hub-lin")
    broker = FederationHubReflectionBroker(
        store, max_pending_bytes=12_000, max_snapshot_frame_bytes=4_000, send_timeout_s=2.0,
    )
    store.set_reflection_broker(broker)
    _register_spoke(store, spoke_id="spoke-sub", route_host="box-sub")
    roster_n = 30
    for idx in range(roster_n):
        sid = f"spoke-r{idx:02d}"
        _register_spoke(store, spoke_id=sid, route_host=f"box-r{idx:02d}")
        _push_report(
            store, spoke_id=sid, epoch="ep-1", revision=1,
            report=_fresh_local_report(
                host=f"box-r{idx:02d}",
                machine=f"box-r{idx:02d}",
                bridges=[_bridge_row(handle=f"wt-r{idx:02d}", machine=f"box-r{idx:02d}")],
            ),
        )

    serialize_calls = 0
    real_size = hub_ref._serialized_size

    def _counting_size(obj: Any) -> int:
        nonlocal serialize_calls
        serialize_calls += 1
        return real_size(obj)

    monkeypatch.setattr(hub_ref, "_serialized_size", _counting_size)
    with store._lock:
        chunks, fits = broker._build_snapshot_chunks_locked(
            exclude_spoke_id="spoke-sub", seq=1, now_mono=time.monotonic(),
        )
    assert fits is True
    assert sum(sz for _p, sz in chunks) <= 12_000
    # Linear bound: at most ~2 serializations per entry + 1 per chunk (quadratic would be >450).
    assert serialize_calls <= roster_n * 2 + len(chunks) + 4
    broker.shutdown()


# ---------------------------------------------------------------------------
# 5. End-to-End Real Loopback WebSocket Reflection + <200 ms Warm Latency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2e_hub_ws_reflection_warm_latency_under_200ms_and_live_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    caller_tok = "caller-" + "token-val"
    spoke_tok = "spoke-" + "token-val"
    spoke_a_tok = "spoke-a-" + "dedicated-val"
    hub_cfg = FederationHubConfig(
        host="127.0.0.1",
        port=port,
        hub_id="hub-e2e-reflect",
        caller_token=caller_tok,
        spoke_token=spoke_tok,
        spoke_tokens={"spoke-a": spoke_a_tok},
        reflection_spokes=["spoke-a"],  # spoke-unauth is intentionally NOT authorized!
    )
    hub_app = create_hub_app(hub_cfg)
    # Hub /health must NOT advertise bridge_fleet_transport (it does not support --transport ssh).
    with TestClient(hub_app) as hub_tc:
        hub_health = hub_tc.get("/health").json()
        assert "bridge_fleet_transport" not in hub_health["capabilities"]
        assert (
            hub_health["capabilities"][FLEET_BRIDGE_REFLECTION]
            == FLEET_BRIDGE_REFLECTION_VERSION
        )
    server = uvicorn.Server(
        uvicorn.Config(
            hub_app,
            host="127.0.0.1",
            port=port,
            ws="wsproto",
            log_level="error",
        )
    )
    serve_task = asyncio.create_task(server.serve())

    async def _wait_hub_ready() -> None:
        deadline = time.monotonic() + 5.0
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as hc:
            while time.monotonic() < deadline:
                with contextlib.suppress(httpx.HTTPError, OSError):
                    r = await hc.get("/health?probe=liveness")
                    if r.status_code == 200:
                        return
                await asyncio.sleep(0.02)
        raise AssertionError("Hub did not start in time")

    await _wait_hub_ready()

    # Build 3 minimal spoke apps: spoke-a (authorized), spoke-b (publisher), spoke-unauth (denied).
    state_b: dict[str, Any] = {
        "report": _fresh_local_report(
            host="box-b",
            machine="box-b",
            bridges=[_bridge_row(handle="wt-b1", machine="box-b", turn_state="idle")],
        )
    }
    report_a = _fresh_local_report(
        host="box-a",
        machine="box-a",
        bridges=[_bridge_row(handle="wt-a1", machine="box-a", turn_state="active")],
    )

    def _build_spoke_app(
        *,
        local_key: str,
        report_getter: Callable[[], dict[str, Any]],
        machines: dict[str, Any],
    ) -> FastAPI:
        app = FastAPI()
        app.state.resolver = _make_resolver(local_key=local_key, machines=machines)

        @app.get("/api/v1/bridges")
        async def _bridges(local_only: bool = False) -> dict[str, Any]:
            return report_getter()

        return app

    machines = {
        "box-a": _make_machine("box-a", ssh_ready=True),
        "box-b": _make_machine("box-b", ssh_ready=False),
    }
    app_a = _build_spoke_app(local_key="box-a", report_getter=lambda: report_a, machines=machines)
    app_b = _build_spoke_app(
        local_key="box-b", report_getter=lambda: state_b["report"], machines=machines,
    )
    app_unauth = _build_spoke_app(
        local_key="box-u",
        report_getter=lambda: _fresh_local_report(host="box-u", machine="box-u", bridges=[]),
        machines={"box-u": _make_machine("box-u", ssh_ready=True)},
    )

    base_url = f"http://127.0.0.1:{port}"
    rt_a = FederationSpokeRuntime(
        app_a,
        FederationSpokeConfig(
            endpoint=base_url,
            token=spoke_a_tok,
            spoke_id="spoke-a",
            route_host="box-a",
            reflect_fleet_bridges=True,
        ),
        epoch="ep-a-1",
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    rt_b = FederationSpokeRuntime(
        app_b,
        FederationSpokeConfig(
            endpoint=base_url,
            token=spoke_tok,
            spoke_id="spoke-b",
            route_host="box-b",
            reflect_fleet_bridges=False,
        ),
        epoch="ep-b-1",
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    rt_unauth = FederationSpokeRuntime(
        app_unauth,
        FederationSpokeConfig(
            endpoint=base_url,
            token=spoke_tok,
            spoke_id="spoke-unauth",
            route_host="box-u",
            reflect_fleet_bridges=True,
        ),
        epoch="ep-u-1",
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )

    rt_a.start()
    rt_b.start()
    rt_unauth.start()
    try:
        assert await rt_a.client.wait_connected(timeout=5.0)
        assert await rt_b.client.wait_connected(timeout=5.0)
        assert await rt_unauth.client.wait_connected(timeout=5.0)

        # Unauthorized spoke MUST NOT receive reflection!
        assert app_unauth.state.federation_reflection.snapshot().state == "unsupported"
        assert app_unauth.state.federation_reflection.snapshot().reason == "reflection_unsupported"
        assert app_unauth.state.federation_reflection.snapshot().spokes == ()

        # Wait for spoke-a to receive spoke-b's bridge inventory via Hub WS reflection.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = app_a.state.federation_reflection.snapshot()
            b_entries = [
                s for s in snap.spokes if s.spoke_id == "spoke-b" and s.report is not None
            ]
            if snap.state == "ready" and b_entries:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError(
                f"spoke-a did not receive reflected spoke-b report: "
                f"{app_a.state.federation_reflection.status_summary()}"
            )

        # Patch local inventory helper on spoke-a so declared_fleet_inventory reads report_a
        # directly and verify ZERO SSH probes + warm latency < 200 ms!
        class _NoSsh:
            async def bridge_inventory(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                raise AssertionError("SSH probe attempted during reflected fleet read")

        app_a.state.remote_operations = _NoSsh()
        req_a = SimpleNamespace(app=app_a)

        async def _local_inv(_req: Any, **_kw: Any) -> dict[str, Any]:
            return report_a

        monkeypatch.setattr("agent_bridge.bridge_fleet_reflection.inventory", _local_inv)
        t0 = time.perf_counter()
        fleet = await declared_fleet_inventory(req_a, [], coverage=True, transport="auto")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 200.0, (
            f"Warm reflected fleet read took {elapsed_ms:.1f}ms (>= 200ms)"
        )
        assert fleet["complete"] is True
        assert fleet["complete_strict"] is True
        assert fleet["federation_feed"]["mode"] == "spoke_reflection"
        assert fleet["federation_feed"]["ssh_probes"] == 0
        handles = {(row["route"]["host"], row["handle"]) for row in fleet["bridges"]}
        assert ("box-a", "wt-a1") in handles
        assert ("box-b", "wt-b1") in handles

        # Live delta propagation: spoke-b updates bridges and wakes publisher -> spoke-a sees.
        state_b["report"] = _fresh_local_report(
            host="box-b",
            machine="box-b",
            bridges=[
                _bridge_row(handle="wt-b1", machine="box-b", turn_state="active"),
                _bridge_row(handle="wt-b2", machine="box-b", turn_state="idle"),
            ],
        )
        rt_b.trigger_sync()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            updated = await declared_fleet_inventory(
                req_a, [], coverage=True, transport="auto",
            )
            if ("box-b", "wt-b2") in {
                (row["route"]["host"], row["handle"]) for row in updated["bridges"]
            }:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("spoke-a did not receive live reflected delta wt-b2")

        # Reconnect / epoch rotation on spoke-b propagates cleanly to spoke-a!
        rt_b.epoch = "ep-b-2"
        rt_b._bridge_inventory.reset_epoch()
        rt_b.client.request_epoch_rotation("ep-b-2")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = app_a.state.federation_reflection.snapshot()
            b_list = [
                s for s in snap.spokes
                if s.spoke_id == "spoke-b" and s.epoch == "ep-b-2" and s.report is not None
            ]
            if b_list:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("spoke-a did not observe spoke-b epoch rotation ep-b-2")
    finally:
        await rt_a.stop()
        await rt_b.stop()
        await rt_unauth.stop()
        server.should_exit = True
        await serve_task
