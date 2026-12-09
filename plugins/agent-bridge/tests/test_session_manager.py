"""Tests for SessionManager lifecycle operations."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from agent_bridge.connect import ConnectTracker
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.session_status import SessionStatus
from agent_bridge.protocol import FAILED_ACP_HANDSHAKE_FAULT
from agent_bridge.routes.sessions import _session_info
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_host.endpoints import CredentialRelayReadinessError
from agent_bridge.session_manager import (
    _STALL_AFTER_S,
    RemoteHostRecoveryPendingError,
    Session,
    SessionManager,
    _container_remote_child_argv,
    _default_cwd,
    _venue_workspace_cwd,
)
from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY
from agent_bridge.transport import SpawnTarget

if TYPE_CHECKING:
    from ssh_manager import LockHolder, TargetLock

    _ProviderAdmission = tuple[Path, list[tuple[SpawnTarget, str]]]
    _RemoteReapStop = tuple[SessionManager, Session, TargetLock]


def test_venue_workspace_cwd() -> None:
    """A venue's workspace_folder becomes the ACP session cwd; absent -> None."""
    assert _venue_workspace_cwd(
        SpawnTarget(type="command", venue={"workspace_folder": "/workspaces/odsp-web"})
    ) == "/workspaces/odsp-web"
    # No venue / no workspace / blank -> None (falls back to target.cwd/default).
    assert _venue_workspace_cwd(SpawnTarget(type="command")) is None
    assert _venue_workspace_cwd(
        SpawnTarget(type="command", venue={"security_profile": "trusted"})
    ) is None
    assert _venue_workspace_cwd(
        SpawnTarget(type="command", venue={"workspace_folder": "  "})
    ) is None


def test_running_session_projects_at_rest_from_terminal_event_tail() -> None:
    session = Session(
        "sid",
        "name",
        SpawnTarget(type="local", cwd="/tmp/x"),
    )
    session.status = SessionStatus.RUNNING
    session.event_log = EventLog()
    session.event_log.append("user_message", {"content": "work"})
    assert session.is_at_rest() is False
    session.event_log.append("turn_complete", {"stop_reason": "end_turn"})
    assert session.is_at_rest() is True
    info = _session_info(session)
    assert info.status == SessionStatus.IDLE
    assert info.at_rest is True
    assert info.liveness is None
    session.event_log.append("user_message", {"content": "more work"})
    assert session.is_at_rest() is False
    info = _session_info(session)
    assert info.status == SessionStatus.RUNNING
    assert info.at_rest is False


def test_active_tool_prevents_at_rest_projection() -> None:
    session = Session(
        "sid",
        "name",
        SpawnTarget(type="local", cwd="/tmp/x"),
    )
    session.status = SessionStatus.RUNNING
    session.event_log = EventLog()
    session.event_log.append("turn_complete", {"stop_reason": "end_turn"})
    session.event_log.append(
        "tool_call_start", {"tool_call_id": "tool-1", "name": "shell"}
    )
    assert session.is_at_rest() is False


def test_nested_tool_does_not_prevent_at_rest_projection() -> None:
    session = Session(
        "sid",
        "name",
        SpawnTarget(type="local", cwd="/tmp/x"),
    )
    session.status = SessionStatus.RUNNING
    session.event_log = EventLog()
    session.event_log.append("turn_complete", {"stop_reason": "end_turn"})
    session.event_log.append(
        "tool_call_start",
        {
            "tool_call_id": "tool-1",
            "name": "nested",
            "agent_id": "sub-1",
        },
    )
    assert session.is_at_rest() is True


def _mock_agent_proc() -> MagicMock:
    """Create a mock AgentProcess with a mock subprocess."""
    proc = MagicMock()
    proc.proc = MagicMock()
    proc.proc.pid = 12345
    proc.proc.returncode = None
    proc.proc.stdin = MagicMock()
    proc.proc.stdout = MagicMock()
    proc.proc.stderr = MagicMock()
    proc.proc.stderr.readline = AsyncMock(return_value=b"")
    return proc


def _db_row(db: Database, session_id: str) -> dict[str, Any]:
    """Typed view of a session row; a missing row still fails at the subscript."""
    return cast("dict[str, Any]", db.get_session(session_id))


def _venue(target: SpawnTarget) -> dict[str, Any]:
    """Typed view of a target venue; a missing venue still fails at the subscript."""
    return cast("dict[str, Any]", target.venue)


@pytest.mark.usefixtures("provider_admission")
@pytest.mark.asyncio
async def test_failed_process_launch_reaps_wrapper_tree(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stage-7 failure must not leave a provider/SSH holder alive.

    An agent-containers member still runs as a bridge-owned process until its
    own Session Host lands; an unelevated local command is hosted instead.
    """

    class FakeAgentProcess:
        def __init__(self) -> None:
            self.proc = MagicMock()
            self.proc.pid = 4242
            self.alive = True
            self.kill = AsyncMock(side_effect=self._mark_dead)

        async def _mark_dead(self) -> None:
            self.alive = False

        @property
        def pid(self) -> int:
            return cast(int, self.proc.pid)

    agent_proc = FakeAgentProcess()
    client = MagicMock()
    client.auto_approve = True
    client.start = AsyncMock(side_effect=TimeoutError)
    client.shutdown = AsyncMock()
    client.stderr_tail.return_value = "provider launch stalled"

    monkeypatch.setattr(
        "agent_bridge.session_manager.spawn",
        AsyncMock(return_value=agent_proc),
    )
    monkeypatch.setattr(
        "agent_bridge.session_manager.AcpClient",
        MagicMock(return_value=client),
    )

    session = await session_manager.start_session(
        SpawnTarget(
            type="command",
            spawn_command=["provider", "exec", "--stdio"],
            venue={
                "kind": "container",
                "provider": "agent-containers",
                "workspace_folder": "/workspaces/repo",
            },
        ),
        agent_name="container:repo-1",
    )

    assert session.status is SessionStatus.FAILED
    client.shutdown.assert_awaited_once()
    agent_proc.kill.assert_awaited_once()
    assert agent_proc.alive is False


class TestDefaultCwd:
    """Fallback cwd derivation for ACP session creation."""

    def test_windows_without_user_uses_drive_root(self) -> None:
        target = SpawnTarget(type="ssh", host="host-a", ssh_shell="pwsh")
        assert _default_cwd(target) == "C:\\"
        assert _default_cwd(target) != "C:\\Users\\root"

    def test_windows_root_user_uses_drive_root(self) -> None:
        target = SpawnTarget(type="ssh", host="host-a", user="root", ssh_shell="pwsh")
        assert _default_cwd(target) == "C:\\"

    def test_posix_root_user_uses_root_home(self) -> None:
        target = SpawnTarget(type="ssh", host="host-a", user="root", ssh_shell="bash")
        assert _default_cwd(target) == "/root"

    def test_posix_without_user_uses_filesystem_root(self) -> None:
        target = SpawnTarget(type="ssh", host="host-a", ssh_shell="bash")
        assert _default_cwd(target) == "/"


class TestUsageModelMerge:
    """`_handle_usage_update` must PRESERVE the applied model across the normal
    (model-less) usage updates copilot emits, so a dispatched agent's model stays
    verifiable in ``status`` (dotfiles#790/#1274 WS1-model)."""

    def _sm_session(self, tmp_path: Path) -> tuple[SessionManager, Session]:
        sm = SessionManager(Database(tmp_path / "s.db"))
        s = Session("sid", "name", SpawnTarget(type="local", cwd="/tmp/x"))
        return sm, s

    def test_model_none_update_does_not_wipe_applied_model(self, tmp_path: Path) -> None:
        sm, s = self._sm_session(tmp_path)
        # The client emits the applied model as a model-only usage_update.
        sm._handle_usage_update(s, {"model": "claude-opus-4.8"})
        assert s.usage_model == "claude-opus-4.8"
        # copilot's per-turn UsageUpdate carries model=None -- must NOT overwrite.
        sm._handle_usage_update(s, {"context_size": 100, "context_used": 10, "model": None})
        assert s.usage_model == "claude-opus-4.8"
        assert s.context_size == 100
        assert s.context_used == 10

    def test_model_only_update_preserves_context(self, tmp_path: Path) -> None:
        sm, s = self._sm_session(tmp_path)
        sm._handle_usage_update(s, {"context_size": 200, "context_used": 50, "model": None})
        # A later model-only update (no context keys) must not wipe context.
        sm._handle_usage_update(s, {"model": "gpt-5.6-sol"})
        assert s.context_size == 200
        assert s.context_used == 50
        assert s.usage_model == "gpt-5.6-sol"


@pytest.fixture
def _patch_spawn() -> Iterator[MagicMock]:
    """Patch spawn to return a mock AgentProcess."""
    with patch("agent_bridge.session_manager.spawn") as mock_spawn:
        mock_spawn.return_value = _mock_agent_proc()
        yield mock_spawn


@pytest.fixture
def provider_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _ProviderAdmission:
    """An isolated enforcing guest for tests that already replace its agent transport."""
    from repository_policy import require_agent_hosting

    guest = tmp_path / "provider-policy-checkout"
    guest.mkdir()
    (guest / ".git").mkdir()
    checks: list[tuple[SpawnTarget, str]] = []

    async def query(target: SpawnTarget, *, operation: str) -> dict[str, Any]:
        checks.append((target, operation))
        return {**require_agent_hosting(guest, operation=operation).to_dict(), "allowed": True}

    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)
    monkeypatch.setattr("agent_bridge.hosting_policy.query_ssh_policy", query)
    return guest, checks


@pytest.fixture
def _patch_acp(mock_acp_client: MagicMock) -> Iterator[MagicMock]:
    """Patch AcpClient construction to return a mock.

    Session Hosts are always on (dotfiles#1478), so a local ``start_session``
    now connects through ``_connect_via_session_host`` (a survivable host +
    loopback socket) rather than the classic ``spawn`` + ``AcpClient`` path.
    That machinery can't stand up in a unit test, so we also stub the host
    connect to hand back the mock client + a stable acp session id. (``resume``
    still uses the classic ``spawn``/``load_session`` path -- ``_patch_spawn``
    covers that -- so resume tests keep asserting ``load_session``.)
    """
    async def _fake_host_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any
    ) -> tuple[MagicMock, str]:
        return mock_acp_client, mock_acp_client.acp_session_id

    with patch("agent_bridge.session_manager.AcpClient") as mock_cls, \
            patch.object(
                SessionManager, "_connect_via_session_host", _fake_host_connect
            ):
        mock_cls.return_value = mock_acp_client
        yield mock_cls


