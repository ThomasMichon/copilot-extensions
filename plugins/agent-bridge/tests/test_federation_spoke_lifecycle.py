"""Focused lifecycle & resilience regression tests for spoke federation (Slice 1.3)."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge.app_lifecycle import _watch_passive_federation_promotion
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.federation_config import FederationSpokeConfig
from agent_bridge.federation_spoke_client import FederationSpokeClient
from agent_bridge.federation_spoke_runtime import (
    FederationSpokeRuntime,
    start_spoke_federation,
    stop_spoke_federation,
)
from agent_bridge.federation_wire import (
    HelloAckFrame,
    HelloFrame,
    LiveSessionEventFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from agent_bridge.models import ServiceConfig
from agent_bridge.session_runtime import session_manager_from_config


class _InMemoryWs:
    def __init__(self) -> None:
        self.to_hub: asyncio.Queue[str] = asyncio.Queue()
        self.to_spoke: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    async def send(self, text: str) -> None:
        if self.closed:
            raise ConnectionError("closed")
        await self.to_hub.put(text)

    async def recv(self) -> str:
        item = await self.to_spoke.get()
        if item is None:
            raise ConnectionError("closed by hub")
        return item

    def close(self) -> None:
        self.closed = True
        self.to_spoke.put_nowait(None)


class _SimpleLiveStore:
    def __init__(self, logs: dict[str, EventLog]) -> None:
        self._logs = logs

    def get(self, session_id: str) -> EventLog | None:
        return self._logs.get(session_id)


def _make_app(
    *,
    live_logs: dict[str, EventLog] | None = None,
    session_manager: Any = None,
    passive: bool = False,
) -> tuple[FastAPI, dict[str, Any]]:
    data: dict[str, Any] = {
        "agents": [{"name": "alpha"}],
        "worktrees": {"alpha": [{"id": "wt-1", "path": "/repo/wt-1"}]},
        "sessions": [],
        "live_sessions": [{"session_id": "live-1", "worktree_id": "wt-live", "status": "alive"}],
    }
    app = FastAPI()
    app.state.config = ServiceConfig(
        federated_endpoint="https://hub.example.test",
        federation=FederationSpokeConfig(
            endpoint="https://hub.example.test",
            token="spoke-secret",  # noqa: S106
            spoke_id="spoke-lifecycle",
            machine="host-a",
            environment="linux",
            reconnect_min_s=0.05,
            reconnect_max_s=0.1,
        ),
    )
    app.state.auth_token = "local-tok"
    app.state.passive = passive
    app.state.shutting_down = False
    app.state.session_manager = session_manager
    app.state.live_event_store = _SimpleLiveStore(live_logs or {})

    @app.get("/api/v1/agents")
    async def get_agents() -> Any:
        return {"agents": data["agents"]}

    @app.get("/api/v1/worktrees")
    async def get_worktrees() -> Any:
        return {"groups": data["worktrees"], "discovery": {"completeness": "complete"}}

    @app.get("/api/v1/sessions")
    async def get_sessions() -> Any:
        return {"sessions": data["sessions"]}

    @app.get("/api/v1/live-sessions")
    async def get_live_sessions() -> Any:
        return {"live_sessions": data["live_sessions"]}

    return app, data


@pytest.mark.asyncio
async def test_shutdown_during_outage_and_interrupted_drain_replay_after_reconnect() -> None:
    """Outage shutdowns and interrupted drains must replay remaining output + session_ended after reconnect."""
    live_log = EventLog(session_id="live-1", worktree_id="wt-live")
    app, data = _make_app(live_logs={"live-1": live_log})

    ws1 = _InMemoryWs()
    ws2 = _InMemoryWs()
    sockets = [ws1, ws2]
    idx = {"n": 0}

    @asynccontextmanager
    async def _connect(_url: str, _headers: dict[str, str]) -> Any:
        sock = sockets[min(idx["n"], len(sockets) - 1)]
        idx["n"] += 1
        yield sock

    runtime = FederationSpokeRuntime(
        app,
        app.state.config.federation,
        ws_connector=_connect,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=0.05,
    )
    runtime.start()
    try:
        # Cycle 1 connects, receives snapshot, then drops
        h1 = parse_wire_frame(json.loads(await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)))
        assert isinstance(h1, HelloFrame)
        await ws1.to_spoke.put(HelloAckFrame(hub_id="hub-1", hub_epoch="he-1").model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)
        snap1 = parse_wire_frame(json.loads(await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)))
        assert isinstance(snap1, SnapshotFrame)

        # Simulate link outage BEFORE final output + shutdown notification arrive
        ws1.close()
        for _ in range(40):
            if not runtime.client.connected:
                break
            await asyncio.sleep(0.02)
        assert not runtime.client.connected

        live_log.append("agent_message", {"content": "outage-msg-1"})
        live_log.append("agent_message", {"content": "outage-msg-2"})
        # Session is removed locally and notifies shutdown while disconnected
        data["live_sessions"] = []
        runtime.notify_live_session_ended("live-1", worktree_id="wt-live", reason="cli_exit")
        # Even after live_event_store drops the log, runtime retained it
        app.state.live_event_store._logs.clear()

        # Cycle 2 reconnects; hub already had seq=1 from an interrupted prior drain
        h2 = parse_wire_frame(json.loads(await asyncio.wait_for(ws2.to_hub.get(), timeout=3.0)))
        assert isinstance(h2, HelloFrame)
        await ws2.to_spoke.put(
            HelloAckFrame(
                hub_id="hub-1",
                hub_epoch="he-1",
                live_cursors={"live-1": 1},
            ).model_dump_json()
        )
        assert await runtime.client.wait_connected(timeout=3.0)

        frames: list[Any] = []
        for _ in range(4):
            raw = await asyncio.wait_for(ws2.to_hub.get(), timeout=3.0)
            frames.append(parse_wire_frame(json.loads(raw)))

        ev_frames = [f for f in frames if isinstance(f, LiveSessionEventFrame)]
        delta_frames = [f for f in frames if isinstance(f, StateDeltaFrame)]
        assert [(f.seq, f.event, f.data.get("content")) for f in ev_frames] == [
            (2, "agent_message", "outage-msg-2"),
            (3, "session_ended", None),
        ]
        assert any(
            d.kind == "live_session" and d.action == "remove" and d.key == "live-1"
            for d in delta_frames
        )
    finally:
        ws1.close()
        ws2.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_elevated_subdaemon_skips_federation_and_passive_promotion_starts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Elevated subdaemon must never register with hub; promoted passive primary must start."""
    import agent_bridge.elevated as elevated_mod
    from zdd import routing as zdd_routing

    app_sub, _ = _make_app(passive=False)
    monkeypatch.setattr(elevated_mod, "is_subdaemon", lambda: True)
    assert start_spoke_federation(app_sub) is None
    assert getattr(app_sub.state, "federation_spoke", None) is None

    # Primary starts passive: does not connect while passive, starts once routing table flips to our PID
    monkeypatch.setattr(elevated_mod, "is_subdaemon", lambda: False)
    app_primary, _ = _make_app(passive=True)
    assert start_spoke_federation(app_primary) is None

    promoted = {"active": False}

    def _fake_read_table(_cfg_dir: Any) -> dict[str, Any]:
        if promoted["active"]:
            return {
                "active": {
                    "bind": "127.0.0.1",
                    "pid": os.getpid(),
                    "port": 9123,
                    "generation": 2,
                }
            }
        return {
            "active": {
                "bind": "127.0.0.1",
                "pid": os.getpid() + 99999,
                "port": 9122,
                "generation": 1,
            }
        }

    monkeypatch.setattr(zdd_routing, "read_table", _fake_read_table)
    watch_task = asyncio.create_task(_watch_passive_federation_promotion(app_primary))
    try:
        await asyncio.sleep(0.05)
        assert getattr(app_primary.state, "federation_spoke", None) is None
        promoted["active"] = True
        await asyncio.wait_for(watch_task, timeout=3.0)
        assert getattr(app_primary.state, "federation_spoke", None) is not None
    finally:
        watch_task.cancel()
        await asyncio.gather(watch_task, return_exceptions=True)
        await stop_spoke_federation(app_primary)


