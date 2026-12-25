"""Private adoption must attest the actual retained SQLite connection."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, cast

import pytest
from fastapi import FastAPI
from zdd.private_protocol import Deadline, PrivateIPCError, Refusal
from zdd.private_receiver import Operation

from agent_bridge.app import create_app
from agent_bridge.db import Database
from agent_bridge.db_adoption import open_existing_writable
from agent_bridge.db_runtime_binding import verify_database_binding
from agent_bridge.effective_runtime import RuntimeOrigins, ServingRuntimeCapture
from agent_bridge.runtime_controls import RuntimeControls
from agent_bridge.runtime_restore import restore_runtime
from agent_bridge.runtime_transfer import PendingRuntime
from agent_bridge.session_manager import SessionManager, session_manager_from_config
from test_runtime_controls import listener, publish, request
from test_runtime_restore import captured as captured
from test_runtime_serving import serving_candidate as _serving_candidate
from test_runtime_transfer import MemoryChannel

CapturedFixture = tuple[FastAPI, RuntimeOrigins, ServingRuntimeCapture]
serving_candidate = cast(
    Callable[[CapturedFixture, pytest.MonkeyPatch], tuple[MemoryChannel, PendingRuntime]],
    _serving_candidate,
)


@contextmanager
def redirected(database: Database, path: Path) -> Iterator[None]:
    foreign = Database(path)
    original = database._local.conn
    database._local.conn = foreign._local.conn
    try:
        yield
    finally:
        database._local.conn = original
        foreign.close()


@pytest.mark.parametrize("operation", ["capture", "manager"])
def test_private_source_and_manager_refuse_redirected_connection(
    captured: CapturedFixture, tmp_path: Path, operation: str,
) -> None:
    app, _origins, capture = captured
    restored = restore_runtime(capture.capture().private_payload())
    with redirected(app.state.db, tmp_path / "other-private.db"):
        with pytest.raises(PrivateIPCError) as caught:
            if operation == "capture":
                capture.capture()
            else:
                restored.build_manager(app.state.db)
        assert caught.value.reason is Refusal.AUTHORITY
        assert "other-private" not in repr(caught.value)


def test_private_candidate_ack_refuses_redirected_connection(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    channel, pending = serving_candidate(captured, monkeypatch)

    async def scenario() -> None:
        app = create_app(restored_runtime=pending.runtime)
        async with app.router.lifespan_context(app):
            with redirected(app.state.db, tmp_path / "other-private.db"):
                with pytest.raises(PrivateIPCError) as caught:
                    pending.acknowledge(app)
                assert caught.value.reason is Refusal.AUTHORITY
                assert channel.writes == 0
                assert not pending.prepared

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["prepared", "writable", "serving"])
def test_private_attestation_refuses_redirected_connection(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str,
) -> None:
    channel, pending = serving_candidate(captured, monkeypatch)
    pending.runtime.origins.config_root.mkdir()

    async def scenario() -> None:
        app = create_app(restored_runtime=pending.runtime)
        app.state.uvicorn_server = SimpleNamespace(started=True, should_exit=False)
        async with app.router.lifespan_context(app):
            pending.acknowledge(app)
            with listener() as sock:
                controls = RuntimeControls(app, sock, pending.runtime.origins, pending=pending)
                endpoint = replace(controls.endpoint(), generation=1)
                publish(pending.runtime.origins.config_root, endpoint)
                if stage != "prepared":
                    controls.execute(channel, request(controls, endpoint, Operation.ACTIVATE_RESOURCES))
                if stage == "serving":
                    pending.prepare_serving(app, Deadline(2))
                    controls.execute(channel, request(controls, endpoint, Operation.ACTIVATE_SERVING))
                wire = request(controls, endpoint, Operation.ATTEST)
                with redirected(app.state.db, tmp_path / "other-private.db"):
                    with pytest.raises(PrivateIPCError) as caught:
                        controls.execute(channel, wire)
                    assert caught.value.reason is Refusal.AUTHORITY
                pending.verify_resources(app)

    asyncio.run(scenario())


def test_writable_adoption_refuses_redirected_passive_connection(tmp_path: Path) -> None:
    original = Database(tmp_path / "actual.db")
    original.close()
    passive = Database(tmp_path / "actual.db", read_only=True)
    try:
        with redirected(passive, tmp_path / "other-private.db"):
            with pytest.raises(ValueError):
                writable = open_existing_writable(passive)
                writable.close()
        assert passive.read_only
        assert passive._writer_thread is None
    finally:
        passive.close()


@pytest.mark.parametrize("drift", [
    "missing", "closed", "temp", "attached", "write-policy", "file-identity",
])
def test_candidate_ack_refuses_missing_or_untransferred_connection_state(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, drift: str,
) -> None:
    channel, pending = serving_candidate(captured, monkeypatch)

    async def scenario() -> None:
        app = create_app(restored_runtime=pending.runtime)
        async with app.router.lifespan_context(app):
            db = app.state.db
            connection = db._local.conn
            try:
                if drift == "missing":
                    db._local.conn = None
                elif drift == "closed":
                    connection.close()
                elif drift == "write-policy":
                    connection.execute("PRAGMA query_only=OFF")
                elif drift == "file-identity":
                    db._read_only_file_id = None
                elif drift == "attached":
                    connection.execute("ATTACH DATABASE ':memory:' AS extra")
                else:
                    connection.execute("PRAGMA query_only=OFF")
                    connection.execute("CREATE TEMP TABLE extra (value INTEGER)")
                    connection.execute("PRAGMA query_only=ON")
                with pytest.raises(PrivateIPCError) as caught:
                    pending.acknowledge(app)
                assert caught.value.reason is Refusal.AUTHORITY
                assert channel.writes == 0
                assert not pending.prepared
                if drift == "missing":
                    assert db._local.conn is None
            finally:
                db._local.conn = connection

    asyncio.run(scenario())


def test_current_core_v2_owner_is_not_misrepresented_as_legacy_capture(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.facade import CoreV2SessionFacade

    app, _origins, capture = captured
    original = app.state.session_manager
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1")
    current: object = session_manager_from_config(app.state.db, app.state.config)
    assert type(current) is CoreV2SessionFacade
    try:
        app.state.session_manager = current
        with pytest.raises(PrivateIPCError) as caught:
            capture.capture()
        assert caught.value.reason is Refusal.AUTHORITY
    finally:
        app.state.session_manager = original
        current._registry.close()


def test_private_restoration_does_not_create_uncaptured_current_registry(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import facade

    app, _origins, capture = captured
    restored = restore_runtime(capture.capture().private_payload())
    registry_path = app.state.db.db_path.parent / "core_v2.db"
    assert not registry_path.exists()
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1")
    monkeypatch.setattr(
        facade, "create_core_v2_facade",
        lambda **_kwargs: pytest.fail("private restoration created uncaptured Core V2 state"),
    )
    manager = restored.build_manager(app.state.db)
    assert type(manager) is SessionManager
    assert manager.effective_runtime_settings() == app.state.session_manager.effective_runtime_settings()
    assert not registry_path.exists()


def test_repeated_binding_checks_do_bounded_metadata_work_without_reopening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "actual.db")
    connection = db._local.conn
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(
                sqlite3, "connect",
                lambda *_args, **_kwargs: pytest.fail("binding check reopened a database"),
            )
            for _ in range(3):
                verify_database_binding(db)
        assert len(statements) == 6
        assert all(statement.lstrip().upper().startswith("PRAGMA ") for statement in statements)
    finally:
        connection.set_trace_callback(None)
        db.close()
