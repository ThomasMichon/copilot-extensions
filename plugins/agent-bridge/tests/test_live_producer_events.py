"""The producer's SDK time and exact registration are both required for turn evidence."""

from __future__ import annotations

import asyncio
import time
from threading import Event
from typing import Any, TypedDict

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import live_backfill, live_producer_events
from agent_bridge.db import Database
from agent_bridge.live_backfill import HistoryBackfill
from agent_bridge.live_exact_end_state import active_live_subagents, register_live_session_fenced
from agent_bridge.live_representation import LiveEventStore
from agent_bridge.routes import live_sessions

SID = "producer"
ROOT = f"/api/v1/live-sessions/{SID}"
_CLI_REGISTRATION = {"machine": "fixture", "cwd": "/fixture", "worktree_id": "fixture-wt"}


class _Producer(TypedDict):
    pid: int
    process_started_at: float


def _setup(
    db: Database,
    *,
    backfill: bool = False,
    cli: bool = False,
) -> tuple[TestClient, LiveEventStore, _Producer]:
    app = FastAPI()
    app.include_router(live_sessions.router)
    app.state.db = db
    store = app.state.live_event_store = LiveEventStore()
    now = time.time()
    app.state.history_backfill = HistoryBackfill(started_at=now + 10 if backfill else 0)
    client = TestClient(app)
    producer = _Producer(pid=123, process_started_at=now - 10)
    identity = _CLI_REGISTRATION if cli else {}
    if cli:
        assert db.create_cli_mode_reservation(identity["worktree_id"], now=now)
    assert client.post(
        "/api/v1/live-sessions",
        json={"session_id": SID, **producer, **identity},
    ).is_success
    return client, store, producer


def _event(kind: str, key: str, timestamp: Any = None, **fields: Any) -> dict[str, Any]:
    return {"type": kind, "id": key, "timestamp": timestamp, **fields}


def _send(client: TestClient, sid: str, producer: _Producer, *events: dict[str, Any]) -> None:
    response = client.post(
        f"/api/v1/live-sessions/{sid}/events",
        json={
            "producer": producer,
            "events": events,
        },
    )
    assert response.is_success, response.text


def _rename(client: TestClient, db: Database, producer: _Producer) -> str:
    renamed = "renamed-producer"
    assert client.post(
        "/api/v1/live-sessions",
        json={"session_id": renamed, **producer, **_CLI_REGISTRATION},
    ).is_success
    assert db.resolve_live_session_id(SID) == renamed
    return renamed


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
            _event("assistant.idle", "idle", 130),
        )
        == "idle"
    )
    assert (
        send(
            _event("tool.execution_start", "untimed", data={"toolCallId": "not-proven"}),
            _event("assistant.idle", "idle-after-unproven", 140),
        )
        is None
    )


def test_untimed_tool_settlement_cannot_establish_idle(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    tool = {"toolCallId": "root", "toolName": "example"}
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_start", "start", 100, data=tool),
        _event("tool.execution_complete", "unknown-completion", data=tool),
        _event("assistant.turn_end", "turn-end", 110),
    )
    assert client.get(ROOT).json()["turn_state"] != "idle"
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_complete", "known-completion", 120, data=tool),
        _event("assistant.idle", "idle", 130),
    )
    assert client.get(ROOT).json()["turn_state"] == "idle"


def test_tool_tracking_overflow_cannot_establish_idle(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    starts = [
        _event(
            "tool.execution_start",
            f"start-{i}",
            100 + i,
            data={"toolCallId": f"tool-{i}", "toolName": "example"},
        )
        for i in range(129)
    ]
    _send(client, SID, producer, *starts)
    ended = [
        _event("tool.execution_complete", f"end-{i}", 300 + i, data={"toolCallId": f"tool-{i}"})
        for i in range(1, 129)
    ]
    _send(client, SID, producer, *ended, _event("assistant.idle", "idle", 500))
    assert client.get(ROOT).json()["turn_state"] is None


def test_same_process_rename_keeps_sdk_watermark_and_open_tool_evidence(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    tool = {"toolCallId": "root", "toolName": "example"}
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_start", "start", 190, data=tool),
        _event("assistant.turn_end", "turn-end", 200),
    )
    renamed = _rename(client, tmp_db, producer)
    _send(client, renamed, producer, _event("assistant.idle", "too-old", 150))
    row = client.get(f"/api/v1/live-sessions/{renamed}").json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 200)
    _send(client, renamed, producer, _event("assistant.turn_end", "next-end", 210))
    assert client.get(f"/api/v1/live-sessions/{renamed}").json()["turn_state"] == "running"


def test_a_metadata_fold_preserves_the_newer_successor_watermark_and_both_tool_histories(
    tmp_db: Database,
) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    assert tmp_db.resolve_live_session_id(SID) == SID
    tool_a = {"toolCallId": "from-predecessor", "toolName": "example"}
    tool_b = {"toolCallId": "from-successor", "toolName": "example"}
    _send(client, SID, producer, _event("tool.execution_start", "start-a", 100, data=tool_a))
    _send(
        client, successor, producer,
        _event("tool.execution_start", "start-b", 200, data=tool_b),
        _event("assistant.turn_end", "newer-end", 300),
    )
    assert _rename(client, tmp_db, producer) == successor
    _send(client, successor, producer, _event("assistant.idle", "late-idle", 250))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 300)
    _send(client, successor, producer, _event("tool.execution_complete", "end-a", 275, data=tool_a))
    assert client.get(target).json()["turn_state"] == "running"
    _send(client, successor, producer, _event("tool.execution_complete", "end-b", 285, data=tool_b))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("idle", 300)


