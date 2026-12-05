"""Cold drain settles a session whose inherited history is still refreshing."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge import cold_outages, local_cache_refresh, transport
from agent_bridge.connect import ConnectTracker
from agent_bridge.events import EventLog
from agent_bridge.session_cold_drain import cold_drain
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

NATIVE = "11111111-2222-4333-8444-555555555555"
PEER = Path(__file__).with_name("cold_drain_peer.py")


async def live_session(
    manager: SessionManager, root: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
) -> Session:
    root.mkdir()

    async def launch(*_args: Any, **_kwargs: Any) -> tuple[list[str], str, dict[str, str]]:
        command = [sys.executable, str(PEER), str(root / "peer.jsonl"), NATIVE, "reply"]
        return command, str(root), dict(os.environ)

    monkeypatch.setattr(transport, "resolve_local_launch", launch)
    monkeypatch.setattr(local_cache_refresh, "refresh_local_cache", AsyncMock())
    target = SpawnTarget(type="local", cwd=str(root))
    session = Session(session_id, session_id, target)
    session.acp_session_id = NATIVE
    session.status = SessionStatus.IDLE
    manager.db.create_session(
        session_id,
        session_id,
        None,
        target.cwd,
        "local",
        "idle",
        time.time(),
        acp_session_id=NATIVE,
        target_json=target.to_json(),
    )
    session.event_log = EventLog(db=manager.db, session_id=session_id)
    manager._sessions[session_id] = session

    def route(event: str, data: Any) -> None:
        manager._route_acp_event(session, event, data)

    session.client, _ = await manager._connect_via_session_host(
        target,
        tracker=ConnectTracker(),
        session_id=session_id,
        on_acp_event=route,
        permission_callback=None,
        load_session_id=NATIVE,
    )
    return session


async def cleanup(manager: SessionManager) -> None:
    for session in manager._sessions.values():
        if session.client is not None:
            await session.client.shutdown()
    for record in manager._host_index.all():
        manager._reap_host_record(record, "cold-drain refreshing fixture cleanup")
    manager.set_draining(False)


@pytest.mark.asyncio
async def test_cold_drain_settles_a_refreshing_session_and_continues(
    session_manager: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = session_manager
    try:
        refreshing = await live_session(manager, tmp_path / "s", monkeypatch, "s-refresh")
        normal = await live_session(manager, tmp_path / "t", monkeypatch, "t-normal")
        log, other = refreshing.event_log, normal.event_log
        assert log is not None and other is not None
        assert log.retire_missing_source(log.refresh_position(), refreshing=True)

        def history() -> tuple[list[tuple[int, str]], list[tuple[Any, Any]]]:
            rows = manager.db.get_events("s-refresh", 0)
            return (
                [(event.id, event.event) for event in log.get_events(0)],
                [(row["event_id"], row["event_type"]) for row in rows],
            )

        before = history()
        result = await asyncio.wait_for(
            cold_drain(
                manager,
                timeout=10,
                poll=0.05,
                source="fixture",
                reason=None,
                exclude_session_id=None,
            ),
            timeout=20,
        )
        assert result["failures"] == []
        assert set(result["interrupted"]) == {"s-refresh", "t-normal"}
        for session in (refreshing, normal):
            assert session.status is SessionStatus.STOPPED
            outage = cold_outages.latest(manager.db, session.session_id)
            assert outage is not None and outage["state"] == "interrupted"
            assert manager._host_index.get(session.session_id) is None
        assert history() == before and log.source_refreshing is True
        assert other.get_events(0)[-1].event == "session_state_changed"
    finally:
        await cleanup(manager)
