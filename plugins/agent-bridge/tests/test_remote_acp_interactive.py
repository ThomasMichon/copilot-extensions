"""Tests for remote ACP interactive carrier operations and HTTP routes."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ssh_manager import (
    CarrierRemoteError, CarrierSubscription, CarrierUnavailable, Envelope, EnvelopeType, encode_envelope,
)
from ssh_manager.carrier_protocol import DEFAULT_MAX_FRAME_SIZE

from agent_bridge import remote_acp_interactive as rai
from agent_bridge.client import BridgeClientError, BridgeConnectionError
from agent_bridge.db import Database
from agent_bridge.remote_acp_interactive import HTTP_CAPABILITY, OPERATIONS
from agent_bridge.remote_operation_versions import request_operation_version
from agent_bridge.remote_operations import CarrierRequestRouter, RemoteOperationService
from agent_bridge.routes.event_pages import MAX_PAGE_LIMIT
from agent_bridge.routes.health import router as health_router
from agent_bridge.routes.remote import router as remote_router
from agent_bridge.routes.sessions import _TERMINAL_STATUSES, _sse_event_stream
from agent_bridge.routes.sessions import router as sessions_router


class _FakeSse:
    def __init__(self, items: list[Any]) -> None:
        self._iter = iter(items)
        self.closed = False

    def __next__(self) -> dict[str, Any]:
        item = next(self._iter)
        if isinstance(item, Exception):
            raise item
        return cast(dict[str, Any], item)

    def close(self) -> None:
        self.closed = True


class _FakeBridgeClient:
    _base = "http://far-daemon"
    _daemon_proto: Any = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any, Any, bool]] = []
        self.responses: dict[tuple[str, str], Any] = {}
        self.sse_items: list[Any] = []
        self.sse_batches: list[list[Any]] = []
        self.streams: list[_FakeSse] = []
        self.protocol_version = 38
        self.min_protocol_version = 1

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        params: dict[str, Any] | None = None,
        allow_retry: bool = True,
        **_kwargs: Any,
    ) -> Any:
        if (method, path) == ("GET", "/health"):
            return {"protocol_version": self.protocol_version, "min_protocol_version": self.min_protocol_version}
        self.calls.append((method, path, body, params, allow_retry))
        outcome = self.responses.get((method, path))
        if callable(outcome):
            outcome = outcome(params or {})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def stream_events(
        self,
        session_id: str,
        *,
        after: int | None = None,
        controlled: bool = False,
        **_kwargs: Any,
    ) -> _FakeSse:
        self.calls.append(("SSE", session_id, None, {
            "after": after, "controlled": controlled, "continuity_id": _kwargs.get("continuity_id"),
        }, True))
        self.streams.append(_FakeSse(self.sse_batches.pop(0) if self.sse_batches else self.sse_items))
        return self.streams[-1]

    def refresh_endpoint(self) -> None:
        pass


class _FakeCarrier:
    def __init__(self, router: CarrierRequestRouter) -> None:
        self._router = router
        self.requests: list[dict[str, Any]] = []
        self.request_ids: list[str | None] = []
        self.fail_once: Exception | None = None

    def encode_request(self, payload: dict[str, Any], *, request_id: str) -> bytes:
        envelope = Envelope(EnvelopeType.REQUEST, payload=dict(payload), request_id=request_id)
        return encode_envelope(envelope, max_frame_size=DEFAULT_MAX_FRAME_SIZE)

    async def request(self, payload: dict[str, Any], *, timeout: float, request_id: str | None = None) -> Envelope:
        self.requests.append(payload)
        self.request_ids.append(request_id)
        if self.fail_once is not None:
            exc, self.fail_once = self.fail_once, None
            raise exc
        env = Envelope(EnvelopeType.REQUEST, payload=payload, request_id=request_id)
        res = await self._router(env)
        assert isinstance(res, Envelope)
        # Every response must fit the real carrier frame limit.
        encode_envelope(res, max_frame_size=DEFAULT_MAX_FRAME_SIZE)
        if res.type is EnvelopeType.ERROR:
            raise CarrierRemoteError(res.payload)
        return res

    async def subscribe(self, payload: dict[str, Any], **kwargs: Any) -> Any:
        env = Envelope(EnvelopeType.REQUEST, payload=payload, position=kwargs.get("position"))
        gen = await self._router(env)
        assert not isinstance(gen, Envelope)
        stream: AsyncIterator[Envelope] = gen

        class _Sub:
            position: int | None = kwargs.get("position")
            closed = False
            _payload = dict(payload)

            async def get(self) -> Envelope:
                item = await anext(stream)
                if item.type is EnvelopeType.ERROR:
                    raise CarrierRemoteError(item.payload)
                # Mirrors CarrierSubscription: reconnects resume from this position.
                if item.position is not None:
                    self.position = cast(int, item.position)
                return item

            async def close(self) -> None:
                self.closed = True
                aclose = getattr(stream, "aclose", None)
                if callable(aclose):
                    await aclose()

        return _Sub()

    async def ensure_started(self) -> None:
        pass


class _FakeLease:
    def __init__(self, carrier: _FakeCarrier) -> None:
        self.carrier = carrier
        self.released = 0

    async def release(self) -> None:
        self.released += 1


def _make_app() -> tuple[FastAPI, _FakeBridgeClient, _FakeCarrier]:
    client = _FakeBridgeClient()
    carrier_router = CarrierRequestRouter(client_factory=lambda: cast(Any, client))
    carrier = _FakeCarrier(carrier_router)
    service = RemoteOperationService(resolver=cast(Any, None))

    async def _lease(_host: str) -> Any:
        return _FakeLease(carrier)

    setattr(service, "_lease", _lease)
    app = FastAPI()
    app.state.ready = True
    app.state.remote_operations = service
    app.include_router(health_router)
    app.include_router(remote_router)
    return app, client, carrier


def test_version_selection_and_health_capability() -> None:
    for op in OPERATIONS:
        assert request_operation_version({"operation": op}) == 2
    app, _client, _carrier = _make_app()
    with TestClient(app) as tc:
        health = tc.get("/health").json()
    assert health["capabilities"][HTTP_CAPABILITY] == 1


def test_remote_acp_read_and_paging_routes() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/status")] = {"session_id": "sess-1", "status": "running"}
    client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = {"session_id": "sess-1", "head_id": 42}
    client.responses[("GET", "/api/v1/sessions/sess-1/events")] = {
        "session_id": "sess-1", "continuity_id": "cont-1", "events": [{"id": 40, "event": "message_chunk"}], "has_more": True,
    }
    client.responses[("GET", "/api/v1/sessions/sess-1/events/range")] = {
        "session_id": "sess-1", "events": [{"id": 41, "event": "turn_complete"}],
    }
    client.responses[("GET", "/api/v1/sessions/sess-1/attention/current")] = {
        "session_id": "sess-1", "reason": "permission_required",
    }

    with TestClient(app) as tc:
        st = tc.get("/api/v1/remote/host-a/sessions/sess-1/status")
        assert st.status_code == 200 and st.json()["status"] == "running"

        cur = tc.get("/api/v1/remote/host-a/sessions/sess-1/cursor")
        assert cur.status_code == 200 and cur.json()["head_id"] == 42

        page = tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 41, "limit": 10, "continuity_id": "cont-1"})
        assert page.status_code == 200 and page.json()["has_more"] is True

        rng = tc.get("/api/v1/remote/host-a/sessions/sess-1/events/range", params={"start": 41, "end": 42})
        assert rng.status_code == 200 and len(rng.json()["events"]) == 1

        att = tc.get("/api/v1/remote/host-a/sessions/sess-1/attention/current")
        assert att.status_code == 200 and att.json()["reason"] == "permission_required"


def test_remote_acp_events_before_propagates_cursor_invalidated_409() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/events")] = BridgeClientError(
        409, {"code": "cursor_invalidated", "message": "log rebuilt"}
    )
    with TestClient(app) as tc:
        resp = tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 10, "limit": 5})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "cursor_invalidated"


def test_remote_acp_turns_queue_interrupt_and_answers() -> None:
    app, client, _carrier = _make_app()
    client.responses[("POST", "/api/v1/sessions/sess-1/turns")] = {
        "session_id": "sess-1", "status": "running", "queued": True, "queue_id": 7, "position": 1,
    }
    client.responses[("GET", "/api/v1/sessions/sess-1/queue")] = {
        "session_id": "sess-1", "pending": [{"id": 7, "prompt": "follow up"}],
    }
    client.responses[("POST", "/api/v1/sessions/sess-1/interrupt")] = {"session_id": "sess-1", "status": "idle"}
    client.responses[("POST", "/api/v1/sessions/sess-1/ask-user")] = {"status": "answered"}
    client.responses[("POST", "/api/v1/sessions/sess-1/permission")] = {"status": "answered"}

    with TestClient(app) as tc:
        turn = tc.post(
            "/api/v1/remote/host-a/sessions/sess-1/turns",
            json={"prompt": "follow up", "queue": True, "caller_id": "ui-user"},
        )
        assert turn.status_code == 202 and turn.json()["queue_id"] == 7

        q = tc.get("/api/v1/remote/host-a/sessions/sess-1/queue")
        assert q.status_code == 200 and len(q.json()["pending"]) == 1

        assert tc.delete("/api/v1/remote/host-a/sessions/sess-1/queue/7").status_code == 204
        assert tc.delete("/api/v1/remote/host-a/sessions/sess-1/queue").status_code == 204
        assert tc.post("/api/v1/remote/host-a/sessions/sess-1/interrupt").status_code == 200
        assert tc.post(
            "/api/v1/remote/host-a/sessions/sess-1/ask-user",
            json={"tool_call_id": "tc-1", "content": {"ok": True}, "action": "accept"},
        ).status_code == 200
        assert tc.post(
            "/api/v1/remote/host-a/sessions/sess-1/permission",
            json={"request_id": "perm-1", "option_id": "allow_once"},
        ).status_code == 200

    # Every mutating call must disable client retries to prevent duplicate delivery.
    mutating_calls = [c for c in client.calls if c[0] in {"POST", "DELETE"}]
    assert len(mutating_calls) == 6
    assert all(c[4] is False for c in mutating_calls)


def test_remote_acp_mutating_turn_does_not_retry_on_reconnectable_carrier_drop() -> None:
    app, _client, carrier = _make_app()
    carrier.fail_once = CarrierUnavailable("dropped after send", reconnectable=True)
    with TestClient(app) as tc:
        resp = tc.post(
            "/api/v1/remote/host-a/sessions/sess-1/turns",
            json={"prompt": "do not duplicate", "queue": True},
        )
    assert resp.status_code == 503
    assert len(carrier.requests) == 1


def test_remote_acp_readonly_sse_stream_without_caller_id() -> None:
    app, client, _carrier = _make_app()
    client.sse_items = [
        {"id": 5, "event": "message_chunk", "data": {"text": "hello"}, "timestamp": "2026-12-19T00:00:00Z"},
        {"event": "bridge_control", "data": {"code": "replay_gap", "message": "end"}},
    ]
    with TestClient(app) as tc:
        with tc.stream("GET", "/api/v1/remote/host-a/sessions/sess-1/events", params={"after": 4}) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())
    assert "id: 5" in body
    assert '"text":"hello"' in body
    # No far continuity is known here, so none is forwarded (the fence test covers a set one).
    assert ("SSE", "sess-1", None, {"after": 4, "controlled": False, "continuity_id": None}, True) in client.calls


def test_remote_acp_rejects_version_1_carrier_requests() -> None:
    client = _FakeBridgeClient()
    router = CarrierRequestRouter(client_factory=lambda: cast(Any, client))
    env = Envelope(EnvelopeType.REQUEST, payload={"version": 1, "operation": "session.turns.submit", "session_id": "s1"})
    res = asyncio.run(router(env))
    assert isinstance(res, Envelope) and res.type is EnvelopeType.ERROR
    assert res.payload["status"] == 426


def _post_turn(tc: TestClient, **body: Any) -> Any:
    return tc.post("/api/v1/remote/host-a/sessions/sess-1/turns", json={"prompt": "hi", **body})


def test_mutating_request_is_framed_before_send_with_versioned_payload() -> None:
    app, client, carrier = _make_app()
    with TestClient(app) as tc:
        too_big = _post_turn(tc, prompt="x" * 1_048_576)
        assert too_big.status_code == 413
        assert too_big.json()["detail"]["code"] == "carrier_frame_limit_exceeded"
        assert carrier.requests == []
        setattr(carrier, "encode_request", None)
        assert _post_turn(tc).status_code == 426
        assert carrier.requests == []
    app, client, carrier = _make_app()
    client.responses[("POST", "/api/v1/sessions/sess-1/interrupt")] = {"status": "idle"}
    with TestClient(app) as tc:
        assert tc.post("/api/v1/remote/host-a/sessions/sess-1/interrupt").status_code == 200
    assert carrier.requests[0]["version"] == request_operation_version(carrier.requests[0]) == 2
    assert isinstance(carrier.request_ids[0], str) and len(carrier.request_ids[0]) == 32


def test_post_send_carrier_failures_report_unknown_outcome() -> None:
    for failure, status in ((TimeoutError(), 504), (CarrierUnavailable("eof", reconnectable=True), 503), (OSError("reset"), 503)):
        app, _client, carrier = _make_app()
        carrier.fail_once = failure
        with TestClient(app) as tc:
            resp = tc.delete("/api/v1/remote/host-a/sessions/sess-1/queue")
        assert resp.status_code == status
        assert resp.json()["detail"]["code"] == "remote_operation_outcome_unknown"
        assert len(carrier.requests) == 1


def test_far_side_post_send_connection_failure_is_unknown_and_not_reconnectable() -> None:
    client = _FakeBridgeClient()
    client.responses[("POST", "/api/v1/sessions/s1/interrupt")] = BridgeConnectionError("reset after send")
    router = CarrierRequestRouter(client_factory=lambda: cast(Any, client))
    env = Envelope(EnvelopeType.REQUEST, payload={"version": 2, "operation": "session.interrupt", "session_id": "s1"})
    res = asyncio.run(router(env))
    assert isinstance(res, Envelope) and res.type is EnvelopeType.ERROR
    assert res.payload["code"] == "remote_operation_outcome_unknown"
    assert res.payload["reconnectable"] is False


def test_turn_admission_parity_and_protocol_gates() -> None:
    app, client, _carrier = _make_app()
    client.responses[("POST", "/api/v1/sessions/sess-1/turns")] = {"session_id": "sess-1", "turn_index": 1}
    with TestClient(app) as tc:
        ok = _post_turn(tc, no_resume=True, expected_native_session_id="native-1")
        assert ok.status_code == 200
        assert client.calls[-1][2] == {"prompt": "hi", "no_resume": True, "expected_native_session_id": "native-1"}
        assert client.calls[-1][4] is False
        assert _post_turn(tc, queue=True, expected_native_session_id="native-1").status_code == 409
        sent = len(client.calls)
        client.protocol_version = 32
        assert _post_turn(tc, expected_native_session_id="native-1").status_code == 426
        client.protocol_version = 24
        assert _post_turn(tc, no_resume=True).status_code == 426
        assert len(client.calls) == sent


def test_ask_user_request_scoped_empty_tool_call_id_and_invalid_body_is_400() -> None:
    app, client, _carrier = _make_app()
    client.responses[("POST", "/api/v1/sessions/sess-1/ask-user")] = {"status": "answered"}
    body = {"tool_call_id": "", "request_id": "req-1", "content": {"a": 1}}
    with TestClient(app) as tc:
        assert tc.post("/api/v1/remote/host-a/sessions/sess-1/ask-user", json=body).status_code == 200
        assert client.calls[-1][2] == {"tool_call_id": "", "request_id": "req-1", "content": {"a": 1}, "action": "accept"}
        client.protocol_version = 37
        assert tc.post("/api/v1/remote/host-a/sessions/sess-1/ask-user", json=body).status_code == 426
    router = CarrierRequestRouter(client_factory=lambda: cast(Any, client))
    env = Envelope(EnvelopeType.REQUEST, payload={
        "version": 2, "operation": "session.ask_user", "session_id": "s1", "action": "bogus",
    })
    res = asyncio.run(router(env))
    assert isinstance(res, Envelope) and res.payload["status"] == 400


def test_mixed_version_daemons_and_carriers_fail_cleanly() -> None:
    app, client, carrier = _make_app()
    with TestClient(app) as tc:
        client.protocol_version = 22
        assert tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 9}).status_code == 426
        assert not [c for c in client.calls if c[1].endswith("/events")]
        client.protocol_version = 28
        assert tc.get("/api/v1/remote/host-a/sessions/sess-1/attention/current").status_code == 426
        carrier.fail_once = CarrierRemoteError(
            {"status": 501, "code": "unsupported_operation", "message": "unknown operation"}
        )
        assert tc.post("/api/v1/remote/host-a/sessions/sess-1/interrupt").status_code == 501


def test_paging_defaults_and_conflicting_cursors() -> None:
    app, client, carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/events")] = {"events": [], "has_more": False}
    with TestClient(app) as tc:
        assert tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 9}).status_code == 200
        assert client.calls[-1][3] == {"before": 9, "limit": 200}
        sent = len(carrier.requests)
        conflict = tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 9, "after": 1})
        assert conflict.status_code == 422
        assert len(carrier.requests) == sent


def _events(ids: range, size: int) -> list[dict[str, Any]]:
    return [{"id": i, "event": "message_chunk", "data": {"text": "x" * size}} for i in ids]


def test_oversized_page_and_range_fit_one_frame() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/events")] = {
        "events": _events(range(1, 31), 100_000), "has_more": False,
    }
    client.responses[("GET", "/api/v1/sessions/sess-1/events/range")] = lambda params: {
        "session_id": "sess-1", "events": _events(range(params["start"], 26), 100_000),
    }
    with TestClient(app) as tc:
        page = tc.get("/api/v1/remote/host-a/sessions/sess-1/events", params={"before": 31}).json()
        assert page["has_more"] is True and page["events"][-1]["id"] == 30 and len(page["events"]) < 30
        rng = tc.get("/api/v1/remote/host-a/sessions/sess-1/events/range", params={"start": 0}).json()
        assert set(rng) == {"session_id", "events"}
        assert [e["id"] for e in rng["events"]] == list(range(26))
        client.responses[("GET", "/api/v1/sessions/sess-1/events/range")] = {
            "session_id": "sess-1", "events": _events(range(1, 3), DEFAULT_MAX_FRAME_SIZE),
        }
        huge = tc.get("/api/v1/remote/host-a/sessions/sess-1/events/range", params={"start": 0})
        assert huge.status_code == 413


def test_readonly_stream_validates_before_headers_and_forwards_terminal_status() -> None:
    app, client, _carrier = _make_app()
    url = "/api/v1/remote/host-a/sessions/sess-1/events"
    client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = BridgeClientError(
        404, {"code": "session_not_found", "message": "no session"}
    )
    with TestClient(app) as tc:
        assert tc.get(url).status_code == 404
        assert not [c for c in client.calls if c[0] == "SSE"]
        client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = {"head_id": 5, "continuity_id": "c1"}
        assert tc.get(url, params={"continuity_id": "old"}).status_code == 409
        client.sse_items = [
            {"id": 5, "event": "message_chunk", "data": {"text": "hello"}},
            {"event": "session_status", "data": {"status": "ended"}},
        ]
        with tc.stream("GET", url, params={"continuity_id": "c1"}) as resp:
            assert resp.status_code == 200
            assert "x-agent-bridge-cursor" not in resp.headers
            assert resp.headers["x-agent-bridge-continuity"] == "c1"
            body = "".join(resp.iter_text())
    assert "id: 5" in body
    assert 'event: session_status\ndata: {"data":{"status":"ended"}}' in body


def test_readonly_stream_reconnect_resumes_from_last_delivered_event() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = {"head_id": 9, "continuity_id": "c1"}
    client.sse_batches = [
        [{"id": 5, "event": "message_chunk", "data": {}}, BridgeConnectionError("dropped")],
        [{"id": 6, "event": "turn_complete", "data": {}}, {"event": "session_status", "data": {}}],
    ]
    service = cast(RemoteOperationService, app.state.remote_operations)

    async def run() -> tuple[list[Any], Any]:
        sub = await service.subscribe_readonly_events("host-a", "sess-1", after=4)
        got = [(await sub.get()).payload.get("id") for _ in range(3)]
        position = sub.subscription.position
        await sub.close()
        return got, position

    got, position = asyncio.run(run())
    assert got == [5, 6, None]
    assert position == 6
    afters = [c[3]["after"] for c in client.calls if c[0] == "SSE"]
    assert afters == [4, 5]


class _RealSubscriptionCarrier:
    """Feeds a real CarrierSubscription; pump() replays it like a carrier resubscribe."""

    _buffer_budget = SimpleNamespace(reserve=lambda _size: True, release=lambda _size: None)

    def __init__(self, router: CarrierRequestRouter) -> None:
        self._router = router

    async def request(self, payload: dict[str, Any], **_kw: Any) -> Envelope:
        return cast(Envelope, await self._router(Envelope(EnvelopeType.REQUEST, payload=payload)))

    async def subscribe(self, payload: dict[str, Any], **kwargs: Any) -> CarrierSubscription:
        sub = CarrierSubscription(
            cast(Any, self), "sub-1", payload, queue_size=16, **kwargs,
        )
        await self.pump(sub)
        return sub

    async def pump(self, sub: CarrierSubscription) -> None:
        stream = await self._router(sub.request_envelope())
        assert not isinstance(stream, Envelope)
        async for envelope in stream:
            sub._offer(envelope, 0)


def test_real_carrier_resubscribe_carries_position_and_continuity_fence() -> None:
    client = _FakeBridgeClient()
    cursor = ("GET", "/api/v1/sessions/sess-1/cursor")
    client.responses[cursor] = {"head_id": 9, "continuity_id": "c1"}
    client.sse_items = [
        {"id": 5, "event": "message_chunk", "data": {}},
        {"event": "session_status", "data": {"status": "ended"}},
    ]
    carrier = _RealSubscriptionCarrier(CarrierRequestRouter(client_factory=lambda: cast(Any, client)))
    service = RemoteOperationService(resolver=cast(Any, None))

    async def _lease(_host: str) -> Any:
        return _FakeLease(cast(Any, carrier))

    setattr(service, "_lease", _lease)

    async def run() -> tuple[Envelope, Envelope]:
        remote = await service.subscribe_readonly_events("host-a", "sess-1")
        sub = cast(CarrierSubscription, remote.subscription)
        assert (await sub.get()).payload["id"] == 5
        await sub.get()
        replay = sub.request_envelope()
        client.responses[cursor] = {"head_id": 2, "continuity_id": "c2"}
        await carrier.pump(sub)
        return replay, await sub.get()

    replay, after_rebuild = asyncio.run(run())
    assert replay.position == 5
    assert replay.payload["continuity_id"] == "c1"
    assert after_rebuild.type is EnvelopeType.ERROR
    assert after_rebuild.payload["code"] == "cursor_invalidated"
    assert [c[3]["after"] for c in client.calls if c[0] == "SSE"] == [0]
    # The fence is resolved before subscribing and carried to the far stream.
    assert client.calls[0][:2] == cursor
    assert [c[3]["continuity_id"] for c in client.calls if c[0] == "SSE"] == ["c1"]


def test_readonly_stream_close_at_ack_closes_far_stream() -> None:
    client = _FakeBridgeClient()
    client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = {"head_id": 0, "continuity_id": "c1"}

    async def run() -> Envelope:
        gen = cast(Any, rai._readonly_event_stream(
            cast(Any, client), session_id="sess-1", after=None, continuity_id=None,
        ))
        ack = await anext(gen)
        await gen.aclose()
        return cast(Envelope, ack)

    assert asyncio.run(run()).type is EnvelopeType.RESPONSE
    assert len(client.streams) == 1 and client.streams[0].closed


def test_readonly_stream_backs_off_on_empty_reopens_until_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeBridgeClient()
    client.responses[("GET", "/api/v1/sessions/sess-1/cursor")] = {"head_id": 9, "continuity_id": "c1"}
    client.sse_batches = [
        [], [], [], [{"id": 1, "event": "message_chunk", "data": {}}], [],
        [{"event": "session_status", "data": {"status": "ended"}}],
    ]
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def run() -> list[Any]:
        stream = rai._readonly_event_stream(cast(Any, client), session_id="sess-1", after=None, continuity_id=None)
        return [env.payload.get("kind") async for env in stream]

    assert asyncio.run(run()) == [None, "event", "session_status"]
    assert delays == [0.25, 0.5, 1.0, 0.25, 0.5]
    assert all(s.closed for s in client.streams)


class _RebuildLog:
    def __init__(self, session: Any) -> None:
        self.continuity_id = "c1"
        self.latest_id = 0
        self._session = session
        self._calls = 0

    async def wait_for_events(self, cursor: int, timeout: float) -> list[Any]:
        self._calls += 1
        if self._calls == 1:
            self.latest_id = 1
            return [SimpleNamespace(id=1, event="message_chunk", data={}, timestamp=1.0)]
        if self._session.rebuild:
            self.continuity_id = "c2"
            return [SimpleNamespace(id=1, event="message_chunk", data={}, timestamp=2.0)]
        terminal = next(iter(_TERMINAL_STATUSES))
        self._session.status = terminal
        self._session.refreshed_status = (1, terminal)
        return []

    def active_tool_call(self) -> None:
        return None


def _readonly_far_frames(rebuild: bool) -> list[str]:
    session = SimpleNamespace(status=SimpleNamespace(value="running"), refreshed_status=None, rebuild=rebuild)
    session.event_log = _RebuildLog(session)

    async def run() -> list[str]:
        frames: list[str] = []
        gen = cast(Any, _sse_event_stream(
            session, 0, server=None, is_disconnected=None, expected_continuity_id="c1",
        ))
        async for frame in gen:
            frames.append(frame)
            if len(frames) == 2:
                break
        await gen.aclose()
        return frames

    return asyncio.run(run())


def test_far_readonly_sse_fences_live_rebuild_and_keeps_terminal_status() -> None:
    rebuilt = _readonly_far_frames(rebuild=True)
    assert rebuilt[0].startswith("id: 1\n") and '"continuity_id": "c1"' in rebuilt[0]
    assert "cursor_invalidated" in rebuilt[1]
    ended = _readonly_far_frames(rebuild=False)
    assert ended[1].startswith("event: session_status\n") and "id:" not in ended[1]


def test_events_range_requests_bounded_chunks_and_bounds_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    app, client, _carrier = _make_app()
    request_threads: set[int] = set()
    fit_threads: set[int] = set()
    seen: list[tuple[int, int]] = []

    def respond(params: dict[str, Any]) -> dict[str, Any]:
        request_threads.add(threading.get_ident())
        seen.append((params["start"], params["limit"]))
        stop = min(params["start"] + params["limit"], 2500)
        events = _events(range(params["start"], stop), 10)
        return {"session_id": "sess-1", "events": events, **({"has_more": True} if stop < 2500 else {})}

    real_fits = rai._fits

    def spy_fits(result: dict[str, Any], request_id: str | None) -> bool:
        fit_threads.add(threading.get_ident())
        return real_fits(result, request_id)

    monkeypatch.setattr(rai, "_fits", spy_fits)
    client.responses[("GET", "/api/v1/sessions/sess-1/events/range")] = respond
    with TestClient(app) as tc:
        rng = tc.get("/api/v1/remote/host-a/sessions/sess-1/events/range", params={"start": 0}).json()
    assert [e["id"] for e in rng["events"]] == list(range(2500))
    assert seen == [(0, MAX_PAGE_LIMIT), (1000, MAX_PAGE_LIMIT), (2000, MAX_PAGE_LIMIT)]
    assert fit_threads and fit_threads <= request_threads


def test_events_range_reads_each_far_row_once(tmp_db: Database) -> None:
    tmp_db.create_session("s1", "test", None, ".", "local", "idle", time.time())
    for i in range(1, 7):
        tmp_db.append_event("s1", i, "message_chunk", {"text": "x" * 600_000}, time.time())
    far = FastAPI()
    far.state.session_manager = SimpleNamespace(
        get_session=lambda _sid: SimpleNamespace(session_id="s1"), db=tmp_db,
    )
    far.include_router(sessions_router)
    far_tc = TestClient(far)
    returned: list[int] = []

    def respond(params: dict[str, Any]) -> dict[str, Any]:
        body = cast(dict[str, Any], far_tc.get("/api/v1/sessions/s1/events/range", params=params).json())
        returned.append(len(body["events"]))
        return body

    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/s1/events/range")] = respond
    with TestClient(app) as tc:
        rng = tc.get("/api/v1/remote/host-a/sessions/s1/events/range", params={"start": 0}).json()
    assert [e["id"] for e in rng["events"]] == [1, 2, 3, 4, 5, 6]
    # Bounded far reads: each ~600 KiB row is read once, not 6+5+4+3+2+1 times.
    assert sum(returned) == 6


def test_queue_list_follows_fifo_order_across_queue_stores() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/queue")] = {
        "session_id": "sess-1",
        "pending": [
            {"id": qid, "session_id": "sess-1", "caller_id": None, "prompt": "p" * 600_000, "created_at": at}
            for qid, at in ((1_000_000_001, 100.0), (42, 101.0))
        ],
    }
    with TestClient(app) as tc:
        queue = tc.get("/api/v1/remote/host-a/sessions/sess-1/queue").json()
    assert [item["id"] for item in queue["pending"]] == [1_000_000_001, 42]


def _queue_items(*items: tuple[int, float]) -> list[dict[str, Any]]:
    return [
        {"id": qid, "session_id": "sess-1", "caller_id": None, "prompt": "p" * 600_000, "created_at": at}
        for qid, at in items
    ]


def test_queue_list_keeps_far_order_despite_decreasing_timestamps() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/queue")] = {
        "session_id": "sess-1", "pending": _queue_items((1, 101.0), (2, 100.0)),
    }
    with TestClient(app) as tc:
        queue = tc.get("/api/v1/remote/host-a/sessions/sess-1/queue").json()
    assert [item["id"] for item in queue["pending"]] == [1, 2]


def test_queue_list_fails_when_anchor_disappears_between_chunks() -> None:
    app, client, _carrier = _make_app()
    reads = iter([_queue_items((1, 1.0), (2, 2.0)), _queue_items((2, 2.0))])
    client.responses[("GET", "/api/v1/sessions/sess-1/queue")] = lambda _params: {
        "session_id": "sess-1", "pending": next(reads),
    }
    with TestClient(app) as tc:
        resp = tc.get("/api/v1/remote/host-a/sessions/sess-1/queue")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "queue_changed"


def test_queue_list_chunks_oversized_prompts_and_reassembles() -> None:
    app, client, carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/sess-1/queue")] = {
        "session_id": "sess-1",
        "pending": [
            {"id": i, "session_id": "sess-1", "caller_id": None, "prompt": "p" * 600_000, "created_at": 1.0}
            for i in (1, 2)
        ],
    }
    with TestClient(app) as tc:
        queue = tc.get("/api/v1/remote/host-a/sessions/sess-1/queue").json()
    assert queue["session_id"] == "sess-1"
    assert [item["id"] for item in queue["pending"]] == [1, 2]
    lists = [r for r in carrier.requests if r["operation"] == "session.queue.list"]
    assert [r.get("after_id") for r in lists] == [None, 1]


def test_events_range_preserves_canonical_session_id() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/alias-1/events/range")] = {
        "session_id": "canonical-1", "events": [{"id": 1, "event": "turn_complete"}],
    }
    with TestClient(app) as tc:
        rng = tc.get("/api/v1/remote/host-a/sessions/alias-1/events/range", params={"start": 0})
    assert rng.json() == {"session_id": "canonical-1", "events": [{"id": 1, "event": "turn_complete"}]}
