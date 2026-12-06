"""Tests for the resume recovery ladder (stop->resume xN) in resume_session (#1468)."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.db import Database
from agent_bridge.session_manager import _MAX_RESUME_ROUNDS, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _events(session: Any, event_type: str) -> list[Any]:
    return [e for e in session.event_log.get_events() if e.event == event_type]


async def _make_stopped_session(
    sm: SessionManager, spawn_target: SpawnTarget, mock_acp_client: MagicMock,
    hosted_acp_open: Any,
) -> Any:
    """Create an IDLE session, then mark it STOPPED so it is resumable."""
    mock_acp_client.start_streams = AsyncMock()
    mock_acp_client.load_session = AsyncMock()
    # A real Session Host can't stand up in a unit test. Every resume round and
    # the recreate relaunch under their own Host, whose connect performs the
    # ACP handshake and loads (or creates) the native session itself; the fake
    # emulates that so the ladder sees each round's stall or success.
    async def _fake_host_connect(target: SpawnTarget, **kwargs: Any) -> tuple[Any, str]:
        if kwargs.get("spawner") is not None or kwargs.get("hosted_launch") is not None:
            await mock_acp_client.start_streams(None, None)
        opened: tuple[Any, str] = await hosted_acp_open(mock_acp_client, kwargs)
        return opened
    cast(Any, sm)._connect_via_session_host = _fake_host_connect
    session = await sm.start_session(spawn_target, agent_name="a")
    session.status = SessionStatus.STOPPED
    sm._db.update_session_status(
        session.session_id, SessionStatus.STOPPED.value, 0.0
    )
    # Force the fresh-Host path (no live Session Host to reattach to).
    cast(Any, sm)._try_reattach_live_host = AsyncMock(return_value=False)
    return session


@pytest.mark.asyncio
async def test_resume_retries_then_succeeds(
    tmp_db: Database, spawn_target: SpawnTarget, mock_acp_client: MagicMock, hosted_acp_open: Any,
) -> None:
    """A stalled first launch is re-rolled; the second attempt lands IDLE, and the
    stalled round is recorded as an acp_resume_retry event."""
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client, hosted_acp_open)
        session.mcp_servers = [{"name": "gitea-mcp"}]

        # First launch stalls (TimeoutError), second succeeds.
        mock_acp_client.start_streams = AsyncMock(side_effect=[asyncio.TimeoutError(), None])
        mock_acp_client.load_session = AsyncMock()
        mock_acp_client.stderr_tail = MagicMock(return_value="Resuming...")

        resumed = await sm.resume_session(session.session_id, drain=False)

    assert resumed.status == SessionStatus.IDLE
    retries = _events(session, "acp_resume_retry")
    assert len(retries) == 1
    assert retries[0].data["attempt"] == 1
    assert retries[0].data["will_retry"] is True
    # A hosted round's child stderr stays with its Session Host, not this
    # frontend, so the marker carries no tail.
    assert retries[0].data["stderr_tail"] == ""
    # Regression guard: a resumed session
    # must re-mount its declared MCP servers via load_session, or a
    # task-bound tool (e.g. a reviewer's dedicated Gitea credential) silently
    # vanishes on every resume after the very first spawn.
    load_kwargs = mock_acp_client.load_session.await_args.kwargs
    assert load_kwargs.get("mcp_servers") == session.mcp_servers


@pytest.mark.asyncio
async def test_resume_exhausts_ladder_then_raises(
    tmp_db: Database, spawn_target: SpawnTarget, mock_acp_client: MagicMock, hosted_acp_open: Any,
) -> None:
    """Every round stalls -> after _MAX_RESUME_ROUNDS the resume raises and the
    session is left STOPPED, with one retry marker per round (last: will_retry False)."""
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client, hosted_acp_open)

        mock_acp_client.start_streams = AsyncMock(side_effect=asyncio.TimeoutError())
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
    tmp_db: Database, spawn_target: SpawnTarget, mock_acp_client: MagicMock, hosted_acp_open: Any,
) -> None:
    """allow_recreate: after the stop->resume ladder is exhausted, a FRESH ACP
    session (new_session) is created in place -- same bridge id, new acp id,
    context dropped -- recorded as acp_resume_recreated (#1468)."""
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client, hosted_acp_open)
        old_acp = session.acp_session_id

        # start() always succeeds; every load_session (resume) stalls; the fresh
        # new_session (recreate) succeeds.
        mock_acp_client.start_streams = AsyncMock()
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
    tmp_db: Database, spawn_target: SpawnTarget, mock_acp_client: MagicMock, hosted_acp_open: Any,
) -> None:
    """If even the fresh new_session recreate fails, the session is left STOPPED
    and the error surfaces (no silent wedged session)."""
    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        session = await _make_stopped_session(sm, spawn_target, mock_acp_client, hosted_acp_open)

        mock_acp_client.start_streams = AsyncMock()
        mock_acp_client.load_session = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_acp_client.new_session = AsyncMock(side_effect=RuntimeError("no fresh"))
        mock_acp_client.stderr_tail = MagicMock(return_value="")

        with pytest.raises(RuntimeError):
            await sm.resume_session(
                session.session_id, drain=False, allow_recreate=True
            )

    assert session.status == SessionStatus.STOPPED
    assert len(_events(session, "acp_resume_recreated")) == 0
