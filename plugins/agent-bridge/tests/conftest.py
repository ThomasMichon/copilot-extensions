"""Shared test fixtures for agent-bridge tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncio
import contextlib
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
    # Tests that launch real Session Host subprocesses write daemon-instance
    # records. Isolate the registry per test so early crashes or timeout kills
    # never pollute the developer's live machine registry.
    daemon_registry = tmp_path / "daemon-instances"
    daemon_registry.mkdir(exist_ok=True)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(daemon_registry))


@pytest.fixture(autouse=True)
def _strict_index_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse new on-loop index/ledger lock waits and impure transactions.

    Production only warns for a store lock wait on an event loop thread and
    leaves the critical-section guard off; tests run strict so a new on-loop
    caller, or a subprocess or connection inside a transaction, fails here.
    """
    monkeypatch.setenv("AGENT_BRIDGE_STRICT_INDEX_IO", "1")


@pytest.fixture
def real_process_table() -> None:
    """Opt a test out of :func:`_no_real_process_tree`."""


@pytest.fixture(autouse=True)
def _no_real_process_tree(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep pinned-group teardown off the real process table.

    Tests fake the group's leader identity with arbitrary pids, which can
    name real processes here; scanning their real descendants would signal
    them. Tests that spawn their own tree request ``real_process_table``.
    """
    if "real_process_table" not in request.fixturenames:
        monkeypatch.setattr("agent_bridge.procgroup._process_table", lambda: {})


@pytest.fixture(autouse=True)
def _isolate_layered_related_view(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read the machine's live agent-worktrees related view in unit tests.

    Tests that cover the layered lane patch ``_read_layered_related`` themselves.
    """
    monkeypatch.setattr("agent_bridge.related_plugins._read_layered_related", lambda anchor: None)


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
    """Emulate the native session open a real Session Host connect performs.

    An owned launch (``_connect_owned_host``: a same-machine command start)
    runs under a Session Host whose connect loads or creates the native
    session itself. A test that replaces
    ``_connect_via_session_host`` with a fake returning ``(client, sid)`` calls
    this so the mock client still sees that load or new. A direct local start
    connect (no ``suppress_replay`` option) keeps the fake's plain result.
    """

    async def open_session(client: Any, kwargs: dict[str, Any]) -> tuple[Any, str]:
        if "suppress_replay" not in kwargs:
            return client, client.acp_session_id
        cwd = kwargs.get("session_cwd")
        mcp_servers = kwargs.get("mcp_servers")
        load_id = kwargs.get("load_session_id")
        if load_id:
            replay = {} if kwargs.get("suppress_replay", True) else {"suppress_replay": False}
            await client.load_session(
                cwd=cwd, session_id=load_id, mcp_servers=mcp_servers, **replay,
            )
            return client, load_id
        return client, await client.new_session(cwd=cwd, mcp_servers=mcp_servers)

    return open_session


class IndexLockHolder:
    """Holds a HostIndex's own cross-process lock until the event loop serves another coroutine.

    The lock is released only after an unrelated coroutine has ticked
    ``ticks`` times. An index transaction that waits for the lock in a worker
    thread commits right after; one that waits on the event loop starves that
    coroutine, so the lock is never released and its wait times out.
    """

    def __init__(self, index: Any, ticks: int) -> None:
        self.ticks = 0
        self._target = ticks
        self._held = index._locked_index()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> IndexLockHolder:
        self._held.__enter__()
        self._task = asyncio.create_task(self._release_after_ticks())
        return self

    async def _release_after_ticks(self) -> None:
        try:
            while self.ticks < self._target:
                await asyncio.sleep(0.02)
                self.ticks += 1
        finally:
            self._held.__exit__(None, None, None)

    @property
    def released(self) -> bool:
        return self._task is not None and self._task.done()

    async def __aexit__(self, *_exc: object) -> None:
        assert self._task is not None
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


@pytest.fixture
def contended_host_index(monkeypatch: pytest.MonkeyPatch) -> Callable[..., IndexLockHolder]:
    """``hold(index, ticks=5)``: hold ``index``'s lock until the loop has run ``ticks`` times."""
    from agent_bridge.session_host.host_index import HostIndex

    # An on-loop wait fails in two seconds instead of the production five.
    monkeypatch.setattr(HostIndex, "_LOCK_TIMEOUT_S", 2.0)

    def hold(index: Any, ticks: int = 5) -> IndexLockHolder:
        return IndexLockHolder(index, ticks)

    return hold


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


@pytest.fixture(autouse=True)
def _strict_session_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse session lifecycle writes that ``session_state.publish`` would flag.

    Production warns once per call site; tests raise, so a new write from a
    worker thread or a loop-less caller fails here.
    """
    monkeypatch.setenv("AGENT_BRIDGE_STRICT_SESSION_WRITES", "1")


@pytest.fixture(autouse=True)
def _no_unsettled_launches() -> Iterator[None]:
    """Start and end every test with no retained failed launch.

    A launch whose cleanup is not confirmed stays in this process-wide map
    and refuses its session's next launch; session ids repeat across tests.
    """
    from agent_bridge import hosted_transport_prepare

    hosted_transport_prepare._UNSETTLED.clear()
    yield
    hosted_transport_prepare._UNSETTLED.clear()
