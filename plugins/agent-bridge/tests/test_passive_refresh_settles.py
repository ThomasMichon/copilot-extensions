"""A passive frontend that owns maintenance never leaves an inherited session deferred."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time

import pytest
from contextlib import aclosing
from typing import AsyncGenerator, cast
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from zdd import diagnostics, process_exit

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge import passive_maintenance
from agent_bridge.models import AttentionReason
from agent_bridge.passive_maintenance import HistoryRefreshPending, refresh_inherited_sessions
from agent_bridge.routes.session_observations import observations
from agent_bridge.routes.sessions import _sse_event_stream, wait_for_attention
from agent_bridge.session_observation_contract import ReadRequest, decode
from agent_bridge.runtime_custody import RuntimeInstallation, RuntimeProducer
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import Session, SessionManager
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


def _live_host(
    manager: SessionManager, sid: str, monkeypatch: pytest.MonkeyPatch,
    owner: tuple[str, int] = ("exited-predecessor", _DEAD_OWNER_PID),
) -> None:
    pid = os.getpid()
    birth = diagnostics.process_start_time(pid)
    manager._host_index.register(HostRecord(
        sid, 9001, pid, pid, owner_generation=owner[0], owner_pid=owner[1],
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


def test_restart_stop_commits_the_status_and_turn_closure_together(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "stop-interrupted"
        _create(db, sid, "running", tmp_path)
        db.create_turn(sid, 0, "unfinished", time.time())
        conn = db._get_conn()
        conn.execute("CREATE TRIGGER refuse_turns BEFORE UPDATE ON turns BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            db.stop_after_restart(sid, time.time())
        row = db.get_session(sid)
        assert row is not None and row["status"] == "running", "the status must roll back with the turn closure"
        conn.execute("DROP TRIGGER refuse_turns")
        conn.commit()
        assert db.stop_after_restart(sid, time.time()) is True
        row, turn = db.get_session(sid), db.get_turn(sid, 0)
        assert row is not None and row["status"] == "stopped"
        assert turn is not None and turn["stop_reason"] == "interrupted"
        assert db.stop_after_restart(sid, time.time()) is False
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["turn-closure", "terminal-event"])
async def test_a_failed_blocked_stop_settlement_is_finished_exactly_once_by_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "stop-interrupted"
        _create(db, sid, "running", tmp_path, "stop-token")
        db.create_turn(sid, 0, "unfinished", time.time())
        EventLog(db=db, session_id=sid).append("agent_message", {"text": "working"})
        db.flush()
        manager = _passive(db)
        session = manager.get_session(sid)
        assert session is not None
        failed: list[str] = []
        if failure == "turn-closure":
            update_turn = db.update_turn

            def fail_turn_once(*args: object, **kwargs: object) -> None:
                if not failed:
                    failed.append(failure)
                    raise sqlite3.OperationalError("injected turn-closure failure")
                update_turn(*args, **kwargs)  # type: ignore[arg-type]

            monkeypatch.setattr(db, "update_turn", fail_turn_once)
            # Before the writes were one transaction, the turn closure followed a committed status.
            stop_after_restart = getattr(db, "stop_after_restart", None)

            def fail_closure_once(session_id: str, now: float) -> bool:
                if not failed:
                    failed.append(failure)
                    raise sqlite3.OperationalError("injected turn-closure failure")
                assert stop_after_restart is not None
                return bool(stop_after_restart(session_id, now))

            monkeypatch.setattr(db, "stop_after_restart", fail_closure_once, raising=False)
        else:
            append = EventLog.append

            def fail_terminal_once(log: EventLog, event_type: str, data: dict[str, object], **kw: object) -> object:
                if event_type == "session_state_changed" and not failed:
                    failed.append(failure)
                    raise sqlite3.OperationalError("injected publication failure")
                return append(log, event_type, data, **kw)  # type: ignore[arg-type]

            monkeypatch.setattr(EventLog, "append", fail_terminal_once)
        await _own_maintenance(manager, passes=1)
        assert failed == [failure]
        assert session.awaiting_maintenance_refresh, "a failed settlement must leave the refresh pending"
        await _own_maintenance(manager)
        assert not session.awaiting_maintenance_refresh and session.status == SessionStatus.STOPPED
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
@pytest.mark.parametrize("blocker", ["stop-token", None])
async def test_a_local_append_during_preparation_leaves_the_refresh_pending_for_a_fresh_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str | None,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "stop-interrupted"
        _create(db, sid, "running", tmp_path, blocker)
        db.create_turn(sid, 0, "unfinished", time.time())
        EventLog(db=db, session_id=sid).append("agent_message", {"text": "working"})
        db.flush()
        manager = _passive(db)
        session = manager.get_session(sid)
        assert session is not None and session.event_log is not None
        # A blocked stop admits without claiming; an unblocked session claims the exited predecessor's Host.
        _live_host(manager, sid, monkeypatch)
        stale_log = session.event_log
        prepare = passive_maintenance._prepare
        raced: list[int] = []

        def prepare_then_race(*args: object) -> object:
            if not raced:
                # A queue edit (e.g. remove_pending_prompt) lands after the cursor was captured.
                raced.append(stale_log.append("prompt_removed", {"queue_id": 1}).id)
            return prepare(*args)  # type: ignore[arg-type]

        monkeypatch.setattr(passive_maintenance, "_prepare", prepare_then_race)
        released: list[str] = []
        release = HostIndex.release

        def spy_release(index: HostIndex, session_id: str, generation: str, **kw: object) -> bool:
            released.append(session_id)
            return release(index, session_id, generation, **kw)  # type: ignore[arg-type]

        monkeypatch.setattr(HostIndex, "release", spy_release)
        await _own_maintenance(manager, passes=1)
        assert raced, "the race must have been injected"
        assert session.awaiting_maintenance_refresh, "an uninstalled history must leave the refresh pending"
        assert released == ([] if blocker else [sid]), "claims of the abandoned preparation must be released"
        row, turn = db.get_session(sid), db.get_turn(sid, 0)
        assert row is not None and row["status"] == "running" and turn is not None and not turn["completed_at"]
        assert [e.event for e in stale_log.get_events(0)] == ["agent_message", "prompt_removed"]
        await _own_maintenance(manager)
        assert not session.awaiting_maintenance_refresh
        db.flush()
        kinds = [event["event_type"] for event in db.get_events(sid)]
        if blocker:
            assert session.status == SessionStatus.STOPPED
            assert kinds == ["agent_message", "prompt_removed", "turn_complete", "session_state_changed"]
        else:
            assert session.status == SessionStatus.RUNNING and manager._host_index.get(sid) is not None
            assert kinds == ["agent_message", "prompt_removed"]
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
                                     ("rebuilt", "running", None), ("ended", "ended", None),
                                     ("deleted-live", "running", None), ("deleted-dead", "running", None)):
            _create(db, sid, status, tmp_path, blocker)
            EventLog(db=db, session_id=sid).append("agent_message", {"text": sid})
        db.flush()
        manager = _passive(db)
        _live_host(manager, "rebuilt", monkeypatch)
        _live_host(manager, "deleted-live", monkeypatch)
        _dead_host(manager, "deleted-dead")
        cleanup = _spy_cleanup(monkeypatch, manager)
        kept = {sid: manager._host_index.get(sid) for sid in ("deleted-live", "deleted-dead")}
        EventLog.from_db(db, "rebuilt").rebuild([("agent_message", {"text": "replayed"})])
        # The predecessor deleted these rows without removing their Host records.
        for sid in ("deleted-live", "deleted-dead"):
            db.delete_session(sid)
        db.flush()
        await _own_maintenance(manager)
        deferred = [s.session_id for s in manager.list_sessions() if s.maintenance_deferred]
        assert deferred == []
        assert manager.get_session("deleted-live") is None and manager.get_session("deleted-dead") is None
        # Refresh never signals or edits the Host index; the records are left to the existing sweeps.
        assert cleanup == [] and all(manager._host_index.get(sid) == record for sid, record in kept.items())
    finally:
        db.close()


def _spy_cleanup(monkeypatch: pytest.MonkeyPatch, manager: SessionManager) -> list[object]:
    """Record any Host signal or reap instead of sending it (the fake Host is this test process)."""
    calls: list[object] = []

    def terminate(pid: int, birth: str | None, **_kwargs: object) -> dict[str, object]:
        calls.append((pid, birth))
        return {"killed": True, "identity_verified": True, "method": "test"}

    monkeypatch.setattr(diagnostics, "terminate_pid_if_identity", terminate)
    monkeypatch.setattr(manager, "_reap_host_record", lambda *args, **_kwargs: calls.append(args))
    return calls


def _dead_host(manager: SessionManager, sid: str) -> None:
    manager._host_index.register(HostRecord(
        sid, 9002, _DEAD_OWNER_PID, _DEAD_OWNER_PID,
        owner_generation="exited-predecessor", owner_pid=_DEAD_OWNER_PID,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["stop-token", "custody"])
@pytest.mark.parametrize("pair", ["complete", "partial"])
async def test_blocked_stop_stays_fenced_while_an_earlier_generation_still_owns_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str, pair: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "still-running-on-a"
        _create(db, sid, "running", tmp_path, blocker)
        db.create_turn(sid, 0, "unfinished", time.time())
        db.flush()
        manager = _passive(db)
        session = manager.get_session(sid)
        assert session is not None
        # Generation A outlived B: the routing table no longer names it, but it still owns the Host.
        # A partial pair (no generation, live pid) is just as unverifiable as a live complete claim.
        generation_a = "generation-a" if pair == "complete" else ""
        _live_host(manager, sid, monkeypatch, owner=(generation_a, os.getpid()))
        await _own_maintenance(manager)
        assert session.status == SessionStatus.RUNNING and session.awaiting_maintenance_refresh
        turn = db.get_turn(sid, 0)
        assert turn is not None and not turn["completed_at"]
        # Once A is gone the fence lifts and the cold-start boundary applies.
        manager._host_index.remove(sid)
        _live_host(manager, sid, monkeypatch, owner=(generation_a, _DEAD_OWNER_PID))
        await _own_maintenance(manager)
        assert cast(SessionStatus, session.status) == SessionStatus.STOPPED
        assert not session.awaiting_maintenance_refresh
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["live", "dead"])
async def test_deleted_row_is_final_even_while_a_host_record_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "gc-deleted"
        _create(db, sid, "running", tmp_path)
        db.flush()
        manager = _passive(db)
        session = manager.get_session(sid)
        assert session is not None and session.event_log is not None
        if host == "live":
            _live_host(manager, sid, monkeypatch)
        else:
            _dead_host(manager, sid)
        cleanup = _spy_cleanup(monkeypatch, manager)
        record = manager._host_index.get(sid)
        assert record is not None
        db.delete_session(sid)
        db.flush()
        await _own_maintenance(manager)
        assert manager.get_session(sid) is None and session.event_log.source_unavailable
        assert not session.event_log.source_refreshing
        assert cleanup == [] and manager._host_index.get(sid) == record
        if host == "dead":
            # No longer skipped as a deferred owner, the dead record goes to the normal prune.
            manager._prune_dead_hosts()
            assert manager._host_index.get(sid) is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_retained_host_refresh_refuses_attachment_and_tells_readers_to_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
        writer.rebuild([("agent_message", {"text": "replayed"})])
        db.flush()
        manager.add_subscriber(sid)
        await _own_maintenance(manager)
        assert log.source_unavailable and log.source_refreshing
        # Attaching a client now would keep the refresh from ever installing.
        with pytest.raises(HistoryRefreshPending, match="merging"):
            passive_maintenance.refuse_while_refreshing(session)
        req = Mock()
        req.app.state.session_manager = manager
        with pytest.raises(HTTPException) as busy:
            await wait_for_attention(sid, req, [AttentionReason.INPUT_REQUIRED], None, 30)
        assert busy.value.status_code == 503
        detail: object = getattr(busy.value, "detail")
        assert isinstance(detail, dict) and detail["code"] == "history_refreshing"
        assert "history_refreshing" in await _first_frame(session, manager, refresh_aware=True)
        manager.remove_subscriber(sid)
        await _own_maintenance(manager)
        assert not log.source_unavailable and not log.source_refreshing
        assert not session.awaiting_maintenance_refresh
        passive_maintenance.refuse_while_refreshing(session)
    finally:
        db.close()


async def _first_frame(session: Session, manager: SessionManager, *, refresh_aware: bool) -> str:
    raw = _sse_event_stream(session, 1, server=None, is_disconnected=None, mgr=manager,
                            refresh_aware=refresh_aware)
    async with aclosing(cast(AsyncGenerator[str, None], raw)) as events:
        return await asyncio.wait_for(anext(events), 1)


def _resynced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: Database) -> tuple[SessionManager, Session, EventLog]:
    """A passive snapshot whose predecessor rebuilt the history while keeping its live Host."""
    sid = "resynced"
    db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time(),
                      target_json=json.dumps({"type": "local", "cwd": str(tmp_path), "worktree_id": "tree"}))
    writer = EventLog(db=db, session_id=sid)
    writer.append("agent_message", {"text": "before resync"})
    db.flush()
    manager = _passive(db)
    session = manager.get_session(sid)
    assert session is not None and session.event_log is not None
    _live_host(manager, sid, monkeypatch)
    return manager, session, writer


@pytest.mark.asyncio
async def test_only_refresh_aware_readers_are_told_to_replay_a_merging_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        writer.rebuild([("agent_message", {"text": "replayed"})])
        db.flush()
        manager.add_subscriber(session.session_id)
        await _own_maintenance(manager)
        assert session.event_log is not None and session.event_log.source_refreshing
        aware = await _first_frame(session, manager, refresh_aware=True)
        assert "history_refreshing" in aware and '"after":0' in aware
        # A reader that ignores the replay frame would reconnect onto the
        # replacement with a stale cursor, so it gets the terminal outcome.
        legacy = await _first_frame(session, manager, refresh_aware=False)
        assert "source_unavailable" in legacy and "history_refreshing" not in legacy
    finally:
        db.close()


@pytest.mark.asyncio
async def test_observation_follower_is_released_so_the_refresh_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        manager, session, writer = _resynced(tmp_path, monkeypatch, db)
        log = session.event_log
        assert log is not None
        req = Mock()
        req.app.state.uvicorn_server = None
        req.app.state.session_manager = manager
        req.app.state.db = db
        req.is_disconnected = AsyncMock(return_value=False)
        read = ReadRequest.parse(session.session_id, [
            ("contract_version", "1"), ("worktree_id", "tree"), ("follow", "true")], history=False)
        async with aclosing(observations(req, read)) as stream:
            snapshot = decode((await anext(stream)).split(b"data: ", 1)[1].strip())
            assert snapshot["kind"] == "snapshot" and session.subscriber_count == 1
            writer.rebuild([("agent_message", {"text": "replayed"})])
            db.flush()
            await _own_maintenance(manager, passes=1)
            assert log.source_refreshing
            # The follower must reconcile rather than keep the retired log attached.
            frame = decode((await asyncio.wait_for(anext(stream), 2)).split(b"data: ", 1)[1].strip())
            assert frame["kind"] == "gap" and frame["code"] == "source-changed"
            assert frame["reconcile"] == "new-snapshot"
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), 1)
        assert session.subscriber_count == 0 and not log.attached(0)
        await _own_maintenance(manager)
        assert not log.source_unavailable and not session.awaiting_maintenance_refresh
    finally:
        db.close()
