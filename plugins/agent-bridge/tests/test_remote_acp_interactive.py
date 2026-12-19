"""Tests for remote ACP interactive carrier operations and HTTP routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
from ssh_manager import CarrierRemoteError, CarrierUnavailable, Envelope, EnvelopeType

from agent_bridge.client import BridgeClientError
from agent_bridge.remote_acp_interactive import HTTP_CAPABILITY, OPERATIONS
from agent_bridge.remote_operation_versions import request_operation_version
from agent_bridge.remote_operations import CarrierRequestRouter, RemoteOperationService
from agent_bridge.routes.health import router as health_router
from agent_bridge.routes.remote import router as remote_router


class _FakeSse:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._iter = iter(items)
        self.closed = False

    def __next__(self) -> dict[str, Any]:
        return next(self._iter)

    def close(self) -> None:
        self.closed = True


class _FakeBridgeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any, Any, bool]] = []
        self.responses: dict[tuple[str, str], Any] = {}
        self.sse_items: list[dict[str, Any]] = []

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
        self.calls.append((method, path, body, params, allow_retry))
        outcome = self.responses.get((method, path))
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
        return _FakeSse(self.sse_items)

    def refresh_endpoint(self) -> None:
        pass


class _FakeCarrier:
    def __init__(self, router: CarrierRequestRouter) -> None:
        self._router = router
        self.requests: list[dict[str, Any]] = []
        self.fail_once: Exception | None = None

    async def request(self, payload: dict[str, Any], *, timeout: float) -> Envelope:
        self.requests.append(payload)
        if self.fail_once is not None:
            exc, self.fail_once = self.fail_once, None
            raise exc
        env = Envelope(EnvelopeType.REQUEST, payload=payload)
        res = await self._router(env)
        assert isinstance(res, Envelope)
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

            async def get(self) -> Envelope:
                item = await anext(stream)
                if item.type is EnvelopeType.ERROR:
                    raise CarrierRemoteError(item.payload)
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
