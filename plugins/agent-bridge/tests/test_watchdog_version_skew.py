"""Regression coverage for watchdog slot selection and stale-daemon recovery."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_bridge
from agent_bridge import app as bridge_app, retained_worktree_resume, runtime_version
from agent_bridge import service_process_cli as service
from agent_bridge import service_process_identity as identity
from agent_bridge import source_start, worktree_native_resume
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.install_paths import CONFIG_DIR_ENV, INSTALL_DIR_ENV
from agent_bridge.models import ServiceConfig
from agent_bridge.provider_refresh_diagnostics import detect_version_skew
from agent_bridge.routes import sessions
from agent_bridge.serving_reconcile import ServingReconcileError
from agent_bridge.session_manager import (
    ProviderTargetRefreshError, Session, SessionManager, session_manager_from_config,
)
from agent_bridge.session_status import SessionStatus
from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY, SpawnTarget

_RUNNING = "1.0"
_SELECTED = "2.0"
_PYTHON = Path("Scripts", "python.exe") if os.name == "nt" else Path("bin", "python")


def _slot(root: Path, version: str, *, modern: bool = True, complete: bool = True) -> Path:
    directory = root / "versions" / version
    python = (directory / ".venv" if modern else directory) / _PYTHON
    python.parent.mkdir(parents=True)
    python.touch()
    if complete:
        (directory / ".install-complete.json").write_text(json.dumps({"version": version}))
    return python


@pytest.mark.parametrize("modern", [True, False])
def test_selected_slot_python(tmp_path: Path, modern: bool) -> None:
    python = _slot(tmp_path, _SELECTED, modern=modern)
    (tmp_path / "current-version").write_text(f" {_SELECTED}\n", encoding="utf-8-sig")
    assert source_start.resolve_selected_slot_python(tmp_path) == str(python)


def test_bootstrap_slot_python(tmp_path: Path) -> None:
    bootstrap = tmp_path / "scripts" / "versioned_runtime.py"
    bootstrap.parent.mkdir()
    bootstrap.write_text(
        "def slot_python(root, version): return root / ('custom-python-' + version)\n"
        "def is_complete(root, version): return version == '2.0'\n",
        encoding="utf-8",
    )
    python = tmp_path / "custom-python-2.0"
    python.touch()
    (tmp_path / "current-version").write_text(_SELECTED, encoding="utf-8")
    assert source_start.resolve_selected_slot_python(tmp_path) == str(python)


def test_incomplete_selected_slot_falls_back_to_last_known_good(tmp_path: Path) -> None:
    _slot(tmp_path, _SELECTED, complete=False)
    python = _slot(tmp_path, _RUNNING, modern=False)
    (tmp_path / "current-version").write_text(_SELECTED)
    (tmp_path / "last-known-good").write_text(_RUNNING)
    assert source_start.resolve_selected_slot_python(tmp_path) == str(python)
    assert detect_version_skew(None, running_version=_RUNNING, install_root=tmp_path) is None


@pytest.mark.parametrize("current_marker", [None, "", "   \n"])
def test_missing_or_blank_current_version_uses_last_known_good(
    tmp_path: Path, current_marker: str | None,
) -> None:
    lkg_python = _slot(tmp_path, _SELECTED)
    (tmp_path / "last-known-good").write_text(f" {_SELECTED}\n", encoding="utf-8-sig")
    if current_marker is not None:
        (tmp_path / "current-version").write_text(current_marker, encoding="utf-8")
    assert source_start.resolve_selected_slot_python(tmp_path) == str(lkg_python)
    assert detect_version_skew(None, running_version=_RUNNING, install_root=tmp_path) == (
        _RUNNING, _SELECTED,
    )
    with pytest.raises(ServingReconcileError, match="executing runtime is no longer selected"):
        source_start._check_ordinary_selection(tmp_path, _RUNNING)
    source_start._check_ordinary_selection(tmp_path, _SELECTED)


@pytest.mark.parametrize("marker", [None, "", _SELECTED])
def test_no_usable_selected_slot_uses_caller_python(tmp_path: Path, marker: str | None) -> None:
    if marker is not None:
        (tmp_path / "current-version").write_text(marker)
    assert source_start.resolve_selected_slot_python(tmp_path) == sys.executable
    assert source_start.resolve_selected_slot_python(tmp_path, fallback="caller") == "caller"


@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("active_port", [8911, 8912])
def test_watchdog_replacement_launches_selected_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, active_port: int,
) -> None:
    install_root = tmp_path / "install"
    config_root = tmp_path / "config"
    install_root.mkdir()
    config_root.mkdir()
    selected = _slot(install_root, _SELECTED)
    (install_root / "current-version").write_text(_SELECTED)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(install_root))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_root))
    start = Mock()
    monkeypatch.setattr(service, "_core", lambda: SimpleNamespace(
        _INSTALL_DIR=str(config_root), _spawn_detached_argv=start,
    ))
    windows = platform == "win32"
    monkeypatch.setattr(service, "os", SimpleNamespace(name="nt" if windows else "posix", path=os.path))
    monkeypatch.setattr(identity, "sys", SimpleNamespace(platform=platform))
    service._spawn_watchdog_replacement(
        delay=0, start_args=[
            "start", "--serving-launch-id", "old", "--passive", "--port", "8911",
            "--serving-launch-id=old",
        ], active_port=active_port,
    )
    (argv,), _ = start.call_args
    assert argv[:2] == [str(selected), "-c"]
    expected = ["start", "--port", "8911"]
    if active_port != 8911:
        expected.insert(1, "--passive")
    assert argv[3:] == ["0", *expected]

    execv = Mock()
    run_module = Mock()
    child_sys = SimpleNamespace(executable=str(selected), argv=argv[2:])
    child_modules = {
        "os": SimpleNamespace(execv=execv),
        "sys": child_sys,
        "time": SimpleNamespace(sleep=Mock()),
        "runpy": SimpleNamespace(run_module=run_module),
    }
    def import_child_module(name: str, *args: object) -> SimpleNamespace:
        return child_modules[name]

    exec(argv[2], {"__builtins__": {"__import__": import_child_module, "float": float}})
    if windows:
        assert child_sys.argv == ["agent_bridge", *expected]
        run_module.assert_called_once_with("agent_bridge", run_name="__main__", alter_sys=True)
        assert identity.bridge_daemon_argv(["python.exe", *argv[1:]])
        execv.assert_not_called()
    else:
        execv.assert_called_once_with(str(selected), [str(selected), "-m", "agent_bridge", *expected])
        assert identity.bridge_daemon_argv(["python", *execv.call_args.args[1][1:]])
        run_module.assert_not_called()


def _session(db: Database, directory: Path, venue: dict[str, object], status: SessionStatus) -> Session:
    target = SpawnTarget(type="command", cwd=str(directory), venue=venue)
    session = Session("provider-session", "provider", target, agent_name="provider:example")
    session.status = status
    db.create_session(
        session.session_id, session.name, session.agent_name, target.cwd, target.type, status.value,
        time.time(), target_json=target.to_json(),
    )
    session.event_log = EventLog(db=db, session_id=session.session_id)
    return session


@pytest.mark.asyncio
async def test_stale_daemon_cannot_mutate_recovery_state(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config))
    running_marker = tmp_path / "running-version"
    running_marker.write_text("incumbent")
    active = config / "active.json"
    active.write_text("incumbent")
    _slot(tmp_path, _SELECTED)
    (tmp_path / "current-version").write_text(_SELECTED)
    session = _session(tmp_db, tmp_path, {}, SessionStatus.RUNNING)

    open_db = Mock(wraps=Database)
    manager = Mock(wraps=session_manager_from_config)
    write_running_version = Mock(wraps=runtime_version.write_running_version)
    reattach = AsyncMock()
    publish = Mock()
    monkeypatch.setattr(bridge_app, "Database", open_db)
    monkeypatch.setattr(bridge_app, "session_manager_from_config", manager)
    monkeypatch.setattr(runtime_version, "write_running_version", write_running_version)
    monkeypatch.setattr(SessionManager, "reattach_session_hosts", reattach)
    monkeypatch.setattr(source_start, "_publish_selected_route", publish)
    app = FastAPI()
    app.state.config = ServiceConfig(db_path=str(tmp_path / "test.db"))
    app.state.publish_on_ready = True
    with pytest.raises(ServingReconcileError, match="executing runtime is no longer selected"):
        async with bridge_app._lifespan(app):
            pytest.fail("stale daemon started")
    open_db.assert_not_called()
    manager.assert_not_called()
    write_running_version.assert_not_called()
    reattach.assert_not_awaited()
    publish.assert_not_called()
    row = tmp_db.get_session(session.session_id)
    assert row is not None and row["status"] == SessionStatus.RUNNING.value
    assert running_marker.read_text() == "incumbent"
    assert active.read_text() == "incumbent"


@pytest.mark.parametrize("failure", ["persisted", "selected", "missing", "invalid", "resolver"])
@pytest.mark.parametrize("route", ["resume", "resync", "turns", "worktree"])
def test_refresh_refusal_http_and_durable_event(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    route: str, failure: str,
) -> None:
    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    venue: dict[str, object] = {"kind": "provider"}
    reason = "missing_overrides"
    if failure == "selected":
        _slot(tmp_path, _SELECTED)
        (tmp_path / "current-version").write_text(_SELECTED)
    if failure in ("persisted", "invalid"):
        venue[REQUEST_OVERRIDES_KEY] = {"bridge_version": _SELECTED if failure == "persisted" else "malformed"}
        reason = "invalid_overrides"
    if failure == "resolver":
        venue[REQUEST_OVERRIDES_KEY] = {"env": {}, "copilot_args": []}
        reason = "resolver_error"
    session = _session(tmp_db, tmp_path, venue, SessionStatus.STOPPED)
    tmp_db.start_writer()
    resolver = SimpleNamespace(resolve_async=AsyncMock(side_effect=RuntimeError("private resolver detail")))
    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(resolver)

    async def refresh(*args: object, **kwargs: object) -> None:
        await manager._refresh_provider_target(session)

    for method in ("resume_session", "resync_session", "submit_prompt"):
        monkeypatch.setattr(manager, method, refresh)
    monkeypatch.setattr(retained_worktree_resume, "resume", refresh)
    app = FastAPI()
    app.include_router(sessions.router)
    app.include_router(worktree_native_resume.router)
    app.state.db = tmp_db
    app.state.resolver = resolver
    app.state.session_manager = manager
    path = f"/api/v1/sessions/{session.session_id}/{route}"
    if route == "worktree":
        path = "/api/v1/worktrees/example/resume/acp"
    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="agent-bridge"):
        response = client.post(path, json={"prompt": "test"} if route == "turns" else None)
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    if route == "worktree":
        assert detail["reason"] == "provider_target_unavailable"
        detail = detail["detail"]
    records = [r for r in caplog.records if "Provider target refresh" in r.getMessage()]
    assert len(records) == 1 and reason in records[0].getMessage()
    assert "private resolver detail" not in response.text
    reader = Database(tmp_path / "test.db")
    try:
        (event,) = reader.get_events(session.session_id)
    finally:
        reader.close()
    assert event["event_type"] == "provider_target_refresh_failed"
    if failure in ("persisted", "selected"):
        assert "version skew" in records[0].getMessage()
        assert detail == (
            "Daemon version skew: running agent-bridge 1.0 cannot safely refresh a session "
            "expecting 2.0; run 'agent-bridge service restart' to activate the current version."
        )
        assert event["data"] == {
            "reason": "version_skew", "detail_reason": reason, "running_version": _RUNNING,
            "expected_version": _SELECTED, "remediation": "agent-bridge service restart",
        }
    else:
        assert detail == ProviderTargetRefreshError.public_message
        assert event["data"] == {"reason": reason}


@pytest.mark.asyncio
@pytest.mark.usefixtures("permitted_provider_hosting")
async def test_start_session_persists_bridge_version_for_skew_detection(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock, patch

    from agent_bridge.provider_refresh_diagnostics import BRIDGE_VERSION_KEY

    _slot(tmp_path, _RUNNING)
    (tmp_path / "current-version").write_text(_RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(agent_bridge, "__version__", _SELECTED)

    mock_acp = MagicMock()
    mock_acp.initialize = AsyncMock(return_value={})
    mock_acp.new_session = AsyncMock(return_value={"sessionId": "acp-1"})
    mock_acp.start_reader = MagicMock()
    mock_acp.on_notification = MagicMock()
    mock_acp.on_request = MagicMock()
    mock_acp.on_disconnect = MagicMock()
    mock_acp.close = AsyncMock()
    mock_proc = MagicMock()
    mock_proc.pid = 424242
    mock_proc.returncode = None
    mock_proc.terminate = MagicMock()
    mock_proc.kill = MagicMock()
    mock_proc.wait = AsyncMock(return_value=0)

    target = SpawnTarget(
        type="command", cwd=str(tmp_path), spawn_command=["echo", "acp"],
        venue={"kind": "provider"},
    )
    manager = SessionManager(tmp_db, defer_rehydrate=True)
    with patch("agent_bridge.session_manager.spawn", AsyncMock(return_value=mock_proc)), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp):
        session = await manager.start_session(target, agent_name="provider:example")

    overrides = (session.target.venue or {}).get(REQUEST_OVERRIDES_KEY)
    assert isinstance(overrides, dict)
    assert overrides.get(BRIDGE_VERSION_KEY) == _SELECTED
    row = tmp_db.get_session(session.session_id)
    assert row is not None and isinstance(row.get("target_json"), str)
    persisted_target = SpawnTarget.from_json(row["target_json"])
    persisted_overrides = (persisted_target.venue or {}).get(REQUEST_OVERRIDES_KEY)
    assert isinstance(persisted_overrides, dict)
    assert persisted_overrides.get(BRIDGE_VERSION_KEY) == _SELECTED

    # Also verify local controller-origin provenance carries bridge_version.
    from agent_bridge.venue_plugins import with_controller_origin

    local_target = with_controller_origin(
        SpawnTarget(type="local", cwd=str(tmp_path), venue={"newer_key": True}),
        "affinity",
        caller_session_id="caller-1",
    )
    local_overrides = (local_target.venue or {}).get(REQUEST_OVERRIDES_KEY)
    assert isinstance(local_overrides, dict)
    assert local_overrides.get(BRIDGE_VERSION_KEY) == _SELECTED

    # Simulate an older daemon matching current-version encountering a refresh refusal
    # for both the created provider session and a newer local-origin metadata shape.
    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    session.status = SessionStatus.STOPPED
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock(side_effect=RuntimeError("schema mismatch"))))
    with pytest.raises(ProviderTargetRefreshError) as exc_info:
        await manager._refresh_provider_target(session)
    assert exc_info.value.public_message == (
        "Daemon version skew: running agent-bridge 1.0 cannot safely refresh a session "
        "expecting 2.0; run 'agent-bridge service restart' to activate the current version."
    )
    local_session = _session(tmp_db, tmp_path, dict(local_target.venue or {}), SessionStatus.STOPPED)
    with pytest.raises(ProviderTargetRefreshError) as local_exc:
        await manager._refresh_provider_target(local_session)
    assert local_exc.value.public_message == (
        "Daemon version skew: running agent-bridge 1.0 cannot safely refresh a session "
        "expecting 2.0; run 'agent-bridge service restart' to activate the current version."
    )


@pytest.mark.asyncio
async def test_refresh_diagnostics_flush_does_not_block_event_loop(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    from agent_bridge import provider_refresh_diagnostics as diagnostics

    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(diagnostics, "_FLUSH_TIMEOUT_S", 0.25)

    first_flush_entered = threading.Event()
    release = threading.Event()
    flush_calls = 0

    def slow_flush(*, session_id: str | None = None) -> None:
        nonlocal flush_calls
        flush_calls += 1
        if flush_calls == 1:
            first_flush_entered.set()
            release.wait(timeout=5.0)

    monkeypatch.setattr(tmp_db, "flush", slow_flush)
    session = _session(tmp_db, tmp_path, {"kind": "provider"}, SessionStatus.STOPPED)
    assert session.event_log is not None and session.event_log.latest_id == 0
    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock()))

    heartbeats_during_first_flush = 0

    async def concurrent_probe() -> None:
        nonlocal heartbeats_during_first_flush
        while not first_flush_entered.is_set():
            await asyncio.sleep(0.01)
        while not release.is_set() and heartbeats_during_first_flush < 3:
            heartbeats_during_first_flush += 1
            await asyncio.sleep(0.01)

    probe_task = asyncio.create_task(concurrent_probe())
    try:
        with pytest.raises(ProviderTargetRefreshError) as exc_info:
            await manager._refresh_provider_target(session)
        assert first_flush_entered.is_set(), "expected first EventLog.append() flush to run"
        assert heartbeats_during_first_flush >= 3, "event loop was blocked during first flush"
        assert flush_calls == 1, "bounded timeout should fire while first flush is still blocked"
        assert exc_info.value.public_message == ProviderTargetRefreshError.public_message
    finally:
        release.set()
        await probe_task
        await asyncio.to_thread(diagnostics.shutdown_refresh_diagnostics, tmp_db)


@pytest.mark.asyncio
async def test_repeated_refresh_refusals_do_not_exhaust_shared_executor(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    from agent_bridge import provider_refresh_diagnostics as diagnostics

    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(diagnostics, "_FLUSH_TIMEOUT_S", 0.05)

    first_flush_entered = threading.Event()
    release = threading.Event()
    flush_calls = 0

    def stalled_flush(*, session_id: str | None = None) -> None:
        nonlocal flush_calls
        flush_calls += 1
        first_flush_entered.set()
        release.wait(timeout=5.0)

    def _echo(idx: int) -> int:
        return idx

    monkeypatch.setattr(tmp_db, "flush", stalled_flush)
    session = _session(tmp_db, tmp_path, {"kind": "provider"}, SessionStatus.STOPPED)
    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock()))

    try:
        for _ in range(12):
            with pytest.raises(ProviderTargetRefreshError) as exc_info:
                await manager._refresh_provider_target(session)
            assert exc_info.value.public_message == ProviderTargetRefreshError.public_message

        assert first_flush_entered.is_set()
        results = await asyncio.wait_for(
            asyncio.gather(*(asyncio.to_thread(_echo, i) for i in range(16))),
            timeout=2.0,
        )
        assert results == list(range(16))
        persister = diagnostics._persister_for(tmp_db)
        assert persister is not None and persister.inflight <= diagnostics._MAX_PENDING_PERSISTS
    finally:
        release.set()
        await asyncio.to_thread(diagnostics.shutdown_refresh_diagnostics, tmp_db)


@pytest.mark.asyncio
async def test_shutdown_settles_timed_out_persistence_before_database_close(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    from agent_bridge import app_lifecycle
    from agent_bridge import provider_refresh_diagnostics as diagnostics

    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(diagnostics, "_FLUSH_TIMEOUT_S", 0.05)

    first_flush_entered = threading.Event()
    release = threading.Event()
    real_flush = tmp_db.flush
    real_close = tmp_db.close
    events_order: list[str] = []
    append_calls = 0

    assert tmp_db is not None
    session = _session(tmp_db, tmp_path, {"kind": "provider"}, SessionStatus.STOPPED)
    assert session.event_log is not None
    real_append = session.event_log.append

    def tracked_append(event_type: str, data: dict[str, Any]) -> Any:
        nonlocal append_calls
        append_calls += 1
        return real_append(event_type, data)

    def blocked_first_flush(*, session_id: str | None = None) -> None:
        if not first_flush_entered.is_set():
            first_flush_entered.set()
            release.wait(timeout=5.0)
            events_order.append("job1_finished")
        real_flush(session_id=session_id)

    def tracked_close() -> None:
        events_order.append("db_closed")
        real_close()

    tmp_db.start_writer()
    monkeypatch.setattr(session.event_log, "append", tracked_append)
    monkeypatch.setattr(tmp_db, "flush", blocked_first_flush)
    monkeypatch.setattr(tmp_db, "close", tracked_close)

    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock()))

    # Job 1 enters blocked flush and times out; job 2 is queued behind it.
    with pytest.raises(ProviderTargetRefreshError):
        await manager._refresh_provider_target(session)
    with pytest.raises(ProviderTargetRefreshError):
        await manager._refresh_provider_target(session)
    assert first_flush_entered.is_set()

    shutdown_task = asyncio.create_task(app_lifecycle.close_database(tmp_db))
    await asyncio.sleep(0.05)
    assert not shutdown_task.done(), "close_database must wait for running persistence job"

    release.set()
    await asyncio.wait_for(shutdown_task, timeout=5.0)

    assert events_order == ["job1_finished", "db_closed"]
    assert append_calls == 1, "queued persistence job must be cancelled on shutdown"
    assert not app_lifecycle.writer_running(tmp_db)

    # Post-shutdown refresh refusal must refuse persistence and never restart the writer.
    with pytest.raises(ProviderTargetRefreshError):
        await manager._refresh_provider_target(session)
    assert append_calls == 1
    assert not app_lifecycle.writer_running(tmp_db)


@pytest.mark.asyncio
async def test_cancelled_close_database_still_settles_diagnostics_and_closes_db(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    from agent_bridge import app_lifecycle
    from agent_bridge import provider_refresh_diagnostics as diagnostics

    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(diagnostics, "_FLUSH_TIMEOUT_S", 0.05)

    first_flush_entered = threading.Event()
    release = threading.Event()
    real_flush = tmp_db.flush
    real_close = tmp_db.close
    events_order: list[str] = []

    def blocked_first_flush(*, session_id: str | None = None) -> None:
        if not first_flush_entered.is_set():
            first_flush_entered.set()
            release.wait(timeout=5.0)
            events_order.append("job1_finished")
        real_flush(session_id=session_id)

    def tracked_close() -> None:
        events_order.append("db_closed")
        real_close()

    tmp_db.start_writer()
    session = _session(tmp_db, tmp_path, {"kind": "provider"}, SessionStatus.STOPPED)
    monkeypatch.setattr(tmp_db, "flush", blocked_first_flush)
    monkeypatch.setattr(tmp_db, "close", tracked_close)

    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock()))
    with pytest.raises(ProviderTargetRefreshError):
        await manager._refresh_provider_target(session)
    assert first_flush_entered.is_set()

    shutdown_task = asyncio.create_task(app_lifecycle.close_database(tmp_db))
    await asyncio.sleep(0.05)
    shutdown_task.cancel()
    await asyncio.sleep(0.05)
    assert not shutdown_task.done(), "cancelled close_database must still wait for settling"

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown_task, timeout=5.0)

    assert events_order == ["job1_finished", "db_closed"]
    assert not app_lifecycle.writer_running(tmp_db)


@pytest.mark.asyncio
async def test_placement_drift_refusal_records_diagnostics_and_version_skew(
    tmp_path: Path, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_bridge import provider_creation
    from agent_bridge.provider_refresh_diagnostics import BRIDGE_VERSION_KEY

    monkeypatch.setattr(agent_bridge, "__version__", _RUNNING)
    monkeypatch.setenv(INSTALL_DIR_ENV, str(tmp_path))
    venue: dict[str, object] = {
        "kind": "provider",
        REQUEST_OVERRIDES_KEY: {"env": {}, "copilot_args": [], BRIDGE_VERSION_KEY: _SELECTED},
    }
    session = _session(tmp_db, tmp_path, venue, SessionStatus.STOPPED)
    tmp_db.start_writer()
    resolved = SpawnTarget(type="command", cwd=str(tmp_path), venue={"kind": "provider"})
    manager = SessionManager(tmp_db, defer_rehydrate=True)
    manager.set_resolver(SimpleNamespace(resolve_async=AsyncMock(return_value=resolved)))

    def _drift(*_args: object, **_kwargs: object) -> None:
        raise ProviderTargetRefreshError("Keyed provider placement changed")

    monkeypatch.setattr(provider_creation, "assert_resume_placement", _drift)
    with caplog.at_level(logging.WARNING, logger="agent-bridge"):
        with pytest.raises(ProviderTargetRefreshError) as exc_info:
            await manager._refresh_provider_target(session)
    assert exc_info.value.public_message == (
        "Daemon version skew: running agent-bridge 1.0 cannot safely refresh a session "
        "expecting 2.0; run 'agent-bridge service restart' to activate the current version."
    )
    records = [r for r in caplog.records if "placement_changed" in r.getMessage()]
    assert len(records) == 1
    reader = Database(tmp_path / "test.db")
    try:
        (event,) = reader.get_events(session.session_id)
    finally:
        reader.close()
    assert event["event_type"] == "provider_target_refresh_failed"
    assert event["data"]["reason"] == "version_skew"
    assert event["data"]["detail_reason"] == "placement_changed"
