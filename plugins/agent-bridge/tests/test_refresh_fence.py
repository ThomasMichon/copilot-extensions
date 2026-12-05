"""No attach or history replacement reaches a session whose inherited history is refreshing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from agent_bridge import cold_outages, hosting_policy
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.passive_maintenance import HistoryRefreshPending
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from test_passive_refresh_settles import _own_maintenance, _resynced
from test_refreshing_write_refusal import _histories


async def _resume(manager: SessionManager, sid: str) -> Session:
    return cast(Session, await manager.resume_session(sid))


async def _refreshing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: Database) -> tuple[
    SessionManager, Session, EventLog,
]:
    manager, session, writer = _resynced(tmp_path, monkeypatch, db)
    session.acp_session_id = "native-resynced"
    db.update_session_acp_id(session.session_id, "native-resynced")  # the predecessor's durable identity
    writer.rebuild([("agent_message", {"text": "replayed"})])
    db.flush()
    manager.add_subscriber(session.session_id)
    await _own_maintenance(manager, passes=1)
    assert session.event_log is not None and session.event_log.source_refreshing
    return manager, session, writer


@pytest.mark.asyncio
async def test_the_fence_refuses_attach_and_replacement_but_not_detach_or_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, _writer = await _refreshing(tmp_path, monkeypatch, db)
        retired = session.event_log
        with pytest.raises(HistoryRefreshPending):
            session.client = Mock()
        with pytest.raises(HistoryRefreshPending):
            session.event_log = EventLog(db=db, session_id=session.session_id)
        assert session.client is None and session.event_log is retired
        session.client = None
        session.event_log = retired
        fresh = EventLog.from_db(db=db, session_id=session.session_id)
        session.install_event_log(fresh)
        assert session.event_log is fresh
        session.client = attached = Mock()
        assert session.client is attached
    finally:
        db.close()


def _spy_attach_attempts(manager: SessionManager, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each real ``_reattach_one`` that passes its deferral, then refuse it while keeping the Host."""
    from agent_bridge.privileged_plugins import PrivilegedLaunchRefused

    attempts: list[str] = []

    async def ensure_forward(rec: Any, **_kw: Any) -> None:
        attempts.append(rec.session_id)
        raise PrivilegedLaunchRefused("probe")

    def reap(*_a: Any, **_k: Any) -> None:
        pytest.fail("the Host record was reaped")

    monkeypatch.setattr(manager, "_ensure_forward", ensure_forward)
    monkeypatch.setattr(manager, "_reap_host_record", reap)
    return attempts