def test_a_fold_cannot_restore_idle_over_untimed_predecessor_activity(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    _send(client, SID, producer, _event("assistant.turn_start", "prior", 100))
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    _send(client, SID, producer, _event("assistant.message", "untimed", data={"content": "unknown"}))
    assert _rename(client, tmp_db, producer) == successor
    assert client.get(target).json()["turn_state"] is None
    _send(client, successor, producer, _event("assistant.idle", "later-canonical-idle", 220))
    assert client.get(target).json()["turn_state"] == "idle"


@pytest.mark.parametrize("with_cached_projection", [True, False])
def test_a_delayed_alias_start_prevents_canonical_idle_without_advancing_the_clock(
    tmp_db: Database, with_cached_projection: bool,
) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    if with_cached_projection:
        _send(client, SID, producer, _event("assistant.idle", "established-idle", 150))
    successor = _rename(client, tmp_db, producer)
    target = f"/api/v1/live-sessions/{successor}"
    _send(client, SID, producer, _event(
        "tool.execution_start", "alias-start", 170, data={"toolCallId": "root"},
    ))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == (
        None, 150 if with_cached_projection else None,
    )
    _send(client, successor, producer, _event("assistant.idle", "canonical-idle", 200))
    assert client.get(target).json()["turn_state"] == "running"


def test_a_cold_alias_census_remembers_a_completion_before_a_delayed_start(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = _rename(client, tmp_db, producer)
    target = f"/api/v1/live-sessions/{successor}"
    tool = {"toolCallId": "root"}
    _send(client, SID, producer, _event("tool.execution_complete", "alias-completion", 200, data=tool))
    _send(client, SID, producer, _event("tool.execution_start", "alias-start", 100, data=tool))
    assert client.get(target).json()["last_activity_at"] is None
    _send(client, successor, producer, _event("assistant.idle", "confirmed-idle", 250))
    assert client.get(target).json()["turn_state"] == "idle"


def test_a_metadata_fold_releases_exact_held_batches_from_both_ids(tmp_db: Database) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    assert tmp_db.resolve_live_session_id(SID) == SID
    tool_a = {"toolCallId": "held-predecessor", "toolName": "example"}
    tool_b = {"toolCallId": "held-successor", "toolName": "example"}
    _send(client, SID, producer, _event("tool.execution_start", "held-a", 100, data=tool_a))
    _send(client, successor, producer, _event("tool.execution_start", "held-b", 110, data=tool_b))
    assert store.get(SID) is None and store.get(successor) is None
    assert _rename(client, tmp_db, producer) == successor
    replay = client.post(
        f"{target}/events?replay=true",
        json={
            "producer": producer, "replay_complete": True,
            "events": [_event("assistant.turn_end", "replay-end", 160)],
        },
    )
    assert replay.is_success and replay.json()["replay_accepted"] is True
    _send(client, successor, producer, _event("tool.execution_complete", "settle-a", 120, data=tool_a))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 160)
    _send(client, successor, producer, _event("tool.execution_complete", "settle-b", 130, data=tool_b))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("idle", 160)


@pytest.mark.parametrize("open_tool", [True, False])
def test_fold_does_not_publish_idle_before_exact_reconciliation(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, open_tool: bool,
) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    if open_tool:
        _send(client, SID, producer, _event(
            "tool.execution_start", "pending", 100, data={"toolCallId": "root"},
        ))
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    committed_states: list[str | None] = []

    def capture_commit(*args: Any, **kwargs: Any) -> str:
        status = register_live_session_fenced(*args, **kwargs)
        row = tmp_db.get_live_session_exact(successor)
        assert row is not None
        committed_states.append(row["turn_state"])
        return status

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", capture_commit)
    assert _rename(client, tmp_db, producer) == successor
    assert committed_states == [None]
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == (
        "running" if open_tool else "idle", 200,
    )


@pytest.mark.parametrize(
    ("completion", "held_tool", "expected"),
    [
        ("replay", True, "running"),
        ("expire", True, None),
        ("replay", False, "idle"),
        ("expire", False, None),
        ("replay-newer", False, None),
        ("replay-untimed", False, None),
    ],
)
def test_fold_resolves_carried_idle_only_after_held_activity_settles(
    tmp_db: Database, completion: str, held_tool: bool, expected: str | None,
) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.started_at = 0
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    start = (
        _event("tool.execution_start", "held-root", 100, data={"toolCallId": "root"})
        if held_tool else _event("assistant.message", "held-root", 100, data={"content": "prior"})
    )
    _send(client, SID, producer, start)
    assert store.get(SID) is None
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    assert client.get(target).json()["turn_state"] == "idle"
    assert _rename(client, tmp_db, producer) == successor
    assert client.get(target).json()["turn_state"] is None
    if completion.startswith("replay"):
        replay = []
        if completion != "replay":
            stamp = 300 if completion == "replay-newer" else None
            replay.append(_event("assistant.turn_start", "unconfirmed-next-turn", stamp))
        response = client.post(f"{target}/events?replay=true", json={
            "producer": producer, "replay_complete": True, "events": replay,
        })
        assert response.is_success and response.json()["replay_accepted"] is True
    else:
        app.state.history_backfill.release_expired(store, float("inf"))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == (expected, 200)


def test_a_same_process_legacy_rename_carries_idle_without_qualifying_sdk_time(
    tmp_db: Database,
) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    response = client.post(f"{ROOT}/events", json={
        "events": [_event("assistant.idle", "legacy-idle", 100)],
    })
    assert response.is_success
    old = client.get(ROOT).json()
    assert old["turn_state"] == "idle"
    successor = _rename(client, tmp_db, producer)
    target = f"/api/v1/live-sessions/{successor}"
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("idle", old["last_activity_at"])
    _send(client, successor, producer, _event("assistant.turn_start", "first-exact", 200))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 200)


