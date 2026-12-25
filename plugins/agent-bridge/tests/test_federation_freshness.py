from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message, Scope
from test_federation_hub import _make_hub_config
from test_federation_spoke import _InMemoryWs, _make_local_spoke_app
from test_worktree_metadata import metadata_boundary as metadata_boundary
from test_worktree_native_resume import boundary as boundary

from agent_bridge import bridge_inventory, federation_spoke_client, federation_store
from agent_bridge.bridge_observations import local_worktrees
from agent_bridge.federation_config import build_federation_auth_headers
from agent_bridge.federation_freshness import (
    CAPABILITY,
    EVENT,
    MAX_SOURCES,
    SNAPSHOT_SOURCES,
    CoveragePublication,
)
from agent_bridge.federation_hub_app import create_hub_app
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.federation_wire import HelloAckFrame, PingFrame

_BASE = "/api/v1/federation"
_SNAPSHOT = f"{_BASE}/inventory-freshness"
_SPOKE = f"{_BASE}/spokes/spoke-a"


def _coverage(revision: int = 1, **overrides: Any) -> dict[str, Any]:
    return {
        "type": "state_delta", "spoke_id": "spoke-a", "epoch": "e1",
        "kind": CAPABILITY, "action": "upsert", "key": "spoke-a",
        "item": {
            "revision": revision, "complete_at_sample": True, "activity_complete": True,
            "sources": [
                {"name": name, "authoritative": True, "state": "within_budget",
                 "health": "healthy", "remaining_s": 1.0 if name == "extension" else 4.0}
                for name in SNAPSHOT_SOURCES
            ],
        },
        **overrides,
    }


@asynccontextmanager
async def _stream(
    app: FastAPI, headers: dict[str, str], snapshot: dict[str, Any],
) -> AsyncIterator[asyncio.Queue[Message]]:
    responses: asyncio.Queue[Message] = asyncio.Queue()
    request: asyncio.Queue[Message] = asyncio.Queue()
    request.put_nowait({"type": "http.request", "body": b""})
    scope: Scope = {
        "type": "http", "asgi": {"spec_version": "2.3"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": f"{_BASE}/events",
        "query_string": urlencode({
            "after": snapshot["after"], "hub_epoch": snapshot["hub_epoch"],
            "inventory_freshness": 1,
        }).encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    task = asyncio.create_task(app(scope, request.get, responses.put))
    try:
        assert (await asyncio.wait_for(responses.get(), 2))["status"] == 200
        yield responses
    finally:
        request.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 2)


async def _next_coverage(responses: asyncio.Queue[Message]) -> tuple[int, dict[str, Any]]:
    async def read() -> tuple[int, dict[str, Any]]:
        while True:
            lines = (await responses.get())["body"].decode().splitlines()
            if f"event: {EVENT}" in lines:
                return int(lines[0].removeprefix("id: ")), json.loads(lines[2][6:])["data"]

    return await asyncio.wait_for(read(), 2)


@pytest.mark.asyncio
async def test_authenticated_sse_covers_publish_expiry_disconnect_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = create_hub_app(_make_hub_config())
    store = hub.state.hub_store
    caller = build_federation_auth_headers("caller-tok-123")
    spoke = build_federation_auth_headers("spoke-a-tok")
    now = 100.0
    monkeypatch.setattr(federation_store, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: now,
    ))

    async def no_probe(*args: Any, **kwargs: Any) -> None:
        pytest.fail("A hub coverage read or subscriber reached the spoke RPC router")

    monkeypatch.setattr(hub.state.hub_rpc, "dispatch_rpc", no_probe)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub), base_url="http://hub") as http:
        assert (await http.get(_SNAPSHOT, headers=spoke)).status_code == 403
        assert (await http.get(f"{_BASE}/events?inventory_freshness=1", headers=caller)).status_code == 428
        hello = {"spoke_id": "spoke-a", "epoch": "e1", "capabilities": {CAPABILITY: 1}}
        ack = await http.post(f"{_SPOKE}/hello", headers=spoke, json=hello)
        assert ack.json()["capabilities"] == {CAPABILITY: 1}
        snapshot = (await http.get(_SNAPSHOT, headers=caller)).json()
        assert snapshot["spokes"][0]["status"] == "unconfirmed"
        async with _stream(hub, caller, snapshot) as feed:
            denied = await http.post(f"{_SPOKE}/delta", headers=caller, json=_coverage())
            assert denied.status_code == 403
            assert (await http.post(f"{_SPOKE}/delta", headers=spoke, json=_coverage())).status_code == 200
            cursor, observed = await _next_coverage(feed)
            assert cursor > snapshot["after"]
            assert (observed["status"], observed["confidence"]) == ("observed", "advisory")
            assert observed["activity_complete_at_sample"] is True
            now += 1.25
            store.record_heartbeat("spoke-a", epoch="e1")
            store.reap_liveness()
            expired_cursor, expired = await _next_coverage(feed)
            assert expired_cursor > cursor and expired["revision"] == observed["revision"]
            assert expired["status"] == "expired"
            assert [item["state"] for item in expired["sources"]] == [
                "within_budget", "within_budget", "within_budget", "exceeded",
            ]

        assert store.mark_disconnected("spoke-a", epoch="e1")
        # Reconnect from the last applied event, not the spoke publication revision.
        async with _stream(hub, caller, {**snapshot, "after": expired_cursor}) as feed:
            _, withdrawn = await _next_coverage(feed)
            assert (withdrawn["status"], withdrawn["reason"], withdrawn["sources"]) == (
                "withdrawn", "disconnected", [],
            )
            await http.post(f"{_SPOKE}/hello", headers=spoke, json=hello)
            _, unconfirmed = await _next_coverage(feed)
            assert unconfirmed["status"] == "unconfirmed"
            replay = await http.post(f"{_SPOKE}/delta", headers=spoke, json=_coverage())
            assert replay.status_code == 409
            fresh = await http.post(f"{_SPOKE}/delta", headers=spoke, json=_coverage(2))
            assert fresh.status_code == 200
            latest, current = await _next_coverage(feed)
            retained = (await http.get(_SNAPSHOT, headers=caller)).json()
            assert retained["after"] == latest
            assert retained["spokes"] == [current]