class TestStartSession:
    """Session start lifecycle."""

    @pytest.mark.asyncio
    async def test_start_creates_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        assert session.status == SessionStatus.IDLE
        assert session.acp_session_id == "acp-test-123"
        assert session.client is not None

    @pytest.mark.asyncio
    async def test_start_persists_to_db(
        self, session_manager: SessionManager, tmp_db: Database, spawn_target: SpawnTarget,
        _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        row = tmp_db.get_session(session.session_id)
        assert row is not None
        assert row["status"] == "idle"
        assert row["acp_session_id"] == "acp-test-123"

    @pytest.mark.asyncio
    async def test_start_unselected_local_still_registers_ordinary_lineage(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        register = Mock(return_value=True)
        monkeypatch.setattr("agent_bridge.worktree_lineage.register_session", register)
        spawn_target.worktree_id = "ordinary-worktree"
        spawn_target.explicit_cwd = True
        session = await session_manager.start_session(spawn_target)
        assert session.status == SessionStatus.IDLE
        register.assert_called_once_with(
            "ordinary-worktree", session.acp_session_id, pid=session.pid,
            worktree_dir=spawn_target.cwd,
        )

    @pytest.mark.asyncio
    async def test_start_failure_marks_failed(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock
    ) -> None:
        with patch("agent_bridge.session_manager.AcpClient") as mock_cls:
            mock_client = MagicMock()
            mock_client.start = AsyncMock(side_effect=RuntimeError("Connection refused"))
            mock_cls.return_value = mock_client

            session = await session_manager.start_session(spawn_target)
            assert session.status == SessionStatus.FAILED
            assert session.event_log is not None
            assert any(
                event.event == "session_state_changed"
                and event.data["status"] == SessionStatus.FAILED.value
                for event in session.event_log.get_events()
            )


class TestLocalCacheRefreshWiring:
    """A ``target.type == "local"`` spawn asks the agent-worktrees owner to
    prepare the resolved worktree (removing retired instruction copies)
    before the Copilot CLI process is launched. See
    ``local_static_preparation.py``.

    The refresh call lives inside ``_connect_via_session_host`` itself
    (``session_host_connection.py``), right after ``resolve_local_launch``
    resolves the authoritative ``work_dir`` -- NOT at ``start_session``'s
    own ``target.type == "local"`` entry, where a project-backed target's
    real directory isn't known yet. These tests therefore drive the real
    Session-Host-mode path end to end (a real
    ``LocalSpawner`` + a tiny fake ACP agent subprocess, matching
    ``test_session_host.py``'s own established pattern for this exact
    boundary) rather than the lighter ``_connect_via_session_host``-stub
    fixture other ``TestStartSession`` tests use, since that stub would
    skip the very code path under test here."""

    _FAKE_AGENT_SRC = (
        "import asyncio, acp\n"
        "from acp.schema import InitializeResponse, NewSessionResponse, "
        "AgentCapabilities\n"
        "class Agent:\n"
        "    async def initialize(self, protocol_version, **kw):\n"
        "        return InitializeResponse(protocol_version=protocol_version, "
        "agent_capabilities=AgentCapabilities())\n"
        "    async def new_session(self, cwd, **kw):\n"
        "        return NewSessionResponse(session_id='host-mode-sess')\n"
        "    def __getattr__(self, name):\n"
        "        if name.startswith('_') or name == 'on_connect':\n"
        "            raise AttributeError(name)\n"
        "        async def _noop(*a, **k):\n"
        "            return None\n"
        "        return _noop\n"
        "asyncio.run(acp.run_agent(Agent()))\n"
    )

    def _fake_agent_argv(self, tmp_path: Path) -> list[str]:
        agent_script = tmp_path / "fake_agent.py"
        agent_script.write_text(self._FAKE_AGENT_SRC)
        return [sys.executable, str(agent_script)]

    async def _kill(self, mgr: SessionManager, session: Session) -> None:
        """Reap both the host and the real child process the Session-Host
        machinery spawns -- captured BEFORE ``shutdown()``, which
        deliberately detaches in host mode (leaving both processes alive)
        rather than reaping them; reading ``session.pid`` afterward
        always returns ``None`` (``Session.pid`` is only populated while
        ``client.is_running``), so a naive post-shutdown read is a no-op
        that leaks a detached host/agent pair on every successful test."""
        host_pid: int | None = None
        child_pid: int | None = None
        with contextlib.suppress(Exception):
            if mgr._host_index is not None:
                records = mgr._host_index.all()
                if records:
                    host_pid, child_pid = records[0].host_pid, records[0].child_pid
        with contextlib.suppress(Exception):
            assert session.client is not None
            await session.client.shutdown()
        for pid in (host_pid, child_pid):
            if not pid:
                continue
            with contextlib.suppress(Exception):
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                else:
                    os.kill(pid, signal.SIGKILL)

    @pytest.mark.asyncio
    async def test_direct_cwd_target_refreshes_using_that_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_argv = self._fake_agent_argv(tmp_path)

        async def _fake_resolve(
            target: SpawnTarget, *, tracker: ConnectTracker | None = None, session_id: str = ""
        ) -> tuple[list[str], str, dict[str, str]]:
            return fake_argv, str(tmp_path), dict(os.environ)

        monkeypatch.setattr(
            "agent_bridge.transport.resolve_local_launch", _fake_resolve
        )
        mock_refresh = AsyncMock()
        monkeypatch.setattr(
            "agent_bridge.local_static_preparation.prepare_for_launch", mock_refresh
        )

        db = Database(tmp_path / "s.db")
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        session = None
        try:
            session = await asyncio.wait_for(
                mgr.start_session(SpawnTarget(type="local", cwd=str(tmp_path))),
                timeout=30,
            )
            mock_refresh.assert_awaited_once_with(str(tmp_path))
        finally:
            if session is not None:
                await self._kill(mgr, session)
            db.close()

    @pytest.mark.asyncio
    async def test_project_backed_target_with_no_cwd_refreshes_the_resolved_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A project-backed target (``cwd=None``) has NO authoritative
        directory until ``resolve_local_launch`` resolves one -- the
        refresh must use that resolved ``work_dir``, never skip because
        ``target.cwd`` was unset at ``start_session``'s own entry."""
        resolved_dir = tmp_path / "resolved-worktree"
        resolved_dir.mkdir()
        monkeypatch.setattr(
            "agent_bridge.hosting_policy.resolve_project_cwd",
            AsyncMock(return_value=str(resolved_dir)),
        )
        fake_argv = self._fake_agent_argv(tmp_path)

        async def _fake_resolve(
            target: SpawnTarget, *, tracker: ConnectTracker | None = None, session_id: str = ""
        ) -> tuple[list[str], str, dict[str, str]]:
            return fake_argv, str(resolved_dir), dict(os.environ)

        monkeypatch.setattr(
            "agent_bridge.transport.resolve_local_launch", _fake_resolve
        )
        mock_refresh = AsyncMock()
        monkeypatch.setattr(
            "agent_bridge.local_static_preparation.prepare_for_launch", mock_refresh
        )

        db = Database(tmp_path / "s.db")
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        session = None
        try:
            session = await asyncio.wait_for(
                mgr.start_session(
                    SpawnTarget(type="local", project="some-project", cwd=None)
                ),
                timeout=30,
            )
            mock_refresh.assert_awaited_once_with(str(resolved_dir))
        finally:
            if session is not None:
                await self._kill(mgr, session)
            db.close()

    @pytest.mark.asyncio
    async def test_a_refresh_failure_never_fails_the_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``prepare_for_launch`` is itself fully best-effort and never
        raises in real use -- this proves the call site also doesn't
        depend on that contract never being violated (defense in depth):
        even a callee that raises must never fail the spawn."""
        fake_argv = self._fake_agent_argv(tmp_path)

        async def _fake_resolve(
            target: SpawnTarget, *, tracker: ConnectTracker | None = None, session_id: str = ""
        ) -> tuple[list[str], str, dict[str, str]]:
            return fake_argv, str(tmp_path), dict(os.environ)

        monkeypatch.setattr(
            "agent_bridge.transport.resolve_local_launch", _fake_resolve
        )

        async def _boom(*a: object, **k: object) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "agent_bridge.local_static_preparation.prepare_for_launch", _boom
        )

        db = Database(tmp_path / "s.db")
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        session = None
        try:
            session = await asyncio.wait_for(
                mgr.start_session(SpawnTarget(type="local", cwd=str(tmp_path))),
                timeout=30,
            )
            assert session.status == SessionStatus.IDLE
        finally:
            if session is not None:
                await self._kill(mgr, session)
            db.close()

    @pytest.mark.usefixtures("provider_admission")
    @pytest.mark.asyncio
    async def test_a_remote_boundary_call_never_invokes_resolve_local_launch_or_refresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A remote-boundary call (``remote_child_argv`` set -- the
        CodeSpace/mesh shape) has no local worktree to resolve at all
        (see ``session_host_connection.py``'s own ``if remote_child_argv
        is not None`` branch): it must never reach ``resolve_local_launch``
        or the refresh, which this proves directly against the real
        ``_connect_via_session_host`` method -- not inferred from the
        ``if``/``else`` structure alone."""

        async def _unexpected_resolve(*a: object, **k: object) -> None:
            raise AssertionError(
                "resolve_local_launch must never be called on the remote-"
                "boundary branch"
            )

        monkeypatch.setattr(
            "agent_bridge.transport.resolve_local_launch", _unexpected_resolve
        )
        mock_refresh = AsyncMock()
        monkeypatch.setattr(
            "agent_bridge.local_static_preparation.prepare_for_launch", mock_refresh
        )

        class _SentinelStop(Exception):
            pass

        class _StubSpawner:
            boundary = "codespace"

            async def spawn(self, *a: object, **k: object) -> None:
                raise _SentinelStop

        db = Database(tmp_path / "s.db")
        mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
        try:
            from agent_bridge.connect import ConnectError

            with pytest.raises(ConnectError) as excinfo:
                await mgr._connect_via_session_host(
                    SpawnTarget(type="command", cwd="/workspaces/repo"),
                    tracker=ConnectTracker(lambda *a, **k: None, session_id="sid"),
                    session_id="sid",
                    on_acp_event=lambda *a, **k: None,
                    permission_callback=None,
                    spawner=_StubSpawner(),
                    remote_child_argv=["codespace-agent"],
                    remote_cwd="/workspaces/repo",
                )
            assert isinstance(excinfo.value.__cause__, _SentinelStop)
        finally:
            db.close()
        mock_refresh.assert_not_awaited()


@pytest.mark.usefixtures("provider_admission")
@pytest.mark.usefixtures("provider_admission")
class TestConcurrencyGuard:
    """Single-session-per-CodeSpace concurrency guard."""

    @staticmethod
    def _command_target() -> SpawnTarget:
        """A command-type (CodeSpace/provider) target, hosted on this machine."""
        return SpawnTarget(
            type="command",
            cwd="/workspaces/repo",
            spawn_command=["provider", "acp", "--stdio"],
        )

    @pytest.mark.asyncio
    async def test_command_agent_blocks_second_session(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        from agent_bridge.session_manager import SessionConflictError

        first = await session_manager.start_session(
            self._command_target(), agent_name="codespace:cs-name",
        )
        assert first.status == SessionStatus.IDLE

        with pytest.raises(SessionConflictError) as excinfo:
            await session_manager.start_session(
                self._command_target(), agent_name="codespace:cs-name",
            )
        assert excinfo.value.existing_session_id == first.session_id
        assert excinfo.value.agent_name == "codespace:cs-name"

    @pytest.mark.asyncio
    async def test_command_agent_blocks_across_callers(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        """Different local callers still map to one CodeSpace session."""
        from agent_bridge.session_manager import SessionConflictError

        first = await session_manager.start_session(
            self._command_target(), agent_name="codespace:cs-name",
            caller_id="worktree-A",
        )
        with pytest.raises(SessionConflictError):
            await session_manager.start_session(
                self._command_target(), agent_name="codespace:cs-name",
                caller_id="worktree-B",
            )
        assert first.caller_id == "worktree-A"

    @pytest.mark.asyncio
    async def test_stopped_session_still_blocks(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        """A STOPPED (resumable) session still owns the CodeSpace."""
        from agent_bridge.session_manager import SessionConflictError

        first = await session_manager.start_session(
            self._command_target(), agent_name="codespace:cs-name",
        )
        await session_manager.stop_session(first.session_id)
        assert first.status == SessionStatus.STOPPED

        with pytest.raises(SessionConflictError) as excinfo:
            await session_manager.start_session(
                self._command_target(), agent_name="codespace:cs-name",
            )
        assert excinfo.value.existing_session_id == first.session_id

    @pytest.mark.asyncio
    async def test_stopped_session_without_acp_is_replaced(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        """A zero-turn failed start is replaced with freshly resolved target data."""
        first = await session_manager.start_session(
            self._command_target(),
            agent_name="codespace:cs-name",
        )
        await session_manager.stop_session(first.session_id)
        first.acp_session_id = None
        session_manager._db.update_session_acp_id(first.session_id, cast(str, None))
        refreshed = self._command_target()
        refreshed.cwd = "/workspaces/current"

        second = await session_manager.start_session(
            refreshed,
            agent_name="codespace:cs-name",
        )

        assert second.status == SessionStatus.IDLE
        assert second.session_id != first.session_id
        assert second.target.cwd == "/workspaces/current"
        assert first.session_id not in {
            session.session_id for session in session_manager.list_sessions()
        }

    @pytest.mark.asyncio
    async def test_ended_session_does_not_block(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock
    ) -> None:
        """Once ended, a new session for the same CodeSpace is allowed."""
        first = await session_manager.start_session(
            self._command_target(), agent_name="codespace:cs-name",
        )
        await session_manager.end_session(first.session_id)

        second = await session_manager.start_session(
            self._command_target(), agent_name="codespace:cs-name",
        )
        assert second.status == SessionStatus.IDLE
        assert second.session_id != first.session_id

    @pytest.mark.asyncio
    async def test_local_agents_not_guarded(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """Local/SSH agents allow concurrent sessions (separate checkouts)."""
        first = await session_manager.start_session(
            spawn_target, agent_name="local-agent",
        )
        second = await session_manager.start_session(
            spawn_target, agent_name="local-agent",
        )
        assert first.session_id != second.session_id
        assert first.status == SessionStatus.IDLE
        assert second.status == SessionStatus.IDLE


async def _start_codespace_session(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, list[str] | None]:
    # Isolate the acp_command from the relay prelude: the real
    # ``_resolve_relay_launch_env`` prepends an auth-scrub/relay setup string to
    # the remote command, which is orthogonal to what these tests assert. Pin it
    # to an empty prelude (its own tests cover the prelude itself).
    monkeypatch.setattr(
        "agent_bridge.session_manager._resolve_relay_launch_env",
        lambda *args, **kwargs: ("", None),
    )
    transport = object()
    factory = Mock(return_value=SimpleNamespace(transport=transport))
    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner",
        factory,
    )
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.prepare_venue_plugins",
        AsyncMock(return_value=[]),
    )
    manager = SessionManager(tmp_db, far_side_protocol=2)
    manager._timeouts.session_host_ready = 150.0
    captured: dict[str, list[str] | None] = {}

    async def fake_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any
    ) -> tuple[MagicMock, str]:
        captured["remote_child_argv"] = kwargs.get("remote_child_argv")
        client = MagicMock()
        client.is_running = True
        client.pid = 12345
        return client, "acp-test-123"

    monkeypatch.setattr(SessionManager, "_connect_via_session_host", fake_connect)
    acp_command = "cd /workspaces/example && copilot --acp --stdio --allow-all-tools"
    target = SpawnTarget(
        type="command",
        cwd="/workspaces/example",
        codespace={
            "name": "example-codespace",
            "repo": "example/repo",
            "acp_command": acp_command,
            "workspace_folder": "/workspaces/example",
        },
    )

    await manager.start_session(target, agent_name="codespace:example")
    assert factory.call_args.kwargs["ready_timeout"] == 150.0
    assert factory.call_args.kwargs["far_side_protocol"] == 2
    assert factory.call_args.kwargs["journal"] is manager._host_index
    return acp_command, captured["remote_child_argv"]


@pytest.mark.usefixtures("provider_admission")
class TestCodespaceSessionHostAcpCommand:
    """The Session-Host CodeSpace dispatch passes copilot's acp_command through
    unchanged (no ``--model`` launch flags).

    Model/effort are NOT set via CLI flags -- copilot ignores them in ``--acp``
    mode. The dispatched agent's model is set after the session exists, via ACP
    ``session/set_config_option`` in ``AcpClient._apply_model_config``
    (dotfiles#790). See ``tests/test_acp_client.py`` for that behavior.
    """

    @pytest.mark.asyncio
    async def test_acp_command_passed_through_unchanged(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        acp_command, remote_argv = await _start_codespace_session(tmp_db, monkeypatch)

        assert remote_argv == ["bash", "-lc", acp_command]


@pytest.mark.asyncio
@pytest.mark.parametrize("relay_fails", [False, True])
async def test_codespace_replacement_factory_receives_configured_readiness(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, relay_fails: bool,
) -> None:
    manager = SessionManager(tmp_db, far_side_protocol=2)
    manager._timeouts.session_host_ready = 150.0
    session = Session(
        "synthetic", "synthetic",
        SpawnTarget(type="command", codespace={"name": "example", "repo": "example/repo"}),
        "codespace:example",
    )
    factory = Mock(side_effect=RuntimeError("factory boundary reached"))
    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner", factory,
    )
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.resolve_controller_cwd", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "agent_bridge.session_manager._resolve_relay_launch_env",
        Mock(side_effect=RuntimeError("relay provider failed")) if relay_fails
        else lambda *args: ("", None),
    )
    monkeypatch.setattr(manager, "_acquire_codespace_lock", Mock())
    monkeypatch.setattr(manager, "_release_codespace_lock", Mock())
    manager._sessions[session.session_id] = session
    with pytest.raises(
        RuntimeError, match="relay provider failed" if relay_fails else "factory boundary reached",
    ):
        await manager._resume_via_new_remote_host(
            session, on_acp_event=None, permission_callback=None,
        )
    if relay_fails:
        factory.assert_not_called()
        cast(Mock, manager._release_codespace_lock).assert_called_once_with("synthetic")
    else:
        assert factory.call_args.kwargs["ready_timeout"] == 150.0
        assert factory.call_args.kwargs["far_side_protocol"] == 2
        assert factory.call_args.kwargs["journal"] is manager._host_index


@pytest.mark.asyncio
async def test_container_replacement_factory_receives_the_far_side_protocol(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db, far_side_protocol=2)
    session = Session(
        "synthetic", "synthetic",
        SpawnTarget(type="command", container={"name": "example-1"}),
        "container:example-1",
    )
    factory = Mock(side_effect=RuntimeError("factory boundary reached"))
    module = "agent_bridge.session_host.container_transport."
    monkeypatch.setattr(module + "build_container_spawner", factory)
    monkeypatch.setattr(module + "ensure_container_ready", AsyncMock())
    monkeypatch.setattr(module + "prepare_container_session_host", AsyncMock(return_value={
        "ssh": {"host_alias": "agent-container-example-1"}, "state_command": ["provider"],
    }))
    monkeypatch.setattr(module + "cleanup_container_session_host", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.resolve_controller_cwd", AsyncMock(return_value=None),
    )
    monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: 61234)
    monkeypatch.setattr(manager, "_acquire_container_lock", Mock())
    monkeypatch.setattr(manager, "_release_container_lock", Mock())
    manager._sessions[session.session_id] = session
    with pytest.raises(RuntimeError, match="factory boundary reached"):
        await manager._resume_via_new_remote_host(
            session, on_acp_event=None, permission_callback=None,
        )
    assert factory.call_args.kwargs["far_side_protocol"] == 2
    assert factory.call_args.kwargs["journal"] is manager._host_index


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_trusted_container_selects_remote_session_host(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = {
        "name": "odsp-web-1",
        "workspace_folder": "/workspaces/odsp-web",
        "ssh": {"host_alias": "agent-container-odsp-web-1"},
        "remote_command": (
            "source /tmp/agent-containers/env-123 && "
            "exec bash -lc 'copilot --acp --stdio'"
        ),
        "remote_env": "/tmp/agent-containers/env-123",
        "acp_command": (
            "cd /workspaces/odsp-web && copilot --acp --stdio"
        ),
        "reverse_forwards": ["9857:127.0.0.1:61234"],
        "state_command": ["agent-containers", "session-host-state", "odsp-web-1"],
    }
    captured: dict[str, Any] = {}

    async def fake_prepare(target: dict[str, Any], relay_port: int | None) -> dict[str, Any]:
        captured["prepare"] = (target, relay_port)
        return prepared

    async def fake_ensure(target: dict[str, Any]) -> None:
        captured["ensure"] = target

    async def fake_cleanup(target: dict[str, Any], result: dict[str, Any]) -> None:
        captured["cleanup"] = (target, result)

    transport = object()

    def fake_build(target: dict[str, Any], **kwargs: Any) -> SimpleNamespace:
        captured["build"] = (target, kwargs)
        return SimpleNamespace(transport=transport)

    async def fake_plugin_dirs(
        venue_target: dict[str, Any], selected_transport: object, repo_dir: str, **options: Any
    ) -> list[str]:
        venue_name = f"container:{venue_target['name']}"
        captured["plugin_resolve"] = (
            selected_transport,
            venue_name,
            repo_dir,
        )
        return ["/workspaces/odsp-web/.ai/odsp-web-agent"]

    async def fake_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any
    ) -> tuple[MagicMock, str]:
        callback = getattr(kwargs.get("spawner"), "prepare_child", None)
        if callback is not None:
            kwargs["remote_child_argv"] = await callback(kwargs["remote_child_argv"])
        captured["connect"] = kwargs
        client = MagicMock()
        client.is_running = True
        client.pid = 12345
        return client, "acp-container-123"

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "prepare_container_session_host",
        fake_prepare,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.ensure_container_ready",
        fake_ensure,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "cleanup_container_session_host",
        fake_cleanup,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.build_container_spawner",
        fake_build,
    )
    monkeypatch.setattr(
        SessionManager, "_connect_via_session_host", fake_connect,
    )
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.prepare_venue_plugins",
        fake_plugin_dirs,
    )
    monkeypatch.setattr(
        SessionManager, "_acquire_container_lock", lambda *args: None,
    )
    monkeypatch.setattr(
        SessionManager, "_release_container_lock", lambda *args: None,
    )
    monkeypatch.setattr(
        "agent_bridge.relay_state.get_live_relay_port", lambda: 61234,
    )
    target = SpawnTarget(
        type="command",
        spawn_command=["agent-containers", "exec", "--stdio", "odsp-web-1"],
        container={
            "name": "odsp-web-1",
            "workspace_folder": "/workspaces/odsp-web",
            "security_profile": "trusted",
            "ssh": {"host_alias": "agent-container-odsp-web-1"},
            "provider_command": ["agent-containers"],
            "acp_command": (
                "cd /workspaces/odsp-web && copilot --acp --stdio"
            ),
        },
    )
    manager = SessionManager(tmp_db)

    session = await manager.start_session(
        target,
        agent_name="container:odsp-web-1",
    )

    assert session.status == SessionStatus.IDLE
    assert captured["ensure"]["name"] == "odsp-web-1"
    assert captured["prepare"][1] == 61234
    assert captured["build"][1]["prepared"] is prepared
    assert captured["build"][1]["far_side_protocol"] == 1
    assert captured["build"][1]["journal"] is manager._host_index
    assert captured["connect"]["remote_child_argv"] == [
        "bash",
        "-lc",
        ". /tmp/agent-containers/env-123; "
        "rm -f /tmp/agent-containers/env-123; "
        "cd /workspaces/odsp-web && copilot --acp --stdio "
        "--plugin-dir=/workspaces/odsp-web/.ai/odsp-web-agent --allow-all",
    ]
    assert captured["connect"]["remote_cwd"] == "/workspaces/odsp-web"
    assert captured["plugin_resolve"] == (
        transport,
        "container:odsp-web-1",
        "/workspaces/odsp-web",
    )
    assert captured["cleanup"][1] is prepared


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_an_unproven_v2_container_launch_keeps_its_lock_and_journal(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A journalled v2 launch that is not proven holds the venue for later.

    The selected protocol and the manager's journal reach the spawner; the
    pending outcome keeps the container lock and the launching row, and the
    v1 recovery the start runs never reaps or rewrites that row.
    """
    from agent_bridge.session_host.far_side_launch import FarSideLaunchPendingError

    built: dict[str, Any] = {}
    released: list[str] = []
    reserved: dict[str, HostRecord] = {}

    def fake_build(target: dict[str, Any], **kwargs: Any) -> SimpleNamespace:
        built.update(kwargs)
        return SimpleNamespace(transport=object())

    async def pending_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any
    ) -> tuple[MagicMock, str]:
        (sid,) = self._sessions
        journal = built["journal"]
        reserved[sid] = journal.reserve_launch(HostRecord(
            session_id=sid, port=0, host_pid=0, child_pid=0, protocol_version=2,
            boundary="container", launch_id="0123456789abcdef0123456789abcdef",
            launch_secret="5e" * 32, launch_state="launching",
            instance={
                "boot_id": "00000000-0000-4000-8000-000000000001",
                "pidns": "pid:[4026532001]", "init_start": 17,
                "dir_token": "b" * 32, "machine_id": "c" * 32,
            },
            instance_scope="start",
            runtime_identity={"kind": "container", "id": "abc"}, p3_eligible=True,
            endpoint={
                "kind": "container", "remote_port": 0, "local_port": 0,
                "reverse_forwards": [], "ssh": {"host_alias": "agent-container-example-1"},
                "container": "abc",
            },
        ))
        raise FarSideLaunchPendingError("verify-unavailable", sid)

    module = "agent_bridge.session_host.container_transport."
    monkeypatch.setattr(module + "prepare_container_session_host", AsyncMock(return_value={
        "name": "example-1", "workspace_folder": "/workspaces/example",
        "ssh": {"host_alias": "agent-container-example-1"},
        "acp_command": "copilot --acp --stdio",
        "state_command": ["agent-containers", "session-host-state", "example-1"],
    }))
    monkeypatch.setattr(module + "ensure_container_ready", AsyncMock())
    monkeypatch.setattr(module + "cleanup_container_session_host", AsyncMock(return_value=True))
    monkeypatch.setattr(module + "build_container_spawner", fake_build)
    monkeypatch.setattr("agent_bridge.venue_plugins.prepare_venue_plugins",
                        AsyncMock(return_value=[]))
    monkeypatch.setattr(SessionManager, "_connect_via_session_host", pending_connect)
    monkeypatch.setattr(SessionManager, "_acquire_container_lock", lambda *args: None)
    monkeypatch.setattr(SessionManager, "_release_container_lock",
                        lambda self, sid: released.append(sid))
    monkeypatch.setattr("agent_bridge.relay_state.get_live_relay_port", lambda: 61234)
    target = SpawnTarget(type="command", container={
        "name": "example-1", "workspace_folder": "/workspaces/example",
        "provider_command": ["agent-containers"], "acp_command": "copilot --acp --stdio",
    })
    manager = SessionManager(tmp_db, far_side_protocol=2)

    session = await manager.start_session(target, agent_name="container:example-1")

    assert built["far_side_protocol"] == 2 and built["journal"] is manager._host_index
    assert session.status == SessionStatus.FAILED
    assert released == []
    container = session.target.container
    assert container is not None
    assert container["launch_pending_session_id"] == session.session_id
    journal = await asyncio.to_thread(manager._host_index.v2_launches)
    assert journal == reserved
    assert manager._host_index.get(session.session_id) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_container_cleanup_exception_does_not_fail_successful_start(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = {
        "name": "example-1",
        "workspace_folder": "/workspaces/example",
        "ssh": {"host_alias": "agent-container-example-1"},
        "acp_command": "copilot --acp --stdio",
        "state_command": ["agent-containers", "session-host-state", "example-1"],
    }

    async def fake_connect(
        self: SessionManager, target: SpawnTarget, **kwargs: Any
    ) -> tuple[MagicMock, str]:
        client = MagicMock()
        client.is_running = True
        client.pid = 12345
        return client, "acp-container-123"

    async def fail_cleanup(target: dict[str, Any], result: dict[str, Any]) -> None:
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "prepare_container_session_host",
        AsyncMock(return_value=prepared),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.ensure_container_ready",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "cleanup_container_session_host",
        fail_cleanup,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.build_container_spawner",
        lambda *args, **kwargs: SimpleNamespace(transport=object()),
    )
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.prepare_venue_plugins",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        SessionManager,
        "_connect_via_session_host",
        fake_connect,
    )
    monkeypatch.setattr(
        SessionManager, "_acquire_container_lock", lambda *args: None,
    )
    monkeypatch.setattr(
        SessionManager, "_release_container_lock", lambda *args: None,
    )
    monkeypatch.setattr(
        "agent_bridge.relay_state.get_live_relay_port",
        lambda: 61234,
    )
    target = SpawnTarget(
        type="command",
        container={
            "name": "example-1",
            "workspace_folder": "/workspaces/example",
            "provider_command": ["agent-containers"],
            "acp_command": "copilot --acp --stdio",
        },
    )

    session = await SessionManager(tmp_db).start_session(
        target,
        agent_name="container:example-1",
    )

    assert session.status == SessionStatus.IDLE
    assert session.acp_session_id == "acp-container-123"


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_codespace_handshake_failure_releases_claim(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[tuple[Any, ...]] = []

    def _record_release(*args: Any) -> bool:
        released.append(args)
        return True

    monkeypatch.setattr(
        "agent_bridge.session_manager._claim_codespace",
        lambda *_args, **_kwargs: ("ok", ""),
    )
    monkeypatch.setattr(
        "agent_bridge.session_manager._release_codespace_claim",
        _record_release,
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.codespace_transport.build_codespace_spawner",
        lambda *args, **kwargs: SimpleNamespace(transport=object()),
    )
    monkeypatch.setattr(
        "agent_bridge.venue_plugins.prepare_venue_plugins",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        SessionManager,
        "_connect_via_session_host",
        AsyncMock(side_effect=RuntimeError("handshake rejected")),
    )
    target = SpawnTarget(
        type="command",
        caller_worktree=str(tmp_db.db_path.parent),
        codespace={
            "name": "example-codespace",
            "repo": "example/repo",
            "acp_command": "copilot --acp --stdio",
            "workspace_folder": "/workspaces/example",
        },
    )

    session = await SessionManager(tmp_db).start_session(
        target,
        agent_name="codespace:example-codespace",
        caller_id=str(tmp_db.db_path.parent),
    )

    assert session.status == SessionStatus.FAILED
    assert released == [("example-codespace", str(tmp_db.db_path.parent))]


@pytest.mark.asyncio
async def test_stopped_container_is_authoritative_remote_host_death(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSpawner:
        boundary = "container"

        async def can_inspect_without_wake(self) -> bool:
            return False

        async def recover_record(self, session_id: str) -> None:
            raise AssertionError("stopped container must not be opened over SSH")

    class FakeIndex:
        def __init__(self) -> None:
            self.removed: list[str] = []
            self.existing = SimpleNamespace(
                extra={"remote_authority_v2": True},
                resume_on_reattach=False,
            )

        def get(self, session_id: str) -> SimpleNamespace:
            return self.existing

        def remove(self, session_id: str) -> None:
            self.removed.append(session_id)

        def fenced_launch(
            self, session_id: str, expected: object, *, retire: bool = False,
            replacement: object = None, allow_absent: bool = False,
            apply: Any = None, owner: object = None, confirmed_stop: bool = False,
        ) -> None:
            if replacement is not None or expected is not self.existing:
                raise AssertionError("only the observed launch may be retired")
            if retire:
                self.removed.append(session_id)
            if apply is not None:
                apply()

        def register(self, record: object) -> None:
            raise AssertionError("dead container record must not be registered")

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "build_container_spawner",
        lambda *args, **kwargs: FakeSpawner(),
    )
    manager = SessionManager(tmp_db)
    manager._host_index = FakeIndex()
    target = SpawnTarget(
        type="command",
        container={
            "name": "odsp-web-1",
            "ssh": {"host_alias": "agent-container-odsp-web-1-a1b2c3d4e5f6"},
            "provider_command": ["agent-containers"],
        },
    )
    session = Session("session-1", "container", target)
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session

    recovered = await manager._recover_remote_host_records(allow_wake=True)

    assert recovered == 0
    assert manager._host_index.removed == ["session-1"]
    assert session.session_id not in manager._remote_recovery_inconclusive


@pytest.mark.asyncio
async def test_container_state_probe_failure_retains_remote_authority(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UnknownSpawner:
        boundary = "container"

        async def can_inspect_without_wake(self) -> bool:
            raise RuntimeError("Docker control plane unavailable")

    class FakeIndex:
        def __init__(self) -> None:
            self.removed: list[str] = []
            self.existing = SimpleNamespace(
                extra={"remote_authority_v2": True},
                resume_on_reattach=False,
            )

        def get(self, session_id: str) -> SimpleNamespace:
            return self.existing

        def remove(self, session_id: str) -> None:
            self.removed.append(session_id)

        def fenced_launch(
            self, session_id: str, expected: object, *, retire: bool = False,
            replacement: object = None, allow_absent: bool = False,
            apply: Any = None, owner: object = None, confirmed_stop: bool = False,
        ) -> None:
            if replacement is not None or expected is not self.existing:
                raise AssertionError("only the observed launch may be retired")
            if retire:
                self.removed.append(session_id)
            if apply is not None:
                apply()

        def register(self, record: object) -> None:
            raise AssertionError("unknown authority must not be replaced")

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "build_container_spawner",
        lambda *args, **kwargs: UnknownSpawner(),
    )
    manager = SessionManager(tmp_db)
    manager._host_index = FakeIndex()
    target = SpawnTarget(
        type="command",
        container={
            "name": "odsp-web-1",
            "ssh": {"host_alias": "agent-container-odsp-web-1-a1b2c3d4e5f6"},
            "provider_command": ["agent-containers"],
        },
    )
    session = Session("session-1", "container", target)
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session

    recovered = await manager._recover_remote_host_records(allow_wake=True)

    assert recovered == 0
    assert manager._host_index.removed == []
    assert session.session_id in manager._remote_recovery_inconclusive


@pytest.mark.asyncio
async def test_confirmed_absent_remote_host_drops_stale_authority(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmed-absent authority file must be pruned like a dead transport.

    ``recover_record`` returning ``None`` means the far side confirmed the
    authority file does not exist (not merely unreachable). A stale HostIndex
    record must not survive that confirmation forever -- otherwise a genuinely
    dead Host can never fall through to fresh-spawn recovery.
    """

    class FakeSpawner:
        boundary = "container"

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, session_id: str) -> None:
            return None

    class FakeIndex:
        def __init__(self) -> None:
            self.removed: list[str] = []
            self.existing = SimpleNamespace(
                extra={"remote_authority_v2": True},
                resume_on_reattach=False,
            )

        def get(self, session_id: str) -> SimpleNamespace:
            return self.existing

        def remove(self, session_id: str) -> None:
            self.removed.append(session_id)

        def fenced_launch(
            self, session_id: str, expected: object, *, retire: bool = False,
            replacement: object = None, allow_absent: bool = False,
            apply: Any = None, owner: object = None, confirmed_stop: bool = False,
        ) -> None:
            if replacement is not None or expected is not self.existing:
                raise AssertionError("only the observed launch may be retired")
            if retire:
                self.removed.append(session_id)
            if apply is not None:
                apply()

        def register(self, record: object) -> None:
            raise AssertionError("confirmed-absent record must not be registered")

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "build_container_spawner",
        lambda *args, **kwargs: FakeSpawner(),
    )
    manager = SessionManager(tmp_db)
    manager._host_index = FakeIndex()
    target = SpawnTarget(
        type="command",
        container={
            "name": "odsp-web-1",
            "ssh": {"host_alias": "agent-container-odsp-web-1-a1b2c3d4e5f6"},
            "provider_command": ["agent-containers"],
        },
    )
    session = Session("session-1", "container", target)
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session

    recovered = await manager._recover_remote_host_records(allow_wake=True)

    assert recovered == 0
    assert manager._host_index.removed == ["session-1"]
    assert session.session_id not in manager._remote_recovery_inconclusive


@pytest.mark.asyncio
async def test_failed_handshake_rollback_removes_remote_holders(
    tmp_db: Database,
) -> None:
    calls: list[str] = []

    class FakeResource:
        async def terminate(self) -> None:
            calls.append("terminate")

        async def aclose(self) -> None:
            calls.append("streams-close")

        async def close(self) -> None:
            calls.append("socket-close")

    class FakeSpawned:
        boundary = "container"

        async def aclose(self) -> None:
            calls.append("spawn-close")

    class FakeSpawner:
        async def abort_spawned(self, spawned: object, session_id: str) -> bool:
            assert isinstance(spawned, FakeSpawned)
            assert session_id == "session-1"
            calls.append("remote-abort")
            return True

    manager = SessionManager(tmp_db)
    manager._forwards["session-1"] = object()
    manager._relays["session-1"] = [object()]
    result: dict[str, Any] = {}

    confirmed = await manager._rollback_failed_host_launch(
        FakeSpawner(),
        FakeSpawned(),
        FakeResource(),
        FakeResource(),
        "session-1",
        result,
    )

    assert confirmed is True
    assert calls == [
        "terminate",
        "streams-close",
        "socket-close",
        "remote-abort",
        "spawn-close",
    ]
    assert result == {
        "host_process_removed": True,
        "child_process_removed": True,
        "remote_authority_removed": True,
        "forward_removed": True,
        "relay_removed": True,
    }


@pytest.mark.asyncio
async def test_finalize_failed_handshake_removes_session_and_target_lock(
    tmp_db: Database,
) -> None:
    class FakeLock:
        released = False

        def release(self) -> None:
            self.released = True

    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session(
        "session-1",
        "failed",
        target,
        agent_name="container:example-1",
        caller_id="venue-parity:test",
    )
    session.status = SessionStatus.FAILED
    session.parity_fault_result = {
        "host_process_removed": True,
        "child_process_removed": True,
        "remote_authority_removed": True,
        "provider_cleanup": True,
        "forward_removed": True,
        "relay_removed": True,
    }
    session.event_log = EventLog(db=tmp_db, session_id=session.session_id)
    manager._sessions[session.session_id] = session
    lock = FakeLock()
    manager._container_locks["example-1"] = (lock, session.session_id)
    manager._container_lock_sessions[session.session_id] = "example-1"
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=session.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.FAILED.value,
        now=1,
        target_json=target.to_json(),
    )

    result = await manager.finalize_parity_fault_start(
        session,
        FAILED_ACP_HANDSHAKE_FAULT,
    )

    assert result["cleanup_confirmed"] is True
    assert result["session_row_removed"] is True
    assert result["session_memory_removed"] is True
    assert result["target_lock_removed"] is True
    assert result["ownership_retained"] is False
    assert lock.released is True


