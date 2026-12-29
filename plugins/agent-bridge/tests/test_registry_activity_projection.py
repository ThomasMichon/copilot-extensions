"""The inventory reads the existing registry, not process or event inference."""

from __future__ import annotations

import sqlite3
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agent_bridge.bridge_inventory import project_bridges
from agent_bridge.bridge_merge import merge_rows
from agent_bridge.db import Database
from agent_bridge.inventory_cli import _live_session_summary_line
from agent_bridge.routes import live_sessions
from test_bridge_inventory import registration, sources, workspace


def test_registry_fields_are_identical_in_live_and_fleet_projection(tmp_db: Database) -> None:
    now = time.time()
    workspace_row = workspace()
    for sid in ("native-a", "empty"):
        tmp_db.register_live_session(
            sid, machine="host-a", cwd="/work/host-a/workspace-a" if sid == "native-a" else "/other",
            worktree_id="workspace-a" if sid == "native-a" else None, repo="demo",
            branch=None, pid=None, role=None, now=now,
        )
    tmp_db.update_live_turn_state("native-a", turn_state="running", last_activity_at=now)
    tmp_db.enqueue_live_message("native-a", "peer", "waiting", now)
    accepted = tmp_db.enqueue_live_message("native-a", "peer", "accepted", now)
    tmp_db.execute_write("UPDATE live_messages SET delivered_at=? WHERE id=?", (now, accepted))
    tmp_db.enqueue_live_message("native-a", "peer", "", now, kind="control:replay-history")
    app = FastAPI()
    app.state.db = tmp_db
    app.include_router(live_sessions.router)
    with TestClient(app) as client:
        current = client.get("/api/v1/live-sessions/native-a").json()
        roster = {row["session_id"]: row for row in client.get("/api/v1/live-sessions").json()["live_sessions"]}
    expected = {
        "turn_state": "running", "turn_state_source": "registry", "last_activity_at": now,
        "liveness": "active", "registered_at": now, "updated_at": now, "undelivered_inbox_depth": 1,
    }
    assert {key: current[key] for key in expected} == expected
    assert {key: roster["native-a"][key] for key in expected} == expected
    assert roster["empty"]["turn_state"] is None and roster["empty"]["undelivered_inbox_depth"] == 0
    item = registration(workspace_row)
    item["registration"] = current
    (exact,) = project_bridges([workspace_row, item], sources())["bridges"]
    fleet, conflict = merge_rows([exact])
    assert not conflict
    assert {key: exact[key] for key in expected} == {key: fleet[key] for key in expected} == expected
    assert "turn=running" in _live_session_summary_line(current)


def test_unregistered_legacy_or_ambiguous_inventory_does_not_infer_a_turn() -> None:
    row = workspace()
    (live,) = project_bridges([row], sources())["bridges"]
    assert live["live"] is True and live["status"] == "running"
    assert live["turn_state"] is None and live["turn_state_source"] is None
    legacy_item = registration(row)
    (legacy,) = project_bridges([row, legacy_item], sources())["bridges"]
    assert legacy["turn_state"] is None and legacy["undelivered_inbox_depth"] is None
    assert "turn=unknown" in _live_session_summary_line(legacy_item["registration"])
    legacy_item["registration"].update(turn_state_source="registry", undelivered_inbox_depth=0)
    (exact,) = project_bridges([row, legacy_item], sources())["bridges"]
    merged, conflict = merge_rows([exact, {**exact, "session_id": "other"}])
    assert conflict and merged["turn_state"] is None and merged["undelivered_inbox_depth"] is None


@pytest.mark.parametrize("status", ["expired", "taken-over"])
def test_terminal_registry_rows_retain_history_without_qualifying_current_activity(
    tmp_db: Database, status: str,
) -> None:
    now = time.time()
    tmp_db.register_live_session(
        "terminal", machine="host-a", cwd="/test", worktree_id=None, repo=None,
        branch=None, pid=None, role=None, now=now,
    )
    tmp_db.update_live_turn_state("terminal", turn_state="running", last_activity_at=now)
    tmp_db.execute_write("UPDATE live_sessions SET status=? WHERE session_id='terminal'", (status,))
    app = FastAPI()
    app.state.db = tmp_db
    app.include_router(live_sessions.router)
    with TestClient(app) as client:
        exact = client.get("/api/v1/live-sessions/terminal").json()
        roster = client.get("/api/v1/live-sessions?include_dead=true").json()["live_sessions"]
        (listed,) = roster
    for row in (exact, listed):
        assert row["turn_state"] == "running" and row["last_activity_at"] == now
        assert row["turn_state_source"] is None and row["undelivered_inbox_depth"] is None
        assert "turn=unknown" in _live_session_summary_line(row)


def test_read_failure_is_not_an_empty_inbox(tmp_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.registry_inbox_counts import registry_inbox_depths

    def fail(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("optional read unavailable")

    monkeypatch.setattr(tmp_db, "execute_read", fail)
    assert registry_inbox_depths(tmp_db, [{"session_id": "native-a", "status": "live", "registered_at": 1}]) == {}