@pytest.mark.asyncio
async def test_skew_invalid_publications_and_cursor_gaps() -> None:
    hub = create_hub_app(_make_hub_config(max_fleet_events=2))
    spoke = build_federation_auth_headers("spoke-a-tok")
    caller = build_federation_auth_headers("caller-tok-123")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub), base_url="http://hub") as http:
        start = (await http.get(_SNAPSHOT, headers=caller)).json()
        assert start["after"] == 0
        hello = {"spoke_id": "spoke-a", "epoch": "e1", "capabilities": {CAPABILITY: True}}
        ack = await http.post(f"{_SPOKE}/hello", headers=spoke, json=hello)
        assert "capabilities" not in ack.json()
        assert (await http.post(f"{_SPOKE}/delta", headers=spoke, json=_coverage())).status_code == 409
        legacy = (await http.get(_SNAPSHOT, headers=caller)).json()
        assert legacy["spokes"] == [] and legacy["missing_coverage"] == "unconfirmed"

        await http.post(f"{_SPOKE}/hello", headers=spoke, json={
            **hello, "epoch": "e2", "capabilities": {CAPABILITY: 1},
        })
        oversized = _coverage(epoch="e2")
        oversized["item"]["sources"] *= MAX_SOURCES
        malformed = _coverage(epoch="e2")
        malformed["item"]["sources"][0]["state"] = "fresh_forever"
        private_path = _coverage(epoch="e2")
        private_path["item"]["sources"][0]["name"] = "worktree:/private/path"
        for invalid in (
            _coverage(), _coverage(epoch="e2", key="spoke-b"), oversized, malformed, private_path,
        ):
            assert (await http.post(f"{_SPOKE}/delta", headers=spoke, json=invalid)).status_code == 409
        assert (await http.get(_SNAPSHOT, headers=caller)).json()["spokes"][0]["status"] == "unconfirmed"
        assert (await http.post(
            f"{_SPOKE}/delta", headers=spoke, json=_coverage(epoch="e2"),
        )).status_code == 200
        replay = await http.get(f"{_BASE}/events", headers=caller, params={
            "after": 0, "inventory_freshness": 1, "hub_epoch": start["hub_epoch"],
        })
        assert '"code":"replay_gap"' in replay.text
        replaced = await http.get(f"{_BASE}/events", headers=caller, params={
            "after": 0, "inventory_freshness": 1, "hub_epoch": "superseded-hub",
        })
        assert '"code":"cursor_invalidated"' in replaced.text


def test_authenticated_websocket_accepts_only_the_bound_spoke_and_epoch() -> None:
    hub = create_hub_app(_make_hub_config(spoke_token=None))
    caller = build_federation_auth_headers("caller-tok-123")
    spoke = build_federation_auth_headers("spoke-a-tok")
    with TestClient(hub) as http, http.websocket_connect(f"{_BASE}/ws", headers=spoke) as ws:
        ws.send_json({
            "type": "hello", "spoke_id": "spoke-a", "epoch": "e1", "capabilities": {CAPABILITY: 1},
        })
        assert ws.receive_json()["capabilities"] == {CAPABILITY: 1}
        ws.send_json(_coverage(spoke_id="spoke-b", key="spoke-b"))
        ws.send_json(_coverage(epoch="e2"))
        ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
        assert ws.receive_json()["type"] == "pong"
        assert http.get(_SNAPSHOT, headers=caller).json()["spokes"][0]["status"] == "unconfirmed"
        ws.send_json(_coverage())
        ws.send_text(PingFrame(spoke_id="spoke-a").model_dump_json())
        assert ws.receive_json()["type"] == "pong"
        assert http.get(_SNAPSHOT, headers=caller).json()["spokes"][0]["revision"] == 1


