"""The producer's SDK time and exact registration are both required for turn evidence."""

from __future__ import annotations

import time
from typing import Any, TypedDict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.db import Database
from agent_bridge.live_backfill import HistoryBackfill
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.routes import live_sessions

SID = "producer"
ROOT = f"/api/v1/live-sessions/{SID}"


class _Producer(TypedDict):
    pid: int
    process_started_at: float


def _setup(db: Database, *, backfill: bool = False) -> tuple[TestClient, LiveEventStore, _Producer]:
    app = FastAPI()
    app.include_router(live_sessions.router)
    app.state.db = db
    store = app.state.live_event_store = LiveEventStore()
    now = time.time()
    app.state.history_backfill = HistoryBackfill(started_at=now + 10 if backfill else 0)
    client = TestClient(app)
    producer = _Producer(pid=123, process_started_at=now - 10)
    assert client.post("/api/v1/live-sessions", json={"session_id": SID, **producer}).is_success
    return client, store, producer


def _event(kind: str, key: str, timestamp: Any = None, **fields: Any) -> dict[str, Any]:
    return {"type": kind, "id": key, "timestamp": timestamp, **fields}


def test_only_ordered_root_sdk_events_are_positive_turn_evidence(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)

    def send(*events: dict[str, Any]) -> tuple[Any, ...]:
        result = client.post(f"{ROOT}/events", json={"producer": producer, "events": events})
        assert result.is_success, result.text
        row = client.get(ROOT).json()
        return row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]

    assert send(_event("assistant.turn_start", "start", 120)) == ("running", 120, None)
    assert send(
        _event("assistant.turn_end", "older", 110),
        _event("assistant.turn_end", "nested", 910, agentId="child"),
        _event("assistant.turn_end", "nested-legacy", 911, data={"parentToolCallId": "tool-a"}),
    ) == ("running", 120, None)
    assert send(_event("assistant.turn_end", "unproven", True)) == (None, 120, None)
    assert send(_event("assistant.idle", "older-still", 115)) == (None, 120, None)
    # A receiver-side inbox beat is not a watermark for the producer's clock.
    tmp_db.update_live_turn_state(SID, turn_state="running", last_activity_at=time.time())
    assert send(_event("assistant.turn_end", "completed", 125)) == ("idle", 125, 125)


def test_replaced_producer_cannot_update_the_same_session_id(tmp_db: Database) -> None:
    client, _store, original = _setup(tmp_db)
    assert client.post(
        f"{ROOT}/events",
        json={
            "producer": original,
            "events": [_event("assistant.turn_start", "original", 900)],
        },
    ).is_success
    replacement = {"pid": 124, "process_started_at": original["process_started_at"] + 1}
    assert (
        client.post("/api/v1/live-sessions", json={"session_id": SID, **replacement}).json()[
            "turn_state"
        ]
        is None
    )
    assert client.post(
        f"{ROOT}/events",
        json={
            "producer": replacement,
            "events": [_event("assistant.reasoning", "replacement", 100)],
        },
    ).is_success
    assert (
        client.post(
            f"{ROOT}/events",
            json={
                "producer": original,
                "events": [_event("assistant.turn_end", "predecessor-late", 1000)],
            },
        ).status_code
        == 409
    )
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        "running",
        100,
        None,
    )


def test_only_proven_tools_keep_a_qualified_turn_running(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)

    def send(*events: dict[str, Any]) -> str | None:
        assert client.post(
            f"{ROOT}/events", json={"producer": producer, "events": events}
        ).is_success
        state = client.get(ROOT).json()["turn_state"]
        assert state is None or isinstance(state, str)
        return state

    tool = {"toolCallId": "root-call", "toolName": "example"}
    assert (
        send(
            _event("tool.execution_start", "start", 100, data=tool),
            _event("assistant.turn_end", "segment-end", 110),
        )
        == "running"
    )
    assert send(_event("assistant.message", "newer-than-finish", 125)) == "running"
    assert (
        send(
            _event("tool.execution_complete", "finished", 120, data=tool),
            _event("tool.execution_start", "untimed", data={"toolCallId": "not-proven"}),
            _event("assistant.idle", "idle", 130),
        )
        == "idle"
    )


def test_same_id_replacement_during_ingest_fences_the_turn_write(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, original = _setup(tmp_db)
    ingest = store.ingest

    def replace_after_translation(*args: Any, **kwargs: Any) -> int:
        count = ingest(*args, **kwargs)
        tmp_db.execute_write(
            "UPDATE live_sessions SET registered_at=registered_at+1, "
            "turn_state='running', last_activity_at=200 WHERE session_id=?",
            (SID,),
        )
        return count

    monkeypatch.setattr(store, "ingest", replace_after_translation)
    response = client.post(
        f"{ROOT}/events",
        json={
            "producer": original,
            "events": [_event("assistant.turn_end", "late-flight", 300)],
        },
    )
    assert response.status_code == 409
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        "running",
        200,
        None,
    )


def test_backfill_folds_replay_before_held_live_uncertainty(tmp_db: Database) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    held = client.post(
        f"{ROOT}/events",
        json={
            "producer": producer,
            "events": [
                _event("assistant.message", "live-untimed", data={"content": "held"}),
                _event("assistant.idle", "live-older", 190),
            ],
        },
    )
    assert held.json()["ingested"] == 0 and store.get(SID) is None
    response = client.post(
        f"{ROOT}/events?replay=true",
        json={
            "producer": producer,
            "events": [
                _event("assistant.message", "old", 180, data={"content": "replayed"}),
                _event("assistant.turn_end", "ended", 200),
            ],
        },
    )
    assert response.json()["replay_accepted"] is True
    log = store.get(SID)
    assert log is not None
    texts = [event.data["text"] for event in log.snapshot_history()[1] if "text" in event.data]
    assert texts == ["replayed", "held"]
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        None,
        200,
        200,
    )


def test_a_held_overlap_does_not_reopen_a_turn_ended_by_replay(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    start = _event("assistant.turn_start", "overlapping-start", 200)
    assert client.post(
        f"{ROOT}/events", json={"producer": producer, "events": [start]}
    ).json()["ingested"] == 0
    replay = client.post(
        f"{ROOT}/events?replay=true",
        json={
            "producer": producer,
            "events": [start, _event("assistant.turn_end", "ended-at-same-stamp", 200)],
        },
    )
    assert replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_turn_completed_at"]) == ("idle", 200)


def test_replacement_does_not_inherit_a_predecessors_held_events(tmp_db: Database) -> None:
    client, store, original = _setup(tmp_db, backfill=True)
    assert (
        client.post(
            f"{ROOT}/events",
            json={
                "producer": original,
                "events": [_event("assistant.turn_end", "held-old", 900)],
            },
        ).json()["ingested"]
        == 0
    )
    replacement = {"pid": 123, "process_started_at": original["process_started_at"] + 1}
    # The replacement is registered in this daemon generation, not its predecessor's.
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.started_at = time.time()
    assert client.post("/api/v1/live-sessions", json={"session_id": SID, **replacement}).is_success
    assert (
        client.post(
            f"{ROOT}/events?replay=true",
            json={
                "producer": original,
                "events": [_event("assistant.turn_end", "replay-old", 800)],
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"{ROOT}/events",
            json={
                "producer": replacement,
                "events": [
                    _event("assistant.message", "new-turn", 100, data={"content": "successor"})
                ],
            },
        ).json()["ingested"]
        > 0
    )
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        "running",
        100,
        None,
    )
    log = store.get(SID)
    assert log is not None
    assert [event.data.get("text") for event in log.snapshot_history()[1]] == ["successor"]
