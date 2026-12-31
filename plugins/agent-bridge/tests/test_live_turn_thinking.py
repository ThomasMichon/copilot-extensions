"""Represented live sessions stay busy during between-tool model thinking."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.db import Database
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.live_turn_state import derive_turn_state
from agent_bridge.routes import live_sessions


@pytest.fixture()
def live_client(tmp_path: Path) -> Iterator[TestClient]:
    db = Database(str(tmp_path / "sessions.db"))
    app = FastAPI()
    app.state.db = db
    app.state.live_event_store = LiveEventStore()
    app.include_router(live_sessions.router)
    with TestClient(app) as client:
        yield client
    db.close()


def test_derive_turn_state_keeps_running_on_turn_start_after_turn_end() -> None:
    state, saw = derive_turn_state([
        {"type": "tool.execution_complete", "data": {"toolCallId": "tc-1", "success": True}},
        {"type": "assistant.turn_end", "data": {"turnId": "19"}},
        {"type": "assistant.turn_start", "data": {"turnId": "20"}},
    ], prior_state="running")
    assert state == "running" and saw is True

    # Explicit root idle signals settle the turn; sub-agent events never affect parent.
    assert derive_turn_state(
        [{"type": "assistant.turn_start", "agentId": "sub-1", "data": {}}],
        prior_state="idle",
    ) == ("idle", False)
    assert derive_turn_state(
        [{"type": "session.idle", "agentId": "sub-1", "data": {}}],
        prior_state="running",
    ) == ("running", False)
    assert derive_turn_state(
        [{"type": "assistant.idle", "data": {}}],
        prior_state="running",
    ) == ("idle", False)
    assert derive_turn_state(
        [{"type": "session.idle", "data": {}}],
        prior_state="running",
    ) == ("idle", False)


def test_represented_result_stays_busy_between_tool_calls_during_model_thinking(
    live_client: TestClient,
) -> None:
    live_client.post("/api/v1/live-sessions", json={"session_id": "headed-1", "worktree_id": "wt-1"})

    # Tool completes, model turn 19 ends, model turn 20 starts (waiting for model response).
    ingest = live_client.post("/api/v1/live-sessions/headed-1/events", json={"events": [
        {"type": "user.message", "id": "e1", "data": {"content": "Fix the bug"}},
        {"type": "assistant.turn_start", "id": "e2", "data": {"turnId": "19"}},
        {"type": "assistant.message", "id": "e3", "data": {"content": "Inspecting files"}},
        {"type": "tool.execution_start", "id": "e4", "data": {"toolCallId": "tc-1", "toolName": "view"}},
        {"type": "tool.execution_complete", "id": "e5", "data": {"toolCallId": "tc-1", "success": True}},
        {"type": "assistant.turn_end", "id": "e6", "data": {"turnId": "19"}},
        {"type": "assistant.turn_start", "id": "e7", "data": {"turnId": "20"}},
    ]})
    assert ingest.status_code == 200, ingest.text

    # No active tool call, yet the model is thinking in turn 20 -> must NOT be idle/at_rest.
    snap = live_client.get("/api/v1/live-sessions/headed-1/result")
    assert snap.status_code == 200, snap.text
    body = snap.json()
    assert body["state"]["session_status"] == "live"
    assert body["state"]["at_rest"] is False
    assert body["state"]["liveness"] == "active"
    assert body["state"]["attention"]["value"] != "turn_complete"

    # Once turn 20 finishes with no follow-up turn_start, session settles cleanly.
    done = live_client.post("/api/v1/live-sessions/headed-1/events", json={"events": [
        {"type": "assistant.message", "id": "e8", "data": {"content": "Done fixing the bug."}},
        {"type": "assistant.turn_end", "id": "e9", "data": {"turnId": "20"}},
        {"type": "session.idle", "id": "e10", "data": {}},
    ]})
    assert done.status_code == 200, done.text

    settled = live_client.get("/api/v1/live-sessions/headed-1/result").json()
    assert settled["state"]["session_status"] == "idle"
    assert settled["state"]["at_rest"] is True
    assert settled["state"]["attention"]["value"] == "turn_complete"
