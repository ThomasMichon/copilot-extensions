"""Shared test fixtures for agent-bridge tests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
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
from ssh_manager import SSHConfig


#: The ``-F`` file a frozen far-side SSH route names under the test stub.
FROZEN_PROFILE_STUB = "frozen-ssh-profile.conf"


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
    # Far-side SSH routes are frozen by a real ``ssh -G`` (ssh-manager's
    # freeze_ssh_config). Unit tests use fictional profiles, so the freeze
    # returns the config pointed at a stub file, as does the exact tunnel's
    # ``prepare_exact_forward``; tests of either patch it again. Any real
    # frozen copy lands in a per-test directory.
    from agent_bridge.session_host import ssh_destination

    monkeypatch.setattr(
        ssh_destination, "freeze_ssh_config",
        lambda config, **_: replace(config, config_file=FROZEN_PROFILE_STUB),
    )
    import ssh_manager
    from ssh_manager import frozen_profile

    async def prepare_exact_forward(config: SSHConfig, **_: object) -> SSHConfig:
        return replace(config, config_file=FROZEN_PROFILE_STUB)

    monkeypatch.setattr(ssh_manager, "prepare_exact_forward", prepare_exact_forward)
    store = Path(os.path.realpath(tmp_path)) / "ssh-frozen"
    monkeypatch.setattr(frozen_profile, "frozen_dir", lambda: store)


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
