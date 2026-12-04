"""Passive promotion refreshes inherited projections without disrupting local readers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
import os
from pathlib import Path
import threading
import time
from typing import Any, cast
from unittest.mock import Mock

import pytest
from zdd import diagnostics, process_exit

from agent_bridge.db import Database
from agent_bridge import passive_refresh
from agent_bridge.events import EventLog, SseEvent
from agent_bridge.passive_maintenance import refresh_inherited_sessions
from agent_bridge.routes.sessions import _sse_event_stream
from agent_bridge.session_host.host_index import ClaimConflict, HostIndex, HostRecord
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.status_store import SelectedAgent, Selection, StatusStore


@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["released", "already-owned", "replacement"])
async def test_route_change_during_history_read_preserves_successor_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    release, routed = threading.Event(), threading.Event()
    routed.set()
    try:
        sid = "worker"
        db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session(sid)
        assert session is not None
        session.awaiting_maintenance_refresh = True
        pid = os.getpid()
        birth = diagnostics.process_start_time(pid)
        record = HostRecord(sid, 9001, pid, pid, extra={"host_process_start": birth, "child_process_start": birth})
        if ownership == "already-owned":
            record.owner_generation, record.owner_pid = manager._generation_id, pid
        index = HostIndex(tmp_path / "hosts" / "index.json")
        index.register(record)
        entered = asyncio.Event()
        loop, original_read = asyncio.get_running_loop(), passive_refresh._read_session_events

        def delayed(owner: Database, key: str) -> list[SseEvent]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return original_read(owner, key)

        monkeypatch.setattr(passive_refresh, "_read_session_events", delayed)
        refresh = asyncio.create_task(refresh_inherited_sessions(manager, routed.is_set))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            routed.clear()
            if ownership == "replacement":
                index.remove(sid)
                record = HostRecord(sid, 9002, pid, pid, nonce="replacement",
                                    owner_generation="other-live-owner", owner_pid=pid)
                index.register(record)
        finally:
            release.set()
            await refresh
        index.refresh(strict=True)
        assert session.awaiting_maintenance_refresh and session.client is None
        assert index.get(sid) == record
        if ownership == "released":
            assert index.claim(sid, generation="successor", owner_pid=pid, pid_alive=lambda _: True,
                               require_owner_fields=True).owner_generation == "successor"
        else:
            with pytest.raises(ClaimConflict):
                index.claim(sid, generation="successor", owner_pid=pid, pid_alive=lambda _: True)
    finally:
        release.set()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["stop-notice", "cancel"])
async def test_history_read_yields_serving_loop_and_cannot_publish_after_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    release = threading.Event()
    try:
        db.create_session("worker", "worker", None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session("worker")
        assert session is not None
        session.awaiting_maintenance_refresh = True
        db.update_session_stopped("worker", time.time(), False)
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        read_events = passive_refresh._read_session_events

        def delayed(owner: Database, sid: str) -> list[SseEvent]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "the serving loop did not run during a blocked history read"
            return read_events(owner, sid)

        monkeypatch.setattr(passive_refresh, "_read_session_events", delayed)
        refresh = asyncio.create_task(refresh_inherited_sessions(manager, lambda: True))
        cancelled = False
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert session.status == SessionStatus.RUNNING and session.awaiting_maintenance_refresh
            if interrupt == "cancel":
                cancelled = refresh.cancel()
                await asyncio.sleep(0)
                assert session._lifecycle_lock.locked() and not refresh.done()
            else:
                session._stop_notices += 1
        finally:
            release.set()
            if cancelled:
                with pytest.raises(asyncio.CancelledError):
                    await refresh
            else:
                await refresh
        assert session.awaiting_maintenance_refresh and not session._lifecycle_lock.locked()
        assert session.status == SessionStatus.RUNNING
        await refresh_inherited_sessions(manager, lambda: True)
        assert not session.awaiting_maintenance_refresh and session.status == SessionStatus.STOPPED
    finally:
        release.set()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("final_status", [SessionStatus.STOPPED, SessionStatus.ENDED])
async def test_subscribed_session_refreshes_lifecycle_and_durable_cursor(
    tmp_path: Path, final_status: SessionStatus,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        db.create_session("watched", "watched", None, str(tmp_path), "local", "running", time.time())
        writer = EventLog(db=db, session_id="watched")
        writer.append("agent_message", {"text": "first"})
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session("watched")
        assert session is not None and session.event_log is not None
        session.awaiting_maintenance_refresh = True
        subscribed_log = session.event_log
        stream = _sse_event_stream(
            session, 0, server=None, mgr=manager, is_disconnected=None, signal_gaps=True,
        )
        async with aclosing(cast(AsyncGenerator[str, None], stream)) as reader:
            assert "id: 1\n" in await asyncio.wait_for(anext(reader), 2)
            assert session.subscriber_count == 1
            second = asyncio.create_task(anext(reader))
            await asyncio.sleep(0)
            writer.append("agent_message", {"text": "second"})
            if final_status == SessionStatus.STOPPED:
                db.update_session_stopped("watched", time.time(), False)
            else:
                db.update_session_status("watched", final_status.value, time.time())
                assert "watched" not in db.gc_retained_relationship_session_ids()
            await refresh_inherited_sessions(manager, lambda: True)
            assert session.status == final_status
            assert session.event_log is subscribed_log and not session.awaiting_maintenance_refresh
            delivered = await asyncio.wait_for(second, 2)
            assert "id: 2\n" in delivered and "second" in delivered
            if final_status == SessionStatus.STOPPED:
                assert not session.background_recovery_enabled
                assert subscribed_log.append("agent_message", {"text": "third"}).id == 3
                assert "id: 3\n" in await asyncio.wait_for(anext(reader), 2)
            else:
                assert subscribed_log.latest_id == db.get_max_event_id("watched") == 2
        assert session.subscriber_count == 0
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["append", "rebuild"])
async def test_subscribed_refresh_defers_history_changed_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "watched"
        db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        writer = EventLog(db=db, session_id=sid)
        writer.append("agent_message", {"text": "first"})
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session(sid)
        assert session is not None and session.event_log is not None
        session.awaiting_maintenance_refresh = True
        reader = session.event_log
        manager.add_subscriber(sid)
        db.update_session_stopped(sid, time.time(), False)
        read_events = passive_refresh._read_session_events

        def finish_predecessor_write(owner: Database, key: str) -> list[SseEvent]:
            rows = read_events(owner, key)
            if change == "append":
                writer.append("agent_message", {"text": "last"})
            else:
                writer.rebuild([("agent_message", {"text": "last"})])
            db.flush()
            return rows

        with monkeypatch.context() as racing:
            racing.setattr(passive_refresh, "_read_session_events", finish_predecessor_write)
            await refresh_inherited_sessions(manager, lambda: True)
        assert session.awaiting_maintenance_refresh and session.status == SessionStatus.RUNNING
        assert session.event_log is reader and reader.get_events()[-1].data["text"] == "first"
        await refresh_inherited_sessions(manager, lambda: True)
        if change == "rebuild":
            # A renumbered history is never installed under an attached reader;
            # the source is retired so the reader gets an explicit outcome.
            assert manager.get_session(sid) is None and reader.source_unavailable
            return
        assert not session.awaiting_maintenance_refresh and session.status == SessionStatus.STOPPED
        assert session.event_log is reader and reader.get_events() == writer.get_events()
        assert reader.continuity_id == writer.continuity_id
        assert reader.append("agent_message", {"text": "next"}).id == writer.latest_id + 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_missing_durable_row_evicts_only_unused_projection(tmp_path: Path) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        for sid in ("removed", "locally-owned"):
            db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        for session in manager.list_sessions():
            session.awaiting_maintenance_refresh = True
            db.delete_session(session.session_id)
        owned = manager.get_session("locally-owned")
        assert owned is not None
        owned.client = Mock()
        await refresh_inherited_sessions(manager, lambda: True)
        assert manager.get_session("removed") is None
        assert manager.list_sessions() == [owned] and owned.client is not None
        assert db.list_sessions() == []
    finally:
        db.close()


@pytest.mark.asyncio
async def test_refresh_isolates_ineligible_hosts_from_compatible_workers_and_stops(tmp_path: Path) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        for sid in ("partial", "stranded", "released", "stopped"):
            db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        records = [
            HostRecord("partial", 9001, 21, 22, owner_generation="prior"),
            HostRecord("stranded", 9002, 31, 32, protocol_version=2),
            HostRecord("released", 9003, os.getpid(), os.getpid(), extra={
                "host_process_start": diagnostics.process_start_time(os.getpid()),
                "child_process_start": diagnostics.process_start_time(os.getpid()),
            }),
        ]
        for record in records:
            manager._host_index.register(record)
        for session in manager.list_sessions():
            session.awaiting_maintenance_refresh = True
        db.update_session_stopped("stopped", time.time(), False)
        await refresh_inherited_sessions(manager, lambda: True)
        assert {s.session_id for s in manager.list_sessions() if s.awaiting_maintenance_refresh} == {
            "partial", "stranded",
        }
        assert manager._host_index.get("partial") == records[0]
        assert manager._host_index.get("stranded") == records[1]
        assert manager._host_index.get("released").owner_generation == manager._generation_id
        stopped = manager.get_session("stopped")
        assert stopped is not None and stopped.status == SessionStatus.STOPPED
        assert not stopped.background_recovery_enabled
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["both-exited", "index-write-failed", "child-still-live", "denied", "native-held", "starting"])
async def test_refresh_preserves_or_settles_original_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "worker"
        status = "starting" if evidence == "starting" else "running"
        db.create_session(sid, sid, None, str(tmp_path), "local", status, time.time(),
                          acp_session_id="11111111-2222-4333-8444-555555555555")
        db.create_turn(sid, 0, "unfinished", time.time(),
                       delivery_id="original-delivery" if evidence == "native-held" else None)
        store = StatusStore(db)
        store.subscribe("watch", Selection(watcher="reader", agents=[SelectedAgent(session_id=sid)], events=["idle"]))
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session(sid)
        assert session is not None
        session.awaiting_maintenance_refresh = True
        manager._host_index.register(HostRecord(sid, 9001, 21, 22, extra={
            "host_process_start": "100", "child_process_start": "102",
        }))
        monkeypatch.setattr(manager, "_rec_host_alive", lambda _: False)

        def exited(pid: int, token: str) -> bool:
            assert (pid, token) in {(21, "100"), (22, "102")}
            if evidence == "denied":
                raise PermissionError("fixture observation unavailable")
            return (pid, evidence) != (22, "child-still-live")

        monkeypatch.setattr(process_exit, "observe_original_exit", exited)
        manager._prune_dead_hosts()
        assert manager._host_index.get(sid) is not None
        if evidence == "index-write-failed":
            flush = HostIndex._flush
            failed = False

            def fail_first_removal(index: HostIndex, records: dict[str, HostRecord] | None = None) -> None:
                nonlocal failed
                if not failed and records is not None and sid not in records:
                    assert index.get(sid) is not None
                    failed = True
                    raise OSError("fixture: index write interrupted")
                flush(index, records)

            monkeypatch.setattr(HostIndex, "_flush", fail_first_removal)
            await refresh_inherited_sessions(manager, lambda: True)
            assert failed
            committed = db.get_session(sid)
            assert committed is not None and committed["status"] == "stopped"
            assert HostIndex(tmp_path / "hosts" / "index.json").get(sid) is not None
        for _ in range(3):
            await refresh_inherited_sessions(manager, lambda: True)
        turn = db.get_turn(sid, 0)
        assert turn is not None
        page = store.page(after=0, epoch=None, subscription_id="watch")
        subscription = page["subscription"]
        if evidence in {"both-exited", "index-write-failed"}:
            assert HostIndex(tmp_path / "hosts" / "index.json").get(sid) is None
            assert manager._host_index.get(sid) is None
            assert session.status == SessionStatus.STOPPED and not session.background_recovery_enabled
            assert turn["completed_at"] and turn["stop_reason"] == "interrupted"
            assert [e["event_type"] for e in db.get_events(sid)] == ["turn_complete", "session_state_changed"]
            assert [event["kind"] for event in page["events"]] == ["idle"]
            assert subscription["unread"] == page["events"][0]["id"] > subscription["acked"]
            assert subscription["notice_epoch"] == 1
        else:
            assert manager._host_index.get(sid) is not None and session.awaiting_maintenance_refresh
            assert session.status.value == status and turn["completed_at"] is None
            assert db.get_events(sid) == []
            assert not page["events"] and subscription["unread"] == subscription["acked"]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_stale_running_snapshot_is_not_resynced_before_serialized_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "stopped-by-predecessor"
        db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time(),
                          acp_session_id="11111111-2222-4333-8444-555555555555")
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session(sid)
        assert session is not None
        initial: SessionStatus = session.status
        assert initial == SessionStatus.RUNNING
        session.awaiting_maintenance_refresh = True
        # The predecessor stops the session after this frontend's passive hydration.
        db.update_session_stopped(sid, time.time(), False)
        resync = Mock()

        async def record(*args: object, **kwargs: object) -> None:
            resync(*args, **kwargs)

        monkeypatch.setattr(manager, "resync_session", record)
        assert await manager.reconcile_wedged_running(now=time.time() + 3600) == 0
        assert await manager.sweep_idle_sessions(now=time.time() + 3600) == 0
        resync.assert_not_called()
        await refresh_inherited_sessions(manager, lambda: True)
        assert not session.awaiting_maintenance_refresh
        assert session.status == SessionStatus.STOPPED and not session.background_recovery_enabled
        assert await manager.reconcile_wedged_running(now=time.time() + 3600) == 0
        resync.assert_not_called()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_pruned_dead_local_host_admits_inherited_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        sid = "pruned"
        db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        session = manager.get_session(sid)
        assert session is not None
        manager._host_index.register(HostRecord(sid, 9001, 21, 22))
        # A frontend without the refresh fence prunes the confirmed-dead Host first.
        monkeypatch.setattr(manager, "_rec_host_alive", lambda _: False)
        manager._prune_dead_hosts()
        assert HostIndex(tmp_path / "hosts" / "index.json").get(sid) is None
        session.awaiting_maintenance_refresh = True
        db.update_session_stopped(sid, time.time(), True)
        await refresh_inherited_sessions(manager, lambda: True)
        assert not session.awaiting_maintenance_refresh
        assert session.status == SessionStatus.STOPPED
    finally:
        db.close()


@pytest.mark.asyncio
async def test_pending_refresh_does_not_fence_sessions_this_frontend_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    try:
        for sid in ("inherited", "retained-client"):
            db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
        manager = SessionManager(db, read_only_rehydrate=True)
        for session in manager.list_sessions():
            session.awaiting_maintenance_refresh = True
        retained = manager.get_session("retained-client")
        assert retained is not None
        retained.client = cast(Any, Mock(is_running=False, session_host_client=None))
        resynced: list[str] = []

        async def record(sid: str, *args: object, **kwargs: object) -> None:
            resynced.append(sid)

        monkeypatch.setattr(manager, "resync_session", record)
        await manager.reconcile_wedged_running(now=time.time() + 3600)
        assert resynced == ["retained-client"]
    finally:
        db.close()