def test_a_same_process_fold_without_an_evidence_owner_preserves_durable_idle(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    assert client.post(f"{ROOT}/events", json={
        "events": [_event("assistant.idle", "legacy-idle", 100)],
    }).is_success
    successor = "renamed-producer"
    assert tmp_db.register_live_session(
        successor, **producer, machine=_CLI_REGISTRATION["machine"], cwd=_CLI_REGISTRATION["cwd"],
        worktree_id=_CLI_REGISTRATION["worktree_id"], repo=None, branch=None, role=None, now=time.time(),
    ) == "live"
    folded = tmp_db.get_live_session(SID)
    assert folded is not None
    assert (folded["session_id"], folded["turn_state"]) == (successor, "idle")


def test_a_metadata_fold_does_not_adopt_replaced_successor_evidence(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    replaced = _Producer(pid=producer["pid"] + 1, process_started_at=producer["process_started_at"] - 5)
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **replaced}).is_success
    _send(
        client, successor, replaced,
        _event("tool.execution_start", "expired-tool", 900, data={
            "toolCallId": "old-process", "toolName": "example",
        }),
    )
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    assert tmp_db.resolve_live_session_id(SID) == SID
    assert _rename(client, tmp_db, producer) == successor
    _send(client, successor, producer, _event("assistant.idle", "real-idle", 200))
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("idle", 200)


def test_event_admission_cannot_discard_successor_evidence_between_commit_and_fold(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_producer_events, "_MAX_WATERMARKS", 1)
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    payload = {"session_id": successor, **producer}
    assert client.post("/api/v1/live-sessions", json=payload).is_success
    assert client.post(
        "/api/v1/live-sessions", json={"session_id": "observer", **producer},
    ).is_success
    _send(
        client, successor, producer,
        _event("tool.execution_start", "already-open", 300, data={"toolCallId": "root"}),
    )
    committed, release = Event(), Event()

    def pause_after_commit(*args: Any, **kwargs: Any) -> str:
        status = register_live_session_fenced(*args, **kwargs)
        committed.set()
        assert release.wait(5)
        return status

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", pause_after_commit)

    async def race() -> None:
        app = client.app
        assert isinstance(app, FastAPI)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            fold = asyncio.create_task(api.post("/api/v1/live-sessions", json={
                **payload, **_CLI_REGISTRATION,
            }))
            try:
                assert await asyncio.to_thread(committed.wait, 3)
                event = asyncio.create_task(api.post(f"{target}/events", json={
                    "producer": producer, "events": [_event("assistant.idle", "racing-idle", 250)],
                }))
                observer = await asyncio.wait_for(api.post("/api/v1/live-sessions/observer/events", json={
                    "producer": producer, "events": [_event("assistant.turn_start", "observer", 300)],
                }), timeout=1)
                assert observer.is_success and not event.done()
            finally:
                release.set()
            assert (await fold).is_success and (await event).is_success
            row = (await api.get(target)).json()
            assert (row["turn_state"], row["last_activity_at"]) == ("running", 300)

    asyncio.run(race())


