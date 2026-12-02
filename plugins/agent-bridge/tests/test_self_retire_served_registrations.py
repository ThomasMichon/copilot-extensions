"""Superseded self-retire counts only live registrations this daemon served (#15233)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast

from agent_bridge.app import _count_active_sessions
from agent_bridge.routes.live_sessions import _note_served


def _fixtures() -> tuple[Any, Any]:
    mgr = SimpleNamespace(list_sessions=lambda: [], _live_host_records=lambda: [])

    def list_fresh(*, now: float) -> list[dict[str, str]]:
        return [{"session_id": "mine"}, {"session_id": "theirs"}, {"session_id": "aged"}]

    return cast(Any, mgr), cast(Any, SimpleNamespace(list_fresh_live_sessions=list_fresh))


def test_retire_gate_ignores_registrations_served_by_another_daemon() -> None:
    mgr, db = _fixtures()
    now = time.time()

    assert _count_active_sessions(mgr, db, {"mine": now, "aged": now - 10_000}) == 1
    assert _count_active_sessions(mgr, db, {}) == 0


def test_retire_gate_without_served_record_keeps_counting_all_fresh() -> None:
    mgr, db = _fixtures()

    assert _count_active_sessions(mgr, db) == 3


def test_register_route_records_served_live_session_ids() -> None:
    state = SimpleNamespace()
    request = cast(Any, SimpleNamespace(app=SimpleNamespace(state=state)))

    _note_served(request, 5.0, "alias", "canonical", "")

    assert state.served_live_sessions == {"alias": 5.0, "canonical": 5.0}