def test_full_outbound_queue_refuses_publication_and_send_ages_retained_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, _ = _make_local_spoke_app(federation_endpoint="https://hub.example")
    runtime = FederationSpokeRuntime(
        local, local.state.config.federation, epoch="e1", max_queue_size=16,
    )
    client = runtime.client
    pub = CoveragePublication.model_validate(_coverage()["item"])
    now = 100.0
    monkeypatch.setattr(federation_spoke_client, "time", SimpleNamespace(monotonic=lambda: now))
    for _ in range(16):
        assert client.enqueue_frame({"type": "snapshot"})
    assert not client.enqueue_freshness(pub, sampled_at=now)
    assert client.consume_overflow_flag()
    for _ in range(16):
        assert client._outbound.get_nowait() == {"type": "snapshot"}
    assert client.enqueue_freshness(pub, sampled_at=now)
    now += 1.25
    prepared = client._prepare_outbound(client._outbound.get_nowait())
    assert "_coverage_sampled_at" not in prepared
    prepared_sources = {source["name"]: source for source in prepared["item"]["sources"]}
    assert prepared_sources["extension"]["state"] == "exceeded"
    assert prepared_sources["extension"]["remaining_s"] == 0
    assert prepared_sources["managed"]["remaining_s"] == 2.75


@pytest.mark.asyncio
@pytest.mark.parametrize("negotiated", [False, True])
async def test_spoke_negotiates_and_publishes_without_a_complete_broad_snapshot(
    monkeypatch: pytest.MonkeyPatch, negotiated: bool,
) -> None:
    local, _ = _make_local_spoke_app(federation_endpoint="https://hub.example")
    ws = _InMemoryWs()
    observed = asyncio.Event()

    @asynccontextmanager
    async def connect(*args: Any, **kwargs: Any) -> AsyncIterator[_InMemoryWs]:
        yield ws

    async def inventory(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs == {"local_only": True, "transport_free": True}
        observed.set()
        source = {
            "state": "within_budget", "health": "healthy", "age_seconds": 1.0, "budget_s": 30.0,
            "irrelevant": "/private/metadata",
        }
        return {
            "host": "local-host", "source_freshness_version": 1, "freshness_sample_offset_s": 0.0,
            "complete_authoritative": True, "activity_complete": False,
            "sources": {
                **dict.fromkeys(SNAPSHOT_SOURCES, source),
                "worktrees": {"sources": {
                    "web-app@dev6": {**source, "authoritative": True},
                    "foreign": {**source, "authoritative": False},
                }},
            },
        }

    async def unavailable() -> Any:
        raise RuntimeError("Legacy inventory is unavailable")

    monkeypatch.setattr(bridge_inventory, "inventory", inventory)
    runtime = FederationSpokeRuntime(local, local.state.config.federation, ws_connector=connect)
    if negotiated:
        monkeypatch.setattr(runtime, "collect_snapshot", unavailable)
    runtime.start()
    try:
        hello = json.loads(await asyncio.wait_for(ws.to_hub.get(), 2))
        assert hello["capabilities"][CAPABILITY] == 1
        ws.to_spoke.put_nowait(HelloAckFrame(
            hub_id="hub", hub_epoch="he1", capabilities={CAPABILITY: 1} if negotiated else None,
        ).model_dump_json(exclude_none=True))
        item = json.loads(await asyncio.wait_for(ws.to_hub.get(), 2))
        if negotiated:
            assert item["kind"] == CAPABILITY and observed.is_set()
            assert item["item"]["activity_complete"] is False
            assert {source["name"] for source in item["item"]["sources"]} == {
                *SNAPSHOT_SOURCES, "worktree:web-app@dev6",
            }
            assert all(0 < source["remaining_s"] <= 29.0 for source in item["item"]["sources"])
            assert "irrelevant" not in str(item) and "_coverage_sampled_at" not in item
        else:
            assert item["type"] == "state_delta"
            assert item["kind"] in {"session", "live_session"} and item["action"] == "upsert"
            assert not observed.is_set()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_transport_free_warming_excludes_even_authoritative_loopback(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = metadata_boundary.request.app.state
    resolver = state.resolver
    resolver._local_machine = SimpleNamespace(key=metadata_boundary.entry.machine)
    direct = resolver.agents["example"]
    direct.worktree_discovery, direct.host, direct.provider = True, None, None
    resolver.agents["other-project@dev6"] = SimpleNamespace(
        **{**vars(direct), "host": "local-loopback", "project": "other-project"},
    )
    resolver._is_local_loopback_agent = lambda config: config.host == "local-loopback"
    warmed: list[set[str]] = []
    monkeypatch.setattr(state.worktree_discovery_cache, "warm_local_if_stale", warmed.append)
    result = await local_worktrees(metadata_boundary.request, transport_free=True)
    assert warmed == [{"example"}]
    assert result["discovery"]["sources"]["other-project@dev6"]["authoritative"] is True
    assert result["discovery"]["sources"]["other-project@dev6"]["freshness"] == "unknown"
