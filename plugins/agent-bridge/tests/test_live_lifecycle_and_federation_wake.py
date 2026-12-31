"""Lifecycle event translation, false-idle guards, federation wake, and layering tests."""

from __future__ import annotations

import ast
import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.db import Database
from agent_bridge.federation_config import FederationSpokeConfig
from agent_bridge.federation_spoke_runtime import FederationSpokeRuntime
from agent_bridge.live_representation import LiveEventStore, translate_sdk_event
from agent_bridge.live_turn_state import derive_turn_state
from agent_bridge.represented_pending import represented_pending_events
from agent_bridge.routes import live_sessions


class _StubFederationSpoke:
    def __init__(self) -> None:
        self.sync_wakes = 0
        self.event_wakes = 0

    def trigger_sync(self) -> None:
        self.sync_wakes += 1

    def trigger_events(self) -> None:
        self.event_wakes += 1


@pytest.fixture()
def live_app_client(tmp_path: Path) -> Iterator[tuple[TestClient, _StubFederationSpoke]]:
    db = Database(str(tmp_path / "sessions.db"))
    app = FastAPI()
    app.state.db = db
    app.state.live_event_store = LiveEventStore()
    spoke = _StubFederationSpoke()
    app.state.federation_spoke = spoke
    app.include_router(live_sessions.router)
    with TestClient(app) as client:
        yield client, spoke
    db.close()


def test_translate_lifecycle_and_permission_completed_preserve_readonly_safety() -> None:
    from agent_bridge.federation_wire import sanitize_represented_event

    req = translate_sdk_event(
        "permission.requested",
        {
            "requestId": "secret-req-id",
            "agentId": {"nested": "not-a-str"},
            "permissionRequest": {"kind": "shell", "toolCallId": "tc-perm-1"},
        },
    )
    assert len(req) == 1 and req[0][0] == "permission_request"
    assert req[0][1]["read_only"] is True
    assert "requestId" not in req[0][1] and "request_id" not in req[0][1]
    assert "secret-req-id" not in str(req[0][1])
    assert "agent_id" not in req[0][1]

    resolved = translate_sdk_event(
        "permission.completed",
        {
            "requestId": "secret-req-id",
            "toolCallId": "tc-perm-1",
            "result": {"kind": "approved"},
        },
    )
    assert len(resolved) == 1 and resolved[0][0] == "permission_resolved"
    assert resolved[0][1]["read_only"] is True
    assert resolved[0][1]["outcome"] == "approved"
    assert resolved[0][1]["tool_call_id"] == "tc-perm-1"
    assert resolved[0][1]["observation_key"] == req[0][1]["observation_key"]
    assert "requestId" not in resolved[0][1]
    assert "request_id" not in resolved[0][1]
    assert "secret-req-id" not in str(resolved[0][1])

    # Federation sanitizer also scrubs permission_resolved and permission.completed.
    scrubbed = sanitize_represented_event(
        "permission_resolved",
        {"request_id": "leak", "correlationId": "leak2", "outcome": "approved"},
    )
    assert scrubbed == {"outcome": "approved", "read_only": True}

    aborted = translate_sdk_event("abort", {"reason": "user_cancelled"})
    assert aborted == [("turn_complete", {"stop_reason": "cancelled", "reason": "user_cancelled"})]

    errored = translate_sdk_event("session.error", {"message": "rate limit", "errorType": "api"})
    assert errored == [("error", {"message": "rate limit", "error_type": "api"})]

    stopped = translate_sdk_event("session.autopilot_stopped", {"reason": "max_turns"})
    assert stopped == [
        ("autopilot_stopped", {"stop_reason": "autopilot_stopped", "reason": "max_turns"})
    ]


