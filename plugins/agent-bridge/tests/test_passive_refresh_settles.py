"""A passive frontend that owns maintenance never leaves an inherited session deferred."""

from __future__ import annotations

import os
from pathlib import Path
import time

import pytest
from zdd import diagnostics, process_exit

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.passive_maintenance import refresh_inherited_sessions
from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus

_DEAD_OWNER_PID = 4_194_000


def _passive(db: Database) -> SessionManager:
    manager = SessionManager(db, read_only_rehydrate=True)
    for session in manager.list_sessions():
        session.awaiting_maintenance_refresh = True
    return manager


async def _own_maintenance(manager: SessionManager, passes: int = 3) -> None:
    for _ in range(passes):
        await refresh_inherited_sessions(manager, lambda: True)


def _create(db: Database, sid: str, status: str, cwd: Path, blocker: str | None = None) -> None:
    admission = None
    if blocker == "custody":
        owner = RuntimeInstallation("installation-a", "source-a", str(db.db_path.parent),
                                    str(db.db_path.absolute()))
        epoch = db.initialize_runtime_epoch(owner)
        admission = db.enroll_runtime_producer(owner, epoch.epoch, RuntimeProducer("frontend-a", 101, "birth-a"))
    db.create_session(sid, sid, None, str(cwd), "local", status, time.time(), runtime_admission=admission)
    row = db.get_session(sid)
    assert row is not None and bool(row["runtime_custody_json"]) == (blocker == "custody")
    if blocker == "stop-token":
        # The predecessor persisted the stop intent, then failed before teardown.
        db.request_cold_recovery_stop(sid)


def _live_host(manager: SessionManager, sid: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = os.getpid()
    birth = diagnostics.process_start_time(pid)
    manager._host_index.register(HostRecord(
        sid, 9001, pid, pid, owner_generation="exited-predecessor", owner_pid=_DEAD_OWNER_PID,
        extra={"host_process_start": birth, "child_process_start": birth},
    ))
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda _pid, _birth: False)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["stop-token", "custody"])
@pytest.mark.parametrize("status", ["idle", "running"])
async def test_blocked_stop_gets_the_cold_start_boundary_once_maintenance_is_owned(
    tmp_path: Path, blocker: str, status: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "stop-interrupted"
        _create(db, sid, status, tmp_path, blocker)
        db.create_turn(sid, 0, "unfinished", time.time())
        EventLog(db=db, session_id=sid).append("agent_message", {"text": "working"})
        db.flush()
        for _deploy in range(2):
            manager = _passive(db)
            session = manager.get_session(sid)
            assert session is not None
            await _own_maintenance(manager)
            assert not session.awaiting_maintenance_refresh and not session.maintenance_deferred
            assert session.status == SessionStatus.STOPPED and not session.background_recovery_enabled
        row = db.get_session(sid)
        assert row is not None and row["status"] == "stopped"
        turn = db.get_turn(sid, 0)
        assert turn is not None and turn["stop_reason"] == "interrupted" and turn["completed_at"]
        db.flush()
        kinds = [event["event_type"] for event in db.get_events(sid)]
        assert kinds == ["agent_message", "turn_complete", "session_state_changed"]
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [False, True])
async def test_rebuilt_history_under_a_live_host_is_installed_once_no_reader_holds_a_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: bool,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "resynced"
        db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        writer = EventLog(db=db, session_id=sid)
        writer.append("agent_message", {"text": "before resync"})
        db.flush()
        manager = _passive(db)
        session = manager.get_session(sid)
        assert session is not None and session.event_log is not None
        log = session.event_log
        _live_host(manager, sid, monkeypatch)
        # The predecessor resynced the session before exiting; its Host survives.
        writer.rebuild([("agent_message", {"text": "replayed"}), ("agent_message", {"text": "after"})])
        db.flush()
        if reader:
            manager.add_subscriber(sid)
            await _own_maintenance(manager)
            # Never moved onto a non-continuing history: the reader gets the explicit outcome.
            assert manager.get_session(sid) is session and log.source_unavailable
            assert session.awaiting_maintenance_refresh
            assert log.get_events()[-1].data["text"] == "before resync"
            manager.remove_subscriber(sid)
        await _own_maintenance(manager)
        assert manager.get_session(sid) is session and session.event_log is log
        assert not session.awaiting_maintenance_refresh and not session.maintenance_deferred
        assert not log.source_unavailable and log.continuity_id == writer.continuity_id
        assert [event.data["text"] for event in log.get_events()] == ["replayed", "after"]
        owner = HostIndex(tmp_path / "hosts" / "index.json").get(sid)
        assert owner is not None and owner.owner_generation == manager._generation_id
        await _own_maintenance(manager)
        owner = HostIndex(tmp_path / "hosts" / "index.json").get(sid)
        assert owner is not None and owner.owner_generation == manager._generation_id
    finally:
        db.close()


@pytest.mark.asyncio
async def test_owned_maintenance_leaves_no_inherited_session_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        for sid, status, blocker in (("plain", "running", None), ("stopped", "stopped", None),
                                     ("token", "idle", "stop-token"), ("custody", "running", "custody"),
                                     ("rebuilt", "running", None), ("ended", "ended", None)):
            _create(db, sid, status, tmp_path, blocker)
            EventLog(db=db, session_id=sid).append("agent_message", {"text": sid})
        db.flush()
        manager = _passive(db)
        _live_host(manager, "rebuilt", monkeypatch)
        EventLog.from_db(db, "rebuilt").rebuild([("agent_message", {"text": "replayed"})])
        db.flush()
        await _own_maintenance(manager)
        deferred = [s.session_id for s in manager.list_sessions() if s.maintenance_deferred]
        assert deferred == []
    finally:
        db.close()
