"""Shared test fixtures for agent-bridge tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import os
import time

import pytest

import http47_binding_validation
from bridge_http47_runtime import install as _install_capture_guard

http47_binding_validation.start()
_install_capture_guard(observer=True)

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.models import ServiceConfig
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    http47_binding_validation.finish()


@pytest.fixture
def native_file_symlink() -> Callable[..., None]:
    def create(path: Path, target: Path | str, *, target_is_directory: bool = False) -> None:
        try:
            path.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("native symlink creation requires Windows privilege")
            raise

    return create


@pytest.fixture(autouse=True)
def _isolate_runtime_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the machine's live agent-bridge runtime.

    Agent enumeration + namespace resolution discover venue providers
    (``codespace:``/``container:``) from that directory (#1643), so without
    isolation a dev box's *live* provider registrations leak into unit tests --
    e.g. ``test_list_agents_empty`` sees the box's real codespace agents and
    fails. Point the provider-manifest dir at an empty per-test tmp dir; tests
    that need manifests set ``AGENT_BRIDGE_PROVIDERS_DIR`` themselves and override
    this (monkeypatch re-set within the test wins)."""
    d = tmp_path / "providers.d-empty"
    d.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(d))
    # App-lifespan tests start a real ephemeral credential relay. Without a
    # per-test config root, relay_state publishes that test port into the live
    # ~/.agent-bridge/relay-port rendezvous, making active CodeSpace/container
    # forwards chase a dead port after the test exits.
    runtime = tmp_path / "agent-bridge-runtime"
    runtime.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(runtime))


@pytest.fixture
def tmp_db(tmp_path: Path) -> Iterator[Database]:
    """Create a temporary SQLite database."""
    db = Database(tmp_path / "test.db")
    yield db
    db.close()


@pytest.fixture
def event_log(tmp_db: Database) -> EventLog:
    """Create an EventLog backed by the tmp database."""
    # Events have a FK to sessions, so create the parent session first
    tmp_db.create_session(
        "test-session", "test", None, ".", "local", "idle", time.time()
    )
    return EventLog(db=tmp_db, session_id="test-session")


@pytest.fixture
def session_manager(tmp_db: Database) -> SessionManager:
    """Create a SessionManager with a temporary DB."""
    return SessionManager(tmp_db)


@pytest.fixture
def permitted_provider_hosting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """A fake provider's policy answer for this permitted temporary workspace."""
    from repository_policy import require_agent_hosting

    result = {"allowed": True, **require_agent_hosting(tmp_path).to_dict()}
    query = AsyncMock(return_value=result)
    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)
    return query


@pytest.fixture
def spawn_target(tmp_path: Path) -> SpawnTarget:
    """A local SpawnTarget for testing."""
    cwd = tmp_path / "test-dir"
    cwd.mkdir()
    return SpawnTarget(type="local", cwd=str(cwd))


@pytest.fixture
def mock_acp_client() -> MagicMock:
    """Create a mock AcpClient."""
    client = MagicMock()
    client.is_running = True
    client.pid = 12345
    client.acp_session_id = "acp-test-123"
    client.start = AsyncMock()
    client.new_session = AsyncMock(return_value="acp-test-123")
    client.load_session = AsyncMock()
    client.send_prompt = AsyncMock(return_value={
        "response_text": "Hello from the agent",
        "thought_text": "Thinking...",
        "tool_calls": [],
        "stop_reason": "end_turn",
        "error": None,
    })
    client.cancel_prompt = AsyncMock()
    client.shutdown = AsyncMock()
    # No background sub-agents by default; tests that exercise the teardown
    # gate set these explicitly. Without an explicit default a bare MagicMock
    # attribute is truthy, which would spuriously trip the busy gate.
    client.has_active_background_tasks = False
    client.active_background_tasks = []
    return client


@pytest.fixture
def hosted_acp_open() -> Callable[[Any, dict[str, Any]], Awaitable[tuple[Any, str]]]:
    """Emulate the ACP session open a real hosted connect performs.

    Every owned launch (SSH and command transports, and any resume, recreate
    or resync relaunch, which pass their own custody ``spawner``) runs under a
    Session Host whose connect loads or creates the native session itself. A
    test that replaces ``_connect_via_session_host`` with a fake returning
    ``(client, sid)`` calls this so the mock client still sees that load/new;
    direct local start/acquisition connects keep the fake's plain result.
    """

    async def open_session(client: Any, kwargs: dict[str, Any]) -> tuple[Any, str]:
        if kwargs.get("hosted_launch") is None and kwargs.get("spawner") is None:
            return client, client.acp_session_id
        cwd = kwargs.get("session_cwd")
        mcp_servers = kwargs.get("mcp_servers")
        load_id = kwargs.get("load_session_id")
        if load_id:
            replay = {} if kwargs.get("suppress_replay", True) else {"suppress_replay": False}
            await client.load_session(cwd=cwd, session_id=load_id, mcp_servers=mcp_servers, **replay)
            return client, load_id
        return client, await client.new_session(cwd=cwd, mcp_servers=mcp_servers)

    return open_session


@pytest.fixture
def test_config(tmp_path: Path) -> ServiceConfig:
    """Create a test ServiceConfig."""
    return ServiceConfig(
        port=0,
        bind="127.0.0.1",
        db_path=str(tmp_path / "test.db"),
        log_level="warning",
    )


@pytest.fixture
def auth_token(tmp_path: Path) -> str:
    """Generate a test auth token."""
    return "test-token-abc123"
