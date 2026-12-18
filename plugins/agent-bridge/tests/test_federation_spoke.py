"""Tests for the opt-in Spoke federation client and runtime (Slice 1.3)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from agent_bridge.events import EventLog
from agent_bridge.federation_config import FederationSpokeConfig
from agent_bridge.federation_spoke_runtime import (
    FederationSpokeRuntime,
    start_spoke_federation,
)
from agent_bridge.federation_wire import (
    HelloAckFrame,
    HelloFrame,
    LiveSessionEventFrame,
    PongFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
    parse_wire_frame,
)
from agent_bridge.models import ServiceConfig


class _FakeSession:
    def __init__(self, session_id: str, *, worktree_id: str | None = None) -> None:
        self.session_id = session_id
        self.worktree_id = worktree_id
        self.event_log = EventLog(session_id=session_id, worktree_id=worktree_id)


class _FakeSessionManager:
    def __init__(self, sessions: list[_FakeSession]) -> None:
        self._sessions = {s.session_id: s for s in sessions}

    def list_sessions(self) -> list[_FakeSession]:
        return list(self._sessions.values())

    def get_session(self, session_id: str) -> _FakeSession | None:
        return self._sessions.get(session_id)


class _FakeLiveEventStore:
    def __init__(self, logs: dict[str, EventLog]) -> None:
        self._logs = logs

    def get(self, session_id: str) -> EventLog | None:
        return self._logs.get(session_id)


def _make_local_spoke_app(
    *,
    token: str = "local-tok",  # noqa: S107
    federation_endpoint: str | None = None,
) -> tuple[FastAPI, dict[str, Any]]:
    state_data: dict[str, Any] = {
        "agents": [{"name": "alpha", "project": "p1"}],
        "worktrees": {"alpha": [{"id": "wt-1", "path": "/repo/wt-1"}]},
        "sessions": [{"session_id": "sess-1", "worktree_id": "wt-1", "status": "idle"}],
        "live_sessions": [
            {"session_id": "live-1", "worktree_id": "wt-live", "status": "alive"}
        ],
        "rpc_calls": [],
    }
    sess_obj = _FakeSession("sess-1", worktree_id="wt-1")
    live_log = EventLog(session_id="live-1", worktree_id="wt-live")

    app = FastAPI()
    cfg = ServiceConfig(
        federated_endpoint=federation_endpoint,
        federation=(
            FederationSpokeConfig(
                endpoint=federation_endpoint,
                token="spoke-secret",  # noqa: S106
                spoke_id="spoke-test",
                machine="host-a",
                environment="linux",
            )
            if federation_endpoint
            else None
        ),
    )
    app.state.config = cfg
    app.state.auth_token = token
    app.state.session_manager = _FakeSessionManager([sess_obj])
    app.state.live_event_store = _FakeLiveEventStore({"live-1": live_log})
    state_data["session_obj"] = sess_obj
    state_data["live_log"] = live_log

    def _check_auth(request: Request) -> None:
        auth = request.headers.get("authorization", "")
        if auth != "Bear" + "er " + token:
            raise PermissionError("Unauthorized")

    @app.get("/api/v1/agents")
    async def get_agents(request: Request) -> Any:
        _check_auth(request)
        return {"agents": state_data["agents"]}

    @app.get("/api/v1/worktrees")
    async def get_worktrees(request: Request) -> Any:
        _check_auth(request)
        return {"groups": state_data["worktrees"], "discovery": {"completeness": "complete"}}

    @app.get("/api/v1/sessions")
    async def get_sessions(request: Request) -> Any:
        _check_auth(request)
        return {"sessions": state_data["sessions"]}

    @app.get("/api/v1/live-sessions")
    async def get_live_sessions(request: Request) -> Any:
        _check_auth(request)
        return {"live_sessions": state_data["live_sessions"]}

    @app.post("/api/v1/sessions/{session_id}/turns")
    async def post_turn(session_id: str, request: Request) -> Any:
        _check_auth(request)
        body = await request.json()
        state_data["rpc_calls"].append(("POST", f"/api/v1/sessions/{session_id}/turns", body))
        return {"ok": True, "session_id": session_id, "prompt": body.get("prompt")}

    @app.get("/api/v1/sessions/{session_id}/attention")
    async def get_attention(session_id: str, request: Request) -> Any:
        _check_auth(request)
        reasons = request.query_params.getlist("reason")
        return {"session_id": session_id, "reasons": reasons}

    return app, state_data


class _InMemoryWs:
    """Deterministic in-memory bidirectional WebSocket double for testing FederationSpokeClient."""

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
        if not self.closed:
            self.closed = True
            self.to_spoke.put_nowait(None)


def test_start_spoke_federation_is_noop_when_unconfigured() -> None:
    app, _ = _make_local_spoke_app(federation_endpoint=None)
    assert start_spoke_federation(app) is None
    assert not hasattr(app.state, "federation_spoke")


@pytest.mark.asyncio
async def test_spoke_ws_lifecycle_snapshot_deltas_events_rpc_and_instant_shutdown() -> None:
    app, state_data = _make_local_spoke_app(
        federation_endpoint="https://hub.example/agent-bridge-hub"
    )
    sess_obj: _FakeSession = state_data["session_obj"]
    live_log: EventLog = state_data["live_log"]
    # Append initial events before connect (seq 1..2); hub will ack known_cursors={'sess-1': 1}
    sess_obj.event_log.append("agent_message", {"content": "old-1"})
    sess_obj.event_log.append("agent_message", {"content": "catchup-2"})
    live_log.append("permission_request", {"requestId": "secret-req", "tool": "bash"})

    seen_headers: list[dict[str, str]] = []
    seen_urls: list[str] = []
    ws_pair = _InMemoryWs()

    @asynccontextmanager
    async def _connector(ws_url: str, headers: dict[str, str]) -> Any:
        seen_urls.append(ws_url)
        seen_headers.append(headers)
        yield ws_pair

    cfg = app.state.config.federation
    assert cfg is not None
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-spoke-1",
        ws_connector=_connector,
        sync_poll_interval_s=0.1,
        event_poll_interval_s=0.05,
    )
    runtime.start()
    try:
        # 1. Spoke sends HelloFrame; hub replies HelloAckFrame with known_cursors={'sess-1': 1}
        raw_hello = await asyncio.wait_for(ws_pair.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        assert hello.spoke_id == "spoke-test"
        assert hello.epoch == "ep-spoke-1"
        assert seen_urls == ["wss://hub.example/agent-bridge-hub/api/v1/federation/ws"]
        assert seen_headers[0]["Authorization"] == "Bear" + "er spoke-secret"

        ack = HelloAckFrame(
            hub_id="hub-1",
            hub_epoch="hub-ep-1",
            heartbeat_interval_s=5.0,
            known_cursors={"sess-1": 1},
            live_cursors={},
        )
        await ws_pair.to_spoke.put(ack.model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)

        # 2. Spoke sends SnapshotFrame + catch-up SessionEventFrame (seq=2 only, skipping seq=1)
        #    + sanitized LiveSessionEventFrame (requestId stripped, read_only=True).
        frames: list[Any] = []
        for _ in range(3):
            raw = await asyncio.wait_for(ws_pair.to_hub.get(), timeout=3.0)
            frames.append(parse_wire_frame(json.loads(raw)))

        snaps = [f for f in frames if isinstance(f, SnapshotFrame)]
        sess_evts = [f for f in frames if isinstance(f, SessionEventFrame)]
        live_evts = [f for f in frames if isinstance(f, LiveSessionEventFrame)]
        assert len(snaps) == 1
        assert snaps[0].agents == [{"name": "alpha", "project": "p1"}]
        assert snaps[0].worktrees == [{"id": "wt-1", "path": "/repo/wt-1", "agent": "alpha"}]
        assert len(sess_evts) == 1
        assert sess_evts[0].seq == 2
        assert sess_evts[0].data["content"] == "catchup-2"
        assert len(live_evts) == 1
        assert "requestId" not in live_evts[0].data
        assert live_evts[0].data["read_only"] is True

        # 3. Inbound RPC over WS executes against local ASGI app (including repeated query params)
        await ws_pair.to_spoke.put(
            RpcRequestFrame(
                rpc_id="rpc-turn-1",
                method="POST",
                path="/api/v1/sessions/sess-1/turns",
                body={"prompt": "hello hub"},
            ).model_dump_json()
        )
        await ws_pair.to_spoke.put(
            RpcRequestFrame(
                rpc_id="rpc-attn-1",
                method="GET",
                path="/api/v1/sessions/sess-1/attention",
                query={"reason": ["permission", "turn_end"]},
            ).model_dump_json()
        )
        # Defense-in-depth: represented live permission RPC is refused with 409 locally
        await ws_pair.to_spoke.put(
            RpcRequestFrame(
                rpc_id="rpc-perm-refused",
                method="POST",
                path="/api/v1/live-sessions/live-1/permission",
                body={"option_id": "allow"},
            ).model_dump_json()
        )
        # Path traversal outside /api/v1/ is refused with 400
        await ws_pair.to_spoke.put(
            RpcRequestFrame(
                rpc_id="rpc-bad-path",
                method="GET",
                path="/api/v1/../../etc/passwd",
            ).model_dump_json()
        )

        rpc_replies: dict[str, RpcResponseFrame] = {}
        while len(rpc_replies) < 4:
            raw = await asyncio.wait_for(ws_pair.to_hub.get(), timeout=3.0)
            parsed = parse_wire_frame(json.loads(raw))
            if isinstance(parsed, RpcResponseFrame):
                rpc_replies[parsed.rpc_id] = parsed

        assert rpc_replies["rpc-turn-1"].status_code == 200
        assert rpc_replies["rpc-turn-1"].body["prompt"] == "hello hub"
        assert rpc_replies["rpc-attn-1"].status_code == 200
        assert rpc_replies["rpc-attn-1"].body["reasons"] == ["permission", "turn_end"]
        assert rpc_replies["rpc-perm-refused"].status_code == 409
        assert rpc_replies["rpc-bad-path"].status_code == 400

        # 4. Immediate live session shutdown emits session_ended + live_session remove delta
        state_data["live_sessions"] = []
        runtime.notify_live_session_ended(
            "live-1", worktree_id="wt-live", reason="cli_exit", exit_code=0, source="extension"
        )
        shutdown_frames: list[Any] = []
        while len(shutdown_frames) < 2:
            raw = await asyncio.wait_for(ws_pair.to_hub.get(), timeout=3.0)
            parsed = parse_wire_frame(json.loads(raw))
            if isinstance(parsed, (LiveSessionEventFrame, StateDeltaFrame)):
                shutdown_frames.append(parsed)
        assert any(
            isinstance(f, LiveSessionEventFrame)
            and f.event == "session_ended"
            and f.session_id == "live-1"
            for f in shutdown_frames
        )
        assert any(
            isinstance(f, StateDeltaFrame)
            and f.kind == "live_session"
            and f.action == "remove"
            and f.key == "live-1"
            for f in shutdown_frames
        )
    finally:
        ws_pair.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_spoke_falls_back_to_http_sse_when_ws_upgrade_rejected() -> None:
    """When a proxy rejects WS upgrade (HTTP 426), spoke connects via HTTP + SSE fallback."""
    app, _ = _make_local_spoke_app(federation_endpoint="https://hub.example/agent-bridge-hub")
    received_http: list[tuple[str, str, Any]] = []
    rpc_reply_event = asyncio.Event()

    hub_double = FastAPI()

    @hub_double.post("/api/v1/federation/spokes/{spoke_id}/hello")
    async def http_hello(spoke_id: str, request: Request) -> Any:
        body = await request.json()
        received_http.append(("hello", spoke_id, body))
        return HelloAckFrame(hub_id="hub-http", hub_epoch="hub-ep-h1").model_dump(mode="json")

    @hub_double.post("/api/v1/federation/spokes/{spoke_id}/snapshot")
    async def http_snapshot(spoke_id: str, request: Request) -> Any:
        received_http.append(("snapshot", spoke_id, await request.json()))
        return {"ok": True}

    @hub_double.post("/api/v1/federation/spokes/{spoke_id}/heartbeat")
    async def http_heartbeat(spoke_id: str, request: Request) -> Any:
        received_http.append(("heartbeat", spoke_id, await request.json()))
        return PongFrame(spoke_id=spoke_id).model_dump(mode="json")

    @hub_double.get("/api/v1/federation/spokes/{spoke_id}/commands")
    async def http_commands(spoke_id: str) -> Any:
        from fastapi.responses import StreamingResponse

        async def _gen() -> Any:
            yield ": connected\n\n"
            req = RpcRequestFrame(
                rpc_id="rpc-http-1",
                method="POST",
                path="/api/v1/sessions/sess-1/turns",
                body={"prompt": "via-fallback"},
            )
            yield f"event: rpc_request\ndata: {req.model_dump_json()}\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @hub_double.post("/api/v1/federation/spokes/{spoke_id}/rpc/{rpc_id}")
    async def http_rpc_reply(spoke_id: str, rpc_id: str, request: Request) -> Any:
        received_http.append(("rpc_reply", rpc_id, await request.json()))
        rpc_reply_event.set()
        return {"ok": True}

    class _UpgradeRejected(Exception):
        status_code = 426

    @asynccontextmanager
    async def _failing_ws(_ws_url: str, _headers: dict[str, str]) -> Any:
        raise _UpgradeRejected("Upgrade Required")
        yield  # pragma: no cover

    def _http_factory(headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hub_double),
            base_url="http://hub.local",
            headers=headers,
        )

    cfg = app.state.config.federation
    assert cfg is not None
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-http-1",
        ws_connector=_failing_ws,
        http_client_factory=_http_factory,
        sync_poll_interval_s=0.5,
        event_poll_interval_s=0.5,
    )
    runtime.start()
    try:
        assert await runtime.client.wait_connected(timeout=5.0)
        assert runtime.client.transport_mode == "http_sse"
        await asyncio.wait_for(rpc_reply_event.wait(), timeout=5.0)
        replies = [item for item in received_http if item[0] == "rpc_reply"]
        assert len(replies) == 1
        assert replies[0][1] == "rpc-http-1"
        assert replies[0][2]["status_code"] == 200
        assert replies[0][2]["body"]["prompt"] == "via-fallback"
    finally:
        rpc_reply_event.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_spoke_reconnects_catches_up_cursors_and_emits_state_deltas() -> None:
    """Spoke reconnects with backoff, replays missed events, and emits state deltas."""
    app, state_data = _make_local_spoke_app(
        federation_endpoint="https://hub.example/agent-bridge-hub"
    )
    sess_obj: _FakeSession = state_data["session_obj"]
    sess_obj.event_log.append("agent_message", {"content": "m1"})

    sockets = [_InMemoryWs(), _InMemoryWs()]
    connect_index = 0

    @asynccontextmanager
    async def _connector(_ws_url: str, _headers: dict[str, str]) -> Any:
        nonlocal connect_index
        ws = sockets[min(connect_index, len(sockets) - 1)]
        connect_index += 1
        yield ws

    cfg = FederationSpokeConfig(
        endpoint="https://hub.example/agent-bridge-hub",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-reconnect",
        reconnect_min_s=0.05,
        reconnect_max_s=0.1,
    )
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-rec-1",
        ws_connector=_connector,
        sync_poll_interval_s=0.05,
        event_poll_interval_s=0.05,
    )
    runtime.start()
    try:
        # First connection
        ws1 = sockets[0]
        raw_h1 = await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)
        hello1 = parse_wire_frame(json.loads(raw_h1))
        assert isinstance(hello1, HelloFrame)
        await ws1.to_spoke.put(
            HelloAckFrame(hub_id="hub-1", hub_epoch="he-1", known_cursors={}).model_dump_json()
        )
        assert await runtime.client.wait_connected(timeout=3.0)
        # Drain snapshot + seq 1
        seen_seq1 = False
        for _ in range(5):
            raw = await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)
            f = parse_wire_frame(json.loads(raw))
            if isinstance(f, SessionEventFrame) and f.seq == 1:
                seen_seq1 = True
                break
        assert seen_seq1

        # Mutate state and verify delta upsert/remove before disconnect
        state_data["agents"] = [{"name": "beta", "project": "p1"}]
        runtime.trigger_sync()
        deltas: list[StateDeltaFrame] = []
        while len(deltas) < 2:
            raw = await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)
            f = parse_wire_frame(json.loads(raw))
            if isinstance(f, StateDeltaFrame) and f.kind == "agent":
                deltas.append(f)
        assert {d.action: d.key for d in deltas} == {"upsert": "beta", "remove": "alpha"}

        # Drop ws1, append seq 2 offline, and reconnect on ws2 with known_cursors
        ws1.close()
        sess_obj.event_log.append("agent_message", {"content": "m2-offline"})

        ws2 = sockets[1]
        raw_h2 = await asyncio.wait_for(ws2.to_hub.get(), timeout=3.0)
        hello2 = parse_wire_frame(json.loads(raw_h2))
        assert isinstance(hello2, HelloFrame)
        await ws2.to_spoke.put(
            HelloAckFrame(
                hub_id="hub-1", hub_epoch="he-1", known_cursors={"sess-1": 1}
            ).model_dump_json()
        )
        replayed: list[SessionEventFrame] = []
        for _ in range(6):
            raw = await asyncio.wait_for(ws2.to_hub.get(), timeout=3.0)
            f = parse_wire_frame(json.loads(raw))
            if isinstance(f, SessionEventFrame):
                replayed.append(f)
                if f.seq == 2:
                    break
        assert [e.seq for e in replayed] == [2]
        assert replayed[0].data["content"] == "m2-offline"
    finally:
        for s in sockets:
            s.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_rpc_idempotency_conflict_timeout_snapshot_abort_and_epoch_rotation() -> None:
    """Cover RPC idempotency, ASGI 504 timeout, snapshot abort, and epoch rotation."""
    from agent_bridge.federation_freshness import CAPABILITY
    from agent_bridge.federation_store import FederationHubStore

    app, state_data = _make_local_spoke_app(
        federation_endpoint="https://hub.example/agent-bridge-hub"
    )
    turn_counter = {"count": 0}
    fail_agents = {"flag": False}

    @app.post("/api/v1/sessions/{session_id}/count-turn")
    async def count_turn(session_id: str) -> Any:
        turn_counter["count"] += 1
        return {"session_id": session_id, "count": turn_counter["count"]}

    @app.get("/api/v1/sessions/slow-1/hang")
    async def hang_route() -> Any:
        await asyncio.sleep(5.0)
        return {"ok": True}

    orig_agents_route = None
    for route in app.routes:
        if getattr(route, "path", None) == "/api/v1/agents":
            orig_agents_route = route
            break
    assert orig_agents_route is not None

    sockets = [_InMemoryWs(), _InMemoryWs()]
    idx = 0

    @asynccontextmanager
    async def _connector(_ws_url: str, _headers: dict[str, str]) -> Any:
        nonlocal idx
        ws = sockets[min(idx, len(sockets) - 1)]
        idx += 1
        yield ws

    cfg = FederationSpokeConfig(
        endpoint="https://hub.example/agent-bridge-hub",
        token="spoke-secret",  # noqa: S106
        spoke_id="spoke-hardened",
        reconnect_min_s=0.05,
        reconnect_max_s=0.1,
    )
    runtime = FederationSpokeRuntime(
        app,
        cfg,
        epoch="ep-hard-1",
        ws_connector=_connector,
        sync_poll_interval_s=10.0,
        event_poll_interval_s=0.05,
        max_concurrent_rpcs=2,
        rpc_admission_cap=2,
    )

    # 1. Explicit ASGI deadline produces 504
    slow_resp = await runtime.execute_rpc(
        RpcRequestFrame(
            rpc_id="rpc-slow",
            method="GET",
            path="/api/v1/sessions/slow-1/hang",
            timeout_s=0.1,
        )
    )
    assert slow_resp.status_code == 504

    runtime.start()
    try:
        ws1 = sockets[0]
        raw_h1 = await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)
        hello1 = parse_wire_frame(json.loads(raw_h1))
        assert isinstance(hello1, HelloFrame)
        store = FederationHubStore(hub_id="hub-real")
        ack1 = store.register_spoke(hello1)
        await ws1.to_spoke.put(ack1.model_dump_json())
        assert await runtime.client.wait_connected(timeout=3.0)

        async def next_frame(socket: _InMemoryWs) -> Any:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 3.0
            while True:
                raw = await asyncio.wait_for(socket.to_hub.get(), deadline - loop.time())
                frame = parse_wire_frame(json.loads(raw))
                if not isinstance(frame, StateDeltaFrame) or frame.kind != CAPABILITY:
                    return frame
                assert store.apply_delta(frame)

        # Drain initial snapshot into real FederationHubStore
        snap1 = await next_frame(ws1)
        assert isinstance(snap1, SnapshotFrame)
        assert store.apply_snapshot(snap1)

        # 2. Repeated rpc_id replays cached response; conflicting payload -> 409
        req_once = RpcRequestFrame(
            rpc_id="rpc-idem-1",
            method="POST",
            path="/api/v1/sessions/sess-1/count-turn",
            body={"n": 1},
        )
        await ws1.to_spoke.put(req_once.model_dump_json())
        r1 = await next_frame(ws1)
        assert isinstance(r1, RpcResponseFrame)
        assert r1.status_code == 200
        assert r1.body["count"] == 1

        await ws1.to_spoke.put(req_once.model_dump_json())
        r2 = await next_frame(ws1)
        assert isinstance(r2, RpcResponseFrame)
        assert r2.status_code == 200
        assert r2.body["count"] == 1
        assert turn_counter["count"] == 1

        conflict_req = RpcRequestFrame(
            rpc_id="rpc-idem-1",
            method="POST",
            path="/api/v1/sessions/sess-1/count-turn",
            body={"n": 999},
        )
        await ws1.to_spoke.put(conflict_req.model_dump_json())
        r3 = await next_frame(ws1)
        assert isinstance(r3, RpcResponseFrame)
        assert r3.status_code == 409

        # 3. Failed snapshot fetch preserves previous state without emitting removal deltas
        async def _boom(path: str, params: dict[str, Any] | None = None) -> Any:
            if fail_agents["flag"] and path == "/api/v1/agents":
                raise RuntimeError("transient 503")
            return await orig_get(path, params)

        orig_get = runtime._local_get_json
        runtime._local_get_json = _boom  # type: ignore[method-assign]
        fail_agents["flag"] = True
        with pytest.raises(RuntimeError, match="transient 503"):
            await runtime._sync_once()
        assert "alpha" in runtime._prev_agents
        fail_agents["flag"] = False
        runtime._local_get_json = orig_get  # type: ignore[method-assign]

        # 4. Log continuity change rotates spoke epoch so FederationHubStore accepts rebuilt seq=1
        sess_obj: _FakeSession = state_data["session_obj"]
        sess_obj.event_log.append("agent_message", {"content": "v1"})
        ev1 = await next_frame(ws1)
        assert isinstance(ev1, SessionEventFrame)
        assert store.ingest_session_event(ev1) is not None

        # Replace session EventLog with a fresh rebuilt log (new continuity_id, seq starts at 1)
        rebuilt = EventLog(session_id="sess-1", worktree_id="wt-1")
        rebuilt.append("agent_message", {"content": "v2-rebuilt"})
        sess_obj.event_log = rebuilt

        ws2 = sockets[1]
        raw_h2 = await asyncio.wait_for(ws2.to_hub.get(), timeout=3.0)
        hello2 = parse_wire_frame(json.loads(raw_h2))
        assert isinstance(hello2, HelloFrame)
        assert hello2.epoch != hello1.epoch
        ack2 = store.register_spoke(hello2)
        await ws2.to_spoke.put(ack2.model_dump_json())

        rebuilt_ingested = False
        for _ in range(5):
            frame = await next_frame(ws2)
            if isinstance(frame, SnapshotFrame):
                store.apply_snapshot(frame)
            elif (
                isinstance(frame, SessionEventFrame)
                and frame.data.get("content") == "v2-rebuilt"
            ):
                assert store.ingest_session_event(frame) is not None
                rebuilt_ingested = True
                break
        assert rebuilt_ingested
    finally:
        for s in sockets:
            s.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_partial_http_200_inventory_rejected_without_removing_hub_state() -> None:
    """Partial HTTP-200 /agents or /worktrees responses must not publish empty removals."""
    app, _state_data = _make_local_spoke_app(federation_endpoint="https://hub.example.test")
    agent_flags: dict[str, Any] = {"incomplete": [], "seen_require_complete": None}
    wt_flags: dict[str, Any] = {"completeness": "complete"}

    # Replace /api/v1/agents and /api/v1/worktrees handlers on a fresh app copy
    app2 = FastAPI()
    app2.state.config = app.state.config
    app2.state.auth_token = app.state.auth_token
    app2.state.session_manager = app.state.session_manager
    app2.state.live_event_store = app.state.live_event_store

    @app2.get("/api/v1/agents")
    async def get_agents(require_complete: bool = False) -> Any:
        agent_flags["seen_require_complete"] = require_complete
        return {
            "agents": [{"name": "alpha"}],
            "incomplete_namespaces": list(agent_flags["incomplete"]),
        }

    @app2.get("/api/v1/worktrees")
    async def get_worktrees() -> Any:
        return {
            "groups": {"alpha": [{"id": "wt-1", "path": "/repo/wt-1"}]},
            "discovery": {"completeness": wt_flags["completeness"]},
        }

    @app2.get("/api/v1/sessions")
    async def get_sessions() -> Any:
        return {"sessions": []}

    @app2.get("/api/v1/live-sessions")
    async def get_live_sessions() -> Any:
        return {"live_sessions": []}

    runtime = FederationSpokeRuntime(app2, app2.state.config.federation)
    try:
        snap = await runtime.collect_snapshot()
        assert agent_flags["seen_require_complete"] is True
        assert len(snap.agents) == 1
        assert len(snap.worktrees) == 1

        # Partial HTTP-200 agents response is rejected
        agent_flags["incomplete"] = ["remote-acp"]
        with pytest.raises(RuntimeError, match="Incomplete /api/v1/agents"):
            await runtime.collect_snapshot()
        agent_flags["incomplete"] = []

        # Partial HTTP-200 worktrees response is rejected
        wt_flags["completeness"] = "incomplete"
        with pytest.raises(RuntimeError, match="Incomplete /api/v1/worktrees"):
            await runtime.collect_snapshot()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_notify_live_session_ended_drains_pending_output_before_session_ended() -> None:
    """Quick output-then-shutdown must drain final EventLog entries in order before session_ended."""
    app, state_data = _make_local_spoke_app(federation_endpoint="https://hub.example.test")
    ws = _InMemoryWs()

    @asynccontextmanager
    async def _connect(_url: str, _headers: dict[str, str]) -> Any:
        yield ws

    runtime = FederationSpokeRuntime(
        app,
        app.state.config.federation,
        ws_connector=_connect,
        sync_poll_interval_s=60.0,
        event_poll_interval_s=60.0,
    )
    runtime.start()
    try:
        raw_hello = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        await ws.to_spoke.put(
            HelloAckFrame(hub_id="hub-1", hub_epoch="he-1").model_dump_json()
        )
        assert await runtime.client.wait_connected(timeout=3.0)
        raw_snap = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        assert isinstance(parse_wire_frame(json.loads(raw_snap)), SnapshotFrame)

        # Append two un-pumped output events, then immediately signal shutdown
        live_log: EventLog = state_data["live_log"]
        live_log.append("agent_message", {"content": "penultimate"})
        live_log.append("agent_message", {"content": "final"})
        runtime.notify_live_session_ended("live-1", worktree_id="wt-live", reason="cli_exit")

        received: list[Any] = []
        for _ in range(4):
            raw = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
            received.append(parse_wire_frame(json.loads(raw)))

        ev_frames = [f for f in received if isinstance(f, LiveSessionEventFrame)]
        delta_frames = [f for f in received if isinstance(f, StateDeltaFrame)]
        assert [(f.seq, f.event, f.data.get("content")) for f in ev_frames] == [
            (1, "agent_message", "penultimate"),
            (2, "agent_message", "final"),
            (3, "session_ended", None),
        ]
        assert len(delta_frames) == 1
        assert delta_frames[0].kind == "live_session"
        assert delta_frames[0].action == "remove"
        assert delta_frames[0].key == "live-1"
    finally:
        ws.close()
        await runtime.stop()


@pytest.mark.asyncio
async def test_connected_flag_set_after_snapshot_and_rpc_replies_bounded() -> None:
    """Connected flips only after on_connected queues snapshot; duplicate/overload replies stay bounded."""
    app, _state_data = _make_local_spoke_app(federation_endpoint="https://hub.example.test")
    ws = _InMemoryWs()
    gate = asyncio.Event()
    connected_inside_callback: list[bool] = []
    rpc_gate = asyncio.Event()
    rpc_exec_count = {"n": 0}

    @asynccontextmanager
    async def _connect(_url: str, _headers: dict[str, str]) -> Any:
        yield ws

    from agent_bridge.federation_spoke_client import FederationSpokeClient

    async def _on_connected(_ack: HelloAckFrame) -> None:
        connected_inside_callback.append(client.connected)
        await gate.wait()
        client.enqueue_frame(SnapshotFrame(spoke_id="spoke-test", epoch="ep-1"))

    async def _slow_rpc(req: RpcRequestFrame) -> RpcResponseFrame:
        rpc_exec_count["n"] += 1
        await rpc_gate.wait()
        return RpcResponseFrame(rpc_id=req.rpc_id, status_code=200, body={"ok": True})

    client = FederationSpokeClient(
        app.state.config.federation,
        spoke_id="spoke-test",
        epoch="ep-1",
        rpc_handler=_slow_rpc,
        on_connected=_on_connected,
        ws_connector=_connect,
        max_concurrent_rpcs=1,
        rpc_admission_cap=1,
        reply_queue_cap=2,
    )
    client.start()
    try:
        raw_hello = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        hello = parse_wire_frame(json.loads(raw_hello))
        assert isinstance(hello, HelloFrame)
        await ws.to_spoke.put(
            HelloAckFrame(hub_id="hub-1", hub_epoch="he-1").model_dump_json()
        )
        # Wait briefly while on_connected is blocked on gate: connected must still be False
        await asyncio.sleep(0.05)
        assert connected_inside_callback == [False]
        assert client.connected is False
        gate.set()
        assert await client.wait_connected(timeout=3.0)
        raw_snap = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        assert isinstance(parse_wire_frame(json.loads(raw_snap)), SnapshotFrame)

        # Send one in-flight RPC + 5 identical duplicates: must coalesce with single execution & single reply
        dup_req = RpcRequestFrame(rpc_id="rpc-dup", method="POST", path="/api/v1/sessions/s1/turns")
        for _ in range(6):
            await ws.to_spoke.put(dup_req.model_dump_json())
        await asyncio.sleep(0.05)
        rpc_gate.set()
        raw_reply = await asyncio.wait_for(ws.to_hub.get(), timeout=3.0)
        reply = parse_wire_frame(json.loads(raw_reply))
        assert isinstance(reply, RpcResponseFrame)
        assert reply.rpc_id == "rpc-dup"
        assert reply.status_code == 200
        assert rpc_exec_count["n"] == 1
        assert ws.to_hub.empty()
    finally:
        ws.close()
        await client.stop()


@pytest.mark.asyncio
async def test_ws_backpressured_send_times_out_and_reconnects() -> None:
    """A stalled ws.send() must time out, break the cycle, and reconnect cleanly."""
    app, _state_data = _make_local_spoke_app(federation_endpoint="https://hub.example.test")
    connect_calls = {"n": 0}
    reconnected = asyncio.Event()

    class _StallingWs(_InMemoryWs):
        def __init__(self, stall_after_hello: bool) -> None:
            super().__init__()
            self._stall = stall_after_hello
            self._sent = 0

        async def send(self, text: str) -> None:
            self._sent += 1
            if self._stall and self._sent >= 2:
                await asyncio.sleep(10.0)
            await super().send(text)

    ws1 = _StallingWs(stall_after_hello=True)
    ws2 = _StallingWs(stall_after_hello=False)

    @asynccontextmanager
    async def _connect(_url: str, _headers: dict[str, str]) -> Any:
        connect_calls["n"] += 1
        if connect_calls["n"] == 1:
            yield ws1
        else:
            reconnected.set()
            yield ws2

    from agent_bridge.federation_spoke_client import FederationSpokeClient

    cfg = app.state.config.federation.model_copy(update={"reconnect_min_s": 0.05, "reconnect_max_s": 0.1})
    client = FederationSpokeClient(
        cfg,
        spoke_id="spoke-test",
        epoch="ep-1",
        rpc_handler=lambda req: asyncio.sleep(0, result=RpcResponseFrame(rpc_id=req.rpc_id, status_code=200)),
        ws_connector=_connect,
        ws_send_timeout_s=0.1,
    )
    client.start()
    try:
        raw_h1 = await asyncio.wait_for(ws1.to_hub.get(), timeout=3.0)
        h1 = parse_wire_frame(json.loads(raw_h1))
        assert isinstance(h1, HelloFrame)
        await ws1.to_spoke.put(
            HelloAckFrame(hub_id="hub-1", hub_epoch="he-1").model_dump_json()
        )
        assert await client.wait_connected(timeout=3.0)
        # Enqueue a frame whose ws.send() stalls; ws_send_timeout_s=0.1 must break the cycle and reconnect
        client.enqueue_frame(SnapshotFrame(spoke_id="spoke-test", epoch="ep-1"))
        await asyncio.wait_for(reconnected.wait(), timeout=3.0)
        assert connect_calls["n"] >= 2
    finally:
        ws1.close()
        ws2.close()
        await client.stop()


@pytest.mark.asyncio
async def test_http_sse_command_stream_read_timeout_reconnects() -> None:
    """A silent HTTP/SSE command stream must hit its read deadline and reconnect."""
    app, _state_data = _make_local_spoke_app(federation_endpoint="https://hub.example.test")
    hello_count = {"n": 0}
    reconnected = asyncio.Event()

    class _SilentByteStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            await asyncio.sleep(10.0)
            yield b": never\n\n"

    class _StreamingHubTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/hello"):
                hello_count["n"] += 1
                if hello_count["n"] >= 2:
                    reconnected.set()
                body = HelloAckFrame(hub_id="hub-http", hub_epoch="he-1").model_dump_json()
                return httpx.Response(200, text=body, headers={"content-type": "application/json"})
            if request.url.path.endswith("/commands"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_SilentByteStream(),
                )
            return httpx.Response(200, json={"ok": True})

    @asynccontextmanager
    async def _fail_ws(_url: str, _headers: dict[str, str]) -> Any:
        class _UpgradeErr(Exception):
            status_code = 426

        raise _UpgradeErr("no ws")
        yield  # pragma: no cover

    def _http_factory(headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=_StreamingHubTransport(),
            base_url="https://hub.example.test",
            headers=headers,
        )

    from agent_bridge.federation_spoke_client import FederationSpokeClient

    cfg = app.state.config.federation.model_copy(update={"reconnect_min_s": 0.05, "reconnect_max_s": 0.1})
    client = FederationSpokeClient(
        cfg,
        spoke_id="spoke-test",
        epoch="ep-1",
        rpc_handler=lambda req: asyncio.sleep(0, result=RpcResponseFrame(rpc_id=req.rpc_id, status_code=200)),
        ws_connector=_fail_ws,
        http_client_factory=_http_factory,
        command_read_timeout_s=0.15,
    )
    client.start()
    try:
        await asyncio.wait_for(reconnected.wait(), timeout=3.0)
        assert hello_count["n"] >= 2
    finally:
        await client.stop()