@pytest.mark.asyncio
async def test_failed_handshake_provider_cleanup_retains_container_lock(
    tmp_db: Database,
) -> None:
    class FakeLock:
        def release(self) -> None:
            raise AssertionError("inconclusive cleanup must retain the lock")

    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session(
        "session-1",
        "failed",
        target,
        agent_name="container:example-1",
        caller_id="venue-parity:test",
    )
    session.status = SessionStatus.FAILED
    session.parity_fault_result = {
        "host_process_removed": True,
        "child_process_removed": True,
        "remote_authority_removed": True,
        "provider_cleanup": False,
        "forward_removed": True,
        "relay_removed": True,
    }
    session.event_log = EventLog(db=tmp_db, session_id=session.session_id)
    manager._sessions[session.session_id] = session
    manager._container_locks["example-1"] = (
        FakeLock(),
        session.session_id,
    )
    manager._container_lock_sessions[session.session_id] = "example-1"
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=session.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.FAILED.value,
        now=1,
        target_json=target.to_json(),
    )

    result = await manager.finalize_parity_fault_start(
        session,
        FAILED_ACP_HANDSHAKE_FAULT,
    )

    assert result["cleanup_confirmed"] is False
    assert result["ownership_retained"] is True
    assert result["durable_session_retained"] is True
    with pytest.raises(RuntimeError, match="already owned"):
        manager._acquire_container_lock("session-2", "example-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("released, concurrent_end, cancel", [
    (False, False, False), (True, False, False), (True, True, False),
    (False, False, True), (True, False, True),
])
async def test_failed_handshake_claim_release_settles_receipt_before_session_removal(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
    released: bool,
    concurrent_end: bool,
    cancel: bool,
) -> None:
    import threading

    entered, finish = threading.Event(), threading.Event()

    def release_claim(*identity: object) -> bool:
        if cancel:
            entered.set()
            assert finish.wait(5)
        return released

    release = Mock(side_effect=release_claim)
    monkeypatch.setattr(
        "agent_bridge.session_manager._release_codespace_claim",
        release,
    )
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        caller_worktree="venue-parity:test",
        codespace={
            "name": "example-codespace",
            "repo": "example/repo",
            "acp_command": "copilot --acp --stdio",
        },
    )
    session = Session(
        "session-1",
        "failed",
        target,
        agent_name="codespace:example-codespace",
        caller_id="venue-parity:test",
    )
    session.status = SessionStatus.FAILED
    session.parity_fault_result = {
        "host_process_removed": True,
        "child_process_removed": True,
        "remote_authority_removed": True,
        "provider_cleanup": True,
        "forward_removed": True,
        "relay_removed": True,
    }
    session.event_log = EventLog(db=tmp_db, session_id=session.session_id)
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=session.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.FAILED.value,
        now=1,
        target_json=target.to_json(),
    )

    finalization = asyncio.create_task(
        manager.finalize_parity_fault_start(session, FAILED_ACP_HANDSHAKE_FAULT),
    )
    try:
        if cancel:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            finalization.cancel()
            await asyncio.sleep(0)
            finalization.cancel()
            await asyncio.sleep(0)
            assert not finalization.done()
            finish.set()
            if released:
                with pytest.raises(asyncio.CancelledError):
                    await finalization
                release.assert_called_once_with("example-codespace", "venue-parity:test")
                assert manager.get_session(session.session_id) is None
                assert tmp_db.get_session(session.session_id) is None
                assert session.session_id not in manager._codespace_lock_sessions
                return
        if concurrent_end:
            result, _ended = await asyncio.gather(
                finalization, manager.end_session(session.session_id, force=True),
            )
        else:
            result = await finalization
    finally:
        finish.set()
        with contextlib.suppress(BaseException):
            await finalization

    release.assert_called_once_with("example-codespace", "venue-parity:test")
    assert result["cleanup_confirmed"] is released
    assert result["codespace_claim_removed"] is released
    assert result["ownership_retained"] is not released
    if released:
        assert manager.get_session(session.session_id) is None
        assert tmp_db.get_session(session.session_id) is None
    else:
        assert result["durable_session_retained"] is True
        assert manager.get_session(session.session_id) is session
        manager._release_codespace_lock(session.session_id)


@pytest.mark.asyncio
async def test_container_recreate_retires_old_session_and_transfers_lock(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={
            "name": "example-1",
            "security_profile": "trusted",
            "provider_command": ["agent-containers"],
            "state_command": [
                "agent-containers",
                "session-host-state",
                "example-1",
            ],
            "acp_command": "copilot --acp --stdio",
        },
    )
    old = Session(
        "session-1",
        "old",
        target,
        agent_name="container:example-1",
        caller_id="venue-parity:test",
        caller_session_id="caller-session-1",
    )
    old.status = SessionStatus.IDLE
    old.acp_session_id = "acp-1"
    old.client = MagicMock(is_running=True, pid=123)
    old.mcp_servers = [{"name": "example", "command": "example-mcp"}]
    old.event_log = EventLog(db=tmp_db, session_id=old.session_id)
    manager._sessions[old.session_id] = old
    tmp_db.create_session(
        session_id=old.session_id,
        name=old.name,
        agent_name=old.agent_name,
        caller_id=old.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=old.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="container",
    ))
    manager._container_lock_sessions[old.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), old.session_id)

    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.container_state",
        AsyncMock(return_value={
            "name": "example-1",
            "running": True,
            "container_id": "a" * 64,
        }),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "recreate_container_for_parity",
        AsyncMock(return_value={
            "name": "example-1",
            "old_container_id": "a" * 64,
            "new_container_id": "b" * 64,
            "running": True,
            "identity_changed": True,
        }),
    )
    monkeypatch.setattr(manager, "_stop_relays", AsyncMock())

    async def fake_end(session_id: str, *, force: bool = False) -> None:
        assert session_id == old.session_id
        manager._sessions.pop(session_id)
        tmp_db.delete_session(session_id)

    async def fake_start(
        replacement_target: SpawnTarget,
        agent_name: str | None = None,
        caller_id: str | None = None,
        **kwargs: Any,
    ) -> Session:
        assert kwargs["mcp_servers"] == [
            {"name": "example", "command": "example-mcp"}
        ]
        assert kwargs["caller_session_id"] == "caller-session-1"
        new = Session(
            "session-2",
            "new",
            replacement_target,
            agent_name=agent_name,
            caller_id=caller_id,
            caller_session_id=kwargs["caller_session_id"],
        )
        new.status = SessionStatus.IDLE
        new.acp_session_id = "acp-2"
        new.client = MagicMock(is_running=True, pid=456)
        manager._sessions[new.session_id] = new
        manager._transfer_container_lock(
            old.session_id,
            new.session_id,
            "example-1",
        )
        manager._host_index.register(HostRecord(
            session_id=new.session_id,
            port=5001,
            host_pid=400,
            child_pid=456,
            boundary="container",
        ))
        return new

    monkeypatch.setattr(manager, "end_session", fake_end)
    monkeypatch.setattr(manager, "start_session", fake_start)

    result = await manager.recreate_container_for_parity(
        old.session_id,
        timeout=1,
    )

    assert result["container_identity_changed"] is True
    assert result["old_session_removed"] is True
    assert result["old_host_index_removed"] is True
    assert result["target_lock_transferred"] is True
    assert result["old_host_pid"] == 300
    assert result["replacement_host_pid"] == 400
    assert result["old_child_pid"] == 123
    assert result["replacement_child_pid"] == 456


@pytest.mark.asyncio
async def test_container_recreate_failed_replacement_keeps_target_owned(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={
            "name": "example-1",
            "security_profile": "trusted",
            "provider_command": ["agent-containers"],
            "state_command": [
                "agent-containers",
                "session-host-state",
                "example-1",
            ],
            "acp_command": "copilot --acp --stdio",
        },
    )
    old = Session(
        "session-1",
        "old",
        target,
        agent_name="container:example-1",
        caller_id="venue-parity:test",
    )
    old.status = SessionStatus.IDLE
    old.acp_session_id = "acp-1"
    old.client = MagicMock(is_running=True, pid=123)
    manager._sessions[old.session_id] = old
    tmp_db.create_session(
        session_id=old.session_id,
        name=old.name,
        agent_name=old.agent_name,
        caller_id=old.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=old.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="container",
    ))
    manager._container_lock_sessions[old.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), old.session_id)
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.container_state",
        AsyncMock(return_value={
            "name": "example-1",
            "running": True,
            "container_id": "a" * 64,
        }),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "recreate_container_for_parity",
        AsyncMock(return_value={
            "name": "example-1",
            "old_container_id": "a" * 64,
            "new_container_id": "b" * 64,
            "running": True,
            "identity_changed": True,
        }),
    )

    async def failed_start(
        replacement_target: SpawnTarget,
        agent_name: str | None = None,
        caller_id: str | None = None,
        **kwargs: Any,
    ) -> Session:
        failed = Session(
            "session-2",
            "failed",
            replacement_target,
            agent_name=agent_name,
            caller_id=caller_id,
        )
        failed.status = SessionStatus.FAILED
        manager._sessions[failed.session_id] = failed
        manager._transfer_container_lock(
            old.session_id,
            failed.session_id,
            "example-1",
        )
        return failed

    monkeypatch.setattr(manager, "start_session", failed_start)

    with pytest.raises(
        RuntimeError,
        match="session-2 failed to reach idle and retains target ownership",
    ):
        await manager.recreate_container_for_parity(old.session_id, timeout=1)

    assert manager.get_session(old.session_id) is old
    assert old.status == SessionStatus.FAILED
    assert manager._host_index.get(old.session_id) is not None
    assert _db_row(tmp_db, old.session_id)["status"] == SessionStatus.FAILED.value
    assert manager._container_lock_sessions["session-2"] == "example-1"
    replacement = manager.get_session("session-2")
    assert replacement is not None and replacement.target.container is not None
    assert (
        replacement.target.container[
            "recreate_failed_without_host"
        ]
        is True
    )
    with pytest.raises(RuntimeError, match="already owned"):
        manager._acquire_container_lock("session-3", "example-1")

    await manager.end_session("session-2", force=True)
    assert "session-2" not in manager._container_lock_sessions
    assert "example-1" not in manager._container_locks


@pytest.mark.asyncio
async def test_end_with_inconclusive_missing_host_retains_session_and_lock(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session("session-1", "container", target)
    session.status = SessionStatus.IDLE
    manager._sessions[session.session_id] = session
    manager._container_lock_sessions[session.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), session.session_id)
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )

    async def inconclusive(*args: Any, **kwargs: Any) -> int:
        manager._remote_recovery_inconclusive.add(session.session_id)
        return 0

    monkeypatch.setattr(
        manager,
        "_recover_remote_host_records",
        inconclusive,
    )

    with pytest.raises(RemoteHostRecoveryPendingError, match="inconclusive"):
        await manager.end_session(session.session_id, force=True)

    assert manager.get_session(session.session_id) is session
    assert tmp_db.get_session(session.session_id) is not None
    assert manager._container_lock_sessions[session.session_id] == "example-1"
    assert manager._container_locks["example-1"][1] == session.session_id


@pytest.mark.asyncio
async def test_end_with_confirmed_missing_host_releases_container_lock(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session("session-1", "container", target)
    session.status = SessionStatus.FAILED
    manager._sessions[session.session_id] = session
    manager._container_lock_sessions[session.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), session.session_id)
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="command",
        status=SessionStatus.FAILED.value,
        now=1,
        target_json=target.to_json(),
    )
    monkeypatch.setattr(
        manager,
        "_recover_remote_host_records",
        AsyncMock(return_value=0),
    )

    await manager.end_session(session.session_id, force=True)

    assert manager.get_session(session.session_id) is None
    assert session.session_id not in manager._container_lock_sessions
    assert "example-1" not in manager._container_locks


@pytest.mark.asyncio
async def test_end_with_recovered_live_host_retains_owner_when_reap_fails(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session("session-1", "container", target)
    session.status = SessionStatus.IDLE
    manager._sessions[session.session_id] = session
    manager._container_lock_sessions[session.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), session.session_id)
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )

    async def recover(*args: Any, **kwargs: Any) -> int:
        manager._host_index.register(HostRecord(
            session_id=session.session_id,
            port=5000,
            host_pid=300,
            child_pid=123,
            boundary="container",
            endpoint={"kind": "container"},
        ))
        return 1

    monkeypatch.setattr(manager, "_recover_remote_host_records", recover)
    monkeypatch.setattr(
        manager,
        "_remote_reap",
        AsyncMock(return_value=False),
    )

    with pytest.raises(RemoteHostRecoveryPendingError, match="reap is inconclusive"):
        await manager.end_session(session.session_id, force=True)

    assert manager.get_session(session.session_id) is session
    assert session.status == SessionStatus.FAILED
    assert tmp_db.get_session(session.session_id) is not None
    assert manager._host_index.get(session.session_id) is not None
    assert manager._container_lock_sessions[session.session_id] == "example-1"


@pytest.mark.asyncio
async def test_end_with_recovered_live_host_deletes_after_confirmed_reap(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={"name": "example-1"},
    )
    session = Session("session-1", "container", target)
    session.status = SessionStatus.IDLE
    manager._sessions[session.session_id] = session
    manager._container_lock_sessions[session.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), session.session_id)
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=session.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="container",
        endpoint={"kind": "container"},
    ))

    async def confirmed_reap(rec: HostRecord, endpoint: dict[str, Any]) -> bool:
        manager._release_container_lock(rec.session_id)
        return True

    monkeypatch.setattr(manager, "_remote_reap", confirmed_reap)

    await manager.end_session(session.session_id, force=True)

    assert manager.get_session(session.session_id) is None
    assert manager._host_index.get(session.session_id) is None
    assert session.session_id not in manager._container_lock_sessions
    assert "example-1" not in manager._container_locks


@pytest.mark.asyncio
async def test_end_session_codespace_boundary_awaits_confirmed_reap(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CodeSpace-boundary end_session must AWAIT and VERIFY the far-side
    kill like the container-boundary path does -- not fire-and-forget it via
    _reap_host_record's own _schedule_remote_reap, which never joins the
    background task and can leave a real CodeSpace Session Host + child alive
    if the caller (e.g. a short-lived test event loop) moves on first."""
    target = SpawnTarget(type="codespace")
    session = Session("session-1", "codespace", target)
    session.status = SessionStatus.IDLE
    manager = SessionManager(tmp_db)
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="codespace",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=session.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="codespace",
        endpoint={"kind": "codespace"},
    ))

    reap_called_with: list[tuple[str, dict[str, Any]]] = []

    async def confirmed_reap(rec: HostRecord, endpoint: dict[str, Any]) -> bool:
        reap_called_with.append((rec.session_id, endpoint))
        return True

    monkeypatch.setattr(manager, "_remote_reap", confirmed_reap)

    await manager.end_session(session.session_id, force=True)

    # The real assertion: end_session awaited _remote_reap itself (not just
    # scheduled it) -- it ran synchronously within this call, confirmed dead,
    # and only then dropped the index record.
    assert reap_called_with == [(session.session_id, {"kind": "codespace"})]
    assert manager._host_index.get(session.session_id) is None


@pytest.mark.asyncio
async def test_end_session_codespace_boundary_raises_on_inconclusive_reap(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inconclusive far-side kill must retain the session/index record and
    surface RemoteHostRecoveryPendingError -- the same contract the
    container-boundary path already gets -- rather than silently reporting
    success while the real CodeSpace Session Host may still be alive."""
    target = SpawnTarget(type="codespace")
    session = Session("session-1", "codespace", target)
    session.status = SessionStatus.IDLE
    manager = SessionManager(tmp_db)
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=None,
        caller_id=None,
        target_dir=None,
        target_type="codespace",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=session.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="codespace",
        endpoint={"kind": "codespace"},
    ))

    monkeypatch.setattr(
        manager,
        "_remote_reap",
        AsyncMock(return_value=False),
    )

    with pytest.raises(RemoteHostRecoveryPendingError, match="inconclusive"):
        await manager.end_session(session.session_id, force=True)

    assert session.status == SessionStatus.FAILED
    assert manager._host_index.get(session.session_id) is not None


@pytest.fixture
def remote_reap_stop(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_RemoteReapStop]:
    from ssh_manager import TargetLock

    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command", codespace={"name": "example-codespace"},
        caller_worktree=str(tmp_path),
    )
    session = Session("reap-stop", "retained", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "retained-conversation"
    session.turn_count = 1
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session.session_id, session.name, None, target.cwd, target.type,
        session.status.value, time.time(), target_json=target.to_json(),
        acp_session_id=session.acp_session_id,
    )
    manager._host_index.register(HostRecord(
        session_id=session.session_id, port=5000, host_pid=300, child_pid=123,
        boundary="codespace", endpoint={"kind": "codespace"},
    ))
    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: tmp_path / "locks")
    manager._acquire_codespace_lock(session.session_id, "example-codespace")
    other_lock = TargetLock("unrelated-codespace").acquire()
    release_claim = Mock(side_effect=AssertionError("stop must retain the durable claim"))
    monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release_claim)
    try:
        yield manager, session, other_lock
    finally:
        manager._release_codespace_lock(session.session_id)
        other_lock.release()


