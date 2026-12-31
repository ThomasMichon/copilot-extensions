"""Superseded self-retire counts only live registrations this daemon served (#15233)."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agent_bridge.app import _count_active_sessions
from agent_bridge.db import Database
from agent_bridge.served_live_sessions import note_served, served_view


def _mgr() -> Any:
    return cast(Any, SimpleNamespace(list_sessions=lambda: [], _live_host_records=lambda: []))


def _register(db: Database, session_id: str, now: float) -> None:
    status = db.register_live_session(
        session_id, machine="m", cwd=None, worktree_id=None, repo=None,
        branch=None, pid=None, role=None, now=now,
    )
    assert status == "live"


def test_retire_gate_ignores_registrations_served_by_another_daemon(tmp_path: Path) -> None:
    path = tmp_path / "bridge.db"
    old, new = Database(path), Database(path)
    try:
        now = time.time()
        _register(old, "mine", now)
        _register(new, "theirs", now)

        assert _count_active_sessions(_mgr(), old) == 2
        assert _count_active_sessions(_mgr(), served_view(old)) == 1
        assert _count_active_sessions(_mgr(), served_view(new)) == 1
    finally:
        old.close()
        new.close()


def test_retire_gate_ignores_served_records_older_than_the_freshness_window() -> None:
    def list_fresh(*, now: float) -> list[dict[str, str]]:
        return [{"session_id": "recent"}, {"session_id": "aged"}]

    db = SimpleNamespace(list_fresh_live_sessions=list_fresh)
    now = time.time()
    note_served(db, now, "recent", "")
    note_served(db, now - 10_000, "aged")

    assert _count_active_sessions(_mgr(), served_view(cast(Any, db))) == 1
    assert served_view(None) is None


def test_served_records_are_pruned_after_the_freshness_window() -> None:
    db = SimpleNamespace(list_fresh_live_sessions=lambda *, now: [])
    now = time.time()
    note_served(db, now - 10_000, "aged")
    note_served(db, now, "recent")
    assert set(db._served_live_sessions) == {"recent"}

    note_served(db, now - 10_000, "aged-again")
    view = served_view(cast(Any, db))
    assert view is not None
    view.list_fresh_live_sessions(now=now)
    assert set(db._served_live_sessions) == {"recent"}
