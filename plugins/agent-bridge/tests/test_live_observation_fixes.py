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

    # Simulate actual transient refusal ("stale") then recovery on next heartbeat.
    class _TransientDb:
        def __init__(self) -> None:
            self.calls = 0
            self.enqueued: list[tuple[str, str]] = []

        def enqueue_live_message_if_fresh(self, sid: str, **kw: Any) -> tuple[int | None, str | None]:
            self.calls += 1
            if self.calls == 1:
                return None, "stale"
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

    # Quoted retained envelope inside prose must NOT count as delivery.
    quoted_evt = {
        "type": "user.message",
        "id": "ev-quoted",
        "data": {
            "source": "agent-bridge",
            "content": (
                f'Quoting historical log: <agent-message retained-session="sess-h" '
                f'retained-consumer="inc-1" retained-handoff="{handoff_id}" msg-id="{mid}">steer body</agent-message>'
            ),
        },
    }
    record_consumption(tmp_db, "sess-h", [quoted_evt])
    assert len(tmp_db.inspect_live_inbox("sess-h", 10)) == 1

    # Exact custody match on the leading envelope (allowing runtime datetime prefix) clears sdk_accepted.
    right_evt = {
        "type": "user.message",
        "id": "ev-right",
        "data": {
            "source": "agent-bridge",
            "content": (
                f'<current_datetime>2026-01-02T00:00:00Z</current_datetime>\n'
                f'<agent-message retained-session="sess-h" retained-consumer="inc-1" '
                f'retained-handoff="{handoff_id}" msg-id="{mid}">steer body</agent-message>'
            ),
        },
    }
    record_consumption(tmp_db, "sess-h", [right_evt])
    receipt = tmp_db.live_message_receipt("sess-h", mid)
    assert receipt is not None and receipt["stage"] == "consumed"
    assert tmp_db.inspect_live_inbox("sess-h", 10) == []


def test_replay_backfills_v51_completion_keeps_active_tool_running_and_separates_activity(
    tmp_db: Database,
) -> None:
    client, store, bf = _client(tmp_db)
    t0 = time.time() - 5.0
    # 1) Migrated v51 session: turn_state already 'idle' but last_turn_completed_at is None.
    tmp_db.register_live_session(
        "sess-v51", machine="m", cwd="/w", worktree_id="wt-v51",
        repo="r", branch="b", pid=404, role=None, now=t0,
    )
    tmp_db.update_live_turn_state("sess-v51", turn_state="idle", last_activity_at=t0)
    reg = tmp_db.get_live_session("sess-v51")
    assert reg is not None and reg["last_turn_completed_at"] is None
    assert bf.maybe_start(tmp_db, store, reg, now=time.time())
    r = client.post(
        "/api/v1/live-sessions/sess-v51/events?replay=true",
        json={"events": [{"type": "assistant.turn_end", "id": "te1", "timestamp": 1700000100.0, "data": {}}]},
    )
    assert r.status_code == 200
    assert client.get("/api/v1/live-sessions/sess-v51").json()["last_turn_completed_at"] == 1700000100.0

    # 2) Replay with open root tool + newer activity after completion stays 'running' with latest activity clock.
    tmp_db.register_live_session(
        "sess-tool", machine="m", cwd="/w", worktree_id="wt-tool",
        repo="r", branch="b", pid=405, role=None, now=t0,
    )
    reg2 = tmp_db.get_live_session("sess-tool")
    assert reg2 is not None
    assert bf.maybe_start(tmp_db, store, reg2, now=time.time())
    r2 = client.post(
        "/api/v1/live-sessions/sess-tool/events?replay=true",
        json={
            "events": [
                {"type": "tool.execution_start", "id": "ts1", "timestamp": 1700000200.0, "data": {"toolCallId": "tc1", "toolName": "bash"}},
                {"type": "assistant.turn_end", "id": "te2", "timestamp": 1700000201.0, "data": {}},
                {"type": "assistant.reasoning", "id": "ar1", "timestamp": 1700000250.0, "data": {"content": "working"}},
            ]
        },
    )
    assert r2.status_code == 200
    info2 = client.get("/api/v1/live-sessions/sess-tool").json()
    assert info2["turn_state"] == "running"
    assert info2["last_turn_completed_at"] == 1700000201.0
    assert info2["last_activity_at"] == 1700000250.0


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