@pytest.mark.asyncio
async def test_post_cutover_reattach_defers_a_subscribed_refreshing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, _writer = await _refreshing(tmp_path, monkeypatch, db)
        sid = session.session_id
        attempts = _spy_attach_attempts(manager, monkeypatch)
        assert manager._host_index is not None
        # A reader is still attached, so the plain merge skips the subscribed history.
        await asyncio.wait_for(manager.reattach_session_hosts(recover_cold=False), timeout=30)
        assert attempts == [] and session.client is None
        assert manager._host_index.get(sid) is not None
        manager.remove_subscriber(sid)
        await _own_maintenance(manager)
        assert session.event_log is not None and not session.event_log.source_refreshing
        assert not session.awaiting_maintenance_refresh
        await asyncio.wait_for(manager.reattach_session_hosts(recover_cold=False), timeout=30)
        assert attempts == [sid]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_cold_outage_resume_rechecks_a_refresh_that_retired_the_history_during_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        sid = session.session_id
        session.acp_session_id = "native-resynced"
        session.status = SessionStatus.STOPPED
        writer.rebuild([("agent_message", {"text": "replayed"})])
        claims: list[str] = []
        outage = {"session_id": sid, "replacement_json": None, "recovery_phase": "launched", "state": "open"}
        monkeypatch.setattr(cold_outages, "latest", lambda _db, _sid: outage)
        monkeypatch.setattr(cold_outages, "_assert_recovery_current", lambda *_a: None)

        def claim(_manager: SessionManager, session_: Session) -> dict[str, Any]:
            claims.append(session_.session_id)
            return outage

        monkeypatch.setattr(cold_outages, "claim", claim)
        paused, release = asyncio.Event(), asyncio.Event()
        real = hosting_policy.require_session_hosting

        async def admit(manager_: SessionManager, session_: Session, **kwargs: Any) -> Any:
            if kwargs.get("fence") is None:
                paused.set()
                await asyncio.wait_for(release.wait(), timeout=10)
            return await real(manager_, session_, **kwargs)

        monkeypatch.setattr(hosting_policy, "require_session_hosting", admit)
        retired = session.event_log
        resume: asyncio.Task[Session] = asyncio.create_task(_resume(manager, sid))
        await asyncio.wait_for(paused.wait(), timeout=10)
        manager.add_subscriber(sid)
        await _own_maintenance(manager, passes=1)
        manager.remove_subscriber(sid)
        assert session.event_log is retired and retired is not None and retired.source_refreshing
        before = _histories(manager, session)
        release.set()
        with pytest.raises(HistoryRefreshPending):
            await asyncio.wait_for(resume, timeout=10)
        assert claims == [] and session.client is None and session.event_log is retired
        assert _histories(manager, session) == before
        assert db.get_session(sid) is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_resume_refuses_rather_than_respawning_when_its_live_host_reattach_defers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        sid = session.session_id
        session.acp_session_id = "native-resynced"
        session.status = SessionStatus.STOPPED
        writer.append("agent_message", {"text": "after the snapshot"})
        db.flush()
        manager.add_subscriber(sid)  # the merge skips this stale snapshot until maintenance refreshes it
        assert session.awaiting_maintenance_refresh and session.event_log is not None
        assert not session.event_log.source_refreshing
        attempts = _spy_attach_attempts(manager, monkeypatch)
        before = _histories(manager, session)
        with pytest.raises(HistoryRefreshPending):
            await asyncio.wait_for(_resume(manager, sid), timeout=30)
        assert attempts == [] and session.client is None
        assert _histories(manager, session) == before
        assert manager._host_index is not None and manager._host_index.get(sid) is not None
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", ["recovery-owner", "durable-hold"])
async def test_a_retained_recovery_hold_is_not_deferred_on_its_unrefreshable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str,
) -> None:
    from agent_bridge.privileged_plugins import PrivilegedLaunchRefused

    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        sid = session.session_id
        session.acp_session_id = "native-resynced"
        writer.append("agent_message", {"text": "after the snapshot"})
        db.flush()
        manager.add_subscriber(sid)  # a reader keeps the stale snapshot awaiting its refresh
        if hold == "recovery-owner":
            session._retained_recovery_owner = object()
        else:
            monkeypatch.setattr(db, "retained_recovery_held", lambda held: held == sid)
        # The hold keeps the maintenance refresh from installing, so a deferral could never clear.
        await _own_maintenance(manager, passes=1)
        assert session.awaiting_maintenance_refresh and session.event_log is not None
        assert not session.event_log.source_refreshing
        attempts = _spy_attach_attempts(manager, monkeypatch)
        assert manager._host_index is not None
        rec = manager._host_index.get(sid)
        session.status = SessionStatus.STOPPED
        # Retained post-load completion reattaches the original Host rather than refusing terminally.
        with pytest.raises(PrivilegedLaunchRefused):
            await asyncio.wait_for(manager._reattach_one(
                rec, session, new_status=SessionStatus.STOPPED, retained_check=lambda: None,
            ), timeout=30)
        assert attempts == [sid]
        with pytest.raises(Exception) as resumed:
            await asyncio.wait_for(_resume(manager, sid), timeout=30)
        assert not isinstance(resumed.value, HistoryRefreshPending)
    finally:
        db.close()
