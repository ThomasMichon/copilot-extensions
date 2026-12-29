"""Real Bridge reads distinguish process presence from exact turn evidence."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import psutil
import pytest

from agent_bridge import bridge_turn_observation as turns
from agent_bridge.bridge_inventory import project_bridges
from agent_bridge.bridge_merge import merge_rows
from agent_bridge.db import Database
from agent_bridge.live_representation import LiveEventStore
from agent_bridge import mux_question_backend
from agent_bridge.routes import live_sessions
from test_bridge_inventory import sources, workspace


def test_live_reads_preserve_legacy_fields_and_count_only_undelivered_input(tmp_db: Database) -> None:
    app = FastAPI()
    app.include_router(live_sessions.router)
    app.state.db = tmp_db
    store = app.state.live_event_store = LiveEventStore()
    now = time.time() - 10
    for sid in ("native-a", "native-b"):
        tmp_db.register_live_session(
            sid, machine="host-a", cwd="/test", worktree_id=None, repo=None,
            branch=None, pid=None, role=None, now=now,
        )
    tmp_db.update_live_turn_state("native-a", turn_state="running", last_activity_at=now + 1)
    store.ingest("native-a", [
        {"id": "p", "type": "elicitation.requested", "data": {"requestId": "form"}, "timestamp": now + 2},
        {"id": "sub", "type": "session.error", "agentId": "child", "timestamp": now + 3},
    ])
    tmp_db.enqueue_live_message("native-a", "sender", "queued", now + 2)
    accepted = tmp_db.enqueue_live_message("native-a", "sender", "accepted", now + 2)
    tmp_db.execute_write("UPDATE live_messages SET delivered_at=? WHERE id=?", (now + 3, accepted))
    tmp_db.enqueue_live_message("native-a", "sender", "", now + 2, kind="control:replay-history")
    accepted_b = tmp_db.enqueue_live_message("native-b", "sender", "only accepted", now + 2)
    tmp_db.execute_write("UPDATE live_messages SET delivered_at=? WHERE id=?", (now + 3, accepted_b))
    tmp_db.mark_live_message_acceptance_busy("native-b", [accepted_b], now + 3)
    with TestClient(app) as client:
        listed = client.get("/api/v1/live-sessions").json()["live_sessions"]
        a, b = sorted(listed, key=lambda row: row["session_id"])
        one = client.get("/api/v1/live-sessions/native-a").json()
    assert a["turn_state"] == "running" and a["last_activity_at"] == now + 1
    assert a["turn_observation"] == one["turn_observation"]
    assert a["turn_observation"]["turn_state"] == "input_required"
    assert a["turn_observation"]["last_activity_at"].endswith("Z")
    assert a["turn_observation"]["undelivered_inbox_depth"] == 1
    assert b["turn_state"] == "running"
    assert b["turn_observation"]["turn_state"] is None
    assert b["turn_observation"]["last_activity_at"] is None
    assert b["turn_observation"]["undelivered_inbox_depth"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("fresh", [False, True])
async def test_mux_fallback_needs_the_exact_current_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool, fresh: bool,
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    target = tmp_path / "session-state" / "native-a"
    target.mkdir(parents=True)
    (target / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in [
            {"type": "session.error", "timestamp": 10},
            {"type": "assistant.turn_start", "timestamp": 51},
            {"type": "session.autopilot_stopped", "timestamp": 52},
            {"type": "assistant.turn_end", "timestamp": 53},
        ]) + "\n", encoding="utf-8",
    )
    monkeypatch.setattr(psutil, "Process", lambda _: SimpleNamespace(create_time=lambda: 50))
    seen = []

    class Mux:
        def __init__(self, *, deadline: float) -> None:
            assert deadline > time.monotonic()

        def binding(self, sid: str, row: dict[str, Any]) -> dict[str, object]:
            assert row["worktree_id"] == "workspace-a"
            seen.append(sid)
            return {"copilot_pid": 5, "pane_id": "%2" if changed and len(seen) == 2 else "%1"}

    monkeypatch.setattr(mux_question_backend, "LocalMux", Mux)
    w = workspace()
    w["worktree"]["live_session_ids"] = ["native-a"]
    w["worktree"]["session_lock_live"] = True
    w["worktree"]["last_session_id"] = "native-a"
    if not fresh:
        w["observation"] = {"completeness": "incomplete", "freshness": "stale"}
        w["worktree"]["session_bound_live"] = None
    (row,) = project_bridges([w], sources())["bridges"]
    assert row["turn_state"] is None
    await turns.observe_mux_turns([row], "host-a")
    assert seen == (["native-a", "native-a"] if fresh else [])
    assert row["undelivered_inbox_depth"] is None
    assert row["turn_state"] == ("autopilot_stopped" if fresh and not changed else None)
    assert row["turn_state_source"] == ("mux" if fresh and not changed else None)


def test_fleet_uses_compatible_exact_evidence_and_drops_it_when_identity_conflicts() -> None:
    base = {"handle": "a", "session_id": "native-a", "live": True, "route": {"host": "a"}}
    current = {
        **base, "route": {"host": "b"}, "turn_state": "idle", "turn_state_source": "mux",
        "last_activity_at": "2026-01-01T00:00:00Z", "undelivered_inbox_depth": None,
    }
    merged, conflict = merge_rows([base, current])
    assert not conflict and merged["turn_state"] == "idle" and merged["undelivered_inbox_depth"] is None
    ambiguous, conflict = merge_rows([base, {**current, "session_id": "native-b"}])
    assert conflict and ambiguous["turn_state"] is None and ambiguous["last_activity_at"] is None


def test_unavailable_inbox_evidence_cannot_turn_legacy_running_into_busy() -> None:
    row = {"status": "live", "turn_state": "running", "last_activity_at": 60}
    unqualified = turns.registered_turn(row)
    assert unqualified.turn_state is None and unqualified.last_activity_at is None
    assert turns.registered_turn(row, 0, acceptance_only=False).turn_state == "busy"


@pytest.mark.parametrize("prefix", [[], [{"type": "assistant.turn_end", "timestamp": 51}]])
@pytest.mark.parametrize("nested", [False, True])
def test_mux_recognizes_only_root_tool_start_after_idle_or_a_missing_prefix(
    tmp_path: Path, prefix: list[dict[str, Any]], nested: bool,
) -> None:
    path = tmp_path / "native-a"
    path.mkdir()
    event = {"type": "tool.execution_start", "timestamp": 52, "agentId": "child" if nested else None}
    (path / "events.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in [*prefix, event]), encoding="utf-8",
    )
    evidence = turns.read_mux_turn(tmp_path, "native-a", 50)
    assert evidence.turn_state == (None if nested else "busy")


def test_observed_input_survives_turn_end_until_its_own_completion_or_reset() -> None:
    born = datetime(2026, 1, 2, tzinfo=timezone.utc)
    pending = [
        {"type": "permission.requested", "timestamp": "2026-01-01T20:00:01-04:00",
         "data": {"requestId": "shared"}},
        {"type": "assistant.turn_end", "timestamp": "2026-01-02T00:00:02Z"},
        {"type": "elicitation.completed", "timestamp": "2026-01-02T00:00:03Z",
         "data": {"requestId": "shared"}},
    ]
    observed = turns._event_observation(pending, born)
    assert observed.turn_state == "input_required"
    assert observed.last_activity_at == "2026-01-02T00:00:02Z"
    done = {"type": "permission.completed", "timestamp": "2026-01-02T00:00:04Z",
            "data": {"requestId": "shared"}}
    assert turns._event_observation([*pending, done], born).turn_state == "busy"
    for event, expected in (("session.reset", None), ("session.idle", "idle")):
        boundary = {"type": event, "timestamp": "2026-01-02T00:00:04Z"}
        assert turns._event_observation([*pending, boundary], born).turn_state == expected
