"""Tests for the delivery-cursor and range HTTP endpoints."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.app import create_app
from agent_bridge.models import ServiceConfig
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@pytest.fixture(autouse=True)
def _isolate_local_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    cfg = ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "test.db"))
    return create_app(config=cfg, token="test-token")


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer test-token"
        yield c


def _seed_session(
    app: FastAPI, sid: str = "sess-1", events: list[dict[str, Any]] | None = None,
) -> SessionManager:
    """Add an in-memory session + DB row (+ optional events)."""
    mgr: SessionManager = app.state.session_manager
    target = SpawnTarget(type="local", cwd="/wt")
    session = Session(sid, "calm-lake", target, "test-agent")
    session.status = SessionStatus.IDLE
    mgr._sessions[sid] = session
    mgr.db.create_session(sid, "calm-lake", "test-agent", "/wt", "local",
                          "idle", time.time())
    for e in events or []:
        mgr.db.append_event(sid, e["id"], e["event"], e["data"], time.time())
    return mgr


def test_controlled_stream_pins_preflight_continuity(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.events import EventLog

    mgr = _seed_session(app)
    session = mgr._sessions["sess-1"]
    session.event_log = EventLog(db=mgr.db, session_id="sess-1")
    session.event_log.append("agent_message", {"text": "one"})
    captured: dict[str, Any] = {}

    async def fake_stream(
        _session: object,
        _start: int,
        *,
        expected_continuity_id: str | None,
        **_kwargs: object,
    ) -> AsyncIterator[str]:
        captured["continuity_id"] = expected_continuity_id
        if False:
            yield ""

    monkeypatch.setattr(
        "agent_bridge.routes.sessions._sse_event_stream", fake_stream
    )

    with client.stream(
        "GET",
        "/api/v1/sessions/sess-1/events",
        params={"caller_id": "consumer-a", "controlled": True},
    ) as response:
        list(response.iter_text())

    assert captured["continuity_id"] == session.event_log.continuity_id


def test_controlled_stream_allows_continuity_guarded_transient_resume(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.events import EventLog

    mgr = _seed_session(app)
    session = mgr._sessions["sess-1"]
    session.event_log = EventLog(db=mgr.db, session_id="sess-1")
    session.event_log.append("agent_message", {"text": "one"})
    captured: dict[str, Any] = {}

    async def fake_stream(_session: object, start: int, **_kwargs: object) -> AsyncIterator[str]:
        captured["start"] = start
        if False:
            yield ""

    monkeypatch.setattr(
        "agent_bridge.routes.sessions._sse_event_stream", fake_stream
    )

    with client.stream(
        "GET",
        "/api/v1/sessions/sess-1/events",
        params={
            "caller_id": "consumer-a",
            "controlled": True,
            "after": 1,
            "continuity_id": session.event_log.continuity_id,
            "transient": True,
        },
    ) as response:
        list(response.iter_text())

    assert response.status_code == 200
    assert captured["start"] == 1


def test_controlled_stream_rejects_reserved_caller(client: TestClient, app: FastAPI) -> None:
    _seed_session(app)

    response = client.get(
        "/api/v1/sessions/sess-1/events",
        params={"caller_id": "__default__", "controlled": True},
    )

    assert response.status_code == 422
    assert "reserved" in response.json()["detail"]


class TestCursorEndpoints:
    def test_get_cursor_defaults_zero(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        resp = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "a"})
        assert resp.status_code == 200
        assert resp.json()["last_acked_id"] == 0

    def test_ack_then_get(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        ack = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={"caller_id": "a", "last_id": 7},
        )
        assert ack.status_code == 200
        assert ack.json()["last_acked_id"] == 7

        got = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "a"})
        assert got.json()["last_acked_id"] == 7

    def test_ack_is_monotonic(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        client.post("/api/v1/sessions/sess-1/cursor",
                    json={"caller_id": "a", "last_id": 10})
        resp = client.post("/api/v1/sessions/sess-1/cursor",
                           json={"caller_id": "a", "last_id": 3})
        # Stale ack ignored.
        assert resp.json()["last_acked_id"] == 10

    def test_cursor_per_caller(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        client.post("/api/v1/sessions/sess-1/cursor",
                    json={"caller_id": "a", "last_id": 5})
        client.post("/api/v1/sessions/sess-1/cursor",
                    json={"caller_id": "b", "last_id": 2})
        a = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "a"})
        b = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "b"})
        assert a.json()["last_acked_id"] == 5
        assert b.json()["last_acked_id"] == 2

    def test_cursor_unknown_session_404(self, client: TestClient) -> None:
        resp = client.get("/api/v1/sessions/nope/cursor")
        assert resp.status_code == 404

    def test_cursor_reports_head_id(self, client: TestClient, app: FastAPI) -> None:
        # head_id lets a fresh caller tell it is behind unseen history
        # without reading the whole backlog (resume-marker, issue A).
        _seed_session(app, events=[
            {"id": 1, "event": "agent_message", "data": {"text": "a"}},
            {"id": 2, "event": "agent_message", "data": {"text": "b"}},
        ])
        resp = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "a"})
        body = resp.json()
        assert body["last_acked_id"] == 0
        assert body["head_id"] == 2

    def test_cursor_head_id_zero_when_no_events(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        resp = client.get("/api/v1/sessions/sess-1/cursor", params={"caller_id": "a"})
        assert resp.json()["head_id"] == 0

    def test_cursor_reports_continuity_and_invalidation(
        self, client: TestClient, app: FastAPI
    ) -> None:
        from agent_bridge.events import EventLog

        mgr = _seed_session(app)
        session = mgr._sessions["sess-1"]
        session.event_log = EventLog(db=mgr.db, session_id="sess-1")
        session.event_log.append("agent_message", {"text": "before"})
        mgr.db.flush()
        client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={"caller_id": "consumer-a", "last_id": 1},
        )
        prior = session.event_log.continuity_id

        session.event_log.rebuild([("agent_message", {"text": "after"})])

        response = client.get(
            "/api/v1/sessions/sess-1/cursor",
            params={"caller_id": "consumer-a"},
        )
        body = response.json()
        assert body["continuity_id"] != prior
        assert body["invalidation"]["prior_last_acked_id"] == 1
        assert body["invalidation"]["prior_continuity_id"] == prior

    def test_ack_rejects_replaced_continuity(self, client: TestClient, app: FastAPI) -> None:
        from agent_bridge.events import EventLog

        mgr = _seed_session(app)
        session = mgr._sessions["sess-1"]
        session.event_log = EventLog(db=mgr.db, session_id="sess-1")
        session.event_log.append("agent_message", {"text": "one"})

        response = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={
                "caller_id": "consumer-a",
                "last_id": 1,
                "continuity_id": "stale-continuity",
            },
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "cursor_invalidated"

    def test_ack_rejects_empty_continuity(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={
                "caller_id": "consumer-a",
                "last_id": 1,
                "continuity_id": "",
            },
        )

        assert response.status_code == 422

    @pytest.mark.parametrize("caller_id", [None, "__default__"])
    def test_controlled_ack_requires_distinct_caller(
        self, client: TestClient, app: FastAPI, caller_id: str
    ) -> None:
        _seed_session(app)
        payload = {
            "last_id": 1,
            "continuity_id": "epoch-a",
        }
        if caller_id is not None:
            payload["caller_id"] = caller_id

        response = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json=payload,
        )

        assert response.status_code == 422

    def test_legacy_ack_without_continuity_survives_rebuild(
        self, client: TestClient, app: FastAPI
    ) -> None:
        from agent_bridge.events import EventLog

        mgr = _seed_session(app)
        session = mgr._sessions["sess-1"]
        session.event_log = EventLog(db=mgr.db, session_id="sess-1")
        session.event_log.append("agent_message", {"text": "before"})
        client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={"caller_id": "legacy", "last_id": 1},
        )
        session.event_log.rebuild(
            [("agent_message", {"text": "replacement"})]
        )

        response = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={"caller_id": "legacy", "last_id": 1},
        )

        # An era-less ack at or below the replaced head may name the old
        # history: it is accepted but keeps the replay position.
        assert response.status_code == 200
        assert response.json()["last_acked_id"] == 0
        session.event_log.append("agent_message", {"text": "next"})
        response = client.post(
            "/api/v1/sessions/sess-1/cursor",
            json={"caller_id": "legacy", "last_id": 2},
        )
        assert response.status_code == 200
        assert response.json()["last_acked_id"] == 2

    def test_controlled_stream_rejects_invalidated_cursor(
        self, client: TestClient, app: FastAPI
    ) -> None:
        from agent_bridge.events import EventLog

        mgr = _seed_session(app)
        session = mgr._sessions["sess-1"]
        session.event_log = EventLog(db=mgr.db, session_id="sess-1")
        session.event_log.append("agent_message", {"text": "before"})
        mgr.db.set_cursor("consumer-a", "sess-1", 1, time.time())
        session.event_log.rebuild([("agent_message", {"text": "after"})])

        response = client.get(
            "/api/v1/sessions/sess-1/events",
            params={"caller_id": "consumer-a", "controlled": "true"},
        )

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "cursor_invalidated"
        assert detail["action"] == "full_reconcile"

    def test_controlled_stream_rejects_empty_continuity(self, client: TestClient) -> None:
        response = client.get(
            "/api/v1/sessions/sess-1/events",
            params={
                "caller_id": "consumer-a",
                "controlled": "true",
                "continuity_id": "",
            },
        )

        assert response.status_code == 422


class TestRangeEndpoint:
    def test_range_returns_events(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app, events=[
            {"id": 1, "event": "agent_message", "data": {"text": "a"}},
            {"id": 2, "event": "agent_message", "data": {"text": "b"}},
            {"id": 3, "event": "agent_message", "data": {"text": "c"}},
        ])
        resp = client.get(
            "/api/v1/sessions/sess-1/events/range",
            params={"start": 2, "end": 3},
        )
        assert resp.status_code == 200
        ids = [e["id"] for e in resp.json()["events"]]
        assert ids == [2, 3]

    def test_range_does_not_move_cursor(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app, events=[
            {"id": 1, "event": "agent_message", "data": {"text": "a"}},
        ])
        client.get("/api/v1/sessions/sess-1/events/range", params={"start": 1})
        cur = client.get("/api/v1/sessions/sess-1/cursor")
        assert cur.json()["last_acked_id"] == 0


def _seed_numbered(app: FastAPI, count: int) -> SessionManager:
    from agent_bridge.events import EventLog

    mgr = _seed_session(app, events=[
        {"id": i, "event": "agent_message", "data": {"text": str(i)}}
        for i in range(1, count + 1)
    ])
    mgr._sessions["sess-1"].event_log = EventLog.from_db(mgr.db, "sess-1")
    return mgr


class TestEventsBeforePaging:
    """GET /events?before=N&limit=M -- backward JSON paging.

    Each test starts a full app, so cases are grouped to keep the suite fast.
    """

    def test_pages_are_ascending_and_report_has_more(self, client: TestClient, app: FastAPI) -> None:
        _seed_numbered(app, 10)
        url = "/api/v1/sessions/sess-1/events"
        resp = client.get(url, params={"before": 8, "limit": 3})
        assert resp.status_code == 200
        body = resp.json()
        assert body["session_id"] == "sess-1"
        assert [e["id"] for e in body["events"]] == [5, 6, 7]
        assert body["events"][0]["event"] == "agent_message"
        assert body["events"][0]["data"] == {"text": "5"}
        assert body["has_more"] is True
        body = client.get(url, params={"before": 4, "limit": 3}).json()
        assert [e["id"] for e in body["events"]] == [1, 2, 3]
        assert body["has_more"] is False
        # Chaining before=<events[0].id> walks back to the start.
        seen: list[int] = []
        before = 11
        while True:
            body = client.get(url, params={"before": before, "limit": 3}).json()
            seen = [e["id"] for e in body["events"]] + seen
            if not body["has_more"]:
                break
            before = body["events"][0]["id"]
        assert seen == list(range(1, 11))

    def test_default_limit_empty_page_and_cursor_untouched(self, client: TestClient, app: FastAPI) -> None:
        _seed_numbered(app, 3)
        url = "/api/v1/sessions/sess-1/events"
        body = client.get(url, params={"before": 1}).json()
        assert body["events"] == [] and body["has_more"] is False
        assert body["session_id"] == "sess-1"
        assert isinstance(body["continuity_id"], str)
        body = client.get(url, params={"before": 100}).json()
        assert [e["id"] for e in body["events"]] == [1, 2, 3]
        cur = client.get("/api/v1/sessions/sess-1/cursor")
        assert cur.json()["last_acked_id"] == 0

    def test_rejects_invalid_requests(self, client: TestClient, app: FastAPI) -> None:
        _seed_numbered(app, 3)
        url = "/api/v1/sessions/sess-1/events"
        invalid: tuple[dict[str, int | str], ...] = (
            # before is not a stream: stream-only parameters are refused.
            {"before": 3, "after": 1},
            {"before": 3, "controlled": "true"},
            {"before": 3, "transient": "true"},
            # bounds
            {"before": 0},
            {"before": 3, "limit": 0},
            {"before": 3, "limit": 1001},
        )
        for params in invalid:
            assert client.get(url, params=params).status_code == 422, params
        resp = client.get("/api/v1/sessions/nope/events", params={"before": 3})
        assert resp.status_code == 404

    def test_stale_continuity_after_rebuild_is_rejected(self, client: TestClient, app: FastAPI) -> None:
        mgr = _seed_numbered(app, 6)
        url = "/api/v1/sessions/sess-1/events"
        first = client.get(url, params={"before": 7, "limit": 2}).json()
        continuity = first["continuity_id"]
        assert [e["id"] for e in first["events"]] == [5, 6]
        page = client.get(
            url, params={"before": 5, "limit": 2, "continuity_id": continuity}
        )
        assert page.status_code == 200
        assert page.json()["continuity_id"] == continuity
        # A resync rebuild renumbers history: the old cursor no longer
        # addresses it, so the next page is refused instead of skipping or
        # duplicating events.
        log = mgr._sessions["sess-1"].event_log
        assert log is not None
        log.rebuild(
            [("agent_message", {"text": f"r{i}"}) for i in range(1, 4)]
        )
        stale = client.get(
            url, params={"before": 3, "limit": 2, "continuity_id": continuity}
        )
        assert stale.status_code == 409
        detail = stale.json()["detail"]
        assert detail["code"] == "cursor_invalidated"
        assert detail["prior_continuity_id"] == continuity
        assert detail["continuity_id"] not in (None, continuity)
        restarted = client.get(url, params={"before": 100}).json()
        assert restarted["continuity_id"] == detail["continuity_id"]
        assert [e["data"]["text"] for e in restarted["events"]] == ["r1", "r2", "r3"]

    def test_db_fallback_without_live_event_log(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app, events=[
            {"id": i, "event": "agent_message", "data": {"text": str(i)}}
            for i in range(1, 5)
        ])
        body = client.get(
            "/api/v1/sessions/sess-1/events", params={"before": 5, "limit": 3}
        ).json()
        assert [e["id"] for e in body["events"]] == [2, 3, 4]
        assert body["has_more"] is True
        assert body["continuity_id"] is None


def test_snapshot_before_is_atomic_with_concurrent_rebuild() -> None:
    """A page read racing EventLog.rebuild() never sees a partial generation."""
    import threading

    from agent_bridge.events import EventLog

    log = EventLog()
    log.rebuild([("agent_message", {"gen": 0}) for _ in range(50)])
    stop = threading.Event()

    def rebuilder() -> None:
        gen = 0
        while not stop.is_set():
            gen += 1
            log.rebuild(
                [("agent_message", {"gen": gen}) for _ in range(20 + gen % 60)]
            )

    worker = threading.Thread(target=rebuilder)
    worker.start()
    try:
        for _ in range(2000):
            _continuity, events, has_more = log.snapshot_before(1000, 15)
            assert events, "a page of a non-empty log is never empty"
            ids = [e.id for e in events]
            assert ids == list(range(ids[0], ids[0] + len(ids)))
            assert len({e.data["gen"] for e in events}) == 1
            assert has_more is (ids[0] > 1)
            # The page is the newest tail of one complete generation.
            assert len(events) == 15
    finally:
        stop.set()
        worker.join()


class TestStatusEndpoint:
    """GET /api/v1/sessions/{id}/status -- compact dispatch status (#46.1)."""

    def test_status_nonexistent(self, client: TestClient) -> None:
        resp = client.get("/api/v1/sessions/nope/status")
        assert resp.status_code == 404

    def test_status_reports_head_and_cursor_lag(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app, events=[
            {"id": 1, "event": "agent_message", "data": {"text": "a"}},
            {"id": 2, "event": "agent_message", "data": {"text": "b"}},
            {"id": 3, "event": "agent_message", "data": {"text": "c"}},
        ])
        # Ack up to event 1 for caller "a"; status should report behind=2.
        client.post("/api/v1/sessions/sess-1/cursor",
                    json={"last_id": 1, "caller_id": "a"})
        resp = client.get("/api/v1/sessions/sess-1/status",
                          params={"caller_id": "a"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "idle"
        assert body["head_id"] == 3
        assert body["last_acked_id"] == 1
        assert body["behind"] == 2
        assert body["active_tool"] is None

    def test_status_surfaces_in_flight_tool(self, client: TestClient, app: FastAPI) -> None:
        from agent_bridge.events import EventLog

        mgr = _seed_session(app)
        # An in-flight tool lives only in the in-memory event log; the status
        # endpoint surfaces it (with elapsed) where `read` cannot see it.
        log = EventLog()
        log.append("tool_call_start", {
            "tool_call_id": "t1", "title": "Build",
            "raw_input": {"command": "rush build"},
        })
        mgr._sessions["sess-1"].event_log = log
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        active = resp.json()["active_tool"]
        assert active is not None
        assert active["title"] == "Build"
        assert active["command"] == "rush build"
        assert active["elapsed_s"] >= 0.0

    def test_status_surfaces_progress_markers(self, client: TestClient, app: FastAPI) -> None:
        # #46.3: structured PROGRESS markers the agent reported are exposed.
        mgr = _seed_session(app)
        mgr._sessions["sess-1"].progress = {"build": "ok", "pr": "42"}
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        assert resp.json()["progress"] == {"build": "ok", "pr": "42"}

    def test_status_surfaces_usage_model(self, client: TestClient, app: FastAPI) -> None:
        # The applied model must be verifiable at a glance from status
        # (dotfiles#790/#1274 WS1-model).
        mgr = _seed_session(app)
        mgr._sessions["sess-1"].usage_model = "claude-opus-4.8"
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        assert resp.json()["usage_model"] == "claude-opus-4.8"

    def test_status_usage_model_absent_when_unknown(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        assert resp.json()["usage_model"] is None

    def test_status_surfaces_pending_ask_user(self, client: TestClient, app: FastAPI) -> None:
        # The dispatched agent's parked ask_user question is surfaced so the
        # host can answer it (elicitation backstop, dotfiles#1275).
        mgr = _seed_session(app)
        fake = MagicMock()
        fake.pending_ask_user.return_value = [
            {"tool_call_id": "tc-1", "message": "Proceed?",
             "requested_schema": {"type": "object", "properties": {}}}
        ]
        mgr._sessions["sess-1"].client = fake
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        pending = resp.json()["pending_ask_user"]
        assert pending[0]["tool_call_id"] == "tc-1"
        assert pending[0]["message"] == "Proceed?"

    def test_status_pending_ask_user_empty_without_client(self, client: TestClient, app: FastAPI) -> None:
        _seed_session(app)
        resp = client.get("/api/v1/sessions/sess-1/status")
        assert resp.status_code == 200
        assert resp.json()["pending_ask_user"] == []
