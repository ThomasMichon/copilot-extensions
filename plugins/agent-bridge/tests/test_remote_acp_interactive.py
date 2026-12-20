"""Tests for remote ACP interactive carrier operations and HTTP routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
from ssh_manager import (
    CarrierRemoteError, CarrierSubscription, CarrierUnavailable, Envelope, EnvelopeType, encode_envelope,
)
from ssh_manager.carrier_protocol import DEFAULT_MAX_FRAME_SIZE

from agent_bridge.client import BridgeClientError, BridgeConnectionError
from agent_bridge.remote_acp_interactive import HTTP_CAPABILITY, OPERATIONS
from agent_bridge.remote_operation_versions import request_operation_version
from agent_bridge.remote_operations import CarrierRequestRouter, RemoteOperationService
from agent_bridge.routes.health import router as health_router
from agent_bridge.routes.remote import router as remote_router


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
        self.calls.append(("SSE", session_id, None, {"after": after, "controlled": controlled}, True))
        return _FakeSse(self.sse_batches.pop(0) if self.sse_batches else self.sse_items)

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
    assert ("SSE", "sess-1", None, {"after": 4, "controlled": False}, True) in client.calls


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


def test_events_range_preserves_canonical_session_id() -> None:
    app, client, _carrier = _make_app()
    client.responses[("GET", "/api/v1/sessions/alias-1/events/range")] = {
        "session_id": "canonical-1", "events": [{"id": 1, "event": "turn_complete"}],
    }
    with TestClient(app) as tc:
        rng = tc.get("/api/v1/remote/host-a/sessions/alias-1/events/range", params={"start": 0})
    assert rng.json() == {"session_id": "canonical-1", "events": [{"id": 1, "event": "turn_complete"}]}
