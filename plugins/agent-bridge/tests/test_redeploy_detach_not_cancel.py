"""Redeploy is DETACH-only, not cancel (dotfiles#1661).

A frontend redeploy / cutover / shutdown is a *transport* event, not an explicit
host-agent cancel: in-flight remote turns are left running on their Session Host
(which buffers frames -- "tmux for the agent") and the successor frontend
reattaches and continues the SAME turn. Cancelling the remote task is reserved
for explicit host actions (``interrupt_turn`` / an explicit stop). The legacy
cancel-then-Resume behavior is opt-in via ``cancel_turns_on_redeploy=True``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.db import Database
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _mgr(tmp_path: Path, *, cancel_on_redeploy: bool = False) -> SessionManager:
    return SessionManager(
        Database(tmp_path / "r.db"),
        session_host_state_dir=str(tmp_path / "hosts"),
        cancel_turns_on_redeploy=cancel_on_redeploy,
        graceful_cancel_settle_seconds=0.1,  # keep the opt-in settle wait short
    )


def _running_session(
    mgr: SessionManager, sid: str, *, boundary: str | None = None
) -> Session:
    s = Session(sid, sid, SpawnTarget(type="command", cwd="/tmp/x"))
    s.status = SessionStatus.RUNNING
    s.acp_session_id = "acp-" + sid
    if mgr._db.get_session(sid) is None:
        mgr._db.create_session(sid, sid, None, "/tmp/x", "command", "running", 1)
    client = MagicMock()
    client.cancel_prompt = AsyncMock()
    client.shutdown = AsyncMock()
    client.is_running = True
    client.has_active_background_tasks = False
    s.client = client
    mgr._sessions[sid] = s
    if boundary:
        mgr._host_index.register(HostRecord(
            session_id=sid, port=1, host_pid=999_001, child_pid=999_001,
            boundary=boundary,
        ))
    return s


def _client(session: Session) -> MagicMock:
    return cast("MagicMock", session.client)


def _resume_flag(mgr: SessionManager, sid: str) -> object:
    record = mgr._host_index.get(sid)
    assert record is not None
    return record.resume_on_reattach


async def _never() -> None:
    await asyncio.Event().wait()


# -- graceful_cancel_for_redeploy: detach-only default -----------------------

@pytest.mark.asyncio
async def test_redeploy_default_is_detach_only_no_cancel(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)  # default: cancel_turns_on_redeploy=False
    s = _running_session(mgr, "s1", boundary="codespace")
    res = await mgr.graceful_cancel_for_redeploy()
    _client(s).cancel_prompt.assert_not_awaited()  # remote turn NOT cancelled
    assert res["mode"] == "detach-only"
    assert res["preserved"] == ["s1"]
    assert res["cancelled"] == []
    # No spurious Resume nudge is armed (nothing was cancelled).
    assert _resume_flag(mgr, "s1") is False


@pytest.mark.asyncio
async def test_redeploy_optin_cancels_turns(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path, cancel_on_redeploy=True)
    s = _running_session(mgr, "s1", boundary="codespace")
    res = await mgr.graceful_cancel_for_redeploy()
    _client(s).cancel_prompt.assert_awaited_once()  # legacy: cancels
    assert res["mode"] == "cancel"
    assert res["cancelled"] == ["s1"]
    assert _resume_flag(mgr, "s1") is True


@pytest.mark.asyncio
async def test_released_legacy_drain_cannot_finish_resume_nudge_or_cancel_another_turn(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path, cancel_on_redeploy=True)
    first = _running_session(mgr, "first", boundary="codespace")
    second = _running_session(mgr, "second", boundary="codespace")
    sent, settled = asyncio.Event(), asyncio.Event()

    async def cancel_first(*, force: bool) -> None:
        assert force
        sent.set()
        await settled.wait()

    first_client = _client(first)
    first_client.cancel_prompt = AsyncMock(side_effect=cancel_first)
    task = asyncio.create_task(mgr.drain(timeout=0))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        mgr.set_draining(False, source="fixture-owner-release")
        settled.set()
        assert (await asyncio.wait_for(task, 2))["reason"] == "drain_gate_changed"
        assert _resume_flag(mgr, "first") is False
        assert _resume_flag(mgr, "second") is False
        _client(second).cancel_prompt.assert_not_awaited()
    finally:
        settled.set()
        await asyncio.gather(task, return_exceptions=True)
        mgr.db.close()


@pytest.mark.asyncio
async def test_redeploy_optin_excludes_self(tmp_path: Path) -> None:
    # The session updating its own bridge is never cancelled.
    mgr = _mgr(tmp_path, cancel_on_redeploy=True)
    s = _running_session(mgr, "self", boundary="codespace")
    res = await mgr.graceful_cancel_for_redeploy(exclude_session_id="self")
    _client(s).cancel_prompt.assert_not_awaited()
    assert res["cancelled"] == []


# -- _quiesce_session / stop_session: the cancel_turn gate -------------------

@pytest.mark.asyncio
async def test_quiesce_detach_does_not_cancel_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_bridge.session_manager as sm
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = _mgr(tmp_path)
    monkeypatch.setattr(mgr, "_detach_host", AsyncMock())
    s = _running_session(mgr, "s1")
    s._prompt_task = asyncio.create_task(_never())
    client = _client(s)  # captured: _quiesce nulls session.client

    await mgr._quiesce_session(s, cancel_turn=False)

    client.cancel_prompt.assert_not_awaited()  # remote turn left running
    client.shutdown.assert_awaited()           # frontend client still torn down


@pytest.mark.asyncio
async def test_quiesce_explicit_cancels_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_bridge.session_manager as sm
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = _mgr(tmp_path)
    monkeypatch.setattr(mgr, "_detach_host", AsyncMock())
    s = _running_session(mgr, "s1")
    s._prompt_task = asyncio.create_task(_never())
    client = _client(s)

    await mgr._quiesce_session(s, cancel_turn=True)

    client.cancel_prompt.assert_awaited_once()  # explicit stop cancels


@pytest.mark.asyncio
async def test_stop_session_detach_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_bridge.session_manager as sm
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = _mgr(tmp_path)
    monkeypatch.setattr(mgr, "_detach_host", AsyncMock())
    s = _running_session(mgr, "s1")
    s._prompt_task = asyncio.create_task(_never())
    client = _client(s)

    await mgr.stop_session("s1", cancel_turn=False)

    client.cancel_prompt.assert_not_awaited()
    assert s.status == SessionStatus.STOPPED  # detached + resumable


@pytest.mark.asyncio
async def test_stop_session_explicit_default_cancels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_bridge.session_lifecycle as lifecycle
    import agent_bridge.session_manager as sm
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_SECONDS", 0.01)  # the turn never settles
    mgr = _mgr(tmp_path)
    monkeypatch.setattr(mgr, "_detach_host", AsyncMock())
    s = _running_session(mgr, "s1")
    s._prompt_task = asyncio.create_task(_never())
    client = _client(s)

    await mgr.stop_session("s1")  # default cancel_turn=True

    client.cancel_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_redeploy_optin_cancel_stays_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy opt-in redeploy path (``cancel_turns_on_redeploy=True``)
    passes ``cancel_turn=True`` to ``stop_session`` on shutdown -- but that
    must NOT derive dormancy from ``cancel_turn`` the way an explicit
    operator stop does (review of #3058): a system-initiated redeploy detach
    stays auto-recoverable regardless of the legacy cancel-turn setting, so
    ``app.py``'s shutdown loop passes ``allow_background_recovery=True``
    explicitly. Without it, an opted-in cancel_turns_on_redeploy would wrongly
    disable background recovery for every session on every redeploy."""
    import agent_bridge.session_manager as sm
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = _mgr(tmp_path, cancel_on_redeploy=True)
    monkeypatch.setattr(mgr, "_detach_host", AsyncMock())
    s = _running_session(mgr, "s1")
    s._prompt_task = asyncio.create_task(_never())

    # Mirrors app.py's shutdown call site exactly.
    await mgr.stop_session(
        "s1", cancel_turn=mgr.cancel_turns_on_redeploy, allow_background_recovery=True,
    )

    assert s.status == SessionStatus.STOPPED
    assert s.background_recovery_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [SessionStatus.IDLE, SessionStatus.RUNNING])
