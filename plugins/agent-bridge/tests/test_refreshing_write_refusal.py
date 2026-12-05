"""Nothing writes through a retired history while its inherited replacement is pending."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge import hosting_policy, session_resume
from agent_bridge.app_routes import answer_history_refreshing
from agent_bridge.db import Database
from agent_bridge.passive_maintenance import HistoryRefreshPending
from agent_bridge.routes.sessions import router as sessions_router
from agent_bridge.session_manager import Session, SessionManager
from test_passive_refresh_settles import _own_maintenance, _resynced

_WRITES = [
    ("post", "turns", {"prompt": "now"}),
    ("post", "turns", {"prompt": "later", "queue": True}),
    ("delete", "queue/{queue_id}", None),
    ("delete", "queue", None),
    ("post", "resume", None),
    ("post", "resync", None),
    ("post", "stop", None),
    ("post", "interrupt", None),
    ("post", "handoff", None),
    ("delete", "", None),
]


def _histories(manager: SessionManager, session: Session) -> tuple[Any, ...]:
    db = manager.db
    db.flush()
    log = session.event_log
    assert log is not None
    sid = session.session_id
    row = db.get_session(sid)
    assert row is not None
    return (
        [(e.id, e.event) for e in log.get_events(0)], log._next_id,
        [(e["event_id"], e["event_type"]) for e in db.get_events(sid, 0)],
        db.list_pending_prompts(sid), row["status"], row["cold_recovery_stop_token"],
        session.status,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path", "body"), _WRITES)
async def test_every_write_route_refuses_a_refreshing_history_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: dict[str, Any] | None,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        reaped: list[str] = []
        # The fixture's live Host is this process; a reap must be recorded, never sent.
        monkeypatch.setattr(manager, "_reap_host_record", lambda _rec, reason, **_kw: reaped.append(reason))
        sid = session.session_id
        queue_id = db.enqueue_prompt(sid, "queued before the refresh", 1.0)
        # The predecessor's replay shrinks the history, so any write here would
        # number past the replacement and leave a gap the install rejects.
        writer.rebuild([("agent_message", {"text": "replayed"})])
        manager.add_subscriber(sid)
        await _own_maintenance(manager, passes=1)
        manager.remove_subscriber(sid)
        assert session.event_log is not None and session.event_log.source_refreshing
        before = _histories(manager, session)
        app = FastAPI()
        app.state.session_manager = manager
        app.include_router(sessions_router)
        answer_history_refreshing(app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as client:
            url = f"/api/v1/sessions/{sid}/{path.format(queue_id=queue_id)}".rstrip("/")
            response = await client.request(method.upper(), url, json=body)
        assert response.status_code == 503, response.text
        assert "merging" in response.text
        assert _histories(manager, session) == before
        assert reaped == []
        await _own_maintenance(manager)
        assert not session.event_log.source_unavailable and not session.awaiting_maintenance_refresh
    finally:
        db.close()


@pytest.mark.asyncio
async def test_a_retired_history_refuses_appends_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        writer.rebuild([("agent_message", {"text": "replayed"})])
        manager.add_subscriber(session.session_id)
        await _own_maintenance(manager, passes=1)
        log = session.event_log
        assert log is not None and log.source_refreshing
        before = _histories(manager, session)
        with pytest.raises(HistoryRefreshPending):
            log.append("agent_message", {"text": "stale"})
        with pytest.raises(HistoryRefreshPending):
            log.rebuild([("agent_message", {"text": "stale"})])
        assert _histories(manager, session) == before
    finally:
        db.close()


@pytest.mark.asyncio
async def test_resync_rechecks_a_refresh_that_retired_the_history_during_hosting_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        session.acp_session_id = "native-resynced"
        sid = session.session_id
        writer.rebuild([("agent_message", {"text": "replayed"})])
        paused, release = asyncio.Event(), asyncio.Event()
        real = hosting_policy.require_session_hosting
        started: list[str] = []

        async def admit(manager_: SessionManager, session_: Session, **kwargs: Any) -> Any:
            if kwargs.get("fence") is None:
                paused.set()
                await asyncio.wait_for(release.wait(), timeout=10)
            return await real(manager_, session_, **kwargs)

        async def start(session_: Session, _db: Database) -> None:
            started.append(session_.session_id)
            raise RuntimeError("client start reached")

        monkeypatch.setattr(hosting_policy, "require_session_hosting", admit)
        monkeypatch.setattr(session_resume, "prepare_owned_workspace", start)
        assert session.event_log is not None and not session.event_log.source_refreshing
        resync = asyncio.create_task(manager.resync_session(sid))
        await asyncio.wait_for(paused.wait(), timeout=10)
        # The refresh retires the history while resync waits for hosting admission.
        manager.add_subscriber(sid)
        await _own_maintenance(manager, passes=1)
        manager.remove_subscriber(sid)
        assert session.event_log.source_refreshing
        before = _histories(manager, session)
        release.set()
        with pytest.raises(HistoryRefreshPending):
            await asyncio.wait_for(resync, timeout=10)
        assert started == [] and session.client is None
        assert _histories(manager, session) == before
    finally:
        db.close()