def test_represented_pending_clears_exact_permission_and_preserves_others() -> None:
    store = LiveEventStore()
    store.ingest("s1", [
        {"type": "tool.execution_start", "id": "q", "data": {"toolCallId": "q-1", "toolName": "ask_user", "arguments": {"message": "Choose?"}}},
        {"type": "permission.requested", "id": "p1", "data": {"requestId": "req-1", "permissionRequest": {"kind": "shell"}}},
        {"type": "permission.requested", "id": "p2", "data": {"requestId": "req-2", "permissionRequest": {"kind": "write"}}},
    ])
    log = store.get("s1")
    assert log is not None
    assert [e.event for e in represented_pending_events(log.get_events(0))] == [
        "ask_user_request",
        "permission_request",
        "permission_request",
    ]

    # Completing req-1 clears ONLY req-1 (not req-2, not ask_user).
    store.ingest("s1", [
        {"type": "permission.completed", "id": "c1", "data": {"requestId": "req-1", "result": {"kind": "approved"}}},
    ])
    remaining = represented_pending_events(log.get_events(0))
    assert [e.event for e in remaining] == ["ask_user_request", "permission_request"]
    assert remaining[1].data.get("kind") == "write"

    # Two requests sharing a toolCallId with distinct requestIds: completing one must NOT clear the other.
    store.ingest("s2", [
        {"type": "permission.requested", "id": "sh1", "data": {"requestId": "r-a", "permissionRequest": {"kind": "shell", "toolCallId": "tc-shared"}}},
        {"type": "permission.requested", "id": "sh2", "data": {"requestId": "r-b", "permissionRequest": {"kind": "write", "toolCallId": "tc-shared"}}},
        {"type": "permission.completed", "id": "sh3", "data": {"requestId": "r-a", "toolCallId": "tc-shared", "result": {"kind": "approved"}}},
    ])
    log2 = store.get("s2")
    assert log2 is not None
    rem2 = represented_pending_events(log2.get_events(0))
    assert len(rem2) == 1 and rem2[0].data.get("kind") == "write"

    # Uncorrelated completion for an unseen request leaves req-2 intact.
    store.ingest("s1", [
        {"type": "permission.completed", "id": "c0", "data": {"requestId": "req-unseen", "result": {"kind": "approved"}}},
    ])
    remaining = represented_pending_events(log.get_events(0))
    assert [e.event for e in remaining] == ["ask_user_request", "permission_request"]
    assert remaining[1].data.get("kind") == "write"

    # Completing req-2 clears req-2, leaving ask_user open.
    store.ingest("s1", [
        {"type": "permission.completed", "id": "c2", "data": {"requestId": "req-2", "result": {"kind": "approved"}}},
    ])
    assert [e.event for e in represented_pending_events(log.get_events(0))] == ["ask_user_request"]

    # Root error clears stale pending input.
    store.ingest("s1", [{"type": "session.error", "id": "err", "data": {"message": "fatal"}}])
    assert represented_pending_events(log.get_events(0)) == []


def test_autopilot_stopped_preserves_last_completed_reply_in_result_snapshot(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
) -> None:
    client, _spoke = live_app_client
    assert client.post("/api/v1/live-sessions", json={"session_id": "ap-1"}).is_success
    assert client.post(
        "/api/v1/live-sessions/ap-1/events",
        json={"events": [
            {"type": "user.message", "id": "a1", "data": {"content": "Do work"}},
            {"type": "assistant.message", "id": "a2", "data": {"content": "Finished the work."}},
            {"type": "assistant.turn_end", "id": "a3", "data": {}},
            {"type": "session.autopilot_stopped", "id": "a4", "data": {"reason": "max_turns"}},
        ]},
    ).is_success
    snap = client.get("/api/v1/live-sessions/ap-1/result").json()
    assert snap["latest_result"]["value"]["text"] == "Finished the work."
    assert client.get("/api/v1/live-sessions/ap-1").json()["turn_state"] == "idle"


