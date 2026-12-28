"""The registered observation never substitutes liveness, ACKs or older sessions."""

from __future__ import annotations

import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.bridge_inventory import project_bridges
from agent_bridge.bridge_merge import merge_rows
from agent_bridge.db import Database
from agent_bridge.inventory_cli import _live_session_summary_line
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.registered_turn import RegisteredTurns
from agent_bridge.routes import live_sessions
from test_bridge_inventory import registration, sources, workspace


def test_actual_registered_http_events_not_ack_activate_the_conversation(tmp_db: Database) -> None:
    now = time.time()
    app = FastAPI()
    app.include_router(live_sessions.router)
    app.state.db = tmp_db
    app.state.live_event_store = LiveEventStore()
    with TestClient(app) as client:
        assert client.post("/api/v1/live-sessions", json={
            "session_id": "native-a", "process_started_at": now - 10, "pid": 1234,
        }).is_success
        acked = tmp_db.enqueue_live_message("native-a", "peer", "accepted", now)
        queued = tmp_db.enqueue_live_message("native-a", "peer", "not yet accepted", now)
        tmp_db.execute_write("UPDATE live_messages SET delivered_at=? WHERE id=?", (now, acked))
        tmp_db.mark_live_message_acceptance_busy("native-a", [acked], now)
        exact = "/api/v1/live-sessions/native-a"
        ack_only = client.get(exact).json()
        assert ack_only["turn_state"] == "running"
        assert ack_only["turn_observation"] == {
            "turn_state": None, "turn_state_source": None,
            "last_activity_at": None, "undelivered_inbox_depth": 1,
        }
        assert "turn=unknown" in _live_session_summary_line(ack_only)
        assert "turn=unknown" in _live_session_summary_line({"liveness": "active"})
        assert client.post(exact + "/events", json={"events": [
            {"type": "assistant.turn_start", "id": "root", "timestamp": now},
            {"type": "assistant.turn_end", "id": "nested", "agentId": "child", "timestamp": now},
        ]}).is_success
        busy = client.get(exact).json()["turn_observation"]
        assert busy["turn_state"] == "busy" and busy["turn_state_source"] == "registration"
        assert busy["last_activity_at"].endswith("Z") and busy["undelivered_inbox_depth"] == 1
        tmp_db.execute_write("UPDATE live_messages SET delivered_at=? WHERE id=?", (now, queued))
        assert client.post(exact + "/events", json={"events": [
            {"type": "assistant.turn_end", "id": "end", "timestamp": time.time()},
        ]}).is_success
        idle = client.get("/api/v1/live-sessions").json()["live_sessions"][0]["turn_observation"]
        assert idle["turn_state"] == "idle" and idle["undelivered_inbox_depth"] == 0
        app.state.live_event_store = LiveEventStore()
        cold = client.get(exact).json()["turn_observation"]
        assert cold["turn_state"] is None and cold["last_activity_at"] is None
        assert cold["undelivered_inbox_depth"] == 0


def test_registered_observation_does_not_transfer_to_replaced_or_stale_owner() -> None:
    provider = RegisteredTurns()
    row = {"session_id": "native-a", "pid": 1, "registered_at": 30, "updated_at": 50, "status": "live"}
    provider.capture(row, [{"type": "assistant.turn_start", "timestamp": 40}], now=50, already_seen=frozenset())
    assert provider.read(row, now=55, depth=0).turn_state == "busy"
    assert provider.read({**row, "pid": 2}, now=55, depth=0).turn_state is None
    assert provider.read(row, now=200, depth=0).undelivered_inbox_depth is None


def test_fleet_read_projects_exact_registered_witness_only() -> None:
    w = workspace()
    (unregistered,) = project_bridges([w], sources())["bridges"]
    assert unregistered["live"] is True and unregistered["turn_state"] is None
    old = registration(w)
    (legacy,) = project_bridges([w, old], sources())["bridges"]
    assert legacy["turn_state"] is None and legacy["undelivered_inbox_depth"] is None
    old["registration"]["turn_observation"] = {
        "turn_state": "idle", "turn_state_source": "registration",
        "last_activity_at": "2026-01-01T00:00:00Z", "undelivered_inbox_depth": 0,
    }
    (exact,) = project_bridges([w, old], sources())["bridges"]
    assert exact["turn_state"] == "idle" and exact["undelivered_inbox_depth"] == 0
    merged, conflict = merge_rows([legacy, exact])
    assert not conflict and merged["turn_state"] == "idle" and merged["undelivered_inbox_depth"] == 0
    merged, conflict = merge_rows([exact, {**exact, "session_id": "other"}])
    assert conflict and merged["turn_state"] is None and merged["undelivered_inbox_depth"] is None