def test_unrelated_ingest_continues_during_registration_preparation(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    preparing, release = Event(), Event()

    def pause_before_registration(*args: Any, **kwargs: Any) -> str:
        preparing.set()
        assert release.wait(5)
        return register_live_session_fenced(*args, **kwargs)

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", pause_before_registration)

    async def race() -> None:
        app = client.app
        assert isinstance(app, FastAPI)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            registration = asyncio.create_task(api.post("/api/v1/live-sessions", json={
                "session_id": "unrelated", **producer,
            }))
            try:
                assert await asyncio.to_thread(preparing.wait, 3)
                result = await asyncio.wait_for(api.post(f"{ROOT}/events", json={
                    "producer": producer, "events": [_event("assistant.turn_start", "independent", 200)],
                }), timeout=1)
                assert result.is_success
                assert (await api.get(ROOT)).json()["turn_state"] == "running"
            finally:
                release.set()
                assert (await registration).is_success

    asyncio.run(race())


def test_id_only_heartbeat_cannot_discard_the_successors_held_tool_during_fold(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    payload = {"session_id": successor, **producer}
    assert client.post("/api/v1/live-sessions", json=payload).is_success
    _send(client, successor, producer, _event(
        "tool.execution_start", "held-during-fold", 100, data={"toolCallId": "root"},
    ))
    assert store.get(successor) is None
    committed, release = Event(), Event()

    def pause_fold(*args: Any, **kwargs: Any) -> str:
        status = register_live_session_fenced(*args, **kwargs)
        if kwargs.get("worktree_id"):
            committed.set()
            assert release.wait(5)
        return status

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", pause_fold)

    async def race() -> None:
        app = client.app
        assert isinstance(app, FastAPI)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            fold = asyncio.create_task(api.post("/api/v1/live-sessions", json={**payload, **_CLI_REGISTRATION}))
            try:
                assert await asyncio.to_thread(committed.wait, 3)
                heartbeat = asyncio.create_task(api.post("/api/v1/live-sessions", json=payload))
                await asyncio.wait([heartbeat], timeout=0.15)
            finally:
                release.set()
            assert (await fold).is_success and (await heartbeat).is_success
            replay = await api.post(f"{target}/events?replay=true", json={
                "producer": producer, "replay_complete": True,
                "events": [_event("assistant.idle", "replay-idle", 200)],
            })
            assert replay.is_success and replay.json()["replay_accepted"] is True
            assert (await api.get(target)).json()["turn_state"] == "running"

    asyncio.run(race())


def test_fold_does_not_confirm_idle_after_skipping_predecessor_tool_history(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_producer_events, "_MAX_WATERMARKS", 1)
    client, _store, producer = _setup(tmp_db, cli=True)
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    _send(client, successor, producer, _event("assistant.idle", "tracked-idle", 200))
    assert client.get(target).json()["turn_state"] == "idle"
    _send(
        client, SID, producer,
        _event("tool.execution_start", "lost-tool", 100, data={"toolCallId": "root"}),
    )
    assert _rename(client, tmp_db, producer) == successor
    assert client.get(target).json()["turn_state"] is None
    _send(client, successor, producer, _event("assistant.idle", "still-incomplete", 250))
    assert client.get(target).json()["turn_state"] is None


def test_a_legacy_open_tool_prevents_the_first_qualified_idle(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    assert client.post(
        f"{ROOT}/events",
        json={
            "events": [
                _event(
                    "tool.execution_start",
                    "legacy-start",
                    data={
                        "toolCallId": "legacy-tool",
                        "toolName": "example",
                    },
                )
            ],
        },
    ).is_success
    _send(client, SID, producer, _event("assistant.turn_end", "pinned-end", 200))
    assert client.get(ROOT).json()["turn_state"] != "idle"


def test_a_replacement_does_not_inherit_a_predecessors_open_tool(tmp_db: Database) -> None:
    client, _store, original = _setup(tmp_db)
    _send(
        client,
        SID,
        original,
        _event(
            "tool.execution_start",
            "original",
            100,
            data={"toolCallId": "old", "toolName": "example"},
        ),
    )
    replacement = _Producer(
        pid=original["pid"] + 1, process_started_at=original["process_started_at"] + 1
    )
    assert client.post("/api/v1/live-sessions", json={"session_id": SID, **replacement}).is_success
    _send(client, SID, replacement, _event("assistant.idle", "new-idle", 200))
    assert client.get(ROOT).json()["turn_state"] == "idle"


def test_a_timestamped_tool_start_without_identity_cannot_establish_idle(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_start", "unidentified", 100, data={"toolName": "example"}),
        _event("assistant.idle", "idle", 200),
    )
    assert client.get(ROOT).json()["turn_state"] is None


def test_late_unresolved_tool_invalidates_current_idle_without_advancing_sdk_time(
    tmp_db: Database,
) -> None:
    client, _store, producer = _setup(tmp_db)
    _send(client, SID, producer, _event("assistant.idle", "idle-first", 130))
    _send(
        client,
        SID,
        producer,
        _event(
            "tool.execution_start",
            "late-start",
            100,
            data={"toolCallId": "late", "toolName": "example"},
        ),
    )
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 130)


def test_a_confirmed_rename_preserves_original_held_tools_after_replay(tmp_db: Database) -> None:
    client, store, producer = _setup(tmp_db, backfill=True, cli=True)
    _send(
        client,
        SID,
        producer,
        _event(
            "tool.execution_start",
            "held",
            100,
            data={"toolCallId": "held-tool", "toolName": "example"},
        ),
    )
    assert store.get(SID) is None
    renamed = _rename(client, tmp_db, producer)
    target = f"/api/v1/live-sessions/{renamed}"
    replay = client.post(
        f"{target}/events?replay=true",
        json={
            "producer": producer,
            "replay_complete": True,
            "events": [_event("assistant.message", "replayed", 90)],
        },
    )
    assert replay.json()["replay_accepted"] is True
    _send(client, renamed, producer, _event("assistant.idle", "idle", 130))
    assert client.get(target).json()["turn_state"] == "running"


def test_late_tool_start_is_not_discarded_by_the_turn_watermark(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    _send(client, SID, producer, _event("assistant.message", "current", 125))
    _send(
        client,
        SID,
        producer,
        _event(
            "tool.execution_start",
            "late-start",
            100,
            data={"toolCallId": "delayed", "toolName": "example"},
        ),
    )
    assert client.get(ROOT).json()["last_activity_at"] == 125
    _send(client, SID, producer, _event("assistant.turn_end", "pinned-end", 130))
    assert client.get(ROOT).json()["turn_state"] != "idle"


def test_completion_received_first_does_not_reopen_the_tool(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    tool = {"toolCallId": "root", "toolName": "example"}
    _send(
        client, SID, producer, _event("tool.execution_complete", "finished-first", 110, data=tool)
    )
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_start", "start-delayed", 100, data=tool),
        _event("assistant.idle", "idle", 120),
    )
    assert client.get(ROOT).json()["turn_state"] == "idle"
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_complete", "equal-time-finish", 125, data=tool),
        _event("assistant.idle", "equal-time-idle", 125),
        _event("tool.execution_start", "equal-time-delayed-start", 125, data=tool),
    )
    assert client.get(ROOT).json()["turn_state"] == "idle"
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_start", "actual-new-start", 130, data=tool),
        _event("assistant.turn_end", "segment-ended", 140),
    )
    assert client.get(ROOT).json()["turn_state"] == "running"


@pytest.mark.parametrize(
    ("latest", "stamp", "expected"),
    [
        ("assistant.idle", 130, "idle"),
        ("assistant.turn_start", 130, "running"),
        ("assistant.turn_start", None, None),
    ],
)
def test_a_late_completion_only_reconciles_the_latest_qualified_idle(
    tmp_db: Database,
    latest: str,
    stamp: int | None,
    expected: str | None,
) -> None:
    client, _store, producer = _setup(tmp_db)
    tool = {"toolCallId": "root", "toolName": "example"}
    _send(client, SID, producer, _event("tool.execution_start", "start", 100, data=tool))
    if stamp is None:
        _send(client, SID, producer, _event("assistant.message", "preceding-known", 130))
    _send(client, SID, producer, _event(latest, "known-signal", stamp))
    assert client.get(ROOT).json()["turn_state"] == ("running" if stamp is not None else None)
    _send(
        client, SID, producer, _event("tool.execution_complete", "older-completion", 95, data=tool)
    )
    assert client.get(ROOT).json()["turn_state"] == ("running" if stamp is not None else None)
    _send(
        client, SID, producer, _event("tool.execution_complete", "late-completion", 120, data=tool)
    )
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == (expected, 130)


def test_exact_live_event_renews_only_the_lease(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db)
    previous = time.time() - 300
    tmp_db.execute_write(
        "UPDATE live_sessions SET updated_at=? WHERE session_id=?", (previous, SID)
    )
    _send(client, SID, producer, _event("assistant.turn_start", "live", 100))
    row = client.get(ROOT).json()
    assert row["updated_at"] > previous
    assert row["last_activity_at"] == 100


def test_exact_alias_completion_settles_tool_without_advancing_turn(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    tool = {"toolCallId": "root", "toolName": "example"}
    _send(client, SID, producer, _event("tool.execution_start", "start", 100, data=tool))
    renamed = _rename(client, tmp_db, producer)
    dest = f"/api/v1/live-sessions/{renamed}"
    _send(
        client,
        SID,
        producer,
        _event("tool.execution_complete", "alias-completion", 150, data=tool),
        _event("assistant.turn_end", "alias-end", 900),
    )
    assert client.get(dest).json()["last_activity_at"] == 100
    _send(client, renamed, producer, _event("assistant.idle", "new-idle", 200))
    row = client.get(dest).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("idle", 200)


def test_capacity_pressure_does_not_forget_a_live_pins_open_tool(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_producer_events, "_MAX_WATERMARKS", 2)
    client, _store, producer = _setup(tmp_db)
    _send(
        client,
        SID,
        producer,
        _event(
            "tool.execution_start", "kept", 100, data={"toolCallId": "root", "toolName": "example"}
        ),
    )
    for sid in ("other-a", "other-b"):
        assert client.post(
            "/api/v1/live-sessions", json={"session_id": sid, **producer}
        ).is_success
        tmp_db.update_live_turn_state(sid, turn_state="idle", last_activity_at=90)
        _send(
            client,
            sid,
            producer,
            _event("tool.execution_start", f"{sid}-start", 101, data={"toolCallId": "child"}),
        )
    assert client.get("/api/v1/live-sessions/other-a").json()["turn_state"] == "running"
    assert client.get("/api/v1/live-sessions/other-b").json()["turn_state"] is None
    _send(client, SID, producer, _event("assistant.idle", "cannot-settle-open-tool", 110))
    assert client.get(ROOT).json()["turn_state"] == "running"
    tmp_db.execute_write("DELETE FROM live_sessions WHERE session_id=?", ("other-a",))
    _send(client, "other-b", producer, _event("assistant.idle", "incomplete-census", 120))
    assert client.get("/api/v1/live-sessions/other-b").json()["turn_state"] is None


@pytest.mark.parametrize("terminal", ["expired", "taken-over", "wedged"])
def test_a_terminal_producer_slot_is_reusable_but_a_wedged_producer_is_retained(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, terminal: str,
) -> None:
    monkeypatch.setattr(live_producer_events, "_MAX_WATERMARKS", 1)
    client, _store, producer = _setup(tmp_db)
    _send(client, SID, producer, _event(
        "tool.execution_start", "pending-before-retirement", 100, data={"toolCallId": "root"},
    ))
    tmp_db.execute_write("UPDATE live_sessions SET status=? WHERE session_id=?", (terminal, SID))
    other = "new-producer"
    target = f"/api/v1/live-sessions/{other}"
    assert client.post("/api/v1/live-sessions", json={"session_id": other, **producer}).is_success
    _send(client, other, producer, _event("assistant.idle", "new-idle", 200))
    assert client.get(target).json()["turn_state"] == (None if terminal == "wedged" else "idle")
    if terminal == "expired":
        assert client.post("/api/v1/live-sessions", json={"session_id": SID, **producer}).is_success
        assert client.get(ROOT).json()["turn_state"] is None
        _send(client, SID, producer, _event("assistant.idle", "returned-idle", 210))
        assert client.get(ROOT).json()["turn_state"] is None


def test_same_process_alias_can_finish_transferred_subagent(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True)
    _send(
        client,
        SID,
        producer,
        _event("subagent.started", "sub-start", 100, agentId="fixture-subagent"),
    )
    renamed = _rename(client, tmp_db, producer)
    assert active_live_subagents(renamed) == ["fixture-subagent"]
    _send(
        client,
        SID,
        producer,
        _event("subagent.completed", "sub-end", 110, agentId="fixture-subagent"),
    )
    assert active_live_subagents(renamed) == []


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


@pytest.mark.parametrize(
    ("ingress", "kind"),
    [(ingress, kind) for ingress in ("predecessor", "successor")
     for kind in ("tool", "message", "subagent", "held-subagent", "before-admission")]
    + [("alias", "held-subagent"), ("predecessor", "seen-before-admission")],
)
def test_confirmed_rename_during_ingest_transfers_accepted_tool_evidence(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, ingress: str, kind: str,
) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=kind == "held-subagent")
    previous = _rename(client, tmp_db, producer) if ingress == "alias" else SID
    successor = "final-producer" if ingress == "alias" else "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    payload = {"session_id": successor, **producer}
    assert client.post("/api/v1/live-sessions", json=payload).is_success
    child = f"child-{kind}-{ingress}"
    if kind in {"subagent", "held-subagent"}:
        _send(client, previous, producer, _event("subagent.started", f"{child}-start", 150, agentId=child))
        assert active_live_subagents(previous) == [child]
    duplicate = _event("assistant.turn_start", "seen-start", 100)
    if kind == "seen-before-admission":
        _send(client, previous, producer, duplicate)
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    preparing, write_fold, committed = Event(), Event(), Event()
    original = store.ingest

    def pause_before_fold(*args: Any, **kwargs: Any) -> str:
        preparing.set()
        assert write_fold.wait(5)
        result = register_live_session_fenced(*args, **kwargs)
        committed.set()
        return result

    def race_after_translation(*args: Any, **kwargs: Any) -> int:
        count = original(*args, **kwargs)
        write_fold.set()
        assert committed.wait(5)
        return count

    original_backfill = live_backfill.ingest

    def race_before_admission(*args: Any, **kwargs: Any) -> tuple[int, bool | None]:
        write_fold.set()
        assert committed.wait(5)
        return original_backfill(*args, **kwargs)

    def race_after_hold(*args: Any, **kwargs: Any) -> tuple[int, bool | None]:
        result = original_backfill(*args, **kwargs)
        assert result == (0, None)
        write_fold.set()
        assert committed.wait(5)
        return result

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", pause_before_fold)
    if kind in {"before-admission", "seen-before-admission"}:
        monkeypatch.setattr(live_backfill, "ingest", race_before_admission)
    elif kind == "held-subagent":
        monkeypatch.setattr(live_backfill, "ingest", race_after_hold)
    else:
        monkeypatch.setattr(store, "ingest", race_after_translation)

    async def race() -> None:
        app = client.app
        assert isinstance(app, FastAPI)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            fold = asyncio.create_task(api.post("/api/v1/live-sessions", json={**payload, **_CLI_REGISTRATION}))
            assert await asyncio.to_thread(preparing.wait, 3)
            source = target if ingress == "successor" else ROOT
            event = (
                _event("subagent.completed", f"{child}-stop", 180, agentId=child)
                if kind in {"subagent", "held-subagent"}
                else _event("assistant.message", "racing-message", 300, data={"content": "working"})
                if kind == "message"
                else duplicate if kind == "seen-before-admission"
                else _event("tool.execution_start", "racing-tool", 180, data={"toolCallId": "root"})
            )
            landed = await api.post(f"{source}/events", json={
                "producer": producer, "events": [event],
            })
            assert (await fold).is_success
            if kind == "seen-before-admission":
                assert landed.status_code == 409
                assert (await api.get(target)).json()["turn_state"] == "idle"
                return
            if kind == "before-admission":
                assert landed.status_code == 409
                assert (await api.get(target)).json()["turn_state"] is None
                idle = await api.post(f"{target}/events", json={
                    "producer": producer, "events": [_event("assistant.idle", "unqualified-idle", 250)],
                })
                assert idle.is_success and (await api.get(target)).json()["turn_state"] is None
                return
            assert landed.is_success and landed.json()["session_id"] == successor
            if kind in {"subagent", "held-subagent"}:
                assert active_live_subagents(successor) == []
                return
            assert (await api.get(target)).json()["turn_state"] != "idle"
            idle = await api.post(f"{target}/events", json={
                "producer": producer, "events": [_event("assistant.idle", "canonical-idle", 250)],
            })
            row = (await api.get(target)).json()
            assert idle.is_success and (row["turn_state"], row["last_activity_at"]) == (
                "running", 300 if kind == "message" else 250,
            )

    asyncio.run(race())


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
            "replay_complete": True,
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
    assert (
        client.post(f"{ROOT}/events", json={"producer": producer, "events": [start]}).json()[
            "ingested"
        ]
        == 0
    )
    replay = client.post(
        f"{ROOT}/events?replay=true",
        json={
            "producer": producer,
            "replay_complete": True,
            "events": [start, _event("assistant.turn_end", "ended-at-same-stamp", 200)],
        },
    )
    assert replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_turn_completed_at"]) == ("idle", 200)


def test_held_live_activity_invalidates_old_idle_and_survives_exact_replay_overlap(
    tmp_db: Database,
) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    start = _event("assistant.message", "live-start", 200, data={"content": "exact-live-overlap"})
    held = client.post(f"{ROOT}/events", json={"producer": producer, "events": [start]})
    assert held.is_success and held.json()["ingested"] == 0 and store.get(SID) is None
    assert client.get(ROOT).json()["turn_state"] != "idle"
    replay = client.post(
        f"{ROOT}/events?replay=true", json={"producer": producer, "replay_complete": True, "events": [start]},
    )
    assert replay.is_success and replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == ("running", 200)
    log = store.get(SID)
    assert log is not None
    assert [e.data["text"] for e in log.snapshot_history()[1] if "text" in e.data] == ["exact-live-overlap"]


@pytest.mark.parametrize("complete", [False, None])
@pytest.mark.parametrize("previously_idle", [True, False])
@pytest.mark.parametrize("with_end", [True, False])
def test_incomplete_replay_cannot_assert_idle_with_an_unseen_open_tool(
    tmp_db: Database, complete: bool | None, previously_idle: bool, with_end: bool,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    if previously_idle:
        tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    _send(client, SID, producer, _event("assistant.idle", "held-idle", 200))
    request: dict[str, Any] = {
        "producer": producer,
        "events": [_event("assistant.turn_end", "replay-end", 150)] if with_end else [],
    }
    if complete is not None:
        request["replay_complete"] = complete
    response = client.post(f"{ROOT}/events?replay=true", json=request)
    assert response.is_success and response.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        None, 200, 150 if with_end else None,
    )
    _send(client, SID, producer, _event("assistant.idle", "later-idle", 210))
    assert client.get(ROOT).json()["turn_state"] is None


@pytest.mark.parametrize("held_before_timeout", [True, False])
def test_expired_replay_cannot_assert_idle_without_a_tool_census(
    tmp_db: Database, held_before_timeout: bool,
) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    idle = _event("assistant.idle", "asserted-idle", 200)
    if held_before_timeout:
        _send(client, SID, producer, idle)
        assert store.get(SID) is None
    app.state.history_backfill.release_expired(store, float("inf"))
    if not held_before_timeout:
        _send(client, SID, producer, idle)
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == (None, 200)
    _send(client, SID, producer, _event("assistant.idle", "later-idle", 210))
    assert client.get(ROOT).json()["turn_state"] is None


def test_a_fold_retains_a_predecessors_timed_out_history_without_held_events(tmp_db: Database) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.release_expired(store, float("inf"))
    app.state.history_backfill.started_at = 0
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    assert client.get(target).json()["turn_state"] == "idle"
    assert _rename(client, tmp_db, producer) == successor
    assert client.get(target).json()["turn_state"] is None
    _send(client, successor, producer, _event("assistant.idle", "still-incomplete", 210))
    assert client.get(target).json()["turn_state"] is None


def test_expired_history_does_not_follow_a_reused_registration_id(tmp_db: Database) -> None:
    client, store, original = _setup(tmp_db, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.release_expired(store, float("inf"))
    app.state.history_backfill.started_at = 0
    replacement = _Producer(pid=original["pid"] + 1, process_started_at=original["process_started_at"] + 1)
    assert client.post("/api/v1/live-sessions", json={"session_id": SID, **replacement}).is_success
    _send(client, SID, replacement, _event("assistant.idle", "replacement-idle", 200))
    assert client.get(ROOT).json()["turn_state"] == "idle"


@pytest.mark.parametrize("held", [False, True])
def test_a_qualified_live_history_gap_disqualifies_idle_even_without_events(
    tmp_db: Database, held: bool,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=held)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    gap = client.post(f"{ROOT}/events", json={
        "producer": producer, "events": [], "history_gap": True,
    })
    assert gap.is_success and gap.json()["ingested"] == 0
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == (None, 100)
    _send(client, SID, producer, _event("assistant.idle", "later-idle", 200))
    if held:
        replay = client.post(f"{ROOT}/events?replay=true", json={
            "producer": producer, "replay_complete": True, "events": [],
        })
        assert replay.is_success
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == (None, 200)


@pytest.mark.parametrize("replayed_start", [True, False])
def test_a_reconstructed_open_tool_invalidates_unanchored_retained_idle(
    tmp_db: Database, replayed_start: bool,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    tool = {"toolCallId": "old-tool"}
    start = _event("tool.execution_start", "tool-start", 150, data=tool)
    histories = [start] if replayed_start else []
    histories.append(_event("assistant.turn_end", "turn-end", 200))
    response = client.post(f"{ROOT}/events?replay=true", json={
        "producer": producer, "replay_complete": True, "events": histories,
    })
    assert response.is_success and response.json()["replay_accepted"] is True
    if not replayed_start:
        assert client.get(ROOT).json()["turn_state"] == "idle"
        _send(client, SID, producer, start)
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (None, 100, 200)
    _send(client, SID, producer, _event("tool.execution_complete", "tool-stop", 210, data=tool))
    _send(client, SID, producer, _event("assistant.idle", "confirmed-idle", 220))
    assert client.get(ROOT).json()["turn_state"] == "idle"


def test_replay_disproves_a_carried_idle_even_without_held_batches(tmp_db: Database) -> None:
    client, _store, producer = _setup(tmp_db, cli=True, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.started_at = 0
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    assert client.post("/api/v1/live-sessions", json={"session_id": successor, **producer}).is_success
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    assert _rename(client, tmp_db, producer) == successor
    assert client.get(target).json()["turn_state"] == "idle"
    response = client.post(f"{target}/events?replay=true", json={
        "producer": producer, "replay_complete": True,
        "events": [_event("tool.execution_start", "history-tool", 220, data={"toolCallId": "root"})],
    })
    assert response.is_success and response.json()["replay_accepted"] is True
    row = client.get(target).json()
    assert (row["turn_state"], row["last_activity_at"]) == (None, 200)


def test_a_fold_during_replay_preserves_the_held_tool_or_its_uncertainty(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    _send(client, SID, producer, _event(
        "tool.execution_start", "held-at-restart", 150, data={"toolCallId": "root"},
    ))
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.started_at = 0
    successor = "renamed-producer"
    target = f"/api/v1/live-sessions/{successor}"
    payload = {"session_id": successor, **producer}
    assert client.post("/api/v1/live-sessions", json=payload).is_success
    _send(client, successor, producer, _event("assistant.idle", "separate-idle", 200))
    preparing, write_fold, committed = Event(), Event(), Event()
    translate = store.ingest

    def pause_fold(*args: Any, **kwargs: Any) -> str:
        preparing.set()
        assert write_fold.wait(5)
        result = register_live_session_fenced(*args, **kwargs)
        committed.set()
        return result

    def commit_during_replay(*args: Any, **kwargs: Any) -> int:
        count = translate(*args, **kwargs)
        write_fold.set()
        assert committed.wait(5)
        return count

    monkeypatch.setattr(live_sessions, "register_live_session_fenced", pause_fold)
    monkeypatch.setattr(store, "ingest", commit_during_replay)

    async def race() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            fold = asyncio.create_task(api.post("/api/v1/live-sessions", json={**payload, **_CLI_REGISTRATION}))
            assert await asyncio.to_thread(preparing.wait, 3)
            replay = await api.post(f"{ROOT}/events?replay=true", json={
                "producer": producer, "replay_complete": True,
                "events": [_event("assistant.turn_end", "older-end", 180)],
            })
            assert (await fold).is_success and replay.status_code == 409
            assert (await api.get(target)).json()["turn_state"] != "idle"
            idle = await api.post(f"{target}/events", json={
                "producer": producer, "events": [_event("assistant.idle", "next-idle", 250)],
            })
            assert idle.is_success and (await api.get(target)).json()["turn_state"] != "idle"

    asyncio.run(race())


@pytest.mark.parametrize("lost_custody", ["taken-over", "replacement"])
def test_expiry_does_not_reschedule_a_batch_without_exact_fold_custody(
    tmp_db: Database, lost_custody: str,
) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    _send(client, SID, producer, _event("assistant.message", "held", 100, data={"content": "old"}))
    assert store.get(SID) is None
    if lost_custody == "taken-over":
        tmp_db.execute_write("UPDATE live_sessions SET status='taken-over' WHERE session_id=?", (SID,))
    else:
        tmp_db.execute_write("UPDATE live_sessions SET registered_at=registered_at+1 WHERE session_id=?", (SID,))
    app = client.app
    assert isinstance(app, FastAPI)
    bf = app.state.history_backfill
    bf.release_expired(store, float("inf"))
    settled = bf.snapshot_prune_candidates()
    bf.release_expired(store, float("inf"))
    assert bf.snapshot_prune_candidates() == settled
    assert store.get(SID) is None


def test_a_revived_producer_does_not_keep_idle_after_interrupted_replay(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    heartbeat = {"session_id": SID, **producer, "qualified_events": True}
    assert client.post("/api/v1/live-sessions", json=heartbeat).is_success
    original = tmp_db.get_live_session_exact(SID)
    assert original is not None
    translate = store.ingest

    def wedge_after_translation(*args: Any, **kwargs: Any) -> int:
        count = translate(*args, **kwargs)
        tmp_db.execute_write("UPDATE live_sessions SET status='wedged' WHERE session_id=?", (SID,))
        return count

    monkeypatch.setattr(store, "ingest", wedge_after_translation)
    replay = client.post(f"{ROOT}/events?replay=true", json={
        "producer": producer, "replay_complete": True,
        "events": [_event("assistant.idle", "interrupted-idle", 200)],
    })
    assert replay.status_code == 409
    revived = client.post("/api/v1/live-sessions", json=heartbeat)
    assert revived.is_success
    row = revived.json()
    assert (row["turn_state"], row["last_activity_at"], row["registered_at"]) == (
        None, 100, original["registered_at"],
    )


@pytest.mark.parametrize("qualified", [True, False])
def test_expiry_with_no_held_events_withholds_only_qualified_idle(
    tmp_db: Database, qualified: bool,
) -> None:
    client, store, producer = _setup(tmp_db, backfill=True)
    app = client.app
    assert isinstance(app, FastAPI)
    tmp_db.update_live_turn_state(SID, turn_state="idle", last_activity_at=100)
    assert client.post("/api/v1/live-sessions", json={
        "session_id": SID, **producer, **({"qualified_events": True} if qualified else {}),
    }).is_success
    assert store.get(SID) is None
    app.state.history_backfill.release_expired(store, float("inf"))
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"]) == (None if qualified else "idle", 100)


def test_a_fold_with_missing_history_does_not_poison_an_unrelated_pin(tmp_db: Database) -> None:
    client, store, producer = _setup(tmp_db, cli=True, backfill=True)
    other = "independent-producer"
    target = f"/api/v1/live-sessions/{other}"
    assert client.post("/api/v1/live-sessions", json={"session_id": other, **producer}).is_success
    tmp_db.execute_write(
        "UPDATE live_sessions SET registered_at=(SELECT registered_at-1 FROM live_sessions WHERE session_id=?) "
        "WHERE session_id=?", (SID, other),
    )
    assert client.post("/api/v1/live-sessions", json={"session_id": other, **producer}).is_success
    completed = client.post(f"{target}/events?replay=true", json={
        "producer": producer, "replay_complete": True, "events": [],
    })
    assert completed.is_success and completed.json()["replay_accepted"] is True
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.history_backfill.release_expired(store, float("inf"))
    app.state.history_backfill.started_at = 0
    _rename(client, tmp_db, producer)
    _send(client, other, producer, _event("assistant.idle", "separate-idle", 200))
    assert client.get(target).json()["turn_state"] == "idle"


@pytest.mark.parametrize(
    ("held_kind", "replay_has_start", "expected_state"),
    [
        ("tool.execution_start", False, "running"),
        ("tool.execution_complete", True, "idle"),
    ],
)
def test_an_older_held_tool_event_corrects_the_replay_projection(
    tmp_db: Database, held_kind: str, replay_has_start: bool, expected_state: str,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    tool = {"toolCallId": "held-tool", "toolName": "example"}
    held = client.post(
        f"{ROOT}/events",
        json={"producer": producer, "events": [_event(held_kind, "held", 100, data=tool)]},
    )
    assert held.is_success and held.json()["ingested"] == 0
    replay_events = [_event("tool.execution_start", "replay-start", 90, data=tool)]
    if not replay_has_start:
        replay_events.clear()
    replay_events.append(_event("assistant.turn_end", "replay-end", 130))
    replay = client.post(
        f"{ROOT}/events?replay=true",
        json={"producer": producer, "replay_complete": True, "events": replay_events},
    )
    assert replay.is_success and replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        expected_state, 130, 130,
    )


@pytest.mark.parametrize("live_state", ["running", None])
def test_replay_does_not_replace_an_existing_live_projection(
    tmp_db: Database, live_state: str | None,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    tmp_db.execute_write(
        "UPDATE live_sessions SET turn_state=?, last_activity_at=200 WHERE session_id=?",
        (live_state, SID),
    )
    replay = client.post(
        f"{ROOT}/events?replay=true",
        json={
            "producer": producer, "replay_complete": True,
            "events": [_event("assistant.turn_end", "prior-end", 130)],
        },
    )
    assert replay.is_success and replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_activity_at"], row["last_turn_completed_at"]) == (
        live_state, 200, 130,
    )


def test_untimed_replay_tail_preserves_completion_without_establishing_idle(
    tmp_db: Database,
) -> None:
    client, _store, producer = _setup(tmp_db, backfill=True)
    replay = client.post(
        f"{ROOT}/events?replay=true",
        json={
            "producer": producer,
            "replay_complete": True,
            "events": [
                _event("assistant.turn_end", "previous-turn", 100),
                _event("assistant.turn_start", "untimed-tail"),
            ],
        },
    )
    assert replay.json()["replay_accepted"] is True
    row = client.get(ROOT).json()
    assert (row["turn_state"], row["last_turn_completed_at"]) == (None, 100)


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
