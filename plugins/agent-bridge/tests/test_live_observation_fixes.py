"""Regression tests for live observation fixes (last_turn_completed_at, replay init, retained consumption)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.db import Database, SCHEMA_VERSION
from agent_bridge.inbox_custody import InboxConsumer
from agent_bridge.live_backfill import REPLAY_HISTORY_CONTROL, HistoryBackfill
from agent_bridge.live_message_receipts import record_consumption
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.routes import live_sessions
from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer


def _client(tmp_db: Database) -> tuple[TestClient, LiveEventStore, HistoryBackfill]:
    app = FastAPI()
    store = LiveEventStore()
    backfill = HistoryBackfill(started_at=time.time() + 10.0)
    app.state.db = tmp_db
    app.state.live_event_store = store
    app.state.history_backfill = backfill
    app.include_router(live_sessions.router)
    return TestClient(app), store, backfill


def test_last_turn_completed_at_tracks_only_root_turn_end(tmp_db: Database) -> None:
    client, _store, _bf = _client(tmp_db)
    now = time.time()
    tmp_db.register_live_session(
        "sess-1", machine="m", cwd="/w", worktree_id="wt-1",
        repo="r", branch="b", pid=101, role=None, now=now,
    )

    # Inbound user.message updates last_activity_at but leaves last_turn_completed_at None.
    r1 = client.post(
        "/api/v1/live-sessions/sess-1/events",
        json={"events": [{"type": "user.message", "id": "u1", "data": {"content": "broadcast"}}]},
    )
    assert r1.status_code == 200
    info1 = client.get("/api/v1/live-sessions/sess-1").json()
    assert info1["turn_state"] == "running"
    assert info1["last_activity_at"] is not None
    assert info1["last_turn_completed_at"] is None

    # Root assistant.turn_end sets last_turn_completed_at and idle state.
    r2 = client.post(
        "/api/v1/live-sessions/sess-1/events",
        json={"events": [{"type": "assistant.turn_end", "id": "t1", "data": {}}]},
    )
    assert r2.status_code == 200
    info2 = client.get("/api/v1/live-sessions/sess-1").json()
    assert info2["turn_state"] == "idle"
    completed = info2["last_turn_completed_at"]
    assert isinstance(completed, float)

    # A subsequent inbound broadcast refreshes last_activity_at without overwriting last_turn_completed_at.
    time.sleep(0.02)
    r3 = client.post(
        "/api/v1/live-sessions/sess-1/events",
        json={"events": [{"type": "user.message", "id": "u2", "data": {"content": "notice"}}]},
    )
    assert r3.status_code == 200
    info3 = client.get("/api/v1/live-sessions/sess-1").json()
    assert info3["last_activity_at"] > completed
    assert info3["last_turn_completed_at"] == completed

    # Listed sessions also expose last_turn_completed_at.
    listed = client.get("/api/v1/live-sessions").json()["live_sessions"]
    assert listed[0]["last_turn_completed_at"] == completed


def test_replay_initializes_unset_turn_state_and_transient_backfill_retries(tmp_db: Database) -> None:
    client, store, bf = _client(tmp_db)
    t0 = time.time() - 5.0
    tmp_db.register_live_session(
        "sess-r", machine="m", cwd="/w", worktree_id="wt-r",
        repo="r", branch="b", pid=202, role=None, now=t0,
    )

    # Simulate transient refusal (session_stale) then recovery on next heartbeat.
    class _TransientDb:
        def __init__(self) -> None:
            self.calls = 0
            self.enqueued: list[tuple[str, str]] = []

        def enqueue_live_message_if_fresh(self, sid: str, **kw: Any) -> tuple[int | None, str | None]:
            self.calls += 1
            if self.calls == 1:
                return None, "session_stale"
            self.enqueued.append((sid, str(kw["kind"])))
            return 1, None

    tdb = _TransientDb()
    bf_local = HistoryBackfill(started_at=t0 + 1.0)
    row = {"session_id": "sess-t", "registered_at": t0, "status": "live"}
    assert not bf_local.maybe_start(tdb, LiveEventStore(), row, now=t0 + 2.0)
    assert bf_local.maybe_start(tdb, LiveEventStore(), row, now=t0 + 3.0)
    assert tdb.enqueued == [("sess-t", REPLAY_HISTORY_CONTROL)]

    # Start real backfill on sess-r and replay a completed turn.
    reg = tmp_db.get_live_session("sess-r")
    assert reg is not None
    assert bf.maybe_start(tmp_db, store, reg, now=time.time())
    replay_events = [
        {"type": "assistant.message", "id": "e1", "timestamp": 1700000001.0, "data": {"content": "done"}},
        {"type": "assistant.turn_end", "id": "e2", "timestamp": 1700000002.0, "data": {}},
    ]
    resp = client.post("/api/v1/live-sessions/sess-r/events?replay=true", json={"events": replay_events})
    assert resp.status_code == 200
    assert resp.json()["replay_accepted"] is True
    info = client.get("/api/v1/live-sessions/sess-r").json()
    assert info["turn_state"] == "idle"
    assert info["liveness"] == "idle"
    assert info["last_turn_completed_at"] == 1700000002.0
    assert info["latest_progress"] is None


def test_matched_retained_handoff_clears_sdk_accepted_on_consumption(tmp_db: Database) -> None:
    now = time.time()
    owner = RuntimeInstallation(
        "installation-h",
        "source-h",
        str(tmp_db.db_path.parent),
        str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    producer = RuntimeProducer("frontend-h", 303, "birth-h")
    admission = tmp_db.enroll_runtime_producer(owner, epoch.epoch, producer)
    consumer = InboxConsumer("sess-h", "inc-1", 303, now - 10.0)
    assert (
        tmp_db.register_live_session(
            "sess-h",
            machine="m",
            cwd="/w",
            worktree_id="wt-h",
            repo="r",
            branch="b",
            pid=303,
            role=None,
            now=now,
            process_started_at=now - 10.0,
        )
        == "live"
    )
    tmp_db.enroll_inbox_consumer(owner, admission, consumer, expected_incarnation=None, now=now)
    mid = tmp_db.enqueue_live_message(
        "sess-h",
        "peer",
        "steer body",
        now,
        delivery="steer",
        runtime_admission=admission,
    )
    polled = tmp_db.poll_live_message_handoffs(owner, admission, consumer, now=now)
    assert len(polled) == 1
    handoff_obj = polled[0]["handoff"]
    assert isinstance(handoff_obj, dict)
    handoff_id = str(handoff_obj["id"])
    assert tmp_db.begin_live_message_handoff(owner, admission, consumer, mid, handoff_id, now=now)
    assert (
        tmp_db.record_live_message_handoff(
            consumer, mid, handoff_id, outcome="sdk_accepted", now=now
        )
        == "sdk_accepted"
    )
    assert len(tmp_db.inspect_live_inbox("sess-h", 10)) == 1

    # Mismatched retained-handoff ID must NOT mark consumed.
    wrong_evt = {
        "type": "user.message",
        "id": "ev-wrong",
        "data": {
            "source": "agent-bridge",
            "content": (
                f'<agent-message retained-session="sess-h" retained-consumer="inc-1" '
                f'retained-handoff="wrong-handoff" msg-id="{mid}">steer body</agent-message>'
            ),
        },
    }
    record_consumption(tmp_db, "sess-h", [wrong_evt])
    assert len(tmp_db.inspect_live_inbox("sess-h", 10)) == 1

    # Exact custody match clears sdk_accepted cleanly out of pending_messages.
    right_evt = {
        "type": "user.message",
        "id": "ev-right",
        "data": {
            "source": "agent-bridge",
            "content": (
                f'<agent-message retained-session="sess-h" retained-consumer="inc-1" '
                f'retained-handoff="{handoff_id}" msg-id="{mid}">steer body</agent-message>'
            ),
        },
    }
    record_consumption(tmp_db, "sess-h", [right_evt])
    receipt = tmp_db.live_message_receipt("sess-h", mid)
    assert receipt is not None and receipt["stage"] == "consumed"
    assert tmp_db.inspect_live_inbox("sess-h", 10) == []


def test_schema_v52_includes_live_sessions_last_turn_completed_at(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate52.db"
    db = Database(db_path)
    try:
        cols = {
            r[1]
            for r in db._get_conn().execute("PRAGMA table_info(live_sessions)").fetchall()
        }
        assert "last_turn_completed_at" in cols
        row = db._get_conn().execute("SELECT version FROM schema_version").fetchone()
        assert row is not None and int(row[0]) == SCHEMA_VERSION
    finally:
        db.close()