@pytest.mark.parametrize("mode", ["explicit", "redeploy", "cancel-redeploy"])
async def test_stop_preserves_host_only_for_recoverable_frontend_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: SessionStatus, mode: str,
) -> None:
    import agent_bridge.session_manager as sm

    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = _mgr(tmp_path, cancel_on_redeploy=mode == "cancel-redeploy")
    mgr._db.create_session("s1", "s1", None, str(tmp_path), "local", status.value, 1)
    session = _running_session(mgr, "s1")
    session.status = status
    client = _client(session)
    client.session_host_client.detach = AsyncMock()
    client.session_host_client.send_status = AsyncMock()
    client.shutdown.side_effect = mgr.refresh_host_reapable
    if mode == "explicit":
        await mgr.stop_session("s1")
    else:
        await mgr.stop_session(
            "s1", cancel_turn=mgr.cancel_turns_on_redeploy, allow_background_recovery=True,
        )

    client.session_host_client.detach.assert_awaited_once_with(
        mode == "explicit" and status is SessionStatus.IDLE,
    )
    client.shutdown.assert_awaited_once()
    client.session_host_client.send_status.assert_not_awaited()
    assert session.status is SessionStatus.STOPPED
    assert session.background_recovery_enabled is (mode != "explicit")
    mgr._db.close()


# -- drain: preserves live-host-backed turns (detach-only) ------------------

@pytest.mark.asyncio
async def test_drain_preserves_host_backed_turns(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)  # detach-only default
    _running_session(mgr, "hosted", boundary="codespace")
    res = await mgr.drain(timeout=0.5, poll=0.05)
    # The host-backed RUNNING turn is preserved (reattach), not waited on:
    assert res["drained"] is True
    assert res["clean"] is True
    assert "hosted" not in res["busy_sessions"]


@pytest.mark.asyncio
async def test_drain_optin_waits_on_running(tmp_path: Path) -> None:
    # Legacy opt-in: nothing is preserved, so a RUNNING turn is waited on and
    # (never settling here) times out -- the pre-#1661 behavior.
    mgr = _mgr(tmp_path, cancel_on_redeploy=True)
    _running_session(mgr, "hosted", boundary="codespace")
    res = await mgr.drain(timeout=0.3, poll=0.05, force=False)
    assert res["clean"] is False
    assert "hosted" in res["busy_sessions"]