def test_duplicate_turn_end_does_not_advance_and_open_tool_preserves_completion(
    tmp_db: Database,
) -> None:
    client, store, bf = _client(tmp_db)
    now = bf.started_at + 1.0
    tmp_db.register_live_session(
        "sess-dup", machine="m", cwd="/w", worktree_id="wt-dup",
        repo="r", branch="b", pid=501, role=None, now=now,
    )
    # Open root tool + root turn_end keeps turn_state running AND records completion time.
    r1 = client.post(
        "/api/v1/live-sessions/sess-dup/events",
        json={
            "events": [
                {"type": "tool.execution_start", "id": "ts-open", "data": {"toolCallId": "tc-open", "toolName": "bash"}},
                {"type": "assistant.turn_end", "id": "te-open", "data": {}},
            ]
        },
    )
    assert r1.status_code == 200
    info1 = client.get("/api/v1/live-sessions/sess-dup").json()
    assert info1["turn_state"] == "running"
    completed1 = info1["last_turn_completed_at"]
    assert isinstance(completed1, float)

    # Close tool and complete another turn, then repost the exact same turn_end ID.
    r2 = client.post(
        "/api/v1/live-sessions/sess-dup/events",
        json={
            "events": [
                {"type": "tool.execution_complete", "id": "tc-done", "data": {"toolCallId": "tc-open", "success": True}},
                {"type": "assistant.turn_end", "id": "te-final", "data": {}},
            ]
        },
    )
    assert r2.status_code == 200
    info2 = client.get("/api/v1/live-sessions/sess-dup").json()
    assert info2["turn_state"] == "idle"
    completed2 = info2["last_turn_completed_at"]
    assert isinstance(completed2, float) and completed2 >= completed1

    time.sleep(0.02)
    r_dup = client.post(
        "/api/v1/live-sessions/sess-dup/events",
        json={"events": [{"type": "assistant.turn_end", "id": "te-final", "data": {}}]},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["ingested"] == 0
    info3 = client.get("/api/v1/live-sessions/sess-dup").json()
    assert info3["last_turn_completed_at"] == completed2

    # Batches held while backfill is pending still record state and completion time.
    t0 = bf.started_at - 20.0
    tmp_db.register_live_session(
        "sess-held", machine="m", cwd="/w", worktree_id="wt-held",
        repo="r", branch="b", pid=502, role=None, now=t0,
    )
    reg_held = tmp_db.get_live_session("sess-held")
    assert reg_held is not None
    assert bf.maybe_start(tmp_db, store, reg_held, now=time.time())
    r_held = client.post(
        "/api/v1/live-sessions/sess-held/events",
        json={"events": [{"type": "assistant.turn_end", "id": "te-held", "data": {}}]},
    )
    assert r_held.status_code == 200
    assert r_held.json()["ingested"] == 0
    info_held = client.get("/api/v1/live-sessions/sess-held").json()
    assert info_held["turn_state"] == "idle"
    held_completed = info_held["last_turn_completed_at"]
    assert isinstance(held_completed, float)

    # Retrying the same held turn_end while replay is still pending must not advance completion time.
    time.sleep(0.02)
    r_held_dup = client.post(
        "/api/v1/live-sessions/sess-held/events",
        json={"events": [{"type": "assistant.turn_end", "id": "te-held", "data": {}}]},
    )
    assert r_held_dup.status_code == 200
    assert r_held_dup.json()["ingested"] == 0
    assert client.get("/api/v1/live-sessions/sess-held").json()["last_turn_completed_at"] == held_completed


def test_replay_monotonically_advances_stale_completion_without_lowering_live(
    tmp_db: Database,
) -> None:
    client, store, bf = _client(tmp_db)
    t0 = bf.started_at - 20.0
    tmp_db.register_live_session(
        "sess-mono", machine="m", cwd="/w", worktree_id="wt-mono",
        repo="r", branch="b", pid=509, role=None, now=t0,
    )
    t_old = t0 - 50.0
    t_newer = t0 - 10.0
    t_older = t0 - 90.0
    tmp_db.update_live_turn_state(
        "sess-mono", turn_state="running", last_activity_at=t0, last_turn_completed_at=t_old,
    )
    reg = tmp_db.get_live_session("sess-mono")
    assert reg is not None
    assert bf.maybe_start(tmp_db, store, reg, now=time.time())
    r = client.post(
        "/api/v1/live-sessions/sess-mono/events?replay=true",
        json={"events": [{"type": "assistant.turn_end", "id": "te-m1", "timestamp": t_newer, "data": {}}]},
    )
    assert r.status_code == 200
    info = client.get("/api/v1/live-sessions/sess-mono").json()
    assert info["turn_state"] == "running"
    assert info["last_turn_completed_at"] == t_newer

    # An older completion timestamp must never lower last_turn_completed_at.
    assert tmp_db.merge_last_turn_completed_at("sess-mono", last_turn_completed_at=t_older) == 0
    assert client.get("/api/v1/live-sessions/sess-mono").json()["last_turn_completed_at"] == t_newer


def test_post_rollover_ingress_session_id_consumes_retained_handoff(tmp_db: Database) -> None:
    client, _store, bf = _client(tmp_db)
    now = bf.started_at + 1.0
    pstart = now - 30.0
    owner = RuntimeInstallation(
        "installation-roll",
        "source-roll",
        str(tmp_db.db_path.parent),
        str(tmp_db.db_path.absolute()),
    )
    epoch = tmp_db.initialize_runtime_epoch(owner)
    producer = RuntimeProducer("frontend-roll", 602, "birth-roll")
    admission = tmp_db.enroll_runtime_producer(owner, epoch.epoch, producer)
    consumer = InboxConsumer("sess-roll-old", "inc-roll", 602, pstart)
    assert tmp_db.create_cli_mode_reservation("wt-roll-h", now=now) is not None
    assert (
        tmp_db.register_live_session(
            "sess-roll-old", machine="m", cwd="/w", worktree_id="wt-roll-h",
            repo="r", branch="b", pid=602, role=None, now=now, process_started_at=pstart,
        )
        == "live"
    )
    tmp_db.enroll_inbox_consumer(owner, admission, consumer, expected_incarnation=None, now=now)
    mid = tmp_db.enqueue_live_message(
        "sess-roll-old", "peer", "rollover steer", now, delivery="steer", runtime_admission=admission,
    )
    polled = tmp_db.poll_live_message_handoffs(owner, admission, consumer, now=now)
    handoff_obj = polled[0]["handoff"]
    assert isinstance(handoff_obj, dict)
    handoff_id = str(handoff_obj["id"])
    assert tmp_db.begin_live_message_handoff(owner, admission, consumer, mid, handoff_id, now=now)
    assert (
        tmp_db.record_live_message_handoff(consumer, mid, handoff_id, outcome="sdk_accepted", now=now)
        == "sdk_accepted"
    )

    # Same-process session-ID rollover creates alias sess-roll-old -> sess-roll-new.
    assert (
        tmp_db.register_live_session(
            "sess-roll-new", machine="m", cwd="/w", worktree_id="wt-roll-h",
            repo="r", branch="b", pid=602, role=None, now=now + 1.0, process_started_at=pstart,
        )
        == "live"
    )

    # Original-session event arriving via /live-sessions/sess-roll-old/events clears sdk_accepted.
    resp = client.post(
        "/api/v1/live-sessions/sess-roll-old/events",
        json={
            "events": [
                {
                    "type": "user.message",
                    "id": "ev-roll-ok",
                    "data": {
                        "source": "agent-bridge",
                        "content": (
                            f'<agent-message retained-session="sess-roll-old" retained-consumer="inc-roll" '
                            f'retained-handoff="{handoff_id}" msg-id="{mid}">rollover steer</agent-message>'
                        ),
                    },
                }
            ]
        },
    )
    assert resp.status_code == 200
    receipt = tmp_db.live_message_receipt("sess-roll-old", mid)
    assert receipt is not None and receipt["stage"] == "consumed"


def test_same_process_session_id_rollover_preserves_last_turn_completed_at(
    tmp_db: Database,
) -> None:
    now = time.time()
    pstart = now - 30.0
    assert tmp_db.create_cli_mode_reservation("wt-roll", now=now) is not None
    assert (
        tmp_db.register_live_session(
            "sess-old", machine="m", cwd="/w", worktree_id="wt-roll",
            repo="r", branch="b", pid=601, role=None, now=now, process_started_at=pstart,
        )
        == "live"
    )
    tmp_db.update_live_turn_state(
        "sess-old", turn_state="idle", last_activity_at=now - 5.0, last_turn_completed_at=now - 5.0,
    )
    assert (
        tmp_db.register_live_session(
            "sess-new", machine="m", cwd="/w", worktree_id="wt-roll",
            repo="r", branch="b", pid=601, role=None, now=now + 1.0, process_started_at=pstart,
        )
        == "live"
    )
    row = tmp_db.get_live_session("sess-new")
    assert row is not None
    assert row["last_turn_completed_at"] == now - 5.0


def test_live_turn_end_prefers_finite_event_timestamp_and_stays_monotonic(
    tmp_db: Database,
) -> None:
    client, _store, bf = _client(tmp_db)
    now = bf.started_at + 1.0
    tmp_db.register_live_session(
        "sess-evts", machine="m", cwd="/w", worktree_id="wt-evts",
        repo="r", branch="b", pid=615, role=None, now=now,
    )
    delayed_ts = now - 120.0
    r1 = client.post(
        "/api/v1/live-sessions/sess-evts/events",
        json={"events": [{"type": "assistant.turn_end", "id": "te-delay-1", "timestamp": delayed_ts, "data": {}}]},
    )
    assert r1.status_code == 200
    assert client.get("/api/v1/live-sessions/sess-evts").json()["last_turn_completed_at"] == delayed_ts

    # A later-arriving even older turn_end timestamp must never lower last_turn_completed_at.
    r2 = client.post(
        "/api/v1/live-sessions/sess-evts/events",
        json={"events": [{"type": "assistant.turn_end", "id": "te-delay-2", "timestamp": delayed_ts - 60.0, "data": {}}]},
    )
    assert r2.status_code == 200
    assert client.get("/api/v1/live-sessions/sess-evts").json()["last_turn_completed_at"] == delayed_ts
