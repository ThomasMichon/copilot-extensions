"""A passive cutover start loads sessions only once it owns them.

The passive frontend starts beside a predecessor that still serves the same
sessions. Until the routing table names it active and the predecessor has
exited it must not reconcile session rows, interrupt turns or reattach hosts;
afterwards it runs the ordinary cold start exactly once.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from zdd.diagnostics import process_start_time

from agent_bridge import deferred_cold_start
from agent_bridge.app import create_app
from agent_bridge.db import Database
from agent_bridge.deferred_cold_start import DeferredColdStart, maintenance_blocker
from agent_bridge.events import EventLog
from agent_bridge.models import ServiceConfig
from agent_bridge.placement_admission import norm_path
from agent_bridge.session_manager import SessionManager, session_manager_from_config
from agent_bridge.session_state import publish
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

PORT = 43210


@pytest.fixture(autouse=True)
def _isolate_local_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    projects = tmp_path / "nonexistent-projects.yaml"
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(projects))


@pytest.fixture
def reattach_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    async def fake_reattach(self: SessionManager, *args: Any, **kwargs: Any) -> int:
        calls.append(len(self.list_sessions()))
        return 0

    monkeypatch.setattr(SessionManager, "reattach_session_hosts", fake_reattach)
    return calls


@pytest.fixture
def predecessor() -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    yield proc
    proc.kill()
    proc.wait()


def _seed(path: Path) -> None:
    db = Database(path)
    now = time.time()
    db.create_session("s1", "test", None, ".", "local", "running", now)
    db.create_turn("s1", 0, "hello", now)
    EventLog(db=db, session_id="s1").append("user_message", {"content": "hello"})
    db.flush()
    db.close()


def _snapshot(db: Database) -> tuple[str, object, list[str]]:
    db.flush()
    row = db.get_session("s1")
    turn = db.get_turn("s1", 0)
    events = [event["event_type"] for event in db.get_events("s1")]
    assert row is not None and turn is not None
    return row["status"], turn["stop_reason"], events


def _assert_cold_started(db: Database) -> None:
    status, stop_reason, events = _snapshot(db)
    assert status == "stopped"
    assert stop_reason == "interrupted"
    assert events[-2:] == ["turn_complete", "session_state_changed"]


def _endpoint(pid: int, port: int) -> dict[str, object]:
    start = process_start_time(pid)
    return {"bind": "127.0.0.1", "port": port, "pid": pid, "process_start_time": start}


def _write_routing(
    root: Path, active: dict[str, object], previous: dict[str, object] | None = None,
) -> None:
    table = {"active": active, **({"previous": previous} if previous is not None else {})}
    (root / "active.json").write_text(json.dumps(table), encoding="utf-8")


def _runtime_root() -> Path:
    return Path(os.environ["AGENT_BRIDGE_CONFIG_DIR"])


def _app(tmp_path: Path, *, passive: bool) -> FastAPI:
    cfg = ServiceConfig(
        port=0, bind="127.0.0.1", db_path=str(tmp_path / "test.db"), enable_credential_relay=False,
    )
    app = create_app(config=cfg, token="test-token")
    if passive:
        app.state.passive = True
        app.state.bound_port = PORT
    return app


def _client(app: FastAPI) -> TestClient:
    scheme = "Be" + "arer"
    return TestClient(app, headers={"Authorization": scheme + " " + "test-token"})


def _wait(predicate: Callable[[], bool], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def test_passive_start_waits_for_predecessor_exit_then_cold_starts_once(
    tmp_path: Path, predecessor: subprocess.Popen[bytes], reattach_calls: list[int],
) -> None:
    _seed(tmp_path / "test.db")
    me, old = _endpoint(os.getpid(), PORT), _endpoint(predecessor.pid, PORT + 1)
    _write_routing(_runtime_root(), me, old)
    app = _app(tmp_path, passive=True)
    with _client(app) as client:
        before = _snapshot(app.state.db)
        time.sleep(2.5)  # several 1 s heartbeat ticks while the predecessor lives

        assert _snapshot(app.state.db) == before
        assert before[0] == "running" and before[1] is None
        assert reattach_calls == []
        for response in (
            client.get("/api/v1/sessions"),
            client.get("/api/v1/sessions/s1"),
            client.post("/api/v1/session-hosts/reattach"),
        ):
            assert response.status_code == 503
            assert "draining" in response.json()["detail"]
            assert response.json()["code"] == "sessions_loading"
            assert response.headers["retry-after"] == "1"
        # A handshake refused before accept is an HTTP denial, not a 1013 close.
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect("/acp/session/s1") as ws:
                ws.receive_text()
        assert denied.value.status_code == 503
        assert denied.value.json()["code"] == "sessions_loading"
        assert denied.value.headers["retry-after"] == "1"
        health = client.get("/health").json()
        assert health["sessions_loaded"] is False
        assert health["sessions_load_reason"] == "predecessor still running"

        predecessor.kill()
        predecessor.wait()
        assert _wait(lambda: client.get("/health").json()["sessions_loaded"] is True)

        _assert_cold_started(app.state.db)
        assert reattach_calls == [1]  # one reattach, after the sessions were loaded
        response = client.get("/api/v1/sessions/s1")
        assert response.status_code == 200 and response.json()["status"] == "stopped"
        time.sleep(2.5)
        assert reattach_calls == [1]


def test_unloaded_refusals_check_credentials_first(
    tmp_path: Path, predecessor: subprocess.Popen[bytes],
) -> None:
    # Missing or wrong credentials stay a terminal rejection while unloaded;
    # only an authenticated request gets the retryable loading refusal.
    _write_routing(
        _runtime_root(), _endpoint(os.getpid(), PORT), _endpoint(predecessor.pid, PORT + 1),
    )
    app = _app(tmp_path, passive=True)
    scheme = "Be" + "arer"
    with TestClient(app) as client:
        assert client.get("/api/v1/sessions").status_code == 401
        for path in ("/acp/session/s1", "/acp/copilot"):
            for credentials in (
                {}, {"headers": {"Authorization": scheme + " wrong"}},
                {"subprotocols": ["bearer.wrong"]},
            ):
                with pytest.raises(WebSocketDisconnect) as closed:
                    with client.websocket_connect(path, **credentials):
                        pass
                assert type(closed.value) is WebSocketDisconnect  # not a loading denial
                assert closed.value.code == 1008
            with pytest.raises(WebSocketDenialResponse) as denied:
                with client.websocket_connect(path, subprotocols=["bearer.test-token"]):
                    pass
            assert denied.value.status_code == 503
            assert denied.value.json()["code"] == "sessions_loading"
        assert client.get("/health").json()["sessions_loaded"] is False


def test_non_passive_start_is_unchanged(tmp_path: Path, reattach_calls: list[int]) -> None:
    # Parity with the pre-deferral start: cold start at startup, sessions
    # served immediately, one background reattach.
    _seed(tmp_path / "test.db")
    app = _app(tmp_path, passive=False)
    with _client(app) as client:
        assert getattr(app.state, "deferred_cold_start", None) is None
        _assert_cold_started(app.state.db)
        assert client.get("/api/v1/sessions/s1").status_code == 200
        health = client.get("/health").json()
        assert "sessions_loaded" not in health and "sessions_load_reason" not in health
        assert _wait(lambda: reattach_calls == [1])


@pytest.fixture
def unloaded(tmp_path: Path) -> Iterator[SessionManager]:
    _seed(tmp_path / "unloaded.db")
    db = Database(tmp_path / "unloaded.db")
    yield SessionManager(db, defer_rehydrate=True)
    db.close()


def test_ownership_never_reached_never_loads(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
) -> None:
    warnings: list[str] = []
    blocked = "predecessor still running"
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: blocked)
    monkeypatch.setattr(
        deferred_cold_start.log, "warning", lambda msg, *args, **_: warnings.append(msg % args),
    )
    monkeypatch.setattr(DeferredColdStart, "OWNERSHIP_WARN_S", 0.0)
    deferred = DeferredColdStart(unloaded, Path("unused"), PORT)
    before = _snapshot(unloaded.db)

    async def attempts() -> list[bool]:
        return [await deferred.ensure_loaded() for _ in range(3)]

    assert asyncio.run(attempts()) == [False, False, False]
    assert not deferred.loaded and unloaded.list_sessions() == []
    assert deferred.reason == "ownership not reached within 0s: predecessor still running"
    assert len(warnings) == 1
    assert _snapshot(unloaded.db) == before and reattach_calls == []


def test_failed_load_stays_unloaded_and_retries_after_backoff(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
) -> None:
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    monkeypatch.setattr(DeferredColdStart, "LOAD_RETRY_BASE_S", 0.5)
    original = unloaded._rehydrate
    failures = [RuntimeError("boom")]
    loads: list[int] = []

    def flaky_rehydrate(*args: Any, **kwargs: Any) -> None:
        loads.append(1)
        original(*args, **kwargs)
        if failures:
            raise failures.pop()

    monkeypatch.setattr(unloaded, "_rehydrate", flaky_rehydrate)
    deferred = DeferredColdStart(unloaded, Path("unused"), PORT)

    async def scenario() -> tuple[bool, bool, bool, str | None, int]:
        first = await deferred.ensure_loaded()
        reason, count = deferred.reason, len(unloaded.list_sessions())
        backed_off = await deferred.ensure_loaded()  # within the backoff: no new load
        await asyncio.sleep(0.6)
        return first, backed_off, await deferred.ensure_loaded(), reason, count

    first, backed_off, second, reason, count = asyncio.run(scenario())
    assert (first, backed_off, reason, count) == (False, False, "load failed: boom", 0)
    assert len(loads) == 2
    assert second is True and deferred.loaded and deferred.settled
    assert [s.session_id for s in unloaded.list_sessions()] == ["s1"]
    assert reattach_calls == [1]
    _assert_cold_started(unloaded.db)


@pytest.mark.parametrize("failing", ["history", "status"])
def test_retried_load_records_the_restart_boundary_exactly_once(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
    failing: str,
) -> None:
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    monkeypatch.setattr(DeferredColdStart, "LOAD_RETRY_BASE_S", 0.0)
    failures = [RuntimeError("boom")]

    def fail_once(original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if failures:
                raise failures.pop()
            return original(*args, **kwargs)
        return wrapper

    if failing == "history":
        from_db = EventLog.from_db.__func__  # type: ignore[attr-defined]
        monkeypatch.setattr(EventLog, "from_db", classmethod(fail_once(from_db)))
    else:
        db = unloaded.db
        monkeypatch.setattr(db, "update_session_status", fail_once(db.update_session_status))
    deferred = DeferredColdStart(unloaded, Path("unused"), PORT)

    async def attempts() -> list[bool]:
        return [await deferred.ensure_loaded(), await deferred.ensure_loaded()]

    assert asyncio.run(attempts()) == [False, True]
    assert _snapshot(unloaded.db) == (
        "stopped", "interrupted", ["user_message", "turn_complete", "session_state_changed"],
    )
    terminal = [event["data"] for event in unloaded.db.get_events("s1")[1:]]
    assert terminal == [
        {"stop_reason": "interrupted"}, {"status": "stopped", "trigger": "daemon_restart"},
    ]
    assert reattach_calls == [1]


def test_retried_load_keeps_each_sessions_original_restart_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Attempt 1 normalizes one STARTING session to STOPPED, then fails on the
    # other's history. The retry must still resume both surviving Hosts when
    # each occupies its own placement, reserving 'starting' under the placement
    # guard and finalizing durable 'idle' status upon reattachment.
    db = Database(tmp_path / "two.db")
    for index, sid in enumerate(("s1", "s2")):
        placement = tmp_path / sid
        placement.mkdir()
        db.create_session(
            sid, "test", None, str(placement), "local", "starting", 100.0 + index,
            acp_session_id=f"acp-{sid}",
        )
    db.flush()
    mgr = SessionManager(db, defer_rehydrate=True, session_host_state_dir=str(tmp_path))
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    monkeypatch.setattr(DeferredColdStart, "LOAD_RETRY_BASE_S", 0.0)
    from_db = EventLog.from_db.__func__  # type: ignore[attr-defined]
    histories: list[str] = []

    def fail_second(cls: type[EventLog], db: Database, sid: str, /, **kwargs: Any) -> EventLog:
        histories.append(sid)
        if len(histories) == 2:
            raise RuntimeError("boom")
        return cast(EventLog, from_db(cls, db, sid, **kwargs))

    monkeypatch.setattr(EventLog, "from_db", classmethod(fail_second))
    records = [
        SimpleNamespace(
            session_id=sid, protocol_version=1, host_version="test", host_pid=123,
            child_pid=456, created_at=time.time(), resume_on_reattach=False, boundary="local",
        )
        for sid in ("s1", "s2")
    ]
    resumed: dict[str, bool] = {}
    reserved_status: dict[str, str | None] = {}

    async def attach(rec: Any, session: Any, **kwargs: Any) -> bool:
        row_in_guard = db.get_session(rec.session_id)
        reserved_status[rec.session_id] = row_in_guard["status"] if row_in_guard else None
        resumed[rec.session_id] = kwargs["send_resume"]
        new_status = cast(SessionStatus, kwargs["new_status"])
        publish(session, status=new_status)
        db.update_session_status(rec.session_id, new_status.value, time.time())
        return True

    monkeypatch.setattr(mgr, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(mgr, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(mgr, "_live_host_records", lambda: records)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_reattach_one", attach)
    deferred = DeferredColdStart(mgr, Path("unused"), PORT)

    async def attempts() -> tuple[bool, str | None, str | None, bool, int]:
        first_loaded = await deferred.ensure_loaded()
        db.flush()
        row1_after_first = db.get_session("s1")
        row2_after_first = db.get_session("s2")
        second_loaded = await deferred.ensure_loaded()
        return (
            first_loaded,
            row1_after_first["status"] if row1_after_first else None,
            row2_after_first["status"] if row2_after_first else None,
            second_loaded,
            await deferred.reattached(),
        )

    try:
        first_loaded, s1_mid, s2_mid, second_loaded, reattached = asyncio.run(attempts())
        assert (first_loaded, second_loaded, reattached) == (False, True, 2)
        mid = {"s1": s1_mid, "s2": s2_mid}
        assert mid[histories[0]] == "stopped" and mid[histories[1]] == "starting"
        assert len(histories) == 4  # one session restored before the failure
        assert reserved_status == {"s1": "starting", "s2": "starting"}
        for index, sid in enumerate(("s1", "s2")):
            session = mgr.get_session(sid)
            assert session is not None and session.restart_status == "starting"
            assert session.updated_at == 100.0 + index
            assert session.status is SessionStatus.IDLE
            row = db.get_session(sid)
            assert row is not None and row["status"] == "idle"
            assert [e["data"] for e in db.get_events(sid)] == [
                {"status": "stopped", "trigger": "daemon_restart"},
            ]
        assert resumed == {"s1": True, "s2": True}
    finally:
        db.close()


def test_deferred_cold_start_enforces_single_placement_across_surviving_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two surviving Hosts sharing one placement directory must not both reattach:
    # atomic placement admission accepts the first and leaves the second STOPPED.
    db = Database(tmp_path / "shared.db")
    shared = tmp_path / "shared"
    shared.mkdir()
    for index, sid in enumerate(("s1", "s2")):
        db.create_session(
            sid, "test", None, str(shared), "local", "starting", 100.0 + index,
            acp_session_id=f"acp-{sid}",
        )
    db.flush()
    mgr = SessionManager(db, defer_rehydrate=True, session_host_state_dir=str(tmp_path))
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    records = [
        SimpleNamespace(
            session_id=sid, protocol_version=1, host_version="test", host_pid=123,
            child_pid=456, created_at=time.time(), resume_on_reattach=False, boundary="local",
        )
        for sid in ("s1", "s2")
    ]
    resumed: dict[str, bool] = {}

    async def attach(rec: Any, session: Any, **kwargs: Any) -> bool:
        resumed[rec.session_id] = kwargs["send_resume"]
        new_status = cast(SessionStatus, kwargs["new_status"])
        publish(session, status=new_status)
        db.update_session_status(rec.session_id, new_status.value, time.time())
        return True

    monkeypatch.setattr(mgr, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(mgr, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(mgr, "_live_host_records", lambda: records)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_reattach_one", attach)
    deferred = DeferredColdStart(mgr, Path("unused"), PORT)

    async def scenario() -> tuple[bool, int]:
        loaded = await deferred.ensure_loaded()
        return loaded, await deferred.reattached()

    try:
        assert asyncio.run(scenario()) == (True, 1)
        assert resumed == {"s1": True}
        first, second = mgr.get_session("s1"), mgr.get_session("s2")
        assert first is not None and first.status is SessionStatus.IDLE
        assert second is not None and second.status is SessionStatus.STOPPED
        assert second.restart_status == "starting"
        row1, row2 = db.get_session("s1"), db.get_session("s2")
        assert row1 is not None and row1["status"] == "idle"
        assert row2 is not None and row2["status"] == "stopped"
        for sid in ("s1", "s2"):
            assert [e["data"] for e in db.get_events(sid)] == [
                {"status": "stopped", "trigger": "daemon_restart"},
            ]
    finally:
        db.close()


def test_deferred_cold_start_failed_reattach_releases_placement_and_restores_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "fail-reattach.db")
    work = tmp_path / "work"
    work.mkdir()
    db.create_session(
        "s1", "test", None, str(work), "local", "starting", 100.0, acp_session_id="acp-s1",
    )
    db.flush()
    mgr = SessionManager(db, defer_rehydrate=True, session_host_state_dir=str(tmp_path))
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    records = [
        SimpleNamespace(
            session_id="s1", protocol_version=1, host_version="test", host_pid=123,
            child_pid=456, created_at=time.time(), resume_on_reattach=False, boundary="local",
        )
    ]
    seen_in_guard: list[str | None] = []

    async def fail_attach(rec: Any, _session: Any, **_kwargs: Any) -> bool:
        row = db.get_session(rec.session_id)
        seen_in_guard.append(row["status"] if row else None)
        return False

    monkeypatch.setattr(mgr, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(mgr, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(mgr, "_live_host_records", lambda: records)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_reattach_one", fail_attach)
    deferred = DeferredColdStart(mgr, Path("unused"), PORT)

    async def scenario() -> tuple[bool, int]:
        loaded = await deferred.ensure_loaded()
        return loaded, await deferred.reattached()

    try:
        assert asyncio.run(scenario()) == (True, 0)
        assert seen_in_guard == ["starting"]
        session = mgr.get_session("s1")
        assert session is not None and session.status is SessionStatus.STOPPED
        row = db.get_session("s1")
        assert row is not None and row["status"] == "stopped"
        owned = db.execute_read(
            "SELECT worktree_id FROM worktree_ownership WHERE session_id=?", ("s1",),
        )
        assert owned == []
    finally:
        db.close()


def test_deferred_cold_start_defers_core_v2_reservation_reconciliation_until_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1")
    db_path = tmp_path / "v2-deferred.db"
    db = Database(db_path)
    legacy_dir = tmp_path / "legacy-work"
    v2_dir = tmp_path / "v2-interrupted"
    legacy_dir.mkdir()
    v2_dir.mkdir()
    now = time.time()
    db.create_session("s1", "legacy", None, str(legacy_dir), "local", "running", now)
    shadow = SpawnTarget(
        type="local", cwd=str(v2_dir), project="example",
        explicit_cwd=True, venue={"_core_v2_owned": True},
    )
    db.create_session(
        "v2-interrupted-1", "v2-interrupted-1", "example", str(v2_dir),
        "local", "starting", now, target_json=shadow.to_json(),
        placement_explicit_dir=norm_path(str(v2_dir)),
    )
    db.flush()
    cfg = ServiceConfig(
        port=0, bind="127.0.0.1", db_path=str(db_path), enable_credential_relay=False,
    )
    mgr = session_manager_from_config(
        db, cfg, session_host_state_dir=str(tmp_path / "hosts"), defer_rehydrate=True,
    )
    assert type(mgr).__name__ == "CoreV2SessionFacade"
    blocker: list[str | None] = ["predecessor still running"]
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: blocker[0])
    deferred = DeferredColdStart(mgr, Path("unused"), PORT)

    async def scenario() -> tuple[bool, str | None, bool, bool, int]:
        try:
            while_blocked = await deferred.ensure_loaded()
            db.flush()
            legacy_mid = db.get_session("s1")
            v2_mid_present = db.get_session("v2-interrupted-1") is not None
            blocker[0] = None
            after_ownership = await deferred.ensure_loaded()
            reattached = await deferred.reattached()
            return (
                while_blocked,
                legacy_mid["status"] if legacy_mid else None,
                v2_mid_present,
                after_ownership,
                reattached,
            )
        finally:
            shutdown = getattr(mgr, "shutdown_core_v2", None)
            if callable(shutdown):
                await shutdown()

    try:
        blocked, legacy_mid, v2_mid_present, loaded, reattached = asyncio.run(scenario())
        assert (blocked, legacy_mid, v2_mid_present) == (False, "running", True)
        assert (loaded, reattached) == (True, 0)
        legacy_row = db.get_session("s1")
        assert legacy_row is not None and legacy_row["status"] == "stopped"
        assert db.get_session("v2-interrupted-1") is None
    finally:
        db.close()


def test_failed_load_backoff_saturates_after_many_failures(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
) -> None:
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)

    def failing_rehydrate(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(unloaded, "_rehydrate", failing_rehydrate)
    deferred = DeferredColdStart(unloaded, Path("unused"), PORT)
    deferred._failures = 1024  # the next failure's 2.0 * 2 ** 1024 overflows a float

    started = time.monotonic()
    assert asyncio.run(deferred.ensure_loaded()) is False
    assert deferred.reason == "load failed: boom" and deferred._failures == 1025
    assert started < deferred._retry_at <= time.monotonic() + DeferredColdStart.LOAD_RETRY_MAX_S
    assert not deferred.loaded and reattach_calls == []


def test_shutdown_cancels_in_flight_deferred_reattach_before_releasing_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import app as app_module
    from agent_bridge.app_supersession import release_own_host_claims as release

    events: list[str] = []

    async def slow_reattach(self: SessionManager, *args: Any, **kwargs: Any) -> int:
        events.append("reattach")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("reattach-cancelled")
            raise
        events.append("claimed")
        return 0

    def recording_release(mgr: SessionManager) -> None:
        events.append("release")
        release(mgr)

    monkeypatch.setattr(SessionManager, "reattach_session_hosts", slow_reattach)
    monkeypatch.setattr(app_module, "release_own_host_claims", recording_release)
    monkeypatch.setattr(DeferredColdStart, "REATTACH_WAIT_S", 0.1)
    _seed(tmp_path / "test.db")
    _write_routing(_runtime_root(), _endpoint(os.getpid(), PORT))
    app = _app(tmp_path, passive=True)
    with _client(app) as client:
        assert _wait(lambda: client.get("/health").json()["sessions_loaded"] is True)
        assert events == ["reattach"]  # loaded and serving; the reattach is in flight
    assert events == ["reattach", "reattach-cancelled", "release"]


def test_shutdown_endpoint_cancels_deferred_reattach_before_releasing_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def slow_reattach(self: SessionManager, *args: Any, **kwargs: Any) -> int:
        events.append("reattach")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("reattach-cancelled")
            raise
        events.append("claimed")
        return 0

    monkeypatch.setattr(SessionManager, "reattach_session_hosts", slow_reattach)
    monkeypatch.setattr(DeferredColdStart, "REATTACH_WAIT_S", 0.1)
    _seed(tmp_path / "test.db")
    _write_routing(_runtime_root(), _endpoint(os.getpid(), PORT))
    app = _app(tmp_path, passive=True)
    with _client(app) as client:
        assert _wait(lambda: client.get("/health").json()["sessions_loaded"] is True)
        index = app.state.session_manager._host_index
        release_all: Callable[[str], list[str]] = index.release_all

        def recording_release_all(generation: str) -> list[str]:
            events.append("release")
            return release_all(generation)

        monkeypatch.setattr(index, "release_all", recording_release_all)
        app.state.uvicorn_server = SimpleNamespace(should_exit=False)
        response = client.post("/api/v1/shutdown")
        assert response.status_code == 200 and response.json()["shutting_down"] is True
        assert events == ["reattach", "reattach-cancelled", "release"]

        async def late_reattach(self: SessionManager, *args: Any, **kwargs: Any) -> int:
            events.append("late-reattach")
            return 1

        # The cancelled deferred reattach leaves the loader settled; a later
        # request must still be refused rather than claim a released Host.
        monkeypatch.setattr(SessionManager, "reattach_session_hosts", late_reattach)
        refused = client.post("/api/v1/session-hosts/reattach")
        assert refused.status_code == 503 and "shutting down" in refused.json()["detail"]
        assert events == ["reattach", "reattach-cancelled", "release"]


def test_deferred_load_keeps_the_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = EventLog.from_db
    original_reattach = SessionManager.reattach_session_hosts
    loading, release, reattaching = threading.Event(), threading.Event(), threading.Event()
    on_loop: list[str] = []
    reattached: list[int] = []

    def slow_history(cls: type[EventLog], db: Database, sid: str, /, **kwargs: Any) -> EventLog:
        # Stands in for rebuilding a large retained history.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loading.set()
            release.wait(10)
        else:
            on_loop.append(sid)
            time.sleep(2.0)
        return original(db, sid, **kwargs)

    async def real_reattach(self: SessionManager, *args: Any, **kwargs: Any) -> int:
        reattaching.set()
        count = await original_reattach(self, *args, **kwargs)
        reattached.append(count)
        return count

    monkeypatch.setattr(EventLog, "from_db", classmethod(slow_history))
    monkeypatch.setattr(SessionManager, "reattach_session_hosts", real_reattach)
    _seed(tmp_path / "test.db")
    _write_routing(_runtime_root(), _endpoint(os.getpid(), PORT))
    app = _app(tmp_path, passive=True)
    with _client(app) as client:
        assert app.state.session_manager._host_index is not None
        assert loading.wait(10)
        started = time.monotonic()
        health = client.get("/health").json()
        refused = client.get("/api/v1/sessions/s1")
        elapsed = time.monotonic() - started
        release.set()
        assert elapsed < 2.0
        assert health["sessions_loaded"] is False
        assert refused.status_code == 503 and refused.json()["code"] == "sessions_loading"
        # The real Session-Host reattach follows the load on the serving loop.
        assert reattaching.wait(10)
        started = time.monotonic()
        client.get("/health")
        assert time.monotonic() - started < 1.0
        assert _wait(lambda: client.get("/health").json()["sessions_loaded"] is True)
        _assert_cold_started(app.state.db)
        assert client.get("/api/v1/sessions/s1").status_code == 200
        assert reattached == [0]
        assert on_loop == []


def test_close_waits_for_the_load_thread(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
) -> None:
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    original = unloaded._rehydrate
    loading, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_rehydrate(*args: Any, **kwargs: Any) -> None:
        loading.set()
        release.wait(10)
        original(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(unloaded, "_rehydrate", slow_rehydrate)
    deferred = DeferredColdStart(unloaded, Path("unused"), PORT)

    async def scenario() -> tuple[bool, bool, bool]:
        loader = asyncio.ensure_future(deferred.ensure_loaded())
        assert await asyncio.to_thread(loading.wait, 10)
        bystander = asyncio.ensure_future(deferred.ensure_loaded())
        await asyncio.sleep(0)
        bystander.cancel()
        await asyncio.wait([bystander])
        assert bystander.cancelled() and not loader.done()  # a caller's own cancel propagates
        closer = asyncio.ensure_future(deferred.close())
        await asyncio.sleep(0.2)
        waiting = not closer.done()
        release.set()
        await closer
        return waiting, finished.is_set(), await loader

    waiting, done, loaded = asyncio.run(scenario())
    assert waiting and done  # close() outwaited the load thread
    assert loaded is False  # the caller sees "not loaded", not a cancellation
    assert not deferred.loaded and unloaded.list_sessions() == [] and reattach_calls == []


def test_deferred_load_never_starts_while_shutting_down(
    unloaded: SessionManager, monkeypatch: pytest.MonkeyPatch, reattach_calls: list[int],
) -> None:
    monkeypatch.setattr(deferred_cold_start, "maintenance_blocker", lambda *_: None)
    before = _snapshot(unloaded.db)
    stopping = DeferredColdStart(unloaded, Path("unused"), PORT, shutting_down=lambda: True)
    closed = DeferredColdStart(unloaded, Path("unused"), PORT)

    async def scenario() -> list[bool]:
        await closed.close()
        await closed.close()  # idempotent, and safe when nothing was started
        return [await stopping.ensure_loaded(), await closed.ensure_loaded()]

    assert asyncio.run(scenario()) == [False, False]
    assert not stopping.loaded and not closed.loaded
    assert unloaded.list_sessions() == [] and reattach_calls == []
    assert _snapshot(unloaded.db) == before


def test_maintenance_blocker_requires_active_self_and_exited_predecessor(
    tmp_path: Path, predecessor: subprocess.Popen[bytes],
) -> None:
    me = _endpoint(os.getpid(), PORT)
    assert maintenance_blocker(tmp_path, PORT) == "no routing table"
    _write_routing(tmp_path, me)
    assert maintenance_blocker(tmp_path, PORT) is None
    assert maintenance_blocker(tmp_path, PORT + 1) == "not the routing active endpoint"
    _write_routing(tmp_path, _endpoint(predecessor.pid, PORT), me)
    assert maintenance_blocker(tmp_path, PORT) == "not the routing active endpoint"
    alive = _endpoint(predecessor.pid, PORT + 1)
    _write_routing(tmp_path, me, alive)
    assert maintenance_blocker(tmp_path, PORT) == "predecessor still running"
    _write_routing(tmp_path, me, {"bind": "127.0.0.1", "port": PORT + 1})
    assert maintenance_blocker(tmp_path, PORT) == "predecessor identity unavailable"
    predecessor.kill()
    predecessor.wait()
    _write_routing(tmp_path, me, alive)
    assert maintenance_blocker(tmp_path, PORT) is None
    (tmp_path / "active.json").write_text("{not json", encoding="utf-8")
    assert (maintenance_blocker(tmp_path, PORT) or "").startswith("routing unreadable:")
