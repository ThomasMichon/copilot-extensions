"""Tests for the resume recovery ladder (stop->resume xN) in resume_session (#1468)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.session_manager import _MAX_RESUME_ROUNDS, Session, SessionManager
from agent_bridge.session_status import SessionStatus


def _mock_agent_proc() -> MagicMock:
    proc = MagicMock()
    proc.proc = MagicMock()
    proc.proc.pid = 12345
    proc.proc.returncode = None
    proc.proc.stderr.readline = AsyncMock(return_value=b"")
    return proc


def _events(session: Session, event_type: str) -> list[Any]:
    assert session.event_log is not None
    return [e for e in session.event_log.get_events() if e.event == event_type]


async def _make_stopped_session(
    sm: SessionManager, spawn_target: Any, mock_acp_client: MagicMock,
) -> Session:
    """Create an IDLE session, then mark it STOPPED so it is resumable."""
    mock_acp_client.start = AsyncMock()
    mock_acp_client.load_session = AsyncMock()
    # Session Hosts are always on (dotfiles#1478): a local start now connects via
    # _connect_via_session_host (a survivable host over a loopback socket) which
    # can't stand up in a unit test. Stub it to hand back the mock client + a
    # stable acp id. (resume_session still uses the classic spawn/load_session
    # path the module-level patches cover.)
    async def _fake_host_connect(target: Any, **kwargs: Any) -> tuple[Any, Any]:
        return mock_acp_client, mock_acp_client.acp_session_id
    setattr(sm, "_connect_via_session_host", _fake_host_connect)
    session = await sm.start_session(spawn_target, agent_name="a")
    session.status = SessionStatus.STOPPED
    sm._db.update_session_status(
        session.session_id, SessionStatus.STOPPED.value, 0.0
    )
    # Force the fresh-child path (no live Session Host to reattach to).
    setattr(sm, "_try_reattach_live_host", AsyncMock(return_value=False))
    return session


@pytest.mark.asyncio
async def test_resume_retries_then_succeeds(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """A stalled first launch is re-rolled; the second attempt lands IDLE, and the
    stalled round is recorded as an acp_resume_retry event (with the stderr tail)."""
    with patch("agent_bridge.session_manager.spawn", return_value=_mock_agent_proc()), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        session.mcp_servers = [{"name": "gitea-mcp"}]

        # First launch stalls (TimeoutError), second succeeds.
        mock_acp_client.start = AsyncMock(side_effect=[asyncio.TimeoutError(), None])
        mock_acp_client.load_session = AsyncMock()
        mock_acp_client.stderr_tail = MagicMock(return_value="Resuming...")

        resumed = await sm.resume_session(session.session_id, drain=False)

    assert resumed.status == SessionStatus.IDLE
    retries = _events(session, "acp_resume_retry")
    assert len(retries) == 1
    assert retries[0].data["attempt"] == 1
    assert retries[0].data["will_retry"] is True
    assert retries[0].data["stderr_tail"] == "Resuming..."
    # Regression guard: a resumed session
    # must re-mount its declared MCP servers via load_session, or a
    # task-bound tool (e.g. a reviewer's dedicated Gitea credential) silently
    # vanishes on every resume after the very first spawn.
    assert mock_acp_client.load_session.await_args is not None
    load_kwargs = mock_acp_client.load_session.await_args.kwargs
    assert load_kwargs.get("mcp_servers") == session.mcp_servers


@pytest.mark.asyncio
async def test_resume_exhausts_ladder_then_raises(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """Every round stalls -> after _MAX_RESUME_ROUNDS the resume raises and the
    session is left STOPPED, with one retry marker per round (last: will_retry False)."""
    with patch("agent_bridge.session_manager.spawn", return_value=_mock_agent_proc()), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)

        mock_acp_client.start = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_acp_client.stderr_tail = MagicMock(return_value="")

        with pytest.raises(asyncio.TimeoutError):
            await sm.resume_session(session.session_id, drain=False)

    assert session.status == SessionStatus.STOPPED
    retries = _events(session, "acp_resume_retry")
    assert len(retries) == _MAX_RESUME_ROUNDS
    assert [r.data["attempt"] for r in retries] == list(range(1, _MAX_RESUME_ROUNDS + 1))
    assert retries[-1].data["will_retry"] is False
    # The type is preserved even though ``str(asyncio.TimeoutError())`` is empty.
    assert retries[-1].data["error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_resume_recreates_when_allowed(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """allow_recreate: after the stop->resume ladder is exhausted, a FRESH ACP
    session (new_session) is created in place -- same bridge id, new acp id,
    context dropped -- recorded as acp_resume_recreated (#1468)."""
    with patch("agent_bridge.session_manager.spawn", return_value=_mock_agent_proc()), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        old_acp = session.acp_session_id

        # start() always succeeds; every load_session (resume) stalls; the fresh
        # new_session (recreate) succeeds.
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_acp_client.new_session = AsyncMock(return_value="fresh-acp-999")
        mock_acp_client.stderr_tail = MagicMock(return_value="Resuming...")

        # Stale context-pressure state from the (dropped) old ACP session.
        session.context_used = 999
        session.context_size = 1000
        session._crossed_thresholds = {"warning", "critical"}
        session._handoff_pending = True

        resumed = await sm.resume_session(
            session.session_id, drain=False, allow_recreate=True
        )

    assert resumed.status == SessionStatus.IDLE
    assert resumed.acp_session_id == "fresh-acp-999"
    # Fresh empty session -> context-usage / handoff state is reset so stale
    # "critical"/pending-handoff can't misfire.
    assert resumed.context_used is None
    assert resumed.context_size is None
    assert resumed._crossed_thresholds == set()
    assert resumed._handoff_pending is False
    # The resume ladder still ran (3 stalled rounds) before the recreate.
    assert len(_events(session, "acp_resume_retry")) == _MAX_RESUME_ROUNDS
    recreated = _events(session, "acp_resume_recreated")
    assert len(recreated) == 1
    assert recreated[0].data["old_acp_session_id"] == old_acp
    assert recreated[0].data["new_acp_session_id"] == "fresh-acp-999"
    assert recreated[0].data["context_dropped"] is True
    # A durable recreated lifecycle event is emitted for SSE/telemetry consumers.
    scs = [e for e in _events(session, "session_state_changed") if e.data.get("recreated")]
    assert len(scs) == 1 and scs[0].data["status"] == "idle"


@pytest.mark.asyncio
async def test_resume_recreate_failure_raises(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """If even the fresh new_session recreate fails, the session is left STOPPED
    and the error surfaces (no silent wedged session)."""
    with patch("agent_bridge.session_manager.spawn", return_value=_mock_agent_proc()), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)

        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_acp_client.new_session = AsyncMock(side_effect=RuntimeError("no fresh"))
        mock_acp_client.stderr_tail = MagicMock(return_value="")

        with pytest.raises(RuntimeError):
            await sm.resume_session(
                session.session_id, drain=False, allow_recreate=True
            )

    assert session.status == SessionStatus.STOPPED
    assert len(_events(session, "acp_resume_recreated")) == 0


@pytest.mark.asyncio
async def test_resume_connection_closed_enriches_exit_code_stderr_and_cleans_up(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """A child closing ACP during load_session raises AcpConnectionClosedError
    carrying exit status, stderr tail, and shutdown cleanup."""
    from agent_bridge.acp_diagnostics import AcpConnectionClosedError

    agent_proc = _mock_agent_proc()
    agent_proc.proc.returncode = 2

    with patch("agent_bridge.session_manager.spawn", return_value=agent_proc), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.stderr_tail = MagicMock(return_value="fatal: corrupt legacy session")
        mock_acp_client.shutdown = AsyncMock()

        with pytest.raises(AcpConnectionClosedError) as closed:
            await sm.resume_session(session.session_id, drain=False)

    assert isinstance(closed.value, ConnectionError)
    detail = closed.value.to_detail()
    assert detail["reason"] == "acp_connection_closed"
    assert detail["exit_code"] == 2
    assert detail["stderr_tail"] == "fatal: corrupt legacy session"
    assert detail["attempts"] == _MAX_RESUME_ROUNDS
    assert session.status == SessionStatus.STOPPED
    assert session.client is None
    assert mock_acp_client.shutdown.await_count == _MAX_RESUME_ROUNDS


@pytest.mark.asyncio
async def test_resume_shutdown_failure_propagates_cleanup_pending(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """If classic-child teardown fails, resume raises RemoteSpawnCleanupPendingError
    and retains the cleanup obligation so a second resume settles it before spawning."""
    from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

    agent_proc = _mock_agent_proc()
    spawn_mock = AsyncMock(return_value=agent_proc)
    with patch("agent_bridge.session_manager.spawn", spawn_mock), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.stderr_tail = MagicMock(return_value="child hung")
        mock_acp_client.shutdown = AsyncMock(side_effect=OSError("kill failed"))

        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.resume_session(session.session_id, drain=False)
        assert spawn_mock.await_count == 1
        assert getattr(session, "_pending_teardown", None) is not None

        # A second resume while teardown still fails must refuse without spawning.
        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.resume_session(session.session_id, drain=False)
        assert spawn_mock.await_count == 1

        # Once teardown succeeds, the retained obligation clears and resume proceeds.
        mock_acp_client.shutdown = AsyncMock(return_value=None)
        mock_acp_client.load_session = AsyncMock(return_value=None)
        resumed = await sm.resume_session(session.session_id, drain=False)
        assert resumed.status == SessionStatus.IDLE
        assert getattr(session, "_pending_teardown", None) is None
        assert spawn_mock.await_count == 2


@pytest.mark.asyncio
async def test_resume_cancelled_during_diagnostics_still_runs_client_shutdown(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """Cancelling while awaiting diagnostic capture runs client.shutdown() and
    retains the cleanup obligation if that shutdown fails."""
    from agent_bridge import acp_diagnostics
    from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

    agent_proc = _mock_agent_proc()
    spawn_mock = AsyncMock(return_value=agent_proc)
    with patch("agent_bridge.session_manager.spawn", spawn_mock), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.shutdown = AsyncMock(side_effect=OSError("teardown failed during cancel"))

        async def cancel_in_diagnostics(*_args: Any, **_kwargs: Any) -> Any:
            raise asyncio.CancelledError()

        with patch.object(acp_diagnostics, "capture_closed_connection", side_effect=cancel_in_diagnostics):
            with pytest.raises(asyncio.CancelledError):
                await sm.resume_session(session.session_id, drain=False)

        assert getattr(session, "_pending_teardown", None) is not None
        assert session.status == SessionStatus.STOPPED
        mock_acp_client.shutdown.assert_awaited_once()
        # Next resume refuses to spawn alongside the unsettled child.
        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.resume_session(session.session_id, drain=False)
        assert spawn_mock.await_count == 1


@pytest.mark.asyncio
async def test_resume_cancelled_during_shutdown_retains_pending_teardown_and_recovers(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """Cancellation inside client.shutdown() retains _pending_teardown and marks
    STOPPED so a subsequent resume settles cleanup before spawning."""
    agent_proc = _mock_agent_proc()
    spawn_mock = AsyncMock(return_value=agent_proc)
    with patch("agent_bridge.session_manager.spawn", spawn_mock), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.shutdown = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await sm.resume_session(session.session_id, drain=False)

        assert session.status == SessionStatus.STOPPED
        assert getattr(session, "_pending_teardown", None) is not None
        assert spawn_mock.await_count == 1

        # Next resume settles the retained shutdown before spawning a replacement.
        mock_acp_client.shutdown = AsyncMock(return_value=None)
        mock_acp_client.load_session = AsyncMock(return_value=None)
        resumed = await sm.resume_session(session.session_id, drain=False)
        assert resumed.status == SessionStatus.IDLE
        assert getattr(session, "_pending_teardown", None) is None
        assert mock_acp_client.shutdown.await_count == 1
        assert spawn_mock.await_count == 2


@pytest.mark.asyncio
async def test_still_live_child_retries_termination_via_retained_process_across_attempts(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """If client.shutdown() clears _process while the child remains alive, a
    later resume retries termination directly through the retained proc."""
    from agent_bridge import acp_diagnostics
    from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

    proc = MagicMock(spec=asyncio.subprocess.Process)
    proc.pid = 54321
    proc.returncode = None
    proc.stderr = MagicMock()
    proc.stderr.readline = AsyncMock(return_value=b"")
    agent_proc = MagicMock(proc=proc)

    terminate_calls = 0

    async def fake_terminate(target_proc: Any) -> None:
        nonlocal terminate_calls
        terminate_calls += 1
        if terminate_calls >= 2:
            target_proc.returncode = -9

    async def clear_client_process() -> None:
        mock_acp_client._process = None

    spawn_mock = AsyncMock(return_value=agent_proc)
    with patch("agent_bridge.session_manager.spawn", spawn_mock), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client), \
         patch.object(acp_diagnostics, "_terminate_retained_proc", side_effect=fake_terminate):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client)
        mock_acp_client._process = proc
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.shutdown = AsyncMock(side_effect=clear_client_process)

        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.resume_session(session.session_id, drain=False)
        assert mock_acp_client._process is None
        assert getattr(session, "_pending_teardown", None) is not None
        assert terminate_calls == 1
        assert spawn_mock.await_count == 1

        # Second resume retries termination via the retained proc and succeeds.
        mock_acp_client.load_session = AsyncMock(return_value=None)
        resumed = await sm.resume_session(session.session_id, drain=False)
        assert resumed.status == SessionStatus.IDLE
        assert getattr(session, "_pending_teardown", None) is None
        assert terminate_calls == 2
        assert spawn_mock.await_count == 2


@pytest.mark.asyncio
async def test_failed_resume_pending_teardown_blocks_stop_and_end_until_settled(
    tmp_db: Any, spawn_target: Any, mock_acp_client: MagicMock,
) -> None:
    """After a failed classic resume, stop_session and end_session settle
    _pending_teardown before releasing worktree ownership or deleting the session."""
    import time
    from dataclasses import replace
    from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

    wt_target = replace(spawn_target, worktree_id="wt-pending-teardown")
    agent_proc = _mock_agent_proc()
    with patch("agent_bridge.session_manager.spawn", return_value=agent_proc), \
         patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, wt_target, mock_acp_client)
        assert tmp_db.reserve_worktree_ownership("wt-pending-teardown", session.session_id, now=time.time())
        mock_acp_client.start = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=ConnectionError("Connection closed"))
        mock_acp_client.shutdown = AsyncMock(side_effect=OSError("still alive"))

        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.resume_session(session.session_id, drain=False)

        # Both stop_session and end_session refuse while teardown remains unconfirmed,
        # preserving both the session record and worktree ownership.
        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.stop_session(session.session_id)
        with pytest.raises(RemoteSpawnCleanupPendingError):
            await sm.end_session(session.session_id)
        assert sm.get_session(session.session_id) is not None
        owned = tmp_db.execute_read(
            "SELECT session_id FROM worktree_ownership WHERE worktree_id=?",
            ("wt-pending-teardown",),
        )
        assert len(owned) == 1 and owned[0]["session_id"] == session.session_id

        # Once teardown succeeds, end_session settles cleanly and releases ownership.
        mock_acp_client.shutdown = AsyncMock(return_value=None)
        await sm.end_session(session.session_id)
        assert sm.get_session(session.session_id) is None
        assert not tmp_db.execute_read(
            "SELECT * FROM worktree_ownership WHERE worktree_id=?",
            ("wt-pending-teardown",),
        )