@pytest.mark.asyncio
async def test_remote_reap_stop_waits_for_confirmation_and_releases_only_connection(
    remote_reap_stop: _RemoteReapStop, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, other_lock = remote_reap_stop
    entered, finish = asyncio.Event(), asyncio.Event()
    manager._remote_recovery_inconclusive.add(session.session_id)
    reap_calls = 0
    lock_dir = manager._codespace_locks["example-codespace"][0].path.parent

    def probe_connection() -> int:
        return subprocess.run(
            [sys.executable, "-c",
             "import sys\nfrom pathlib import Path\n"
             "from ssh_manager import TargetLock, TargetBusyError\n"
             "try:\n"
             " with TargetLock('example-codespace', directory=Path(sys.argv[1])): pass\n"
             "except TargetBusyError: sys.exit(75)\n",
             str(lock_dir)],
            capture_output=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        ).returncode

    async def confirm(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal reap_calls
        reap_calls += 1
        entered.set()
        await finish.wait()
        from agent_bridge.session_host.remote_stop import STOP_MARKER

        gone = '{"state": "gone", "reason": "host exited", "authority": "kept"}'
        return SimpleNamespace(exit_code=0, stdout=STOP_MARKER + gone)

    monkeypatch.setattr("ssh_manager.ConnectionManager", lambda **_k: SimpleNamespace(
        ensure_connected=AsyncMock(), disconnect=AsyncMock(), exec_command=confirm,
    ))
    monkeypatch.setattr(
        "agent_bridge.session_host.endpoints.ssh_config_from_endpoint",
        lambda endpoint: SimpleNamespace(host_alias="synthetic"),
    )
    operation = asyncio.create_task(manager.stop_session(session.session_id, reap_host=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not operation.done()
        assert manager._host_index.get(session.session_id) is not None
        assert session.session_id in manager._codespace_lock_sessions
        assert probe_connection() == 75
        finish.set()
        await operation
        assert session.status == SessionStatus.STOPPED
        assert manager._host_index.get(session.session_id) is None
        assert session.session_id not in manager._codespace_lock_sessions
        assert probe_connection() == 0
        assert cast("LockHolder", other_lock.read_holder()).pid == os.getpid()
        row = manager.db.get_session(session.session_id)
        assert row is not None
        assert row["acp_session_id"] == "retained-conversation"
        assert SpawnTarget.from_json(row["target_json"]).caller_worktree == session.target.caller_worktree
        assert not manager._remote_reap_tasks
        await manager.stop_session(session.session_id, reap_host=True)
        assert reap_calls == 1
    finally:
        finish.set()
        await asyncio.gather(operation, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_reap_stop_cancellation_preserves_custody(
    remote_reap_stop: _RemoteReapStop, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, session, _other_lock = remote_reap_stop
    monkeypatch.setattr(manager, "_remote_reap", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await manager.stop_session(session.session_id, reap_host=True)
    assert manager._host_index.get(session.session_id) is not None
    assert session.session_id in manager._codespace_lock_sessions
    assert session.status != SessionStatus.STOPPED
    assert session.background_recovery_enabled is False
    assert not manager._remote_reap_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("record_present", [True, False])
@pytest.mark.parametrize("reap_raises", [True, False])
async def test_remote_reap_stop_retains_unconfirmed_custody(
    remote_reap_stop: _RemoteReapStop, monkeypatch: pytest.MonkeyPatch,
    record_present: bool, reap_raises: bool,
) -> None:
    manager, session, other_lock = remote_reap_stop
    if not record_present:
        manager._host_index.remove(session.session_id)
    reap = AsyncMock(return_value=False, side_effect=ValueError("invalid endpoint") if reap_raises else None)
    monkeypatch.setattr(manager, "_remote_reap", reap)

    with pytest.raises(RemoteHostRecoveryPendingError, match="retained session"):
        await manager.stop_session(session.session_id, reap_host=True)

    assert session.status != SessionStatus.STOPPED
    assert _db_row(manager.db, session.session_id)["acp_session_id"] == "retained-conversation"
    assert (manager._host_index.get(session.session_id) is not None) == record_present
    assert session.session_id in manager._codespace_lock_sessions
    assert cast("LockHolder", other_lock.read_holder()).pid == os.getpid()
    assert not manager._remote_reap_tasks
    assert reap.await_count == int(record_present)


@pytest.mark.asyncio
async def test_remote_reap_stop_refuses_active_background_tasks(
    remote_reap_stop: _RemoteReapStop, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_manager import SessionBusyError

    manager, session, _other_lock = remote_reap_stop
    monkeypatch.setattr(type(session), "has_active_background_tasks", property(lambda _: True))
    monkeypatch.setattr(type(session), "active_background_tasks", property(lambda _: ["active-task"]))
    reap = AsyncMock()
    monkeypatch.setattr(manager, "_remote_reap", reap)
    with pytest.raises(SessionBusyError):
        await manager.stop_session(session.session_id, reap_host=True)
    reap.assert_not_awaited()
    assert manager._host_index.get(session.session_id) is not None
    assert session.session_id in manager._codespace_lock_sessions


@pytest.mark.asyncio
async def test_container_recreate_post_removal_failure_marks_predecessor_failed(
    tmp_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host.container_transport import (
        ContainerRecreateAfterRemovalError,
    )

    manager = SessionManager(tmp_db)
    target = SpawnTarget(
        type="command",
        container={
            "name": "example-1",
            "security_profile": "trusted",
            "provider_command": ["agent-containers"],
            "state_command": [
                "agent-containers",
                "session-host-state",
                "example-1",
            ],
        },
    )
    old = Session(
        "session-1",
        "old",
        target,
        agent_name="container:example-1",
        caller_id="venue-parity:test",
    )
    old.status = SessionStatus.IDLE
    old.client = MagicMock(is_running=True, pid=123)
    manager._sessions[old.session_id] = old
    tmp_db.create_session(
        session_id=old.session_id,
        name=old.name,
        agent_name=old.agent_name,
        caller_id=old.caller_id,
        target_dir=None,
        target_type="command",
        status=SessionStatus.IDLE.value,
        now=1,
        target_json=target.to_json(),
    )
    manager._host_index.register(HostRecord(
        session_id=old.session_id,
        port=5000,
        host_pid=300,
        child_pid=123,
        boundary="container",
    ))
    manager._container_lock_sessions[old.session_id] = "example-1"
    manager._container_locks["example-1"] = (MagicMock(), old.session_id)
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport.container_state",
        AsyncMock(return_value={
            "name": "example-1",
            "running": True,
            "container_id": "a" * 64,
        }),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.container_transport."
        "recreate_container_for_parity",
        AsyncMock(side_effect=ContainerRecreateAfterRemovalError(
            "replacement failed"
        )),
    )

    with pytest.raises(
        ContainerRecreateAfterRemovalError,
        match="replacement failed",
    ):
        await manager.recreate_container_for_parity(old.session_id, timeout=1)

    assert old.status == SessionStatus.FAILED
    assert _db_row(tmp_db, old.session_id)["status"] == SessionStatus.FAILED.value
    assert manager._host_index.get(old.session_id) is not None
    assert manager._container_lock_sessions[old.session_id] == "example-1"

    old.client = None
    await manager.end_session(old.session_id, force=True)
    assert manager._host_index.get(old.session_id) is None
    assert old.session_id not in manager._container_lock_sessions
    assert "example-1" not in manager._container_locks


class _ParityRelayProcess:
    def __init__(
        self, owner: _ParityRelay, pid: int, *, replacement_pid: int | None = None
    ) -> None:
        self._owner = owner
        self.pid = pid
        self.returncode: int | None = None
        self._replacement_pid = replacement_pid

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        if self._replacement_pid is not None:
            self._owner._proc = _ParityRelayProcess(
                self._owner,
                self._replacement_pid,
            )
        return self.returncode


class _ParityRelay:
    def __init__(self, pid: int, replacement_pid: int | None) -> None:
        self._proc = _ParityRelayProcess(
            self,
            pid,
            replacement_pid=replacement_pid,
        )

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None


@pytest.mark.asyncio
async def test_parity_relay_interrupt_preserves_single_owner(
    tmp_db: Database, tmp_path: Path,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    manager._sessions["s1"] = cast(Session, SimpleNamespace(
        session_id="s1",
        caller_id="venue-parity:test",
        status=SessionStatus.IDLE,
    ))
    relay = _ParityRelay(100, 200)
    manager._relays["s1"] = [relay]

    result = await manager.interrupt_relays_for_parity("s1", timeout=1)

    assert result == {
        "owner_count_before": 1,
        "owner_count_after": 1,
        "interrupted_count": 1,
        "all_recovered": True,
        "owner_identity_preserved": True,
        "processes_replaced": True,
    }
    assert manager._relays["s1"] == [relay]
    assert relay.is_alive is True
    assert relay._proc.pid == 200


@pytest.mark.asyncio
async def test_parity_relay_interrupt_requires_harness_owned_idle_session(
    tmp_db: Database,
    tmp_path: Path,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    manager._sessions["s1"] = cast(Session, SimpleNamespace(
        session_id="s1",
        caller_id="ordinary-caller",
        status=SessionStatus.IDLE,
    ))

    with pytest.raises(PermissionError, match="venue-parity"):
        await manager.interrupt_relays_for_parity("s1", timeout=1)

    manager._sessions["s1"].caller_id = "venue-parity:test"
    manager._sessions["s1"].status = SessionStatus.RUNNING
    with pytest.raises(RuntimeError, match="idle session"):
        await manager.interrupt_relays_for_parity("s1", timeout=1)


class TestRemoteForwardRelaySupervision:
    """Remote Session-Host reattach owns relay supervisors separately from -L."""

    class _Forward:
        instances: list["TestRemoteForwardRelaySupervision._Forward"] = []

        def __init__(
            self, config: Any, remote_port: int, *, local_port: int | None = None, **kw: Any
        ) -> None:
            self.config = config
            self.remote_port = remote_port
            self.local_port = local_port or 49555
            self.kw = kw
            self.established = 0
            self.refreshed = 0
            self.cancelled = 0
            self._proc = None
            self.__class__.instances.append(self)

        async def establish(self) -> int:
            self.established += 1
            return self.local_port

        async def refresh(self) -> int:
            self.refreshed += 1
            return self.local_port

        async def cancel(self) -> None:
            self.cancelled += 1

    class _Relay:
        instances: list["TestRemoteForwardRelaySupervision._Relay"] = []

        def __init__(
            self, config: Any, relay_port: int, *, serving_probe: Any = None, **kw: Any
        ) -> None:
            self.config = config
            self.relay_port = relay_port
            self.serving_probe = serving_probe
            self.kw = kw
            self.started = 0
            self.stopped = 0
            self.is_alive = False
            self._proc = None
            self.__class__.instances.append(self)

        async def start(self) -> None:
            self.started += 1
            self.is_alive = True

        async def stop(self) -> None:
            self.stopped += 1
            self.is_alive = False

    @pytest.fixture(autouse=True)
    def _patch_endpoint_forwards(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        from agent_bridge.session_host import endpoints as endpoints_mod

        self._Forward.instances.clear()
        self._Relay.instances.clear()
        monkeypatch.setattr(endpoints_mod, "LocalForward", self._Forward)
        monkeypatch.setattr(endpoints_mod, "SupervisedRelayForward", self._Relay)
        yield
        self._Forward.instances.clear()
        self._Relay.instances.clear()

    @staticmethod
    def _indexed(manager: SessionManager, **fields: Any) -> Any:
        """A real launch record, indexed so the launch fence admits it."""
        from agent_bridge.session_host.host_index import HostRecord

        rec = HostRecord(port=49555, host_pid=111, child_pid=222, **fields)
        manager._host_index.register(rec)
        return rec

    @staticmethod
    def _endpoint(reverse_forwards: list[str] | None = None) -> dict[str, Any]:
        return {
            "kind": "codespace",
            "remote_port": 51000,
            "local_port": 49555,
            "reverse_forwards": list(reverse_forwards or []),
            "ssh": {
                "host_alias": "cs.box",
                "hostname": None,
                "user": "vscode",
                "port": None,
                "identity_file": None,
                "proxy_command": None,
                "config_file": "cs.config",
                "extra_options": {},
            },
        }

    @pytest.mark.asyncio
    async def test_ensure_forward_rebuilds_l_only_and_starts_relay(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="codespace",
            endpoint=self._endpoint(["9857:127.0.0.1:9857"]),
        )

        await manager._ensure_forward(rec)

        assert len(self._Forward.instances) == 1
        assert self._Forward.instances[0].kw.get("reverse_forwards") is None
        assert self._Forward.instances[0].established == 1
        assert len(self._Relay.instances) == 1
        assert self._Relay.instances[0].relay_port == 9857
        assert self._Relay.instances[0].started == 1
        assert manager._relays["s1"] == [self._Relay.instances[0]]

    @pytest.mark.asyncio
    async def test_ensure_forward_leaves_live_relay_on_front_reattach(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="codespace",
            endpoint=self._endpoint(["9857:127.0.0.1:9857"]),
        )
        forward = self._Forward(None, 51000)
        live_relay = self._Relay(None, 9857)
        live_relay.is_alive = True
        manager._forwards["s1"] = forward
        manager._relays["s1"] = [live_relay]

        await manager._ensure_forward(rec)

        assert forward.refreshed == 1
        assert live_relay.stopped == 0
        assert len(self._Relay.instances) == 1

    @pytest.mark.asyncio
    async def test_ensure_forward_replaces_dead_prior_relay(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="codespace",
            endpoint=self._endpoint(["9857:127.0.0.1:9857"]),
        )
        dead_relay = self._Relay(None, 9857)
        dead_relay.is_alive = False
        manager._relays["s1"] = [dead_relay]

        await manager._ensure_forward(rec)

        assert dead_relay.stopped == 1
        assert len(self._Relay.instances) == 2
        assert self._Relay.instances[-1].started == 1
        assert manager._relays["s1"] == [self._Relay.instances[-1]]

    @pytest.mark.asyncio
    async def test_stopped_container_refreshes_relay_to_current_host_port(
        self, tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_bridge import relay_state
        from agent_bridge.session_host import endpoints as endpoints_mod

        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        endpoint = self._endpoint(["9857:127.0.0.1:60000"])
        endpoint["kind"] = "container"
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="container",
            endpoint=endpoint,
        )
        forward = self._Forward(None, 51000)
        prior_relay = self._Relay(None, 9857)
        prior_relay.is_alive = True
        manager._forwards["s1"] = forward
        manager._relays["s1"] = [prior_relay]

        async def ready_probe() -> bool:
            return True

        probe_budgets: list[tuple[bool, float]] = []

        def probe_factory(
            _endpoint: dict[str, Any], *, fail_open: bool = True, timeout: float = 60.0
        ) -> Callable[[int], Callable[[], Coroutine[Any, Any, bool]]]:
            probe_budgets.append((fail_open, timeout))
            return lambda _port: ready_probe

        manager._timeouts.session_host_ready = 150.0
        monkeypatch.setattr(relay_state, "get_live_relay_port", lambda: 62000)
        monkeypatch.setattr(
            endpoints_mod,
            "endpoint_serving_probe_factory",
            probe_factory,
        )

        await manager._ensure_forward(
            rec,
            refresh_relays=True,
            require_relay_ready=True,
        )

        current = self._Relay.instances[-1]
        assert prior_relay.stopped == 1
        assert current is not prior_relay
        assert current.kw["host_port_resolver"]() == 62000
        assert current.started == 1
        assert manager._relays["s1"] == [current]
        assert probe_budgets == [(True, 150.0), (False, 150.0)]

    @pytest.mark.asyncio
    async def test_stopped_container_relay_failure_is_explicit(
        self, tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_bridge.session_host import endpoints as endpoints_mod

        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        endpoint = self._endpoint(["9857:127.0.0.1:60000"])
        endpoint["kind"] = "container"
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="container",
            endpoint=endpoint,
        )
        prior_relay = self._Relay(None, 9857)
        prior_relay.is_alive = True
        manager._relays["s1"] = [prior_relay]

        async def failed_start(_relay: object) -> None:
            raise RuntimeError("reverse-forward failed")

        monkeypatch.setattr(self._Relay, "start", failed_start)
        monkeypatch.setattr(
            endpoints_mod,
            "endpoint_serving_probe_factory",
            lambda _endpoint, fail_open=True, timeout=60.0: lambda _port: AsyncMock(
                return_value=True
            ),
        )

        with pytest.raises(
            CredentialRelayReadinessError,
            match="before stopped session",
        ):
            await manager._ensure_forward(
                rec,
                refresh_relays=True,
                require_relay_ready=True,
            )

        assert prior_relay.stopped == 1
        assert "s1" not in manager._relays

    @pytest.mark.asyncio
    async def test_stopped_container_missing_relay_declaration_is_explicit(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        endpoint = self._endpoint()
        endpoint["kind"] = "container"
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="container",
            endpoint=endpoint,
        )

        with pytest.raises(
            CredentialRelayReadinessError,
            match="no recoverable reverse-forward declaration",
        ):
            await manager._ensure_forward(
                rec,
                refresh_relays=True,
                require_relay_ready=True,
            )

        assert "s1" not in manager._relays
        assert self._Relay.instances == []

    @pytest.mark.asyncio
    async def test_stopped_container_relay_disabled_skips_readiness_gate(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        endpoint = self._endpoint()
        endpoint["kind"] = "container"
        rec = self._indexed(
            manager,
            session_id="s1",
            boundary="container",
            endpoint=endpoint,
        )

        await manager._ensure_forward(
            rec,
            refresh_relays=False,
            require_relay_ready=False,
        )

        assert "s1" not in manager._relays
        assert self._Relay.instances == []

    @pytest.mark.asyncio
    async def test_drop_forward_stops_relay_and_l_forward(
        self, tmp_db: Database, tmp_path: Path,
    ) -> None:
        manager = SessionManager(
            tmp_db, session_host_state_dir=str(tmp_path),
        )
        forward = self._Forward(None, 51000)
        relay = self._Relay(None, 9857)
        relay.is_alive = True
        manager._forwards["s1"] = forward
        manager._relays["s1"] = [relay]

        await manager._drop_forward("s1")

        assert relay.stopped == 1
        assert forward.cancelled == 1
        assert "s1" not in manager._forwards
        assert "s1" not in manager._relays


@pytest.mark.asyncio
async def test_startup_reattach_resumes_session_stopped_while_starting(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A surviving Session Host that was STARTING at daemon restart is re-driven."""
    tmp_db.create_session(
        "session-1", "agent", None, str(tmp_path), "local", "starting", 1,
        acp_session_id="acp-1",
    )
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = manager._sessions["session-1"]
    assert session.status is SessionStatus.STOPPED
    assert session.restart_status == SessionStatus.STARTING.value
    assert _db_row(tmp_db, "session-1")["status"] == "stopped"
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(manager, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    assert await manager.reattach_session_hosts(remote_recovery_timeout=1.0) == 1
    assert attach.await_args is not None
    assert attach.await_args.kwargs["send_resume"] is True


@pytest.mark.asyncio
async def test_startup_reattach_leaves_prior_idle_session_idle(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already-idle sessions are adopted without manufacturing an extra turn."""
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    session.restart_status = SessionStatus.IDLE.value
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(manager, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    assert await manager.reattach_session_hosts(remote_recovery_timeout=1.0) == 1
    assert attach.await_args is not None
    assert attach.await_args.kwargs["send_resume"] is False


@pytest.mark.asyncio
async def test_startup_reattach_skips_session_with_inflight_lifecycle_op(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup reattach pass must not race a concurrent resume_session().

    resume_session() holds `session._lifecycle_lock` for its whole
    reattach-or-respawn decision. If the background startup reattach pass
    (reattach_session_hosts) drove the same session concurrently, both paths
    could read/recover the same far-side authority and establish competing
    forwards. When the lock is already held, the startup pass must skip that
    session for this pass (leaving it to the in-flight operation) instead of
    calling `_reattach_one` for it.
    """
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    monkeypatch.setattr(manager, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    await session._lifecycle_lock.acquire()
    try:
        assert await manager.reattach_session_hosts(remote_recovery_timeout=1.0) == 0
    finally:
        session._lifecycle_lock.release()

    attach.assert_not_awaited()
    assert session.session_id in manager._remote_recovery_inconclusive


@pytest.mark.asyncio
async def test_explicit_stop_stays_dormant_until_explicit_resume(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("session-1", "agent", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    now = time.time()
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=session.caller_id,
        target_dir=target.cwd,
        target_type=target.type,
        status=SessionStatus.IDLE.value,
        now=now,
        target_json=target.to_json(),
    )
    tmp_db.update_session_acp_id(session.session_id, session.acp_session_id)

    await manager.stop_session(session.session_id)
    assert _db_row(tmp_db, session.session_id)["background_recovery_enabled"] == 0

    restarted = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    reattach = AsyncMock(return_value=True)
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    monkeypatch.setattr(restarted, "_prune_dead_hosts", lambda: None)
    monkeypatch.setattr(restarted, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(restarted, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(restarted, "_reattach_one", reattach)

    assert await restarted.reattach_session_hosts(remote_recovery_timeout=1.0) == 0
    reattach.assert_not_awaited()

    resumed_session = restarted.get_session(session.session_id)

    async def reattach_live(session_arg: Session, **_kwargs: Any) -> bool:
        assert session_arg.background_recovery_enabled is True
        session_arg.status = SessionStatus.IDLE
        return True

    monkeypatch.setattr(restarted, "_try_reattach_live_host", reattach_live)

    resumed = await restarted.resume_session(session.session_id)

    assert resumed is resumed_session
    assert _db_row(tmp_db, session.session_id)["background_recovery_enabled"] == 1


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_skips_session_with_inflight_lifecycle_op(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-session liveness reattach driver must not race resume_session()
    either -- same lock-held check as the startup path above."""
    from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=PROTOCOL_VERSION,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    await session._lifecycle_lock.acquire()
    try:
        assert await manager.recover_disconnected_hosts() == 0
    finally:
        session._lifecycle_lock.release()

    attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_escalates_after_repeated_failures(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A remote host that keeps failing reattach with no error surfacing the
    child's actual death (#2998) must not be retried forever. After
    _DISCONNECTED_REATTACH_ESCALATE_AFTER consecutive failures, an
    authoritative liveness check (_recover_remote_host_records) must run
    instead of blindly retrying _reattach_one again.
    """
    from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION
    from agent_bridge.session_manager import _DISCONNECTED_REATTACH_ESCALATE_AFTER
    import agent_bridge.session_manager as sm

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    now = time.time()
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=PROTOCOL_VERSION,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=now,
        resume_on_reattach=False,
        boundary="codespace",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    attach = AsyncMock(return_value=False)
    authoritative_check = AsyncMock(return_value=0)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)
    monkeypatch.setattr(manager, "_recover_remote_host_records", authoritative_check)
    monkeypatch.setattr(
        manager, "_codespace_host_available", AsyncMock(return_value=True),
    )

    # Fewer than the threshold: no escalation yet, just a failed reattach.
    for _ in range(_DISCONNECTED_REATTACH_ESCALATE_AFTER - 1):
        assert await manager.recover_disconnected_hosts() == 0
        now = manager._disconnected_reattach_retry_at[session.session_id]
    authoritative_check.assert_not_awaited()
    assert (
        manager._disconnected_reattach_failures[session.session_id]
        == _DISCONNECTED_REATTACH_ESCALATE_AFTER - 1
    )

    # The threshold-th failure escalates to the authoritative check instead of
    # just incrementing the counter again.
    assert await manager.recover_disconnected_hosts() == 0
    authoritative_check.assert_awaited_once_with(
        allow_wake=True, session_ids={session.session_id},
    )
    assert (
        manager._disconnected_reattach_failures[session.session_id]
        == _DISCONNECTED_REATTACH_ESCALATE_AFTER
    )


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_backs_off_exponentially(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.session_manager as sm

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=1000.0,
        resume_on_reattach=False,
        boundary="local",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    now = 1000.0
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    attach = AsyncMock(return_value=False)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    assert await manager.recover_disconnected_hosts() == 0
    assert manager._disconnected_reattach_retry_at[session.session_id] == 1030.0

    now = 1015.0
    assert await manager.recover_disconnected_hosts() == 0
    assert attach.await_count == 1

    now = 1030.0
    assert await manager.recover_disconnected_hosts() == 0
    assert attach.await_count == 2
    assert manager._disconnected_reattach_retry_at[session.session_id] == 1090.0


def test_background_recovery_backoff_caps() -> None:
    from agent_bridge.session_manager import _background_recovery_backoff_seconds

    assert [
        _background_recovery_backoff_seconds(n)
        for n in range(1, 7)
    ] == [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
    # A float power overflows past 2**1023: a long failure run stays at the cap.
    assert _background_recovery_backoff_seconds(5_000) == 300.0


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_clears_failure_count_on_success(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful reattach must clear any accrued failure count -- a
    transient blip that then recovers should not carry stale state toward a
    future escalation."""
    from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=PROTOCOL_VERSION,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    manager._disconnected_reattach_failures[session.session_id] = 2
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", AsyncMock(return_value=True))

    assert await manager.recover_disconnected_hosts() == 1
    assert session.session_id not in manager._disconnected_reattach_failures


@pytest.mark.asyncio
async def test_idle_unwatched_session_goes_dormant_after_repeated_recovery_failures(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.session_manager as sm
    from agent_bridge.session_manager import _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    tmp_db.create_session(
        session.session_id, session.name, None, str(tmp_path), "local", "idle", 1.0,
        acp_session_id=session.acp_session_id,
    )
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=1000.0,
        resume_on_reattach=False,
        boundary="local",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    now = 1000.0
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    attach = AsyncMock(return_value=False)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    for _ in range(_BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER):
        assert await manager.recover_disconnected_hosts() == 0
        now = manager._disconnected_reattach_retry_at.get(session.session_id, now)

    assert attach.await_count == _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER
    assert session.status is SessionStatus.STOPPED
    assert session.background_recovery_enabled is False

    now += 1000.0
    assert await manager.recover_disconnected_hosts() == 0
    assert attach.await_count == _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER


@pytest.mark.asyncio
async def test_recoverable_stopped_session_also_reaches_idle_dormancy(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A daemon restart rehydrates every formerly RUNNING/IDLE/STARTING
    session as STOPPED (still recoverable, unless explicitly stopped). Such a
    session must still reach idle auto-dormancy after repeated failures
    (review of #3058) -- excluding STOPPED here would let an unwatched
    post-restart session retry forever under backoff, never truly dormant."""
    import agent_bridge.session_manager as sm
    from agent_bridge.session_manager import _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.STOPPED  # as rehydrate() would leave it
    session.acp_session_id = "acp-1"
    session.client = None
    tmp_db.create_session(
        session.session_id, session.name, None, str(tmp_path), "local", "stopped", 1.0,
        acp_session_id=session.acp_session_id,
    )
    session.background_recovery_enabled = True  # not an explicit stop
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=1000.0,
        resume_on_reattach=False,
        boundary="local",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    now = 1000.0
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    attach = AsyncMock(return_value=False)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    for _ in range(_BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER):
        assert await manager.recover_disconnected_hosts() == 0
        now = manager._disconnected_reattach_retry_at.get(session.session_id, now)

    assert attach.await_count == _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER
    assert session.background_recovery_enabled is False


@pytest.mark.asyncio
async def test_stop_serializes_with_inflight_reattach(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit stop overlapping an in-flight background reattach must not
    let the reattach's later success revive the session after stop already
    persisted dormancy (review finding on #3058): stop must serialize with
    the same lifecycle lock a reattach holds across its await, not race it.
    """
    from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    now = time.time()
    tmp_db.create_session(
        session_id=session.session_id,
        name=session.name,
        agent_name=session.agent_name,
        caller_id=session.caller_id,
        target_dir=session.target.cwd,
        target_type=session.target.type,
        status=SessionStatus.IDLE.value,
        now=now,
        target_json=session.target.to_json(),
    )
    tmp_db.update_session_acp_id(session.session_id, session.acp_session_id)
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=PROTOCOL_VERSION,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=now,
        resume_on_reattach=False,
        boundary="local",
    )

    reattach_started = asyncio.Event()
    release_reattach = asyncio.Event()

    async def slow_reattach_one(rec_arg: Any, session_arg: Any, **kwargs: Any) -> bool:
        reattach_started.set()
        await release_reattach.wait()
        # A successful reattach establishes a live client and lands IDLE --
        # exactly what must not survive a stop that raced it.
        session_arg.client = object()
        session_arg.status = SessionStatus.IDLE
        return True

    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", slow_reattach_one)

    reattach_task = asyncio.create_task(manager.recover_disconnected_hosts())
    await reattach_started.wait()

    stop_task = asyncio.create_task(manager.stop_session(session.session_id))
    await asyncio.sleep(0)  # let stop_session start waiting on the lock
    assert not stop_task.done()

    release_reattach.set()
    await reattach_task
    await stop_task

    # Stop must win: the session ends dormant, not silently revived by the
    # reattach that raced it.
    assert session.status is SessionStatus.STOPPED
    assert session.client is None
    assert session.background_recovery_enabled is False
    assert _db_row(tmp_db, session.session_id)["background_recovery_enabled"] == 0


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_skips_failed_session(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A FAILED session with a surviving HostRecord (partial/inconclusive
    cleanup) must wait for explicit recovery (#2379), the same terminal-state
    guard the startup reattach path already applies."""
    from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.FAILED
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=PROTOCOL_VERSION,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=time.time(),
        resume_on_reattach=False,
        boundary="local",
    )
    attach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_reattach_one", attach)

    assert await manager.recover_disconnected_hosts() == 0
    attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_disconnected_hosts_feeds_codespace_unavailable_into_backoff(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable CodeSpace venue must feed the same backoff/dormancy
    bookkeeping as a failed reattach (#2378/#2379), not bypass it via a bare
    ``continue`` -- otherwise a persistently unavailable target is probed on
    every heartbeat and never reaches idle dormancy."""
    import agent_bridge.session_manager as sm
    from agent_bridge.session_manager import _BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    tmp_db.create_session(
        session.session_id, session.name, None, str(tmp_path), "local", "idle", 1.0,
        acp_session_id=session.acp_session_id,
    )
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=1000.0,
        resume_on_reattach=False,
        boundary="codespace",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    now = 1000.0
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_recover_remote_host_records", AsyncMock(return_value=0))
    reattach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_reattach_one", reattach)
    monkeypatch.setattr(
        manager, "_codespace_host_available", AsyncMock(return_value=False),
    )

    for _ in range(_BACKGROUND_RECOVERY_IDLE_DORMANCY_AFTER):
        assert await manager.recover_disconnected_hosts() == 0
        now = manager._disconnected_reattach_retry_at.get(session.session_id, now)

    # An unavailable venue never even attempts a reattach...
    reattach.assert_not_awaited()
    # ...but still accrues failures and reaches idle dormancy exactly like a
    # failed reattach would.
    assert session.status is SessionStatus.STOPPED
    assert session.background_recovery_enabled is False


@pytest.mark.asyncio
async def test_stop_persists_status_and_dormancy_atomically(
    tmp_db: Database, tmp_path: Path,
) -> None:
    """Status and the dormancy gate must land in one write (review of #3058)
    -- two separate writes could leave a row 'stopped' but still recovery-
    enabled if the daemon were interrupted between them."""
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("session-1", "agent", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    now = time.time()
    tmp_db.create_session(
        session_id=session.session_id, name=session.name,
        agent_name=session.agent_name, caller_id=session.caller_id,
        target_dir=target.cwd, target_type=target.type,
        status=SessionStatus.IDLE.value, now=now, target_json=target.to_json(),
    )
    tmp_db.update_session_acp_id(session.session_id, session.acp_session_id)

    await manager.stop_session(session.session_id)

    row = _db_row(tmp_db, session.session_id)
    assert row["status"] == SessionStatus.STOPPED.value
    assert row["background_recovery_enabled"] == 0


@pytest.mark.asyncio
async def test_codespace_unavailable_never_escalates_to_authoritative_check(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable-venue failure (apply_backoff=False) must never trigger
    the authoritative-check escalation (review of #3058) -- that would
    contact the provider and defeat the whole point of a no-wake check."""
    import agent_bridge.session_manager as sm
    from agent_bridge.session_manager import _DISCONNECTED_REATTACH_ESCALATE_AFTER

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session("session-1", "agent", SpawnTarget(type="local", cwd=str(tmp_path)))
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-1"
    session.client = None
    manager._sessions[session.session_id] = session
    rec = SimpleNamespace(
        session_id=session.session_id,
        protocol_version=1,
        host_version="test",
        host_pid=123,
        child_pid=456,
        created_at=1000.0,
        resume_on_reattach=False,
        boundary="codespace",
    )
    manager._host_index.register(
        HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
    )
    now = 1000.0
    monkeypatch.setattr(cast(Any, sm).time, "time", lambda: now)
    monkeypatch.setattr(manager, "_live_host_records", lambda: [rec])
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    authoritative_check = AsyncMock(return_value=0)
    monkeypatch.setattr(manager, "_recover_remote_host_records", authoritative_check)
    monkeypatch.setattr(
        manager, "_codespace_host_available", AsyncMock(return_value=False),
    )

    for _ in range(_DISCONNECTED_REATTACH_ESCALATE_AFTER):
        assert await manager.recover_disconnected_hosts() == 0

    authoritative_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_prompt_admission_arms_recovery_for_stopped_session(
    tmp_db: Database, tmp_path: Path,
) -> None:
    """Prompt admission for a STOPPED session about to be kicked must arm
    ``background_recovery_enabled`` immediately (review of #3058) -- not wait
    for the later async ``_kick_pending_drain()``/``resume_session()`` call,
    so an explicit stop racing right after admission cannot leave the
    session dormant despite a queued prompt already committed to running."""
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("session-1", "agent", target)
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    session.background_recovery_enabled = False
    manager._sessions[session.session_id] = session
    now = time.time()
    tmp_db.create_session(
        session_id=session.session_id, name=session.name,
        agent_name=session.agent_name, caller_id=session.caller_id,
        target_dir=target.cwd, target_type=target.type,
        status=SessionStatus.STOPPED.value, now=now, target_json=target.to_json(),
    )
    tmp_db.update_session_background_recovery(session.session_id, False)
    # Simulate a queue that already outlived the stop (queue_nonempty=True is
    # what makes a fresh submit to a STOPPED session take the queue+kick path
    # rather than submit_prompt's own immediate auto-resume).
    tmp_db.enqueue_prompt(session.session_id, "earlier", now)

    result, kick_session = await manager._submit_or_queue_prompt_locked(
        session, "hello",
    )

    assert result["queued"] is True
    assert kick_session is session
    assert session.background_recovery_enabled is True
    assert _db_row(tmp_db, session.session_id)["background_recovery_enabled"] == 1


def test_ensure_columns_backfills_background_recovery_for_stopped_rows(
    tmp_path: Path,
) -> None:
    """A sessions table stamped at the current schema_version but missing
    ``background_recovery_enabled`` (the #815 elevated-DB shape) must not
    just add the column with its blanket ``DEFAULT 1`` -- existing ``stopped``
    rows must land dormant (0), same as the v19 migration's own backfill,
    or the safety net would silently re-enable background recovery for
    already-dormant sessions."""
    import sqlite3

    from agent_bridge.db import SCHEMA_VERSION, Database

    path = tmp_path / "legacy.db"
    prepared = Database(path)
    prepared.close()
    conn = sqlite3.connect(str(path))
    conn.execute("ALTER TABLE sessions DROP COLUMN background_recovery_enabled")
    assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    assert "background_recovery_enabled" not in columns
    assert "runtime_custody_json" in columns
    conn.executescript(
        """
        INSERT INTO sessions (id, name, status, created_at, updated_at)
        VALUES ('stopped-1', 'agent', 'stopped', 0, 0);
        INSERT INTO sessions (id, name, status, created_at, updated_at)
        VALUES ('idle-1', 'agent', 'idle', 0, 0);
        """
    )
    conn.commit()
    conn.close()

    # Opening the Database runs _init_schema -> _ensure_columns.
    reopened = Database(path)
    reopened.close()

    check = sqlite3.connect(str(path))
    rows = {
        r[0]: r[1]
        for r in check.execute(
            "SELECT id, background_recovery_enabled FROM sessions"
        )
    }
    check.close()
    assert rows == {"stopped-1": 0, "idle-1": 1}


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_stopped_container_resume_reattaches_without_refresh(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A surviving container Host is reattached using the persisted target.

    Reattach dials the far side using whatever is already persisted on the
    session -- it needs no refreshed provider data -- so a successful reattach
    must never require (or wait on) a provider-target refresh first. Mirrors
    the codespace contract in
    ``test_resume_does_not_refresh_surviving_provider_host``.
    """
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = Session(
        "session-1",
        "agent",
        SpawnTarget(
            type="command",
            container={
                "name": "container-1",
                "ssh": {"host_alias": "persisted-generation"},
            },
            venue={
                "_agent_bridge_request_overrides": {
                    "env": {},
                    "copilot_args": [],
                },
            },
        ),
        "container:container-1",
    )
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id, name=session.name,
        agent_name=session.agent_name, caller_id=session.caller_id,
        target_dir=None, target_type="command", status=SessionStatus.STOPPED.value,
        now=1, target_json=session.target.to_json(),
    )

    class Resolver:
        async def resolve_async(self, _name: str) -> SpawnTarget:
            raise AssertionError(
                "resolve_async must not be awaited when reattach succeeds"
            )

    manager.set_resolver(Resolver())

    async def reattach(session_arg: Session, **_kwargs: Any) -> bool:
        assert (
            cast("dict[str, Any]", session_arg.target.container)["ssh"]["host_alias"]
            == "persisted-generation"
        )
        session_arg.status = SessionStatus.IDLE
        return True

    monkeypatch.setattr(manager, "_try_reattach_live_host", reattach)

    resumed = await manager.resume_session(session.session_id)

    assert resumed is session
    assert session.status is SessionStatus.IDLE


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_stopped_legacy_container_resume_reattaches_despite_missing_overrides(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy container session (no request-override provenance) still
    reattaches to its surviving Host.

    Regression test: resume previously called ``_refresh_provider_target``
    unconditionally before attempting reattach for a container-backed
    session, which raised ``ProviderTargetRefreshError`` for any session
    predating override provenance (or when the resolver could not yet
    resolve the agent, e.g. immediately after a daemon restart) -- aborting
    resume outright and permanently blocking reattach even though a live
    Session Host was reachable on the other end.
    """
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = Session(
        "session-1",
        "agent",
        SpawnTarget(
            type="command",
            container={"name": "container-1"},
            # No `_agent_bridge_request_overrides` key -- the legacy shape.
        ),
        "container:container-1",
    )
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id, name=session.name,
        agent_name=session.agent_name, caller_id=session.caller_id,
        target_dir=None, target_type="command", status=SessionStatus.STOPPED.value,
        now=1, target_json=session.target.to_json(),
    )

    class Resolver:
        async def resolve_async(self, _name: str) -> SpawnTarget:
            raise KeyError("Agent 'container:container-1' not found in registry")

    manager.set_resolver(Resolver())

    async def reattach(session_arg: Session, **_kwargs: Any) -> bool:
        session_arg.status = SessionStatus.IDLE
        return True

    monkeypatch.setattr(manager, "_try_reattach_live_host", reattach)

    resumed = await manager.resume_session(session.session_id)

    assert resumed is session
    assert session.status is SessionStatus.IDLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("container", "relay_required"),
    [
        ({"name": "container-1", "relay_remote_port": 9857}, True),
        ({"name": "container-1"}, False),
    ],
)
async def test_stopped_container_live_host_applies_current_relay_policy(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    container: dict[str, Any], relay_required: bool,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path))
    session = Session(
        "session-1",
        "agent",
        SpawnTarget(
            type="command",
            container=container,
        ),
        "container:container-1",
    )
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    rec = HostRecord(
        session_id=session.session_id,
        port=49555,
        host_pid=123,
        child_pid=456,
        host_version="test",
        protocol_version=1,
        state_file="/tmp/host.json",
        created_at=time.time(),
        nonce="nonce",
        boundary="container",
        endpoint={
            "kind": "container",
            "remote_port": 51000,
            "local_port": 49555,
            "reverse_forwards": ["9857:127.0.0.1:60000"],
            "ssh": {"host_alias": "container-1"},
        },
        extra={},
    )
    manager._host_index.register(rec)
    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    reattach = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_reattach_one", reattach)

    assert await manager._try_reattach_live_host(session) is True

    assert reattach.await_args is not None
    assert reattach.await_args.kwargs["refresh_relays"] is relay_required
    assert reattach.await_args.kwargs["require_relay_ready"] is relay_required


@pytest.mark.asyncio
@pytest.mark.usefixtures("provider_admission")
async def test_stopped_container_relay_failure_prevents_prompt_admission(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = Session(
        "session-1",
        "agent",
        SpawnTarget(
            type="command",
            container={"name": "container-1"},
        ),
        "container:container-1",
    )
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-1"
    manager._sessions[session.session_id] = session
    tmp_db.create_session(
        session_id=session.session_id, name=session.name,
        agent_name=session.agent_name, caller_id=session.caller_id,
        target_dir=None, target_type="command", status=SessionStatus.STOPPED.value,
        now=1, target_json=session.target.to_json(),
    )
    monkeypatch.setattr(
        manager,
        "_refresh_provider_target",
        AsyncMock(),
    )
    monkeypatch.setattr(
        manager,
        "_try_reattach_live_host",
        AsyncMock(
            side_effect=CredentialRelayReadinessError(
                "credential relay readiness could not be proved"
            )
        ),
    )
    fresh_host = AsyncMock()
    monkeypatch.setattr(manager, "_resume_via_new_remote_host", fresh_host)
    run_prompt = AsyncMock()
    monkeypatch.setattr(manager, "_run_prompt", run_prompt)

    with pytest.raises(
        CredentialRelayReadinessError,
        match="could not be proved",
    ):
        await manager.submit_prompt(session.session_id, "do work")

    assert session.status is SessionStatus.STOPPED
    assert session.turn_count == 0
    assert tmp_db.get_turns(session.session_id) == []
    fresh_host.assert_not_awaited()
    run_prompt.assert_not_awaited()


class TestSubmitPrompt:
    """Prompt submission."""

    @pytest.mark.asyncio
    async def test_submit_returns_turn_index(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        turn_idx = await session_manager.submit_prompt(session.session_id, "Hello")
        assert turn_idx == 0

    @pytest.mark.asyncio
    async def test_submit_rejects_running(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        with pytest.raises(ValueError, match="not idle"):
            await session_manager.submit_prompt(session.session_id, "Hello")

    @pytest.mark.asyncio
    async def test_submit_auto_resumes_stopped(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """STOPPED sessions with an ACP session ID auto-resume on submit."""
        session = await session_manager.start_session(spawn_target)
        session.acp_session_id = "test-acp-id"
        session.status = SessionStatus.STOPPED
        session.client = None
        # submit_prompt should auto-resume then deliver the prompt
        turn = await session_manager.submit_prompt(session.session_id, "Hello")
        assert isinstance(turn, int)
        assert session.status == SessionStatus.RUNNING

    @pytest.mark.asyncio
    async def test_submit_cancels_out_of_turn_bracket(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A new turn cancels any pending out-of-turn content bracket up front
        (#2835), so a due settle timer can't inject a spurious ``idle`` into the
        turn. The cancel must run synchronously during submit, before ``running``
        is written and the prompt task is scheduled."""
        session = await session_manager.start_session(spawn_target)
        cancel = MagicMock()
        cast(Any, session.client)._cancel_out_of_turn = cancel
        await session_manager.submit_prompt(session.session_id, "Hello")
        cancel.assert_called_once()

    @pytest.mark.asyncio
    async def test_submit_persists_user_message_event(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """The prompt is persisted as a durable ``user_message`` event (ahead
        of the running state change) so it replays on resume/open -- not just a
        row in the turns table that the chat history never sees (issue #912)."""
        session = await session_manager.start_session(spawn_target)
        await session_manager.submit_prompt(session.session_id, "Hello there")

        assert session.event_log is not None
        events = session.event_log.get_events()
        user_events = [e for e in events if e.event == "user_message"]
        assert len(user_events) == 1
        assert user_events[0].data.get("content") == "Hello there"
        # The user bubble is logged immediately before the turn goes "running".
        types = [e.event for e in events]
        ui = types.index("user_message")
        assert events[ui + 1].event == "session_state_changed"
        assert events[ui + 1].data.get("status") == "running"

    @pytest.mark.asyncio
    async def test_submit_unknown_session(self, session_manager: SessionManager) -> None:
        with pytest.raises(KeyError):
            await session_manager.submit_prompt("nonexistent", "Hello")

    @pytest.mark.asyncio
    async def test_run_prompt_emits_terminal_idle_on_success(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A completed turn drives the event log to a terminal idle so no
        consumer is left mirroring a turn that never ends (issue #22)."""
        session = await session_manager.start_session(spawn_target)
        await session_manager.submit_prompt(session.session_id, "Hello")
        assert session._prompt_task is not None
        await session._prompt_task

        assert session.event_log is not None
        events = session.event_log.get_events()
        state_changes = [
            e for e in events if e.event == "session_state_changed"
        ]
        assert state_changes[-1].data.get("status") == "idle"
        assert session.status == SessionStatus.IDLE

    @pytest.mark.asyncio
    async def test_run_prompt_emits_terminal_idle_on_failure(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A turn whose ACP prompt fails (e.g. transport lost mid-turn) still
        reaches a terminal idle in the event log instead of wedging the session
        in 'running' forever (issue #22)."""
        session = await session_manager.start_session(spawn_target)
        cast(Any, session.client).send_prompt = AsyncMock(
            side_effect=ConnectionResetError("transport lost")
        )
        await session_manager.submit_prompt(session.session_id, "Hello")
        assert session._prompt_task is not None
        await session._prompt_task

        assert session.event_log is not None
        events = session.event_log.get_events()
        state_changes = [
            e for e in events if e.event == "session_state_changed"
        ]
        assert state_changes[-1].data.get("status") == "idle"
        assert session.status == SessionStatus.IDLE


class TestStopSession:
    """Session stop."""

    @pytest.mark.asyncio
    async def test_stop_sets_status(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED
        assert session.client is None


class TestEndSession:
    """Session end."""

    @pytest.mark.asyncio
    async def test_end_removes_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        await session_manager.end_session(sid)
        assert session_manager.get_session(sid) is None

    @pytest.mark.asyncio
    async def test_end_if_idle_removes_idle_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)

        await session_manager.end_session_if_idle(session.session_id)

        assert session_manager.get_session(session.session_id) is None

    @pytest.mark.asyncio
    async def test_end_if_idle_removes_stopped_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)

        await session_manager.end_session_if_idle(session.session_id)

        assert session_manager.get_session(session.session_id) is None

    @pytest.mark.asyncio
    async def test_end_if_idle_preserves_running_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING

        with pytest.raises(ValueError, match="is not idle"):
            await session_manager.end_session_if_idle(session.session_id)

        assert session_manager.get_session(session.session_id) is session

    @pytest.mark.asyncio
    async def test_end_if_idle_preserves_queued_prompts(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session_manager._db.enqueue_prompt(
            session.session_id,
            "continue later",
            session.updated_at,
        )

        with pytest.raises(ValueError, match="has queued prompts"):
            await session_manager.end_session_if_idle(session.session_id)

        assert session_manager.get_session(session.session_id) is session

    @pytest.mark.asyncio
    async def test_end_if_idle_excludes_concurrent_prompt_admission(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        ending = asyncio.Event()
        release_end = asyncio.Event()
        original_end = session_manager.end_session

        async def delayed_end(session_id: str, *, force: bool = False) -> None:
            ending.set()
            await release_end.wait()
            await original_end(session_id, force=force)

        cast(Any, session_manager).end_session = delayed_end
        end_task = asyncio.create_task(
            session_manager.end_session_if_idle(session.session_id)
        )
        await ending.wait()

        submit_task = asyncio.create_task(
            session_manager.submit_or_queue_prompt(
                session.session_id,
                "do not discard",
            )
        )
        await asyncio.sleep(0)
        assert not submit_task.done()

        release_end.set()
        await end_task
        with pytest.raises(KeyError, match="not found"):
            await submit_task
        assert session_manager._db.count_pending_prompts(session.session_id) == 0

    @pytest.mark.asyncio
    async def test_end_if_idle_revalidates_after_waiting_for_lock(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session._turn_start_lock.acquire()
        end_task = asyncio.create_task(
            session_manager.end_session_if_idle(session.session_id)
        )
        await asyncio.sleep(0)
        assert not end_task.done()

        await session_manager.end_session(session.session_id)
        session._turn_start_lock.release()

        with pytest.raises(KeyError, match="not found"):
            await end_task

    @pytest.mark.asyncio
    async def test_end_succeeds_when_shutdown_raises(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        # Report 4.4(a): ending a mid-turn session raised out of shutdown ->
        # HTTP 500. Teardown must be best-effort so the session is always ended.
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        mock_acp_client.shutdown = AsyncMock(side_effect=RuntimeError("busy mid-turn"))
        # Must not raise, and must remove the session.
        await session_manager.end_session(sid)
        assert session_manager.get_session(sid) is None

    @pytest.mark.asyncio
    async def test_end_succeeds_when_db_delete_raises(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        # #48: a transient DB error during teardown (e.g. a locked SQLite file)
        # must not surface as HTTP 500. The session is still removed from memory,
        # and the row is marked ENDED *before* the delete so a later restart
        # rehydrate purges it instead of resurrecting it as active.
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        cast(Any, session_manager._db).delete_session = MagicMock(
            side_effect=RuntimeError("database is locked")
        )
        await session_manager.end_session(sid)
        assert session_manager.get_session(sid) is None
        rows = {r["id"]: r["status"] for r in session_manager._db.list_sessions()}
        assert rows.get(sid) == SessionStatus.ENDED.value

    @pytest.mark.asyncio
    async def test_stop_succeeds_when_shutdown_raises(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        mock_acp_client.shutdown = AsyncMock(side_effect=RuntimeError("busy mid-turn"))
        await session_manager.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED
        assert session.client is None


class TestBackgroundTaskGate:
    """Teardown is refused while a session hosts active background sub-agents."""

    @pytest.mark.asyncio
    async def test_stop_refused_when_background_tasks_active(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        from agent_bridge.session_manager import SessionBusyError

        session = await session_manager.start_session(spawn_target)
        mock_acp_client.has_active_background_tasks = True
        mock_acp_client.active_background_tasks = ["pr-daemon"]

        with pytest.raises(SessionBusyError):
            await session_manager.stop_session(session.session_id)

        # Session is left intact -- the background work keeps running.
        assert session.status == SessionStatus.IDLE
        assert session.client is mock_acp_client

    @pytest.mark.asyncio
    async def test_end_refused_when_background_tasks_active(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        from agent_bridge.session_manager import SessionBusyError

        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        mock_acp_client.has_active_background_tasks = True
        mock_acp_client.active_background_tasks = ["pr-daemon"]

        with pytest.raises(SessionBusyError):
            await session_manager.end_session(sid)

        assert session_manager.get_session(sid) is session

    @pytest.mark.asyncio
    async def test_force_stop_overrides_background_tasks(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        mock_acp_client.has_active_background_tasks = True
        mock_acp_client.active_background_tasks = ["pr-daemon"]

        await session_manager.stop_session(session.session_id, force=True)
        assert session.status == SessionStatus.STOPPED
        assert session.client is None

    @pytest.mark.asyncio
    async def test_reaping_stop_retires_owned_session_host(
        self,
        session_manager: SessionManager,
        spawn_target: SpawnTarget,
        _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        record = HostRecord(
            session_id=session.session_id,
            port=49555,
            host_pid=123,
            child_pid=456,
        )
        session_manager._host_index.register(record)
        reap = MagicMock()
        monkeypatch.setattr(session_manager, "_reap_host_record", reap)

        await session_manager.stop_session(
            session.session_id,
            reap_host=True,
        )

        reap.assert_called_once_with(record, "idle reap (#1826)")
        assert session.status == SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_force_end_overrides_background_tasks(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        mock_acp_client.has_active_background_tasks = True
        mock_acp_client.active_background_tasks = ["pr-daemon"]

        await session_manager.end_session(sid, force=True)
        assert session_manager.get_session(sid) is None


@pytest.mark.usefixtures("provider_admission")
class TestAcpLaunchPreapproval:
    """Unattended Bridge launches must not wait on Copilot's own approvals."""

    @pytest.mark.asyncio
    async def test_start_preapproves_auto_approve_launch(
        self, session_manager: SessionManager, tmp_path: Path, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        session = await session_manager.start_session(
            SpawnTarget(type="local", cwd=str(tmp_path)), copilot_args=["--request-flag"],
        )
        assert session.target.copilot_args == ["--request-flag", "--allow-all"]

    @pytest.mark.asyncio
    async def test_start_keeps_manual_permission_prompts(
        self, session_manager: SessionManager, tmp_path: Path, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        session = await session_manager.start_session(
            SpawnTarget(type="local", cwd=str(tmp_path)), permission_callback=AsyncMock(),
        )
        assert "--allow-all" not in session.target.copilot_args

    @pytest.mark.asyncio
    async def test_resume_preapproves_session_created_before_fix(
        self, session_manager: SessionManager, tmp_path: Path, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        session = await session_manager.start_session(
            SpawnTarget(type="local", cwd=str(tmp_path)), copilot_args=["--request-flag"],
        )
        await session_manager.stop_session(session.session_id)
        session.target = replace(session.target, copilot_args=["--request-flag"])
        session_manager._db.update_session_target(
            session.session_id, session.target.to_json(), session.target.cwd,
        )
        with patch.object(
            session_manager, "_try_reattach_live_host", AsyncMock(return_value=False),
        ):
            await session_manager.resume_session(session.session_id)

        spawned = _patch_spawn.call_args.args[0]
        assert spawned.copilot_args == ["--request-flag", "--allow-all"]
        durable = session_manager._db.execute_read(
            "SELECT target_json FROM sessions WHERE id=?", (session.session_id,),
        )
        assert durable[0]["target_json"] == session.target.to_json()

    @pytest.mark.asyncio
    async def test_manual_resume_drops_launch_only_preapproval(
        self, session_manager: SessionManager, tmp_path: Path, _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
    ) -> None:
        session = await session_manager.start_session(
            SpawnTarget(type="local", cwd=str(tmp_path)), copilot_args=["--request-flag"],
        )
        durable = _db_row(session_manager._db, session.session_id)["target_json"]
        assert SpawnTarget.from_json(durable).copilot_args == ["--request-flag"]
        await session_manager.stop_session(session.session_id)
        with patch.object(
            session_manager, "_try_reattach_live_host", AsyncMock(return_value=False),
        ):
            await session_manager.resume_session(
                session.session_id, permission_callback=AsyncMock(),
            )

        assert _patch_spawn.call_args.args[0].copilot_args == ["--request-flag"]


@pytest.mark.usefixtures("provider_admission")
class TestResumeSession:
    """Session resume from STOPPED state."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("explicit_controller", [False, True])
    async def test_local_controller_metadata_does_not_require_provider_refresh(
        self, session_manager: SessionManager, tmp_path: Path,
        _patch_spawn: MagicMock, _patch_acp: MagicMock,
        mock_acp_client: MagicMock, explicit_controller: bool,
    ) -> None:
        target = SpawnTarget(
            type="local", cwd=str(tmp_path), local_plugin_preparation=True,
            static_plugin_args={"base": [], "automatic": []},
            caller_worktree=str(tmp_path) if explicit_controller else None,
            env={"REQUEST": "kept"},
        )
        session = await session_manager.start_session(
            target, agent_name="static-local", copilot_args=["--request-flag"],
            env_overrides={"REQUEST": "kept"},
        )
        await session_manager.stop_session(session.session_id)
        session.target = SpawnTarget.from_json(
            _db_row(session_manager._db, session.session_id)["target_json"],
        )
        assert _venue(session.target)["_agent_bridge_request_overrides"][
            "controller_worktree_origin"
        ] == ("explicit" if explicit_controller else "affinity")
        resolver = MagicMock()
        resolver.resolve_async = AsyncMock()
        session_manager.set_resolver(resolver)

        with patch.object(
            session_manager, "_try_reattach_live_host", AsyncMock(return_value=False),
        ):
            resumed = await session_manager.resume_session(session.session_id)

        assert resumed.status == SessionStatus.IDLE
        assert resumed.target.env["REQUEST"] == "kept"
        assert resumed.target.copilot_args == ["--request-flag", "--allow-all"]
        assert resumed.target.local_plugin_preparation is True
        resolver.resolve_async.assert_not_awaited()
        mock_acp_client.load_session.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_session_preserves_existing_provider_override_provenance(
        self, session_manager: SessionManager, _patch_spawn: MagicMock, _patch_acp: MagicMock,
        tmp_path: Path
    ) -> None:
        target = SpawnTarget(
            type="local",
            cwd=str(tmp_path),
            env={"REQUEST_OVERRIDE": "kept"},
            copilot_args=["--request-flag"],
            venue={
                "kind": "provider",
                "_agent_bridge_request_overrides": {
                    "env": {"REQUEST_OVERRIDE": "kept"},
                    "copilot_args": ["--request-flag"],
                },
            },
        )

        session = await session_manager.start_session(
            target,
            agent_name="provider:example",
        )

        assert _venue(session.target)["_agent_bridge_request_overrides"] == {
            "env": {"REQUEST_OVERRIDE": "kept"},
            "copilot_args": ["--request-flag"],
        }
        assert session.target.copilot_args == ["--request-flag", "--allow-all"]

    @pytest.mark.asyncio
    async def test_resume_stopped_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED

        # Resume spawns new process + loads session
        session = await session_manager.resume_session(session.session_id)
        assert session.status == SessionStatus.IDLE
        assert session.client is not None
        mock_acp_client.load_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_resume_prefers_reattach_over_respawn(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        """A resume adopts a surviving Session Host (no fresh child /
        load_session) when one is still alive for the session (#145)."""
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED

        async def _fake_reattach(sess: Session, **_kwargs: object) -> bool:
            sess.client = mock_acp_client
            sess.status = SessionStatus.IDLE
            return True

        mock_acp_client.load_session.reset_mock()
        with patch.object(
            session_manager, "_try_reattach_live_host",
            AsyncMock(side_effect=_fake_reattach),
        ):
            resumed = await session_manager.resume_session(session.session_id)

        assert resumed.status == SessionStatus.IDLE
        # Reattach path: the running child is adopted, so no fresh-child replay.
        mock_acp_client.load_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_refreshes_stopped_provider_target(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(
            spawn_target,
            agent_name="codespace:example",
        )
        await session_manager.stop_session(session.session_id)
        session.target = SpawnTarget(
            type="command",
            cwd="/workspaces/example",
            explicit_cwd=True,
            project="example",
            worktree_id="wt-1",
            caller_worktree="caller-wt",
            caller_owner_ref="owner/ref",
            env={
                "PROVIDER_DEFAULT": "old",
                "REQUEST_OVERRIDE": "kept",
            },
            copilot_args=[
                "--additional-mcp-config",
                "@old-provider.json",
                "--additional-mcp-config",
                "@request.json",
            ],
            codespace={"name": "old", "repo": "example"},
            venue={
                "kind": "codespace",
                "revision": "old",
                "_agent_bridge_request_overrides": {
                    "env": {"REQUEST_OVERRIDE": "kept"},
                    "copilot_args": [
                        "--additional-mcp-config",
                        "@request.json",
                    ],
                },
            },
        )
        session_manager._db.update_session_target(
            session.session_id,
            session.target.to_json(),
            session.target.cwd,
        )
        refreshed = SpawnTarget(
            type="ssh",
            host="new-host",
            cwd="/provider/default",
            project="provider-project",
            env={"PROVIDER_DEFAULT": "new"},
            copilot_args=[
                "--additional-mcp-config",
                "@new-provider.json",
            ],
            venue={"kind": "codespace", "revision": "new"},
        )
        resolver = MagicMock()
        resolver.resolve_async = AsyncMock(return_value=refreshed)
        session_manager.set_resolver(resolver)

        with patch.object(
            session_manager,
            "_try_reattach_live_host",
            AsyncMock(return_value=False),
        ):
            resumed = await session_manager.resume_session(session.session_id)

        resolver.resolve_async.assert_awaited_once_with("codespace:example")
        assert resumed.target.type == "ssh"
        assert resumed.target.host == "new-host"
        assert resumed.target.venue == {
            "kind": "codespace",
            "revision": "new",
            "_agent_bridge_request_overrides": {
                "env": {"REQUEST_OVERRIDE": "kept"},
                "copilot_args": [
                    "--additional-mcp-config",
                    "@request.json",
                ],
            },
        }
        assert resumed.target.cwd == "/workspaces/example"
        assert resumed.target.explicit_cwd is True
        assert resumed.target.project == "example"
        assert resumed.target.worktree_id == "wt-1"
        assert resumed.target.caller_worktree == "caller-wt"
        assert resumed.target.caller_owner_ref == "owner/ref"
        assert resumed.target.env == {
            "PROVIDER_DEFAULT": "new",
            "REQUEST_OVERRIDE": "kept",
        }
        assert resumed.target.copilot_args == [
            "--additional-mcp-config",
            "@new-provider.json",
            "--additional-mcp-config",
            "@request.json",
            "--allow-all",
        ]
        persisted = SpawnTarget.from_json(
            _db_row(session_manager._db, session.session_id)["target_json"]
        )
        assert persisted.host == "new-host"
        assert persisted.venue == resumed.target.venue
        assert persisted.copilot_args == resumed.target.copilot_args[:-1]

    @pytest.mark.asyncio
    async def test_resume_does_not_refresh_surviving_provider_host(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        session = await session_manager.start_session(
            spawn_target,
            agent_name="codespace:example",
        )
        await session_manager.stop_session(session.session_id)
        session.target = SpawnTarget(
            type="command",
            codespace={"name": "existing", "repo": "example"},
        )
        resolver = MagicMock()
        resolver.resolve_async = AsyncMock()
        session_manager.set_resolver(resolver)

        async def _fake_reattach(sess: Session, **_kwargs: object) -> bool:
            sess.client = mock_acp_client
            sess.status = SessionStatus.IDLE
            return True

        with patch.object(
            session_manager,
            "_try_reattach_live_host",
            AsyncMock(side_effect=_fake_reattach),
        ):
            await session_manager.resume_session(session.session_id)

        resolver.resolve_async.assert_not_awaited()
        assert cast("dict[str, Any]", session.target.codespace)["name"] == "existing"

    @pytest.mark.asyncio
    async def test_resume_provider_refresh_failure_keeps_session_stopped(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(
            spawn_target,
            agent_name="codespace:example",
        )
        await session_manager.stop_session(session.session_id)
        session.target = SpawnTarget(
            type="command",
            codespace={"name": "stale", "repo": "example"},
            venue={
                "_agent_bridge_request_overrides": {
                    "env": {},
                    "copilot_args": [],
                },
            },
        )
        resolver = MagicMock()
        resolver.resolve_async = AsyncMock(
            side_effect=RuntimeError("provider unavailable")
        )
        session_manager.set_resolver(resolver)

        with patch.object(
            session_manager,
            "_try_reattach_live_host",
            AsyncMock(return_value=False),
        ):
            with pytest.raises(
                RuntimeError,
                match="Current provider target could not be resolved",
            ):
                await session_manager.resume_session(session.session_id)

        assert session.status == SessionStatus.STOPPED
        assert cast("dict[str, Any]", session.target.codespace)["name"] == "stale"

    @pytest.mark.asyncio
    async def test_resume_legacy_provider_target_requires_recreate(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(
            spawn_target,
            agent_name="codespace:example",
        )
        await session_manager.stop_session(session.session_id)
        session.target = SpawnTarget(
            type="command",
            codespace={"name": "legacy", "repo": "example"},
        )
        resolver = MagicMock()
        resolver.resolve_async = AsyncMock()
        session_manager.set_resolver(resolver)

        with patch.object(
            session_manager,
            "_try_reattach_live_host",
            AsyncMock(return_value=False),
        ):
            with pytest.raises(RuntimeError, match="recreate the session"):
                await session_manager.resume_session(session.session_id)

        resolver.resolve_async.assert_not_awaited()
        assert session.status == SessionStatus.STOPPED

    @pytest.mark.asyncio
    async def test_resume_rejects_non_stopped(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        with pytest.raises(ValueError, match="not stopped"):
            await session_manager.resume_session(session.session_id)

    @pytest.mark.asyncio
    async def test_resume_rejects_missing_acp_id(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)
        session.acp_session_id = None  # Simulate missing ACP ID

        with pytest.raises(RuntimeError, match="no ACP session ID"):
            await session_manager.resume_session(session.session_id)

    @pytest.mark.asyncio
    async def test_auto_recreate_missing_acp_id(
        self,
        session_manager: SessionManager,
        spawn_target: SpawnTarget,
        _patch_spawn: MagicMock,
        _patch_acp: MagicMock,
        mock_acp_client: MagicMock,
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        await session_manager.stop_session(session.session_id)
        session.acp_session_id = None
        session.mcp_servers = [{"name": "test-mcp", "command": "server"}]
        session_manager._db.update_session_acp_id(session.session_id, cast(str, None))

        with patch.object(
            session_manager,
            "_try_reattach_live_host",
            AsyncMock(return_value=False),
        ):
            resumed = await session_manager.resume_session(
                session.session_id,
                allow_recreate=True,
            )

        assert resumed.status == SessionStatus.IDLE
        assert resumed.acp_session_id == "acp-test-123"
        mock_acp_client.new_session.assert_awaited_once()
        assert mock_acp_client.new_session.await_args.kwargs["mcp_servers"] == [
            {"name": "test-mcp", "command": "server"}
        ]
        mock_acp_client.load_session.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resume_failure_reverts_to_stopped(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock
    ) -> None:
        # First start with working mock
        with patch("agent_bridge.session_manager.AcpClient") as mock_cls:
            mock_client = MagicMock()
            mock_client.is_running = True
            mock_client.pid = 111
            mock_client.acp_session_id = "acp-1"
            mock_client.start = AsyncMock()
            mock_client.new_session = AsyncMock(return_value="acp-1")
            mock_client.shutdown = AsyncMock()
            mock_client.cancel_prompt = AsyncMock()
            mock_client.has_active_background_tasks = False
            mock_client.active_background_tasks = []
            mock_cls.return_value = mock_client

            async def _fake_host_connect(
                self: SessionManager, target: SpawnTarget, **kwargs: Any,
            ) -> tuple[MagicMock, str]:
                return mock_client, "acp-1"

            with patch.object(
                SessionManager, "_connect_via_session_host", _fake_host_connect
            ):
                session = await session_manager.start_session(spawn_target)
            await session_manager.stop_session(session.session_id)

        # Now resume with failing ACP
        with patch("agent_bridge.session_manager.AcpClient") as mock_cls:
            fail_client = MagicMock()
            fail_client.start = AsyncMock(side_effect=RuntimeError("spawn failed"))
            fail_client.shutdown = AsyncMock()
            fail_client.stderr_tail = MagicMock(return_value="")
            mock_cls.return_value = fail_client

            with pytest.raises(RuntimeError, match="spawn failed"):
                await session_manager.resume_session(session.session_id)

            assert session.status == SessionStatus.STOPPED
            assert session.client is None

    @pytest.mark.asyncio
    async def test_resume_unknown_session(self, session_manager: SessionManager) -> None:
        with pytest.raises(KeyError):
            await session_manager.resume_session("nonexistent")


class TestResyncSession:
    """Session resync -- rebuild the event log from the agent's replay."""

    @staticmethod
    def _replay_acp_factory(
        replay_events: list[tuple[str, dict[str, Any]]],
    ) -> Callable[..., MagicMock]:
        """Build a patch factory whose load_session emits ``replay_events``.

        When the SessionManager constructs ``AcpClient(on_event=cb)`` and then
        calls ``load_session(..., suppress_replay=False)``, the mock invokes
        ``cb`` with each replayed event -- emulating the agent streaming its
        full history back during load.
        """
        def factory(
            *args: Any, on_event: Callable[..., Any] | None = None, **kwargs: Any,
        ) -> MagicMock:
            client = MagicMock()
            client.is_running = True
            client.pid = 222
            client.acp_session_id = "acp-test-123"
            client.start = AsyncMock()
            client.shutdown = AsyncMock()
            client.cancel_prompt = AsyncMock()

            async def _load(
                cwd: str, session_id: str, suppress_replay: bool = True, mcp_servers: Any = None,
            ) -> None:
                if not suppress_replay and on_event:
                    for etype, data in replay_events:
                        on_event(etype, data)

            client.load_session = AsyncMock(side_effect=_load)
            return client
        return factory

    @pytest.mark.asyncio
    async def test_resync_rebuilds_log_from_replay(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        # Simulate a truncated log: only a couple of events were captured live.
        assert session.event_log is not None
        session.event_log.append("agent_message", {"text": "partial"})
        session.event_log.append("error", {"message": "Connection closed"})

        replay: list[tuple[str, dict[str, Any]]] = [
            ("agent_message", {"text": "Let's add a pride theme"}),
            ("tool_call_start", {"tool_call_id": "t1", "title": "hue-hue_export_scenes"}),
            ("tool_call_update", {"tool_call_id": "t1", "status": "completed",
                                  "content": ["Exported 46 scenes."]}),
            ("agent_message", {"text": "Here are the front-yard lights."}),
        ]
        with patch("agent_bridge.session_manager.AcpClient",
                   side_effect=self._replay_acp_factory(replay)):
            count = await session_manager.resync_session(sid)

        assert count == len(replay)
        events = session.event_log.get_events()
        # Rebuilt replay (IDs from 1) + a trailing resync state event.
        types = [e.event for e in events]
        assert types[:len(replay)] == [
            "agent_message", "tool_call_start", "tool_call_update", "agent_message",
        ]
        assert types[-1] == "session_state_changed"
        assert events[-1].data.get("resynced") is True
        # The old truncated "Connection closed" error is gone.
        assert all(e.data.get("message") != "Connection closed" for e in events)
        assert session.status == SessionStatus.IDLE
        assert session.client is not None

    @pytest.mark.asyncio
    async def test_resync_is_idempotent(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        replay = [("agent_message", {"text": "hi"})]
        factory = self._replay_acp_factory(replay)

        with patch("agent_bridge.session_manager.AcpClient", side_effect=factory):
            first = await session_manager.resync_session(sid)
        with patch("agent_bridge.session_manager.AcpClient", side_effect=factory):
            second = await session_manager.resync_session(sid)

        assert first == second == len(replay)
        # Log reflects exactly the replay (+ trailing state event), no growth.
        assert session.event_log is not None
        types = [e.event for e in session.event_log.get_events()]
        assert types == ["agent_message", "session_state_changed"]

    @pytest.mark.asyncio
    async def test_resync_rejects_missing_acp_id(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session.acp_session_id = None
        with pytest.raises(RuntimeError, match="no ACP session ID"):
            await session_manager.resync_session(session.session_id)

    @pytest.mark.asyncio
    async def test_resync_unknown_session(self, session_manager: SessionManager) -> None:
        with pytest.raises(KeyError):
            await session_manager.resync_session("nonexistent")

    @pytest.mark.asyncio
    async def test_resync_heals_wedged_running_session(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A session left in RUNNING with no live prompt task (wedged -- e.g.
        a turn whose runner died without a terminal event, or a session
        rehydrated after a restart) must be resyncable so it can be healed
        back to idle (issue #22 / #2385)."""
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        session.status = SessionStatus.RUNNING
        session._prompt_task = None  # no live turn -> wedged, not live

        replay = [("agent_message", {"text": "recovered"})]
        with patch("agent_bridge.session_manager.AcpClient",
                   side_effect=self._replay_acp_factory(replay)):
            count = await session_manager.resync_session(sid)

        assert count == len(replay)
        assert session.status == SessionStatus.IDLE
        assert session.event_log is not None
        events = session.event_log.get_events()
        assert events[-1].event == "session_state_changed"
        assert events[-1].data.get("resynced") is True

    @pytest.mark.asyncio
    async def test_resync_refuses_live_running_turn(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A genuinely live turn (a running prompt task) must still be refused
        -- healing only applies to a wedged RUNNING with no live turn."""
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING

        async def _never() -> None:
            await asyncio.Event().wait()

        live_task = asyncio.ensure_future(_never())
        session._prompt_task = live_task
        try:
            with pytest.raises(ValueError, match="live turn"):
                await session_manager.resync_session(session.session_id)
        finally:
            live_task.cancel()


class TestReconcileWedged:
    """Eventual-terminal reconciliation of sessions wedged in RUNNING."""

    @staticmethod
    def _replay_factory(
        replay: list[tuple[str, dict[str, Any]]],
    ) -> Callable[..., MagicMock]:
        def factory(
            *args: Any, on_event: Callable[..., Any] | None = None, **kwargs: Any,
        ) -> MagicMock:
            client = MagicMock()
            client.is_running = True
            client.pid = 333
            client.acp_session_id = "acp-test-123"
            client.start = AsyncMock()
            client.shutdown = AsyncMock()
            client.cancel_prompt = AsyncMock()

            async def _load(
                cwd: str, session_id: str, suppress_replay: bool = True, mcp_servers: Any = None,
            ) -> None:
                if not suppress_replay and on_event:
                    for etype, data in replay:
                        on_event(etype, data)

            client.load_session = AsyncMock(side_effect=_load)
            return client
        return factory

    @pytest.mark.asyncio
    async def test_reconciles_stalled_running_with_no_live_turn(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A RUNNING session that has stopped producing output and has no live
        prompt task is healed back to idle instead of hanging forever."""
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        session._prompt_task = None
        session.last_output_at = time.time() - 10_000  # stalled
        session.mcp_servers = [{"name": "gitea-mcp"}]

        created_clients: list[MagicMock] = []
        factory = self._replay_factory([("agent_message", {"text": "x"})])

        def _capturing_factory(*args: Any, **kwargs: Any) -> MagicMock:
            client = factory(*args, **kwargs)
            created_clients.append(client)
            return client

        with patch("agent_bridge.session_manager.AcpClient",
                   side_effect=_capturing_factory):
            healed = await session_manager.reconcile_wedged_running()

        assert healed == 1
        assert session.status == SessionStatus.IDLE
        assert session.event_log is not None
        assert session.event_log.get_events()[-1].data.get("resynced") is True
        # Regression guard (issue #7239): resync must re-mount the session's
        # declared MCP servers via load_session, matching the resume ladder.
        load_kwargs = created_clients[-1].load_session.await_args.kwargs
        assert load_kwargs.get("mcp_servers") == session.mcp_servers


    @pytest.mark.asyncio
    async def test_leaves_stalled_no_live_turn_within_threshold(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A client-UP `stalled` session with no live prompt task but whose
        silence is still WITHIN the live-stall threshold is left alone -- it may
        be a reattached, still-thinking turn (adopted after a restart), and
        resyncing it would land a live think IDLE (dotfiles#1276). It heals only
        once silence passes the conservative threshold."""
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        session._prompt_task = None
        # Stalled (>_STALL_AFTER_S) but well within the 900s interrupt threshold.
        session.last_output_at = time.time() - (_STALL_AFTER_S + 120)
        assert session.liveness_state() == "stalled"

        with patch("agent_bridge.session_manager.AcpClient",
                   side_effect=self._replay_factory([("agent_message", {"text": "x"})])):
            healed = await session_manager.reconcile_wedged_running()

        assert healed == 0
        assert session.status == SessionStatus.RUNNING

    @pytest.mark.asyncio
    async def test_leaves_actively_progressing_turn(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A RUNNING session still producing output (liveness 'active') is never
        reconciled."""
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        session._prompt_task = None
        session.last_output_at = time.time()  # active

        healed = await session_manager.reconcile_wedged_running()
        assert healed == 0
        assert session.status == SessionStatus.RUNNING

    @pytest.mark.asyncio
    async def test_leaves_live_prompt_task_within_threshold(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A RUNNING session with a live prompt task that is stalled but still
        WITHIN the live-stall interrupt threshold is left untouched -- only real
        silence past the large threshold triggers an interrupt (#2427)."""
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        # Stalled (>180s silent) but well within the 900s interrupt threshold.
        session.last_output_at = time.time() - 300

        async def _never() -> None:
            await asyncio.Event().wait()

        live = asyncio.ensure_future(_never())
        session._prompt_task = live
        try:
            healed = await session_manager.reconcile_wedged_running()
        finally:
            live.cancel()
        assert healed == 0
        assert session.status == SessionStatus.RUNNING
        cast(Any, session.client).cancel_prompt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_interrupts_live_stalled_turn_past_threshold(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A RUNNING session with a *live* prompt task that has gone silent past
        the conservative live-stall threshold is gracefully interrupted so it
        settles to IDLE with the session intact (#2427, Phase 5)."""
        session = await session_manager.start_session(spawn_target)

        cancelled = asyncio.Event()

        async def _blocking_prompt(_text: str) -> dict[str, Any]:
            await cancelled.wait()
            return {
                "response_text": "", "thought_text": "", "tool_calls": [],
                "stop_reason": "cancelled", "error": None,
            }

        async def _cancel(*, force: bool = False) -> None:
            cancelled.set()

        cast(Any, session.client).send_prompt = AsyncMock(side_effect=_blocking_prompt)
        cast(Any, session.client).cancel_prompt = AsyncMock(side_effect=_cancel)

        await session_manager.submit_prompt(session.session_id, "Hello")
        assert session.status == SessionStatus.RUNNING
        assert session._prompt_task is not None and not session._prompt_task.done()

        # Live-stalled: transport up, output silent far past the 900s threshold.
        session.last_output_at = time.time() - 10_000

        healed = await session_manager.reconcile_wedged_running()

        assert healed == 1
        cast(Any, session.client).cancel_prompt.assert_awaited()
        assert cast(SessionStatus, session.status) == SessionStatus.IDLE
        assert session.client is not None  # session survives -- not torn down

    @pytest.mark.asyncio
    async def test_live_stall_interrupt_disabled_by_zero_threshold(
        self, tmp_db: Database, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """With live_stall_interrupt_after_s=0 the watchdog never interrupts a
        live-stalled turn, no matter how long it has been silent (opt-out)."""
        mgr = SessionManager(tmp_db, live_stall_interrupt_after_s=0)
        session = await mgr.start_session(spawn_target)
        session.status = SessionStatus.RUNNING
        session.last_output_at = time.time() - 10_000  # stalled, long silence

        async def _never() -> None:
            await asyncio.Event().wait()

        live = asyncio.ensure_future(_never())
        session._prompt_task = live
        try:
            healed = await mgr.reconcile_wedged_running()
        finally:
            live.cancel()
        assert healed == 0
        assert session.status == SessionStatus.RUNNING
        cast(Any, session.client).cancel_prompt.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_new_turn_after_idle_gap_not_interrupted(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """Regression (bridge-resume-phantom-cancel, #4122): a fresh turn started
        after a long idle gap must NOT be interrupted by the live-stall watchdog.

        `last_output_at` only advances on an ACP frame, so after an idle gap it
        still points at the *previous* turn's last frame. `submit_prompt` must
        reset the stall clock at turn start; otherwise the watchdog sees the
        brand-new turn as silent for the entire idle gap and cancels it before
        it emits its first frame -- the phantom "Operation cancelled by user".
        """
        session = await session_manager.start_session(spawn_target)

        cancelled = asyncio.Event()

        async def _blocking_prompt(_text: str) -> dict[str, Any]:
            await cancelled.wait()
            return {
                "response_text": "", "thought_text": "", "tool_calls": [],
                "stop_reason": "cancelled", "error": None,
            }

        cast(Any, session.client).send_prompt = AsyncMock(side_effect=_blocking_prompt)
        cast(Any, session.client).cancel_prompt = AsyncMock(
            side_effect=lambda **_kw: cancelled.set()
        )

        # A completed prior turn left the stall clock ancient; then a long idle
        # gap (well past the 900s interrupt threshold).
        session.last_output_at = time.time() - 10_000

        # The operator's next message after the idle gap.
        await session_manager.submit_prompt(session.session_id, "Yes, start")
        try:
            assert session.status == SessionStatus.RUNNING
            assert (session._prompt_task is not None
                    and not session._prompt_task.done())
            # Turn start reset the silence clock so the new turn reads as active,
            # not stalled-across-the-idle-gap.
            assert session.last_output_at is not None
            assert time.time() - session.last_output_at < _STALL_AFTER_S

            # The watchdog must leave the fresh turn alone (pre-fix: interrupted).
            healed = await session_manager.reconcile_wedged_running()
            assert healed == 0
            cast(Any, session.client).cancel_prompt.assert_not_awaited()
            assert session.status == SessionStatus.RUNNING
        finally:
            cancelled.set()
            assert session._prompt_task is not None
            session._prompt_task.cancel()
            try:
                await session._prompt_task
            except BaseException:
                pass


class TestInterruptTurn:
    """Per-turn interrupt -- cancel the turn, keep the session alive (#899)."""

    @pytest.mark.asyncio
    async def test_interrupt_cancels_and_settles_to_idle(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """Interrupt sends an ACP cancel and the session settles to IDLE with
        the client and session intact (not stopped/ended)."""
        session = await session_manager.start_session(spawn_target)

        cancelled = asyncio.Event()

        async def _blocking_prompt(_text: str) -> dict[str, Any]:
            await cancelled.wait()
            return {
                "response_text": "", "thought_text": "", "tool_calls": [],
                "stop_reason": "cancelled", "error": None,
            }

        async def _cancel(*, force: bool = False) -> None:
            cancelled.set()

        cast(Any, session.client).send_prompt = AsyncMock(side_effect=_blocking_prompt)
        cast(Any, session.client).cancel_prompt = AsyncMock(side_effect=_cancel)

        await session_manager.submit_prompt(session.session_id, "Hello")
        assert session.status == SessionStatus.RUNNING

        result = await session_manager.interrupt_turn(session.session_id)

        cast(Any, session.client).cancel_prompt.assert_awaited()
        assert result is session
        assert cast(SessionStatus, session.status) == SessionStatus.IDLE
        assert session.client is not None  # session survives -- not torn down
        assert session.event_log is not None
        state_changes = [
            e for e in session.event_log.get_events()
            if e.event == "session_state_changed"
        ]
        assert state_changes[-1].data.get("status") == "idle"

    @pytest.mark.asyncio
    async def test_interrupt_is_noop_when_idle(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """Interrupting a session with no live turn does nothing (no cancel)."""
        session = await session_manager.start_session(spawn_target)
        # Idle session, no prompt task.
        result = await session_manager.interrupt_turn(session.session_id)
        assert result is session
        cast(Any, session.client).cancel_prompt.assert_not_awaited()
        assert session.status == SessionStatus.IDLE

    @pytest.mark.asyncio
    async def test_interrupt_unknown_session(self, session_manager: SessionManager) -> None:
        with pytest.raises(KeyError):
            await session_manager.interrupt_turn("nonexistent")


class TestAnswerAskUser:
    """Answering a parked ask_user elicitation on a live session."""

    @pytest.mark.asyncio
    async def test_answer_proxies_to_client_resolve(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        cast(Any, session.client).resolve_elicitation = MagicMock(return_value=True)

        ok = await session_manager.answer_ask_user(
            session.session_id, "tc-1", {"choice": "a"}
        )

        assert ok is True
        cast(Any, session.client).resolve_elicitation.assert_called_once_with(
            "tc-1", {"choice": "a"}, action="accept"
        )

    @pytest.mark.asyncio
    async def test_answer_forwards_action(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        cast(Any, session.client).resolve_elicitation = MagicMock(return_value=True)

        await session_manager.answer_ask_user(
            session.session_id, "tc-1", None, action="decline"
        )

        cast(Any, session.client).resolve_elicitation.assert_called_once_with(
            "tc-1", None, action="decline"
        )

    @pytest.mark.asyncio
    async def test_answer_returns_false_when_nothing_pending(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        cast(Any, session.client).resolve_elicitation = MagicMock(return_value=False)

        ok = await session_manager.answer_ask_user(
            session.session_id, "tc-x", {}
        )
        assert ok is False

    @pytest.mark.asyncio
    async def test_answer_unknown_session(self, session_manager: SessionManager) -> None:
        with pytest.raises(KeyError):
            await session_manager.answer_ask_user("nonexistent", "tc", {})

    @pytest.mark.asyncio
    async def test_answer_no_live_client(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session.client = None
        with pytest.raises(ValueError):
            await session_manager.answer_ask_user(
                session.session_id, "tc", {}
            )


class TestRehydrate:
    """Session rehydration on restart."""

    def test_rehydrate_marks_running_as_stopped(self, tmp_db: Database) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "running", now)
        tmp_db.update_session_acp_id("s1", "acp-123")

        mgr = SessionManager(tmp_db)
        session = mgr.get_session("s1")
        assert session is not None
        assert session.status == SessionStatus.STOPPED
        assert session.acp_session_id == "acp-123"

    def test_rehydrate_marks_incomplete_turns(self, tmp_db: Database) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "running", now)
        tmp_db.create_turn("s1", 0, "hello", now)
        # Leave turn incomplete (no completed_at)

        # Constructing the manager triggers rehydrate, which marks the
        # incomplete turn as interrupted.
        SessionManager(tmp_db)
        turn = tmp_db.get_turn("s1", 0)
        assert turn is not None
        assert turn["stop_reason"] == "interrupted"
        assert turn["completed_at"] is not None

    def test_rehydrate_closes_an_open_event_trace(self, tmp_db: Database) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "running", now)
        tmp_db.create_turn("s1", 0, "hello", now)
        log = EventLog(db=tmp_db, session_id="s1")
        log.append("user_message", {"content": "hello"})
        log.append("session_state_changed", {"status": "running"})
        tmp_db.flush()

        mgr = SessionManager(tmp_db)
        session = mgr.get_session("s1")
        assert session is not None
        assert session.event_log is not None
        events = session.event_log.get_events()
        assert [event.event for event in events[-2:]] == [
            "turn_complete",
            "session_state_changed",
        ]
        assert events[-2].data["stop_reason"] == "interrupted"
        assert events[-1].data["status"] == "stopped"

    def test_rehydrate_does_not_duplicate_an_existing_turn_complete(
        self, tmp_db: Database
    ) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "running", now)
        # Simulate the crash window where the durable event arrived but the
        # turn row had not yet been marked complete.
        tmp_db.create_turn("s1", 0, "hello", now)
        log = EventLog(db=tmp_db, session_id="s1")
        log.append("user_message", {"content": "hello"})
        log.append("session_state_changed", {"status": "running"})
        log.append("turn_complete", {"stop_reason": "end_turn"})
        tmp_db.flush()

        mgr = SessionManager(tmp_db)
        session = mgr.get_session("s1")
        assert session is not None
        assert session.event_log is not None
        events = session.event_log.get_events()
        assert sum(event.event == "turn_complete" for event in events) == 1
        assert events[-1].event == "session_state_changed"
        assert events[-1].data["status"] == "stopped"

    def test_rehydrate_cleans_ended_sessions(self, tmp_db: Database) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "ended", now)

        mgr = SessionManager(tmp_db)
        assert mgr.get_session("s1") is None
        assert tmp_db.get_session("s1") is None

    def test_rehydrate_preserves_stopped_sessions(self, tmp_db: Database) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "stopped", now)
        tmp_db.update_session_acp_id("s1", "acp-456")

        mgr = SessionManager(tmp_db)
        session = mgr.get_session("s1")
        assert session is not None
        assert session.status == SessionStatus.STOPPED
        assert session.acp_session_id == "acp-456"

    def test_rehydrate_restores_mcp_servers_from_config_json(
        self, tmp_db: Database
    ) -> None:
        """A session's declared per-session MCP toolset must survive a daemon
        restart, not just an in-process resume -- regression for a reviewer
        task permanently losing its dedicated credential-bound tools after
        any restart (the downstream tracker)."""
        now = time.time()
        tmp_db.create_session(
            "s1", "test", None, ".", "local", "idle", now,
            config_json=json.dumps(
                {"mcp_servers": [{"name": "gitea-mcp", "type": "stdio"}]}
            ),
        )

        mgr = SessionManager(tmp_db)
        session = mgr.get_session("s1")
        assert session is not None
        assert session.mcp_servers == [{"name": "gitea-mcp", "type": "stdio"}]

    def test_rehydrate_tolerates_missing_or_malformed_config_json(
        self, tmp_db: Database
    ) -> None:
        now = time.time()
        tmp_db.create_session("s1", "test", None, ".", "local", "idle", now)
        tmp_db.create_session(
            "s2", "test", None, ".", "local", "idle", now,
            config_json="not json",
        )

        mgr = SessionManager(tmp_db)
        assert cast(Session, mgr.get_session("s1")).mcp_servers == []
        assert cast(Session, mgr.get_session("s2")).mcp_servers == []


class TestTeardownDuringDrain:
    """Teardown (stop/end) must stay permitted while draining (#1755).

    The drain gate blocks only *new* work (create session / submit turn);
    stop/end are exactly what let the busy sessions the drain waits on settle,
    so gating them self-deadlocks a redeploy.
    """

    @pytest.mark.asyncio
    async def test_stop_allowed_while_draining(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session_manager.set_draining(True, source="test")
        await session_manager.stop_session(session.session_id)
        assert session.status == SessionStatus.STOPPED
        # The gate is untouched by teardown -- it stays open for the redeploy.
        assert session_manager.is_draining is True

    @pytest.mark.asyncio
    async def test_end_allowed_while_draining(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        session_manager.set_draining(True, source="test")
        await session_manager.end_session(sid)
        assert session_manager.get_session(sid) is None
        assert session_manager.is_draining is True

    @pytest.mark.asyncio
    async def test_create_and_turn_blocked_while_draining(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        from agent_bridge.session_manager import DaemonDrainingError

        session = await session_manager.start_session(spawn_target)
        session_manager.set_draining(True, source="test")
        # New work is refused...
        with pytest.raises(DaemonDrainingError):
            await session_manager.start_session(spawn_target)
        with pytest.raises(DaemonDrainingError):
            await session_manager.submit_prompt(session.session_id, "hi")
        # ...but teardown of the existing session still succeeds.
        await session_manager.end_session(session.session_id)
        assert session_manager.get_session(session.session_id) is None


class TestCodespaceRequiresSessionHost:
    """A CodeSpace target must never silently fall to classic (non-survivable)
    mode -- ``connect`` refuses it, keyed off ``_is_codespace_target``."""

    def test_detects_structured_codespace_metadata(self, tmp_db: Database) -> None:
        from agent_bridge.transport import SpawnTarget
        mgr = SessionManager(tmp_db)
        meta = {"name": "cs-foo", "repo": "org/repo",
                "acp_command": "cd /workspaces/x && copilot --acp --stdio"}
        t = SpawnTarget(type="command", spawn_command=["x"], codespace=meta)
        assert mgr._is_codespace_target(t) is True

    def test_detects_codespace_shaped_spawn_command(self, tmp_db: Database) -> None:
        from agent_bridge.transport import SpawnTarget
        mgr = SessionManager(tmp_db)
        cmd = [
            "python", "-m", "agent_codespaces", "ssh", "--stdio",
            "cs-x", "--repo", "org/repo-codespaces",
            "--remote-cmd", "cd /workspaces/repo && copilot --acp --stdio",
        ]
        t = SpawnTarget(type="command", spawn_command=cmd)
        assert mgr._is_codespace_target(t) is True

    def test_local_and_ssh_targets_are_not_codespace(self, tmp_db: Database) -> None:
        from agent_bridge.transport import SpawnTarget
        mgr = SessionManager(tmp_db)
        assert mgr._is_codespace_target(SpawnTarget(type="local", cwd="/wt")) is False
        assert mgr._is_codespace_target(
            SpawnTarget(type="ssh", host="h", cwd="/w")) is False
        # agent_codespaces but not an stdio launch -> not a host-required target.
        assert mgr._is_codespace_target(SpawnTarget(
            type="command",
            spawn_command=["python", "-m", "agent_codespaces", "ssh", "cs-x",
                           "--remote-cmd", "ls"],
        )) is False


class TestDurablePromptQueue:
    """Durable send-or-queue (pending_prompts) + drain-on-settle (#4114)."""

    async def _settle_chain(
        self, mgr: SessionManager, session: Session, sid: str, limit: int = 20,
    ) -> None:
        """Await the chain of drained turns until IDLE with an empty queue.

        Each settled turn's tail drains one queued prompt by scheduling a fresh
        prompt task, so follow the reassigned ``_prompt_task`` until the queue
        empties.
        """
        for _ in range(limit):
            task = session._prompt_task
            if task is not None and not task.done():
                await task
            if (session.status == SessionStatus.IDLE
                    and mgr._db.count_pending_prompts(sid) == 0):
                return
        raise AssertionError("queue did not drain")

    @pytest.mark.asyncio
    async def test_runs_immediately_when_idle(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        result = await session_manager.submit_or_queue_prompt(
            session.session_id, "Hello"
        )
        assert result["queued"] is False
        assert result["turn_index"] == 0
        assert session_manager._db.count_pending_prompts(session.session_id) == 0

    @pytest.mark.asyncio
    async def test_queues_when_running(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        session.status = SessionStatus.RUNNING  # simulate a live turn
        r1 = await session_manager.submit_or_queue_prompt(
            session.session_id, "one", caller_id="op"
        )
        r2 = await session_manager.submit_or_queue_prompt(session.session_id, "two")
        assert r1["queued"] is True and r1["position"] == 1
        assert r2["queued"] is True and r2["position"] == 2
        rows = session_manager._db.list_pending_prompts(session.session_id)
        assert [r["prompt"] for r in rows] == ["one", "two"]
        assert rows[0]["caller_id"] == "op"

    @pytest.mark.asyncio
    async def test_drains_fifo_exactly_once_on_settle(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock, mock_acp_client: MagicMock
    ) -> None:
        """The core guarantee: follow-ups queued during a turn drain in FIFO
        order, one per turn, each exactly once."""
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        # First prompt runs; two follow-ups queue behind it.
        await session_manager.submit_or_queue_prompt(sid, "A")
        assert session.status == SessionStatus.RUNNING
        await session_manager.submit_or_queue_prompt(sid, "B")
        await session_manager.submit_or_queue_prompt(sid, "C")
        assert session_manager._db.count_pending_prompts(sid) == 2

        await self._settle_chain(session_manager, session, sid)

        sent = [c.args[0] for c in mock_acp_client.send_prompt.call_args_list]
        assert sent == ["A", "B", "C"]
        assert cast(SessionStatus, session.status) == SessionStatus.IDLE
        assert session_manager._db.count_pending_prompts(sid) == 0

    @pytest.mark.asyncio
    async def test_queue_drain_excludes_conditional_teardown(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        session_manager._db.enqueue_prompt(sid, "next", session.updated_at)
        submitting = asyncio.Event()
        release_submit = asyncio.Event()

        async def delayed_submit(session_id: str, prompt: str, **kwargs: Any) -> int:
            submitting.set()
            await release_submit.wait()
            session.status = SessionStatus.RUNNING
            return 0

        cast(Any, session_manager)._submit_prompt_locked = delayed_submit
        drain_task = asyncio.create_task(
            session_manager._drain_pending_prompts(session)
        )
        await submitting.wait()

        end_task = asyncio.create_task(
            session_manager.end_session_if_idle(sid)
        )
        await asyncio.sleep(0)
        assert not end_task.done()

        release_submit.set()
        await drain_task
        with pytest.raises(ValueError, match="is not idle"):
            await end_task
        assert session_manager.get_session(sid) is session
        assert session.status == SessionStatus.RUNNING

    @pytest.mark.asyncio
    async def test_interrupt_clears_queue(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        # A live turn with queued follow-ups.
        await session_manager.submit_or_queue_prompt(sid, "A")
        await session_manager.submit_or_queue_prompt(sid, "B")
        assert session_manager._db.count_pending_prompts(sid) >= 1
        await session_manager.interrupt_turn(sid)
        assert session_manager._db.count_pending_prompts(sid) == 0
        assert session.event_log is not None
        events = [e.event for e in session.event_log.get_events()]
        assert "queue_cleared" in events

    @pytest.mark.asyncio
    async def test_end_clears_queue(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        session.status = SessionStatus.RUNNING
        await session_manager.submit_or_queue_prompt(sid, "A")
        assert session_manager._db.count_pending_prompts(sid) == 1
        await session_manager.end_session(sid, force=True)
        assert session_manager._db.count_pending_prompts(sid) == 0

    @pytest.mark.asyncio
    async def test_stop_preserves_queue(
        self, session_manager: SessionManager, spawn_target: SpawnTarget, _patch_spawn: MagicMock,
        _patch_acp: MagicMock
    ) -> None:
        """A plain stop (redeploy/idle-reap path) must NOT clear the queue --
        the durable rows survive so a later resume delivers them."""
        session = await session_manager.start_session(spawn_target)
        sid = session.session_id
        session.status = SessionStatus.RUNNING
        await session_manager.submit_or_queue_prompt(sid, "A")
        session.status = SessionStatus.IDLE  # stop refuses mid-turn; idle it
        await session_manager.stop_session(sid)
        assert session.status == SessionStatus.STOPPED
        assert session_manager._db.count_pending_prompts(sid) == 1


@pytest.mark.usefixtures("provider_admission")
class TestCodespaceExclusiveClaim:
    """#897 Increment B step 2: the Session-Host CodeSpace dispatch path
    acquires an exclusive, worktree-keyed claim before establishing the
    transport (a second worktree is BOUNCED), and releases it on session end.

    Session-Host dispatch never runs ``agent-codespaces ssh`` (the direct-path
    enforcement point), so the daemon shells the ``agent-codespaces claim`` seam
    -- these tests mock that seam (``_claim_codespace`` / ``_release_codespace_claim``)
    to keep unit tests off real ``~/.agent-codespaces/leases.json`` state.
    """

    @staticmethod
    def _cs_target(
        caller_worktree: str | None = None,
        caller_owner_ref: str | None = None,
    ) -> SpawnTarget:
        acp = "cd /workspaces/example && copilot --acp --stdio --allow-all-tools"
        return SpawnTarget(
            type="command",
            cwd="/workspaces/example",
            caller_worktree=caller_worktree,
            caller_owner_ref=caller_owner_ref,
            codespace={
                "name": "example-codespace",
                "repo": "example/repo",
                "acp_command": acp,
                "workspace_folder": "/workspaces/example",
            },
        )

    async def _start(
        self,
        tmp_db: Database,
        monkeypatch: pytest.MonkeyPatch,
        *,
        claim_result: Any,
        caller_worktree: str | None,
        caller_id: str | None = None,
        caller_owner_ref: str | None = None,
        acp_command: str | None = None,
        relay_fails: bool = False,
        relay_result: Any = None,
        manager: SessionManager | None = None,
    ) -> tuple[SessionManager, Session, list[tuple[str, str, str | None]]]:
        if caller_owner_ref is not None:
            machine, project, worktree = caller_owner_ref.partition("#")[0].split("/")
            monkeypatch.setattr(
                "agent_bridge.acquisition_authority._run_worktree_command",
                AsyncMock(return_value={"worktrees": [{
                    "id": worktree, "repo": project, "machine": machine,
                    "path": caller_worktree or str(tmp_db.db_path.parent), "status": "active",
                }]}),
            )
        monkeypatch.setattr(
            "agent_bridge.session_host.codespace_transport.build_codespace_spawner",
            lambda *a, **k: SimpleNamespace(transport=object()),
        )
        monkeypatch.setattr(
            "agent_bridge.venue_plugins.prepare_venue_plugins",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "agent_bridge.session_manager._resolve_relay_launch_env",
            Mock(side_effect=RuntimeError("relay provider failed")) if relay_fails
            else relay_result or (lambda *a: ("", None)),
        )
        claim_calls: list[tuple[str, str, str | None]] = []

        def fake_claim(name: str, owner: str, *, holder_ref: str | None = None) -> Any:
            claim_calls.append((name, owner, holder_ref))
            return claim_result(name, owner) if callable(claim_result) else claim_result

        monkeypatch.setattr(
            "agent_bridge.session_manager._claim_codespace", fake_claim,
        )

        async def fake_connect(
            self: SessionManager, target: SpawnTarget, **kwargs: Any,
        ) -> tuple[MagicMock, str]:
            client = MagicMock()
            client.is_running = True
            client.pid = 12345
            client.shutdown = AsyncMock()
            return client, "acp-test-123"

        monkeypatch.setattr(
            SessionManager, "_connect_via_session_host", fake_connect,
        )
        manager = manager or SessionManager(tmp_db)
        target = self._cs_target(caller_worktree, caller_owner_ref)
        if acp_command is not None:
            cast("dict[str, Any]", target.codespace)["acp_command"] = acp_command
        session = await manager.start_session(
            target,
            agent_name="codespace:example",
            caller_id=caller_id,
        )
        return manager, session, claim_calls

    @pytest.mark.asyncio
    async def test_claim_acquired_with_caller_worktree_owner(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A successful claim is keyed by the caller's worktree and the session
        comes up IDLE."""
        _, session, claim_calls = await self._start(
            tmp_db, monkeypatch,
            claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        assert claim_calls == [
            ("example-codespace", str(tmp_db.db_path.parent), None)
        ]
        assert session.status == SessionStatus.IDLE

    @pytest.mark.asyncio
    async def test_relay_provider_failure_cleans_claim_without_connecting(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release = Mock(return_value=True)
        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        manager, session, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent), relay_fails=True,
        )
        assert session.status == SessionStatus.FAILED
        assert not manager._codespace_lock_sessions
        release.assert_called_once_with("example-codespace", str(tmp_db.db_path.parent))
        assert session.event_log is not None
        assert any(
            event.event == "error" and "relay provider failed" in event.data["message"]
            for event in session.event_log.get_events()
        )

    @pytest.mark.asyncio
    async def test_claim_owner_falls_back_to_caller_id(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no pre-bound caller_worktree, the claim owner is the caller_id
        (bound onto the target as caller_worktree earlier in start_session)."""
        _, _session, claim_calls = await self._start(
            tmp_db, monkeypatch,
            claim_result=("ok", ""),
            caller_worktree=None,
            caller_id="/wt/dispatcher-b",
        )
        assert claim_calls == [
            ("example-codespace", "/wt/dispatcher-b", None)
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("managed", [False, True])
    async def test_absolute_opaque_affinity_is_preserved_for_claim(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, managed: bool,
    ) -> None:
        affinity = str(tmp_db.db_path.parent / "nonexistent-affinity-identity")
        owner_ref = "machine/project/worktree" if managed else None
        _, session, calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""), caller_worktree=None,
            caller_id=affinity, caller_owner_ref=owner_ref,
        )
        assert session.status == SessionStatus.IDLE
        assert session.target.caller_worktree == affinity
        assert calls == [("example-codespace", affinity, owner_ref)]

    @pytest.mark.asyncio
    async def test_claim_forwards_caller_owner_ref(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, session, claim_calls = await self._start(
            tmp_db,
            monkeypatch,
            claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
            caller_owner_ref="machine/project/worktree",
        )
        assert claim_calls == [
            (
                "example-codespace",
                str(tmp_db.db_path.parent),
                "machine/project/worktree",
            )
        ]
        assert session.status == SessionStatus.IDLE

    @pytest.mark.asyncio
    async def test_conflict_bounces_session_failed(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live claim conflict BOUNCES the dispatch: the session ends FAILED
        with a distinguishable ``codespace_claim_conflict`` event, not an opaque
        transport error."""
        _, session, _calls = await self._start(
            tmp_db, monkeypatch,
            claim_result=("conflict", "[BUSY] held by /wt/other"),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        assert session.status == SessionStatus.FAILED
        assert session.event_log is not None
        types = [e.event for e in session.event_log.get_events()]
        assert "codespace_claim_conflict" in types

    @pytest.mark.asyncio
    async def test_coordination_rejection_blocks_transport(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, session, _calls = await self._start(
            tmp_db,
            monkeypatch,
            claim_result=(
                "coordination-rejected",
                "[BLOCKED] knowledge_binding_required",
            ),
            caller_worktree=str(tmp_db.db_path.parent),
            caller_owner_ref="machine/project/worktree",
        )
        assert session.status == SessionStatus.FAILED
        assert session.event_log is not None
        types = [e.event for e in session.event_log.get_events()]
        assert "codespace_coordination_rejected" in types

    @pytest.mark.asyncio
    async def test_end_session_releases_claim(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ending a claimed CodeSpace session releases the claim (keyed off the
        persisted target: codespace name + caller worktree owner)."""
        released: list[tuple[str, str]] = []
        def _release(name: str, owner: str) -> bool:
            released.append((name, owner))
            return True

        monkeypatch.setattr(
            "agent_bridge.session_manager._release_codespace_claim",
            _release,
        )
        manager, session, _calls = await self._start(
            tmp_db, monkeypatch,
            claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        await manager.end_session(session.session_id, force=True)
        assert released == [("example-codespace", str(tmp_db.db_path.parent))]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("release_ok", [False, True])
    @pytest.mark.parametrize("legacy_target", [False, True])
    @pytest.mark.parametrize("with_host_record", [False, True])
    async def test_cancelled_teardown_settles_release_before_receipt_or_lock_removal(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, release_ok: bool,
        legacy_target: bool, with_host_record: bool,
    ) -> None:
        import threading
        from agent_bridge.session_manager import RemoteHostRecoveryPendingError
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

        manager, session, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        cast(Any, session.client).shutdown = AsyncMock()
        await manager.stop_session(session.session_id, force=True)
        if legacy_target:
            session.target.venue = None
            tmp_db.update_session_target(
                session.session_id, session.target.to_json(), session.target.cwd,
            )
        if with_host_record:
            from agent_bridge.session_host.host_index import HostRecord
            record = HostRecord(
                session_id=session.session_id, port=12345, host_pid=101, child_pid=102,
                boundary="codespace", endpoint={"codespace": "example-codespace"},
            )
            manager._host_index.register(record)
            from agent_bridge.session_host.remote_stop import STOP_MARKER
            gone = STOP_MARKER + '{"state": "gone", "reason": "host exited", "authority": "kept"}'
            monkeypatch.setattr("ssh_manager.ConnectionManager", lambda **_k: SimpleNamespace(
                ensure_connected=AsyncMock(), disconnect=AsyncMock(),
                exec_command=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout=gone)),
            ))
            monkeypatch.setattr(
                "agent_bridge.session_host.endpoints.ssh_config_from_endpoint",
                lambda endpoint: SimpleNamespace(host_alias="synthetic"),
            )
        entered = threading.Event()
        finish = threading.Event()
        calls: list[tuple[Any, ...]] = []

        def release(name: str, owner: str) -> bool:
            calls.append((name, owner))
            entered.set()
            assert finish.wait(5)
            return release_ok

        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        operation = asyncio.create_task(manager.end_session(session.session_id, force=True))
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            if with_host_record:
                await manager._drop_forward(session.session_id)
                manager._kill_forward_sync(session.session_id)
                assert session.session_id in manager._codespace_lock_sessions
            operation.cancel()
            await asyncio.sleep(0)
            operation.cancel()
            await asyncio.sleep(0)
            assert not operation.done()
            assert session.session_id in manager._codespace_lock_sessions
            finish.set()
            expected = asyncio.CancelledError if release_ok else RemoteHostRecoveryPendingError
            with pytest.raises(expected):
                await operation
            assert len(calls) == 1
            if release_ok:
                assert session.session_id not in manager._sessions
                assert tmp_db.get_session(session.session_id) is None
                with pytest.raises(KeyError):
                    await manager.resume_session(session.session_id)
                if with_host_record:
                    assert await manager._remote_reap(record, record.endpoint)
                return
            assert tmp_db.get_session(session.session_id) is not None
            persisted = SpawnTarget.from_json(_db_row(tmp_db, session.session_id)["target_json"])
            identity = (
                persisted.venue[_REQUEST_OVERRIDES_KEY]["codespace_claim"]
                if persisted.venue is not None
                else {"name": "example-codespace", "owner": str(tmp_db.db_path.parent)}
            )
            assert (identity is None) is release_ok
            assert (session.session_id in manager._codespace_lock_sessions) is not release_ok
            if with_host_record:
                # A reap that finishes after the ownership guard exits cannot
                # free custody retained by a failed provider release.
                assert await manager._remote_reap(record, record.endpoint)
                await manager._drop_forward(session.session_id)
                manager._kill_forward_sync(session.session_id)
                assert (session.session_id in manager._codespace_lock_sessions) is not release_ok
            def _record_release(*a: Any) -> bool:
                calls.append(a)
                return True

            monkeypatch.setattr(
                "agent_bridge.session_manager._release_codespace_claim",
                _record_release,
            )
            await manager.end_session(session.session_id, force=True)
            assert len(calls) == (1 if release_ok else 2)
            assert tmp_db.get_session(session.session_id) is None
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await operation
            manager._release_codespace_lock(session.session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", ["release-first", "admission-first"])
    async def test_restarted_teardown_excludes_same_owner_alias_admission(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, order: str,
    ) -> None:
        import threading

        owner = str(tmp_db.db_path.parent)
        original, session, claims = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""), caller_worktree=owner,
        )
        original._release_codespace_lock(session.session_id)
        manager = SessionManager(tmp_db)
        entered, finish = threading.Event(), threading.Event()
        releases: list[tuple[Any, ...]] = []

        def release(*identity: Any) -> bool:
            releases.append(identity)
            entered.set()
            assert finish.wait(5)
            return True

        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        end = None
        try:
            if order == "release-first":
                end = asyncio.create_task(manager.end_session(session.session_id, force=True))
                async with cast(Any, asyncio).timeout(5):
                    while not entered.is_set():
                        await asyncio.sleep(0.01)
            other = await manager.start_session(
                self._cs_target(owner), agent_name="codespace:example-other",
            )
            if order == "release-first":
                assert other.status == SessionStatus.FAILED
                assert len(claims) == 1
                finish.set()
                assert end is not None
                await end
                assert len(releases) == 1
            else:
                assert other.status == SessionStatus.IDLE
                assert len(claims) == 2
                with pytest.raises(RuntimeError, match="already owned"):
                    await manager.end_session(session.session_id, force=True)
                assert releases == []
                assert tmp_db.get_session(session.session_id) is not None
                assert other.session_id in manager._codespace_lock_sessions
        finally:
            finish.set()
            if end is not None:
                with contextlib.suppress(BaseException):
                    await end
            for session_id in list(manager._codespace_lock_sessions):
                manager._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    async def test_rehydrate_during_admission_keeps_owning_target_and_receipt(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import threading
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

        entered, finish = threading.Event(), threading.Event()
        releases = Mock(return_value=True)
        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", releases)
        manager = SessionManager(tmp_db)

        def claim(*identity: Any) -> tuple[str, str]:
            entered.set()
            assert finish.wait(5)
            return "ok", ""

        start = asyncio.create_task(self._start(
            tmp_db, monkeypatch, manager=manager, claim_result=claim,
            caller_worktree=str(tmp_db.db_path.parent),
        ))
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            session = next(iter(manager._sessions.values()))
            target = session.target
            manager._rehydrate(merge=True)
            assert session.target is target
            finish.set()
            await start
            receipt = {"name": "example-codespace", "owner": str(tmp_db.db_path.parent)}
            assert _venue(session.target)[_REQUEST_OVERRIDES_KEY]["codespace_claim"] == receipt
            await manager.end_session(session.session_id, force=True)
            releases.assert_called_once_with(*receipt.values())
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await start
            for session_id in list(manager._codespace_lock_sessions):
                manager._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("phase", ["claim", "relay"])
    async def test_cancelled_start_persists_failed_after_original_provider_settles(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, phase: str,
    ) -> None:
        import threading

        entered, finish = threading.Event(), threading.Event()
        releases = Mock(return_value=True)
        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", releases)
        manager = SessionManager(tmp_db)

        def wait(result: tuple[str, str | None]) -> tuple[str, str | None]:
            entered.set()
            assert finish.wait(5)
            return result

        start = asyncio.create_task(self._start(
            tmp_db, monkeypatch, manager=manager,
            claim_result=(lambda *a: wait(("ok", ""))) if phase == "claim" else ("ok", ""),
            relay_result=(lambda *a: wait(("", None))) if phase == "relay" else None,
            caller_worktree=str(tmp_db.db_path.parent),
        ))
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            session = next(iter(manager._sessions.values()))
            start.cancel()
            await asyncio.sleep(0)
            start.cancel()
            await asyncio.sleep(0)
            assert not start.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await start
            assert session.status == SessionStatus.FAILED
            assert _db_row(tmp_db, session.session_id)["status"] == SessionStatus.FAILED.value
            assert not manager._codespace_lock_sessions
            releases.assert_called_once()
            replacement = await manager.start_session(
                self._cs_target(str(tmp_db.db_path.parent)), agent_name="codespace:example",
            )
            assert replacement.status == SessionStatus.IDLE
            await manager.end_session(replacement.session_id, force=True)
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await start
            for session_id in list(manager._codespace_lock_sessions):
                manager._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_fails", [False, True])
    async def test_cancelled_resume_retains_stopped_conversation_and_claim(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, provider_fails: bool,
    ) -> None:
        import threading

        manager, session, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        await manager.stop_session(session.session_id, force=True)
        native_id = session.acp_session_id
        monkeypatch.setattr(manager, "_try_reattach_live_host", AsyncMock(return_value=False))
        monkeypatch.setattr(manager, "_refresh_provider_target", AsyncMock())
        entered, finish = threading.Event(), threading.Event()
        calls: list[tuple[Any, ...]] = []

        def relay(*args: Any) -> tuple[str, None]:
            calls.append(args)
            entered.set()
            assert finish.wait(5)
            if provider_fails and len(calls) == 1:
                raise RuntimeError("synthetic relay refusal after cancellation")
            return "", None

        monkeypatch.setattr("agent_bridge.session_manager._resolve_relay_launch_env", relay)
        resume = asyncio.create_task(cast(
            "Coroutine[Any, Any, Any]", manager.resume_session(session.session_id, drain=False),
        ))
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            resume.cancel()
            await asyncio.sleep(0)
            resume.cancel()
            await asyncio.sleep(0)
            assert not resume.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await resume
            assert len(calls) == 1
            if provider_fails:
                assert isinstance(cancelled.value.__cause__, RuntimeError)
                assert "synthetic relay refusal" in str(cancelled.value.__cause__)
            assert session.status == SessionStatus.STOPPED
            assert _db_row(tmp_db, session.session_id)["status"] == SessionStatus.STOPPED.value
            assert session.acp_session_id == native_id
            assert session.session_id in manager._codespace_lock_sessions
            monkeypatch.setattr("agent_bridge.session_manager._resolve_relay_launch_env", lambda *a: ("", None))
            await manager.resume_session(session.session_id, drain=False)
            assert cast(SessionStatus, session.status) == SessionStatus.IDLE
            assert session.acp_session_id == native_id
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await resume
            manager._release_codespace_lock(session.session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("authority", ["dead", "missing"])
    async def test_authority_recovery_preserves_pending_and_failed_release(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, authority: str,
    ) -> None:
        import threading
        from agent_bridge.session_host.spawner import RemoteHostDeadError
        from agent_bridge.session_manager import RemoteHostRecoveryPendingError

        manager, session, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        recover = (
            AsyncMock(side_effect=RemoteHostDeadError("synthetic host is dead"))
            if authority == "dead" else AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            "agent_bridge.session_host.codespace_transport.build_codespace_spawner",
            lambda *a, **k: SimpleNamespace(recover_record=recover),
        )
        entered, finish = threading.Event(), threading.Event()

        def release(*identity: Any) -> bool:
            entered.set()
            assert finish.wait(5)
            return False

        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        end = asyncio.create_task(manager.end_session(session.session_id, force=True))
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            await manager._recover_remote_host_records(allow_wake=True)
            assert not end.done()
            assert session.session_id in manager._codespace_lock_sessions
            finish.set()
            with pytest.raises(RemoteHostRecoveryPendingError):
                await end
            await manager._recover_remote_host_records(allow_wake=True)
            assert session.session_id in manager._codespace_lock_sessions
            assert tmp_db.get_session(session.session_id) is not None
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await end
            manager._release_codespace_lock(session.session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("phase", ["claim", "relay"])
    async def test_stop_during_admission_waits_before_acknowledging_dormancy(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, phase: str,
    ) -> None:
        import threading

        entered, finish = threading.Event(), threading.Event()
        manager = SessionManager(tmp_db)

        def wait_for_stop(result: tuple[str, str | None]) -> tuple[str, str | None]:
            entered.set()
            assert finish.wait(5)
            return result

        start = asyncio.create_task(self._start(
            tmp_db, monkeypatch, manager=manager,
            claim_result=(lambda *a: wait_for_stop(("ok", ""))) if phase == "claim" else ("ok", ""),
            relay_result=(lambda *a: wait_for_stop(("", None))) if phase == "relay" else None,
            caller_worktree=str(tmp_db.db_path.parent),
        ))
        stop = None
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            session = next(iter(manager._sessions.values()))
            stop = asyncio.create_task(manager.stop_session(session.session_id, force=True))
            await asyncio.sleep(0.02)
            assert not stop.done()
            assert session.status == SessionStatus.STARTING
            assert _db_row(tmp_db, session.session_id)["status"] == SessionStatus.STARTING.value
            finish.set()
            await asyncio.wait_for(asyncio.gather(start, stop), 5)
            assert cast(SessionStatus, session.status) == SessionStatus.STOPPED
            assert session.client is None
            assert _db_row(tmp_db, session.session_id)["status"] == SessionStatus.STOPPED.value
            assert session.session_id in manager._codespace_lock_sessions
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await start
            if stop is not None:
                with contextlib.suppress(BaseException):
                    await stop
            for session_id in list(manager._codespace_lock_sessions):
                manager._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    async def test_end_during_claim_waits_for_original_start_and_receipt(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import threading

        entered, finish = threading.Event(), threading.Event()
        releases = Mock(return_value=True)
        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", releases)
        manager = SessionManager(tmp_db)

        def claim(name: str, owner: str) -> tuple[str, str]:
            entered.set()
            assert finish.wait(5)
            return "ok", ""

        start = asyncio.create_task(self._start(
            tmp_db, monkeypatch, manager=manager, claim_result=claim,
            caller_worktree=str(tmp_db.db_path.parent),
        ))
        end = None
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            session = next(iter(manager._sessions.values()))
            end = asyncio.create_task(manager.end_session(session.session_id, force=True))
            await asyncio.sleep(0.02)
            assert not end.done()
            assert tmp_db.get_session(session.session_id) is not None
            assert session.session_id in manager._codespace_lock_sessions
            finish.set()
            await start
            await end
            releases.assert_called_once()
            assert not manager._sessions and not manager._codespace_lock_sessions
            assert tmp_db.get_session(session.session_id) is None
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await start
            if end is not None:
                with contextlib.suppress(BaseException):
                    await end

    @pytest.mark.asyncio
    async def test_concurrent_end_requests_release_claim_once(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import threading

        manager, session, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""),
            caller_worktree=str(tmp_db.db_path.parent),
        )
        entered, finish = threading.Event(), threading.Event()
        calls: list[tuple[Any, ...]] = []

        def release(*identity: Any) -> bool:
            calls.append(identity)
            entered.set()
            assert finish.wait(5)
            return True

        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        first = asyncio.create_task(manager.end_session(session.session_id, force=True))
        second = None
        try:
            async with cast(Any, asyncio).timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            second = asyncio.create_task(manager.end_session(session.session_id, force=True))
            await asyncio.sleep(0.02)
            assert len(calls) == 1
            finish.set()
            await asyncio.gather(first, second)
            assert len(calls) == 1
            assert not manager._codespace_lock_sessions
            assert tmp_db.get_session(session.session_id) is None
        finally:
            finish.set()
            with contextlib.suppress(BaseException):
                await first
            if second is not None:
                with contextlib.suppress(BaseException):
                    await second

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restart", [False, True])
    @pytest.mark.parametrize("admission", ["ok", "skipped"])
    async def test_owner_only_claim_teardown_uses_durable_acquired_identity(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, restart: bool, admission: str,
    ) -> None:
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

        released: list[tuple[str, str]] = []
        def _release(name: str, owner: str) -> bool:
            released.append((name, owner))
            return True

        monkeypatch.setattr(
            "agent_bridge.session_manager._release_codespace_claim",
            _release,
        )
        manager, session, calls = await self._start(
            tmp_db, monkeypatch, claim_result=(admission, ""),
            caller_worktree=None, caller_id=None, caller_owner_ref="machine/project/worktree",
        )
        cast(Any, session.client).shutdown = AsyncMock()
        managers = [manager]
        expected = ("example-codespace", str(tmp_db.db_path.parent))
        try:
            assert session.status == SessionStatus.IDLE
            assert calls == [(*expected, "machine/project/worktree")]
            assert session.target.caller_worktree is None
            assert session.target.caller_owner_ref == "machine/project/worktree"
            origin = _venue(session.target)[_REQUEST_OVERRIDES_KEY]["controller_worktree_origin"]
            assert origin == "affinity"
            persisted = SpawnTarget.from_json(_db_row(tmp_db, session.session_id)["target_json"])
            assert persisted.caller_worktree is None
            assert persisted.caller_owner_ref == "machine/project/worktree"
            identity = {"name": expected[0], "owner": expected[1]} if admission == "ok" else None
            assert _venue(persisted)[_REQUEST_OVERRIDES_KEY]["codespace_claim"] == identity
            if restart:
                # Simulate daemon exit releasing its OS lock, not its durable lease.
                manager._release_codespace_lock(session.session_id)
                manager = SessionManager(tmp_db)
                managers.append(manager)
                session = cast(Session, manager.get_session(session.session_id))
                assert session.target.caller_worktree is None
                assert _venue(session.target)[_REQUEST_OVERRIDES_KEY][
                    "controller_worktree_origin"
                ] == origin
                manager.set_resolver(SimpleNamespace(
                    resolve_async=AsyncMock(return_value=self._cs_target()),
                ))
                await manager._refresh_provider_target(session)
                assert _venue(session.target)[_REQUEST_OVERRIDES_KEY][
                    "codespace_claim"
                ] == identity
                assert session.target.caller_worktree is None
            await manager.end_session(session.session_id, force=True)
            assert released == ([expected] if admission == "ok" else [])
        finally:
            for current in managers:
                for session_id in list(current._codespace_lock_sessions):
                    current._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restart", [False, True])
    async def test_confirmed_failed_owner_only_rollback_cannot_release_next_sessions_claim(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, restart: bool,
    ) -> None:
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY

        active: dict[str, tuple[str, str]] = {}
        releases: list[tuple[str, str, str]] = []
        generation = "failed-A"

        def acquire(name: str, owner: str) -> tuple[str, str]:
            active[name] = (generation, owner)
            return "ok", ""

        def release(name: str, owner: str) -> bool:
            current = active.get(name)
            if current and current[1] == owner:
                releases.append((current[0], name, owner))
                active.pop(name)
            return True

        monkeypatch.setattr("agent_bridge.session_manager._release_codespace_claim", release)
        owner_ref = "machine/project/worktree"
        manager, failed, _calls = await self._start(
            tmp_db, monkeypatch, claim_result=acquire, caller_worktree=None,
            caller_owner_ref=owner_ref,
            acp_command='cd "${WORKSPACE:=/unsupported}" && copilot --acp',
        )
        managers = [manager]
        next_session = None
        owner = str(tmp_db.db_path.parent)
        try:
            assert failed.status == SessionStatus.FAILED
            assert not active
            assert releases == [("failed-A", "example-codespace", owner)]
            generation = "successful-B"
            next_session = await manager.start_session(
                self._cs_target(None, owner_ref), agent_name="codespace:example",
            )
            assert next_session.status == SessionStatus.IDLE
            cast(Any, next_session.client).shutdown = AsyncMock()
            assert active == {"example-codespace": ("successful-B", owner)}
            if restart:
                manager._release_codespace_lock(next_session.session_id)
                manager = SessionManager(tmp_db)
                managers.append(manager)
            persisted = SpawnTarget.from_json(_db_row(tmp_db, failed.session_id)["target_json"])
            await manager.end_session(failed.session_id, force=True)
            assert active == {"example-codespace": ("successful-B", owner)}, "failed A released B's new claim"
            assert _venue(persisted)[_REQUEST_OVERRIDES_KEY]["codespace_claim"] is None
            assert persisted.caller_worktree is None
            await manager.end_session(next_session.session_id, force=True)
            assert not active
            assert releases[-1] == ("successful-B", "example-codespace", owner)
        finally:
            for current in managers:
                for session_id in list(current._codespace_lock_sessions):
                    current._release_codespace_lock(session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("restart", [False, True])
    async def test_unadmitted_start_cannot_release_incumbent_same_owner_claim(
        self, tmp_db: Database, monkeypatch: pytest.MonkeyPatch, restart: bool,
    ) -> None:
        released: list[tuple[str, str]] = []
        def _release(name: str, owner: str) -> bool:
            released.append((name, owner))
            return True

        monkeypatch.setattr(
            "agent_bridge.session_manager._release_codespace_claim",
            _release,
        )
        owner = str(tmp_db.db_path.parent)
        manager, incumbent, calls = await self._start(
            tmp_db, monkeypatch, claim_result=("ok", ""), caller_worktree=owner,
        )
        cast(Any, incumbent.client).shutdown = AsyncMock()
        managers = [manager]
        try:
            refused = await manager.start_session(
                self._cs_target(owner), agent_name="codespace:example-alias",
            )
            assert incumbent.status == SessionStatus.IDLE
            assert refused.status == SessionStatus.FAILED
            assert len(calls) == 1
            if restart:
                manager._release_codespace_lock(incumbent.session_id)
                manager = SessionManager(tmp_db)
                managers.append(manager)
            await manager.end_session(refused.session_id, force=True)
            assert released == [], "unadmitted start released the incumbent's claim"
            await manager.end_session(incumbent.session_id, force=True)
            assert released == [("example-codespace", owner)]
        finally:
            for current in managers:
                for session_id in list(current._codespace_lock_sessions):
                    current._release_codespace_lock(session_id)


class TestClaimCodespaceHelper:
    """``_claim_codespace`` shells ``agent-codespaces claim`` and maps its exit
    code: 75 -> conflict (bounce), 0/other -> proceed (degrade-safe)."""

    def test_conflict_on_busy_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-codespaces")
        monkeypatch.setattr(
            sm, "run_captured",
            lambda *a, **k: SimpleNamespace(returncode=75, stdout="", stderr="[BUSY] x"),
        )
        status, detail = sm._claim_codespace("cs", "/wt/a")
        assert status == "conflict"
        assert "BUSY" in detail

    def test_success_on_zero_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-codespaces")
        monkeypatch.setattr(
            sm, "run_captured",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="[OK]", stderr=""),
        )
        assert sm._claim_codespace("cs", "/wt/a") == ("ok", "")

    def test_other_nonzero_is_degrade_safe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-codespaces")
        monkeypatch.setattr(
            sm, "run_captured",
            lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="boom"),
        )
        assert sm._claim_codespace("cs", "/wt/a") == ("ok", "")

    def test_coordination_rejection_is_blocking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-codespaces")
        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
            seen["command"] = command
            return SimpleNamespace(
                returncode=78,
                stdout="",
                stderr="[BLOCKED] knowledge_binding_required",
            )

        monkeypatch.setattr(sm, "run_captured", run)
        result = sm._claim_codespace(
            "cs",
            "/wt/a",
            holder_ref="machine/project/worktree",
        )
        assert result[0] == "coordination-rejected"
        assert seen["command"][-2:] == [
            "--holder-ref",
            "machine/project/worktree",
        ]

    def test_no_owner_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        called = {"ran": False}

        def _run(*a: Any, **k: Any) -> SimpleNamespace:
            called["ran"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(sm, "run_captured", _run)
        assert sm._claim_codespace("cs", "") == ("skipped", "")
        assert called["ran"] is False

    def test_missing_binstub_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: None)
        assert sm._claim_codespace("cs", "/wt/a") == ("skipped", "")

    def test_disabled_env_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.setenv("AGENT_CODESPACES_DISABLE_CLAIM", "1")
        called = {"ran": False}

        def _run(*a: Any, **k: Any) -> SimpleNamespace:
            called["ran"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(sm, "run_captured", _run)
        assert sm._claim_codespace("cs", "/wt/a") == ("skipped", "")
        assert called["ran"] is False

    def test_disabled_env_with_holder_ref_still_preflights(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.setenv("AGENT_CODESPACES_DISABLE_CLAIM", "1")
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-codespaces")
        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
            seen["command"] = command
            return SimpleNamespace(
                returncode=78,
                stdout="",
                stderr="[BLOCKED] knowledge_binding_required",
            )

        monkeypatch.setattr(sm, "run_captured", run)
        status, detail = sm._claim_codespace(
            "cs",
            "/wt/a",
            holder_ref="machine/project/worktree",
        )
        assert status == "coordination-rejected"
        assert "knowledge_binding_required" in detail
        assert "--holder-ref" in seen["command"]


class TestReleaseCodespaceClaimHelper:
    def test_missing_binstub_is_not_confirmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CODESPACES_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: None)

        assert sm._release_codespace_claim("cs", "/wt/a") is False

    def test_disabled_new_admission_cannot_skip_an_acquired_claim_release(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.setenv("AGENT_CODESPACES_DISABLE_CLAIM", "1")
        monkeypatch.setattr(sm, "_codespace_provider_command", lambda: ["/provider/present"])
        run = Mock(return_value=SimpleNamespace(returncode=0))
        monkeypatch.setattr(sm, "run_captured", run)

        assert sm._release_codespace_claim("cs", "/wt/a") is True
        assert run.call_args.args[0] == [
            "/provider/present", "release-claim", "cs", "--owner", "/wt/a",
        ]
        assert run.call_args.kwargs["timeout"] == 30
        assert "AGENT_CODESPACES_DISABLE_CLAIM" not in run.call_args.kwargs["env"]


class TestCodespaceClaimKey:
    """``_codespace_claim_key`` resolves (name, owner) from a target for the
    end-session release, deterministically from persisted state."""

    def test_structured_codespace_dict(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(
            type="command", cwd="/workspaces/x", caller_worktree="/wt/a",
            codespace={"name": "cs-1", "repo": "o/r", "acp_command": "c"},
        )
        assert sm._codespace_claim_key(t) == ("cs-1", "/wt/a")

    def test_no_owner_returns_none(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(
            type="command", cwd="/workspaces/x",
            codespace={"name": "cs-1", "repo": "o/r", "acp_command": "c"},
        )
        assert sm._codespace_claim_key(t) is None

    def test_non_codespace_returns_none(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(type="local", cwd="/tmp", caller_worktree="/wt/a")
        assert sm._codespace_claim_key(t) is None

    def test_recorded_identity_is_exact_and_does_not_reinterpret_affinity(self) -> None:
        from agent_bridge import session_manager as sm

        target = SpawnTarget(
            type="command", caller_worktree="/different/controller",
            codespace={"name": "refreshed-name"},
            venue={REQUEST_OVERRIDES_KEY: {
                "controller_worktree_origin": "affinity",
                "codespace_claim": {"name": "actually-claimed", "owner": "opaque-affinity"},
            }},
        )
        restored = SpawnTarget.from_json(target.to_json())
        assert sm._codespace_claim_key(restored) == ("actually-claimed", "opaque-affinity")
        assert restored.caller_worktree == "/different/controller"
        assert _venue(restored)[REQUEST_OVERRIDES_KEY]["controller_worktree_origin"] == "affinity"

    def test_non_codespace_metadata_does_not_create_claim_authority(self) -> None:
        from agent_bridge import session_manager as sm

        target = SpawnTarget(type="local", venue={REQUEST_OVERRIDES_KEY: {
            "codespace_claim": {"name": "not-this-target", "owner": "/wt/other"},
        }})
        assert sm._codespace_claim_key(target) is None

    @pytest.mark.parametrize("identity", [None, {}, {"name": "claimed"}, {"name": "", "owner": "/wt/a"}])
    def test_known_skipped_or_invalid_identity_does_not_fall_back(
        self, identity: dict[str, Any] | None,
    ) -> None:
        from agent_bridge import session_manager as sm

        target = SpawnTarget(
            type="command", caller_worktree="/wt/a", codespace={"name": "unclaimed"},
            venue={REQUEST_OVERRIDES_KEY: {"codespace_claim": identity}},
        )
        assert sm._codespace_claim_key(SpawnTarget.from_json(target.to_json())) is None


class TestClaimContainerHelper:
    """``_claim_container`` shells ``agent-containers borrow`` and maps its
    exit code the same way ``_claim_codespace`` does: 75 -> conflict
    (bounce), 0/other -> proceed (degrade-safe). No coordination-rejected
    leg exists here (containers have no cross-machine coordination)."""

    def test_conflict_on_busy_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-containers")
        monkeypatch.setattr(
            sm, "run_captured",
            lambda *a, **k: SimpleNamespace(returncode=75, stdout="", stderr="[BUSY] x"),
        )
        status, detail = sm._claim_container("box", "/wt/a")
        assert status == "conflict"
        assert "BUSY" in detail

    def test_success_on_zero_exit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-containers")
        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
            seen["command"] = command
            return SimpleNamespace(returncode=0, stdout="box", stderr="")

        monkeypatch.setattr(sm, "run_captured", run)
        assert sm._claim_container("box", "/wt/a") == ("ok", "")
        assert seen["command"] == [
            "/usr/bin/agent-containers", "borrow", "/wt/a",
            "--container", "box",
        ]

    def test_other_nonzero_is_degrade_safe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-containers")
        monkeypatch.setattr(
            sm, "run_captured",
            lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="boom"),
        )
        assert sm._claim_container("box", "/wt/a") == ("ok", "")

    def test_no_owner_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        called = {"ran": False}

        def _run(*a: Any, **k: Any) -> SimpleNamespace:
            called["ran"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(sm, "run_captured", _run)
        assert sm._claim_container("box", "") == ("ok", "")
        assert called["ran"] is False

    def test_missing_binstub_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: None)
        assert sm._claim_container("box", "/wt/a") == ("ok", "")

    def test_disabled_env_is_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.setenv("AGENT_CONTAINERS_DISABLE_CLAIM", "1")
        called = {"ran": False}

        def _run(*a: Any, **k: Any) -> SimpleNamespace:
            called["ran"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(sm, "run_captured", _run)
        assert sm._claim_container("box", "/wt/a") == ("ok", "")
        assert called["ran"] is False


class TestReleaseContainerClaimHelper:
    def test_missing_binstub_is_not_confirmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: None)
        assert sm._release_container_claim("box", "/wt/a") is False

    def test_disabled_claim_needs_no_release(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.setenv("AGENT_CONTAINERS_DISABLE_CLAIM", "1")
        assert sm._release_container_claim("box", "/wt/a") is True

    def test_success_shells_release(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge import session_manager as sm

        monkeypatch.delenv("AGENT_CONTAINERS_DISABLE_CLAIM", raising=False)
        monkeypatch.setattr(cast(Any, sm).shutil, "which", lambda _: "/usr/bin/agent-containers")
        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
            seen["command"] = command
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(cast(Any, sm).subprocess, "run", run)
        assert sm._release_container_claim("box", "/wt/a") is True
        assert seen["command"] == ["/usr/bin/agent-containers", "release", "box"]


class TestContainerClaimKey:
    """``_container_claim_key`` resolves (name, owner) from a target for the
    end-session release -- the container counterpart to
    ``_codespace_claim_key``."""

    def test_structured_container_dict(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(
            type="command", cwd="/workspaces/x", caller_worktree="/wt/a",
            container={"name": "box-1"},
        )
        assert sm._container_claim_key(t) == ("box-1", "/wt/a")

    def test_no_owner_returns_none(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(
            type="command", cwd="/workspaces/x", container={"name": "box-1"},
        )
        assert sm._container_claim_key(t) is None

    def test_non_container_returns_none(self) -> None:
        from agent_bridge import session_manager as sm

        t = SpawnTarget(type="local", cwd="/tmp", caller_worktree="/wt/a")
        assert sm._container_claim_key(t) is None



class TestContainerRemoteChildArgv:
    """Tests for _container_remote_child_argv's copilot_args forwarding
    (the trusted/SSH container route's own charter-overlay support --
    separate from the restricted/docker-exec route's own, in
    agent_containers.resolver._append_copilot_args)."""

    def test_no_copilot_args_is_unchanged(self) -> None:
        argv = _container_remote_child_argv(
            {"acp_command": "copilot --acp --stdio"}, {}, [],
        )
        assert argv == ["bash", "-lc", "copilot --acp --stdio"]

    def test_copilot_args_are_quoted_and_appended(self) -> None:
        argv = _container_remote_child_argv(
            {"acp_command": "copilot --acp --stdio"},
            {},
            [],
            copilot_args=["--agent", "some charter"],
        )
        assert argv == [
            "bash", "-lc",
            "copilot --acp --stdio --agent 'some charter'",
        ]

    def test_copilot_args_apply_after_remote_env_sourcing(self) -> None:
        argv = _container_remote_child_argv(
            {"acp_command": "copilot --acp --stdio"},
            {"remote_env": "/tmp/env.sh"},
            [],
            copilot_args=["--agent", "some-charter"],
        )
        assert argv[-1].endswith("copilot --acp --stdio --agent some-charter")
        assert argv[-1].startswith(". /tmp/env.sh; rm -f /tmp/env.sh;")