@pytest.mark.asyncio
async def test_http_sse_eof_waits_for_inflight_rpc_reply_post_completion() -> None:
    """When SSE /commands reaches EOF while an RPC reply POST is mid-flight, finish the POST first."""
    app, _ = _make_app()
    reply_started = asyncio.Event()
    reply_finished = asyncio.Event()
    posted_replies: list[dict[str, Any]] = []

    req_frame = RpcRequestFrame(rpc_id="rpc-eof-1", method="GET", path="/api/v1/agents")
    sse_bytes = f"event: rpc_request\ndata: {req_frame.model_dump_json()}\n\n".encode()

    class _SingleEventStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield sse_bytes
            # Yield briefly so _admit_rpc + worker + _reply_loop start the POST, then hit EOF
            await asyncio.sleep(0.05)

    class _SlowReplyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/hello"):
                return httpx.Response(
                    200,
                    text=HelloAckFrame(hub_id="hub-http", hub_epoch="he-1").model_dump_json(),
                    headers={"content-type": "application/json"},
                )
            if request.url.path.endswith("/commands"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_SingleEventStream(),
                )
            if "/rpc/" in request.url.path:
                reply_started.set()
                await asyncio.sleep(0.15)
                posted_replies.append(json.loads(request.content.decode("utf-8")))
                reply_finished.set()
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json={"ok": True})

    @asynccontextmanager
    async def _fail_ws(_url: str, _headers: dict[str, str]) -> Any:
        class _UpgradeErr(Exception):
            status_code = 426

        raise _UpgradeErr("no ws")
        yield  # pragma: no cover

    def _http_factory(headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=_SlowReplyTransport(),
            base_url="https://hub.example.test",
            headers=headers,
        )

    async def _handle_rpc(req: RpcRequestFrame) -> RpcResponseFrame:
        return RpcResponseFrame(rpc_id=req.rpc_id, status_code=200, body={"ok": True})

    client = FederationSpokeClient(
        app.state.config.federation,
        spoke_id="spoke-lifecycle",
        epoch="ep-1",
        rpc_handler=_handle_rpc,
        ws_connector=_fail_ws,
        http_client_factory=_http_factory,
    )
    client.start()
    try:
        await asyncio.wait_for(reply_started.wait(), timeout=3.0)
        await asyncio.wait_for(reply_finished.wait(), timeout=3.0)
        assert len(posted_replies) == 1
        assert posted_replies[0]["rpc_id"] == "rpc-eof-1"
        assert posted_replies[0]["status_code"] == 200
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_idle_event_pump_ticks_do_zero_db_queries_on_core_v2_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle 200ms event-pump ticks must inspect in-memory EventLogs without DB SELECTs."""
    db = Database(tmp_path / "bridge.db")
    cfg = ServiceConfig(db_path=str(tmp_path / "bridge.db"))
    mgr = session_manager_from_config(db, cfg)
    assert isinstance(mgr, CoreV2SessionFacade)
    try:
        # Populate 10 quiet in-memory v2 event logs
        for i in range(10):
            ev = EventLog(session_id=f"sess-v2-{i}", worktree_id=f"wt-{i}")
            ev.append("agent_message", {"content": f"hello-{i}"})
            mgr._event_logs[f"sess-v2-{i}"] = ev

        app, _ = _make_app(session_manager=mgr)
        runtime = FederationSpokeRuntime(app, app.state.config.federation)
        runtime.client._connected_event.set()
        for i in range(10):
            runtime._session_cursors[f"sess-v2-{i}"] = 1

        # Fail immediately if list_sessions() or registry DB reads are invoked during idle ticks
        def _forbid_db(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Idle event-pump tick must not query SQLite or rebuild views")

        monkeypatch.setattr(mgr, "list_sessions", _forbid_db)
        monkeypatch.setattr(mgr._registry, "list_all", _forbid_db)
        monkeypatch.setattr(mgr._registry, "count_pending_prompts", _forbid_db)

        for _ in range(5):
            more = await runtime._pump_events_once()
            assert more is False

        # Appending a new event is still picked up immediately via iter_event_logs()
        mgr._event_logs["sess-v2-3"].append("agent_message", {"content": "wake"})
        await runtime._pump_events_once()
        assert runtime._session_cursors["sess-v2-3"] == 2
    finally:
        db.close()