def test_terminal_controls_clear_event_log_tools_and_handle_out_of_order_qualified_arrival(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
) -> None:
    client, _spoke = live_app_client
    now = time.time()

    # Legacy: start -> abort -> unrelated usage event must NOT flip back to running.
    assert client.post("/api/v1/live-sessions", json={"session_id": "abort-legacy"}).is_success
    assert client.post(
        "/api/v1/live-sessions/abort-legacy/events",
        json={"events": [
            {"type": "tool.execution_start", "id": "l1", "timestamp": 100, "data": {"toolCallId": "tc-1", "toolName": "bash"}},
            {"type": "abort", "id": "l2", "timestamp": 105, "data": {"reason": "user_cancelled"}},
        ]},
    ).is_success
    assert client.get("/api/v1/live-sessions/abort-legacy").json()["turn_state"] == "idle"
    assert client.post(
        "/api/v1/live-sessions/abort-legacy/events",
        json={"events": [{"type": "assistant.usage", "id": "l3", "timestamp": 106, "data": {"model": "m"}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/abort-legacy").json()["turn_state"] == "idle"
    snap = client.get("/api/v1/live-sessions/abort-legacy/result").json()
    assert snap["state"]["active_work"]["value"] is None

    # Qualified out-of-order 1: start@100 -> idle@102 -> abort@101 settles to idle.
    prod1 = {"pid": 7701, "process_started_at": now - 10}
    assert client.post("/api/v1/live-sessions", json={"session_id": "ooo-1", **prod1, "qualified_events": True}).is_success
    assert client.post(
        "/api/v1/live-sessions/ooo-1/events",
        json={"producer": prod1, "events": [
            {"type": "tool.execution_start", "id": "o1", "timestamp": 100, "data": {"toolCallId": "tc-o1", "toolName": "run"}},
            {"type": "assistant.idle", "id": "o2", "timestamp": 102, "data": {}},
        ]},
    ).is_success
    assert client.get("/api/v1/live-sessions/ooo-1").json()["turn_state"] == "running"
    assert client.post(
        "/api/v1/live-sessions/ooo-1/events",
        json={"producer": prod1, "events": [{"type": "abort", "id": "o3", "timestamp": 101, "data": {}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/ooo-1").json()["turn_state"] == "idle"

    # Qualified out-of-order 2: abort@101 -> delayed start@100 stays idle.
    prod2 = {"pid": 7702, "process_started_at": now - 10}
    assert client.post("/api/v1/live-sessions", json={"session_id": "ooo-2", **prod2, "qualified_events": True}).is_success
    assert client.post(
        "/api/v1/live-sessions/ooo-2/events",
        json={"producer": prod2, "events": [{"type": "abort", "id": "p1", "timestamp": 101, "data": {}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/ooo-2/events",
        json={"producer": prod2, "events": [
            {"type": "tool.execution_start", "id": "p2", "timestamp": 100, "data": {"toolCallId": "tc-o2", "toolName": "run"}},
        ]},
    ).is_success
    assert client.get("/api/v1/live-sessions/ooo-2").json()["turn_state"] == "idle"


def test_cross_post_open_permission_prevents_false_idle_on_turn_end(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
) -> None:
    client, _spoke = live_app_client
    now = time.time()

    # Legacy cross-POST: permission.requested -> TWO consecutive assistant.turn_end POSTs stay running.
    assert client.post("/api/v1/live-sessions", json={"session_id": "perm-leg"}).is_success
    assert client.post(
        "/api/v1/live-sessions/perm-leg/events",
        json={"events": [{"type": "permission.requested", "id": "pl1", "data": {"requestId": "pr-1", "permissionRequest": {"kind": "shell"}}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/perm-leg/events",
        json={"events": [{"type": "assistant.turn_end", "id": "pl2", "data": {}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/perm-leg").json()["turn_state"] == "running"
    assert client.post(
        "/api/v1/live-sessions/perm-leg/events",
        json={"events": [{"type": "assistant.turn_end", "id": "pl3", "data": {}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/perm-leg").json()["turn_state"] == "running"

    # Qualified cross-POST: permission.requested -> assistant.turn_end stays running, then permission.completed + idle settles.
    prod = {"pid": 7703, "process_started_at": now - 10}
    assert client.post("/api/v1/live-sessions", json={"session_id": "perm-qual", **prod, "qualified_events": True}).is_success
    assert client.post(
        "/api/v1/live-sessions/perm-qual/events",
        json={"producer": prod, "events": [
            {"type": "permission.requested", "id": "pq1", "timestamp": 100, "data": {"requestId": "pr-2"}},
            {"type": "assistant.turn_end", "id": "pq2", "timestamp": 105, "data": {}},
        ]},
    ).is_success
    assert client.get("/api/v1/live-sessions/perm-qual").json()["turn_state"] == "running"
    assert client.post(
        "/api/v1/live-sessions/perm-qual/events",
        json={"producer": prod, "events": [
            {"type": "permission.completed", "id": "pq3", "timestamp": 110, "data": {"requestId": "pr-2", "result": {"kind": "approved"}}},
            {"type": "assistant.turn_end", "id": "pq4", "timestamp": 115, "data": {}},
        ]},
    ).is_success
    assert client.get("/api/v1/live-sessions/perm-qual").json()["turn_state"] == "idle"


def test_derive_turn_state_prevents_false_idle_and_settles_on_terminal_controls() -> None:
    # Intermediate assistant.turn_end with an open root tool stays running.
    assert derive_turn_state([
        {"type": "tool.execution_start", "data": {"toolCallId": "tc-1", "toolName": "powershell"}},
        {"type": "assistant.turn_end", "data": {"turnId": "1"}},
    ]) == ("running", True)

    # Intermediate assistant.turn_end with an open root permission stays running.
    assert derive_turn_state([
        {"type": "permission.requested", "data": {"requestId": "p-1"}},
        {"type": "assistant.turn_end", "data": {"turnId": "1"}},
    ]) == ("running", True)

    # Unmatched keyed permission.completed must NOT clear a different open permission.
    assert derive_turn_state([
        {"type": "permission.requested", "data": {"requestId": "p-1"}},
        {"type": "permission.completed", "data": {"requestId": "p-unseen"}},
        {"type": "assistant.turn_end", "data": {"turnId": "1"}},
    ]) == ("running", True)

    # permission.completed resolves the permission and refreshes activity.
    assert derive_turn_state([
        {"type": "permission.requested", "data": {"requestId": "p-1"}},
        {"type": "permission.completed", "data": {"requestId": "p-1"}},
        {"type": "assistant.turn_end", "data": {"turnId": "1"}},
    ]) == ("idle", True)

    # Terminal controls settle cleanly even when a root tool was never completed.
    for control_type in ("abort", "session.error", "session.autopilot_stopped"):
        assert derive_turn_state([
            {"type": "tool.execution_start", "data": {"toolCallId": "tc-open", "toolName": "run"}},
            {"type": control_type, "data": {}},
        ]) == ("idle", True)


@pytest.mark.parametrize("control_type", ["abort", "session.error", "session.autopilot_stopped"])
def test_terminal_controls_settle_open_tools_for_legacy_and_qualified_producers(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
    control_type: str,
) -> None:
    client, _spoke = live_app_client
    now = time.time()

    # Legacy producer (no producer pin)
    legacy_sid = f"legacy-{control_type}"
    assert client.post("/api/v1/live-sessions", json={"session_id": legacy_sid}).is_success
    assert client.post(
        f"/api/v1/live-sessions/{legacy_sid}/events",
        json={"events": [
            {"type": "tool.execution_start", "id": "t1", "timestamp": 100, "data": {"toolCallId": "tc-1", "toolName": "bash"}},
            {"type": "assistant.turn_end", "id": "t2", "timestamp": 105, "data": {}},
        ]},
    ).is_success
    assert client.get(f"/api/v1/live-sessions/{legacy_sid}").json()["turn_state"] == "running"

    assert client.post(
        f"/api/v1/live-sessions/{legacy_sid}/events",
        json={"events": [{"type": control_type, "id": "t3", "timestamp": 110, "data": {}}]},
    ).is_success
    assert client.get(f"/api/v1/live-sessions/{legacy_sid}").json()["turn_state"] == "idle"

    # Qualified producer (fenced PID + process_started_at)
    qual_sid = f"qual-{control_type}"
    producer = {"pid": 9001, "process_started_at": now - 5}
    assert client.post(
        "/api/v1/live-sessions",
        json={"session_id": qual_sid, **producer, "qualified_events": True},
    ).is_success
    assert client.post(
        f"/api/v1/live-sessions/{qual_sid}/events",
        json={
            "producer": producer,
            "events": [
                {"type": "tool.execution_start", "id": "q1", "timestamp": 200, "data": {"toolCallId": "tc-q", "toolName": "bash"}},
                {"type": "assistant.turn_end", "id": "q2", "timestamp": 205, "data": {}},
            ],
        },
    ).is_success
    assert client.get(f"/api/v1/live-sessions/{qual_sid}").json()["turn_state"] == "running"

    assert client.post(
        f"/api/v1/live-sessions/{qual_sid}/events",
        json={
            "producer": producer,
            "events": [{"type": control_type, "id": "q3", "timestamp": 210, "data": {}}],
        },
    ).is_success
    assert client.get(f"/api/v1/live-sessions/{qual_sid}").json()["turn_state"] == "idle"


def test_live_session_routes_wake_federation_spoke_immediately(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
) -> None:
    client, spoke = live_app_client

    # Registration wakes sync
    assert client.post("/api/v1/live-sessions", json={"session_id": "wake-1", "worktree_id": "wt-wake"}).is_success
    assert spoke.sync_wakes == 1
    assert spoke.event_wakes == 0

    # Progress update wakes sync
    assert client.post(
        "/api/v1/live-sessions/wake-1/progress",
        json={"summary": "Running tests", "phase": "verify"},
    ).is_success
    assert spoke.sync_wakes == 2

    # Ingesting translated live events wakes both sync and event pump
    assert client.post(
        "/api/v1/live-sessions/wake-1/events",
        json={"events": [
            {"type": "assistant.turn_start", "id": "e1", "data": {}},
            {"type": "assistant.message", "id": "e2", "data": {"content": "Hello"}},
        ]},
    ).is_success
    assert spoke.sync_wakes == 3
    assert spoke.event_wakes == 1

    # Steady-state running events wake only event pump, NOT whole-roster sync.
    wakes_before_burst = spoke.sync_wakes
    ev_before_burst = spoke.event_wakes
    for idx in range(5):
        assert client.post(
            "/api/v1/live-sessions/wake-1/events",
            json={"events": [{"type": "assistant.message", "id": f"burst-{idx}", "data": {"content": "working"}}]},
        ).is_success
    assert spoke.sync_wakes == wakes_before_burst
    assert spoke.event_wakes == ev_before_burst + 5

    # Turn transition running -> idle wakes sync immediately.
    assert client.post(
        "/api/v1/live-sessions/wake-1/events",
        json={"events": [{"type": "session.idle", "id": "e3", "data": {}}]},
    ).is_success
    assert spoke.sync_wakes == wakes_before_burst + 1
    assert spoke.event_wakes == ev_before_burst + 5

    # Empty qualified history_gap invalidation (idle -> None) also wakes sync.
    prod = {"pid": 7709, "process_started_at": time.time() - 5}
    assert client.post(
        "/api/v1/live-sessions",
        json={"session_id": "wake-gap", **prod, "qualified_events": True},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/wake-gap/events",
        json={"producer": prod, "events": [{"type": "session.idle", "id": "g0", "timestamp": 500, "data": {}}]},
    ).is_success
    wakes_before = spoke.sync_wakes
    assert client.post(
        "/api/v1/live-sessions/wake-gap/events",
        json={"producer": prod, "events": [], "history_gap": True},
    ).is_success
    assert spoke.sync_wakes == wakes_before + 1


def test_event_log_terminal_cutoff_arrival_order_and_producer_permission_invariants(
    live_app_client: tuple[TestClient, _StubFederationSpoke],
    tmp_path: Path,
) -> None:
    from agent_bridge.events import EventLog
    from agent_bridge.producer_tool_evidence import ProducerTools

    # EventLog: start@110 then delayed abort@101 keeps newer tool active; abort@101 then delayed start@100 rejects old tool.
    log = EventLog()
    log.append("tool_call_start", {"tool_call_id": "tc-new", "title": "new"}, timestamp=110.0)
    log.append("turn_complete", {"stop_reason": "cancelled"}, timestamp=101.0)
    active = log.active_tool_call(include_nested=False)
    assert active is not None and active["tool_call_id"] == "tc-new"
    log.append("tool_call_start", {"tool_call_id": "tc-old", "title": "old"}, timestamp=100.0)
    active2 = log.active_tool_call(include_nested=False)
    assert active2 is not None and active2["tool_call_id"] == "tc-new"

    # ProducerTools permission overflow marks census incomplete rather than manufacturing idle.
    tools = ProducerTools()
    for i in range(5):
        tools.start_permission(f"p-{i}", 100.0 + i, cap=4)
    assert tools.incomplete is True

    # Qualified out-of-order cutoffs below watermark:
    # 1) idle@200 -> abort@150 -> delayed tool start@100 stays idle.
    client, _spoke = live_app_client
    now = time.time()
    prod = {"pid": 7711, "process_started_at": now - 10}
    assert client.post("/api/v1/live-sessions", json={"session_id": "below-wm-1", **prod, "qualified_events": True}).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-1/events",
        json={"producer": prod, "events": [{"type": "assistant.idle", "id": "bw1", "timestamp": 200, "data": {}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-1/events",
        json={"producer": prod, "events": [{"type": "abort", "id": "bw2", "timestamp": 150, "data": {}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-1/events",
        json={"producer": prod, "events": [{"type": "tool.execution_start", "id": "bw3", "timestamp": 100, "data": {"toolCallId": "tc-late", "toolName": "run"}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/below-wm-1").json()["turn_state"] == "idle"

    # 2) turn_end@200 -> permission.completed(p)@150 -> delayed permission.requested(p)@100 stays idle.
    prod2 = {"pid": 7712, "process_started_at": now - 10}
    assert client.post("/api/v1/live-sessions", json={"session_id": "below-wm-2", **prod2, "qualified_events": True}).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-2/events",
        json={"producer": prod2, "events": [{"type": "assistant.turn_end", "id": "bp1", "timestamp": 200, "data": {}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-2/events",
        json={"producer": prod2, "events": [{"type": "permission.completed", "id": "bp2", "timestamp": 150, "data": {"requestId": "p-early"}}]},
    ).is_success
    assert client.post(
        "/api/v1/live-sessions/below-wm-2/events",
        json={"producer": prod2, "events": [{"type": "permission.requested", "id": "bp3", "timestamp": 100, "data": {"requestId": "p-early"}}]},
    ).is_success
    assert client.get("/api/v1/live-sessions/below-wm-2").json()["turn_state"] == "idle"

    # 3) Replay containing an unresolved root permission invalidates carried idle state.
    from agent_bridge.live_backfill import HistoryBackfill

    bf_db = Database(str(tmp_path / "replay_perm.db"))
    try:
        bf_app = FastAPI()
        bf_app.state.db = bf_db
        bf_app.state.live_event_store = LiveEventStore()
        bf_app.state.history_backfill = HistoryBackfill(started_at=now + 10)
        bf_app.include_router(live_sessions.router)
        with TestClient(bf_app) as bf_client:
            prod3 = {"pid": 7713, "process_started_at": now - 10}
            assert bf_client.post(
                "/api/v1/live-sessions",
                json={"session_id": "replay-perm", **prod3, "qualified_events": True},
            ).is_success
            bf_db.update_live_turn_state("replay-perm", turn_state="idle", last_activity_at=300.0)
            resp = bf_client.post(
                "/api/v1/live-sessions/replay-perm/events?replay=true",
                json={
                    "producer": prod3,
                    "replay_complete": True,
                    "events": [{"type": "permission.requested", "id": "rp1", "timestamp": 310, "data": {"requestId": "p-open"}}],
                },
            )
            assert resp.is_success and resp.json().get("replay_accepted") is True
            assert bf_client.get("/api/v1/live-sessions/replay-perm").json()["turn_state"] is None
    finally:
        bf_db.close()

    # 4) Legacy live cross-POST & replay: delayed terminal control @101 after tool.execution_start@110 keeps running.
    for ctrl in ("abort", "session.error", "session.autopilot_stopped"):
        sid = f"delayed-leg-{ctrl}"
        assert client.post("/api/v1/live-sessions", json={"session_id": sid}).is_success
        assert client.post(
            f"/api/v1/live-sessions/{sid}/events",
            json={"events": [{"type": "tool.execution_start", "id": f"{sid}-1", "timestamp": 110, "data": {"toolCallId": "tc-new", "toolName": "run"}}]},
        ).is_success
        assert client.post(
            f"/api/v1/live-sessions/{sid}/events",
            json={"events": [{"type": ctrl, "id": f"{sid}-2", "timestamp": 101, "data": {}}]},
        ).is_success
        assert client.get(f"/api/v1/live-sessions/{sid}").json()["turn_state"] == "running"

    rep_db = Database(str(tmp_path / "delayed_replay.db"))
    try:
        rep_app = FastAPI()
        rep_app.state.db = rep_db
        rep_app.state.live_event_store = LiveEventStore()
        rep_app.state.history_backfill = HistoryBackfill(started_at=now + 10)
        rep_app.include_router(live_sessions.router)
        with TestClient(rep_app) as rep_client:
            assert rep_client.post("/api/v1/live-sessions", json={"session_id": "delayed-rep"}).is_success
            resp = rep_client.post(
                "/api/v1/live-sessions/delayed-rep/events?replay=true",
                json={"events": [
                    {"type": "tool.execution_start", "id": "dr1", "timestamp": 110, "data": {"toolCallId": "tc-new", "toolName": "run"}},
                    {"type": "abort", "id": "dr2", "timestamp": 101, "data": {}},
                ]},
            )
            assert resp.is_success and resp.json().get("replay_accepted") is True
            assert rep_client.get("/api/v1/live-sessions/delayed-rep").json()["turn_state"] == "running"
    finally:
        rep_db.close()


@pytest.mark.asyncio
async def test_bridge_inventory_loop_honors_retry_backoff_and_coalesces_wakes() -> None:
    app = FastAPI()
    runtime = FederationSpokeRuntime(
        app,
        FederationSpokeConfig(endpoint="http://127.0.0.1:19999", token="tok"),
        sync_poll_interval_s=10.0,
        publish_bridge_inventory=False,
    )
    runtime._bridge_inventory.enabled = True
    runtime._bridge_inventory._prev_semantic = {"bridges": []}
    runtime._bridge_inventory._last_push_mono = time.monotonic()
    runtime._bridge_inventory._last_full_push_mono = time.monotonic()
    runtime.client._connected_event.set()
    sample_times: list[float] = []
    done = asyncio.Event()

    async def fake_sync_bi(*, force_full: bool = False) -> None:
        _ = force_full
        await asyncio.sleep(0)
        sample_times.append(time.monotonic())
        if len(sample_times) == 1:
            # Simulate enqueue failure retry backoff (120ms) while wakes keep arriving.
            runtime._bridge_inventory._retry_after_mono = time.monotonic() + 0.12
            runtime._bi_wake.set()
        else:
            runtime._bridge_inventory._retry_after_mono = None
            runtime._bridge_inventory._last_push_mono = time.monotonic()
            done.set()

    setattr(runtime, "_sync_bridge_inventory", fake_sync_bi)
    task = asyncio.create_task(runtime._bridge_inventory_loop())
    try:
        runtime._bi_wake.set()
        await asyncio.wait_for(done.wait(), timeout=1.5)
        assert len(sample_times) >= 2
        assert sample_times[1] - sample_times[0] >= 0.09
    finally:
        runtime._stop_event.set()
        runtime._bi_wake.set()
        await task


@pytest.mark.asyncio
async def test_federation_sync_loop_retains_wakes_received_during_active_pass() -> None:
    app = FastAPI()
    runtime = FederationSpokeRuntime(
        app,
        FederationSpokeConfig(endpoint="http://127.0.0.1:19999", token="tok"),
        sync_poll_interval_s=10.0,
        publish_bridge_inventory=False,
    )
    calls = 0
    second_done = asyncio.Event()

    async def fake_sync_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Trigger a second wake while pass 1 is actively running.
            runtime.trigger_sync()
            await asyncio.sleep(0.01)
        elif calls >= 2:
            second_done.set()

    setattr(runtime, "_sync_once", fake_sync_once)
    task = asyncio.create_task(runtime._sync_loop())
    try:
        runtime.trigger_sync()
        await asyncio.wait_for(second_done.wait(), timeout=1.0)
        assert calls >= 2
    finally:
        runtime._stop_event.set()
        runtime._sync_wake.set()
        await task


def test_federation_spoke_runtime_wakes_events_and_bridge_inventory_on_shutdown() -> None:
    app = FastAPI()
    runtime = FederationSpokeRuntime(
        app,
        FederationSpokeConfig(endpoint="http://127.0.0.1:19999", token="tok"),
        publish_bridge_inventory=False,
    )
    assert not runtime._event_wake.is_set()
    runtime.trigger_events()
    assert runtime._event_wake.is_set()

    # Connected shutdown wakes both _sync_wake and _bi_wake.
    runtime._sync_wake.clear()
    runtime._bi_wake.clear()
    runtime.client._connected_event.set()
    setattr(runtime.client, "enqueue_frame", lambda frame: True)
    runtime.notify_live_session_ended("ended-sid", worktree_id="wt-ended")
    assert runtime._sync_wake.is_set()
    assert runtime._bi_wake.is_set()


def test_copilot_driver_core_has_zero_runtime_agent_bridge_imports() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    core_src = repo_root / "libs" / "copilot-driver-core" / "src"
    offenders: list[str] = []
    for path in sorted(core_src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "agent_bridge" or alias.name.startswith("agent_bridge."):
                        offenders.append(f"{path.relative_to(repo_root)}:{node.lineno}:{alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "agent_bridge" or mod.startswith("agent_bridge."):
                    offenders.append(f"{path.relative_to(repo_root)}:{node.lineno}:{mod}")
    assert offenders == [], f"copilot-driver-core must stay strictly below agent-bridge: {offenders}"
