"""Verify ordinary local ACP resume refreshes ground-layer session registration."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _stopped_session(
    manager: SessionManager,
    db: Database,
    *,
    target_type: str,
    cwd: str,
    worktree_id: str | None,
) -> Session:
    target = SpawnTarget(
        type=target_type,
        cwd=cwd,
        host="remote-host" if target_type == "ssh" else None,
        project="demo-repo",
        worktree_id=worktree_id,
        explicit_cwd=True,
    )
    now = time.time()
    db.create_session(
        "sess-res-1",
        "resumable-worker",
        "demo-repo",
        cwd,
        target_type,
        SessionStatus.STOPPED.value,
        now,
        target_json=target.to_json(),
        acp_session_id="native-uuid-1234",
    )
    session = Session(
        session_id="sess-res-1",
        name="resumable-worker",
        target=target,
        agent_name="demo-repo",
    )
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "native-uuid-1234"
    session.event_log = EventLog(db=db, session_id="sess-res-1")
    session.created_at = now
    session.updated_at = now
    manager._sessions["sess-res-1"] = session
    return session


@pytest.mark.asyncio
async def test_local_acp_resume_calls_worktree_lineage_register_session(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt-1"
    wt_dir.mkdir()
    session = _stopped_session(
        session_manager,
        tmp_db,
        target_type="local",
        cwd=str(wt_dir),
        worktree_id="wt-1",
    )
    calls: list[dict[str, Any]] = []

    def _fake_register(
        worktree_id: str,
        session_id: str,
        *,
        pid: int | None = None,
        pane: str | None = None,
        worktree_dir: str | None = None,
        owner_prefix: tuple[str, ...] | None = None,
        hosted_activation: dict[str, Any] | None = None,
    ) -> bool:
        del pane, owner_prefix, hosted_activation
        calls.append({
            "worktree_id": worktree_id,
            "session_id": session_id,
            "pid": pid,
            "worktree_dir": worktree_dir,
        })
        return True

    monkeypatch.setattr("agent_bridge.worktree_lineage.register_session", _fake_register)
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_target_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(session_manager, "_admit_relaunch", AsyncMock())
    def _attach_local_client(s: Session, **_k: Any) -> bool:
        s.client = mock_acp_client
        return True

    monkeypatch.setattr(
        session_manager,
        "_try_reattach_live_host",
        AsyncMock(side_effect=_attach_local_client),
    )

    resumed = await session_manager.resume_session(session.session_id, drain=False)
    assert resumed is session
    assert calls == [
        {
            "worktree_id": "wt-1",
            "session_id": "native-uuid-1234",
            "pid": session.pid,
            "worktree_dir": str(wt_dir),
        }
    ]


@pytest.mark.asyncio
async def test_ssh_acp_resume_skips_local_worktree_lineage_register_session(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt-ssh"
    wt_dir.mkdir()
    session = _stopped_session(
        session_manager,
        tmp_db,
        target_type="ssh",
        cwd=str(wt_dir),
        worktree_id="wt-ssh",
    )
    calls: list[tuple[str, str]] = []

    def _record_call(wt: str, sid: str, **_k: Any) -> bool:
        calls.append((wt, sid))
        return True

    def _attach_ssh_client(s: Session, **_k: Any) -> bool:
        s.client = mock_acp_client
        return True

    monkeypatch.setattr("agent_bridge.worktree_lineage.register_session", _record_call)
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_target_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(session_manager, "_admit_relaunch", AsyncMock())
    monkeypatch.setattr(
        session_manager,
        "_try_reattach_live_host",
        AsyncMock(side_effect=_attach_ssh_client),
    )

    await session_manager.resume_session(session.session_id, drain=False)
    assert calls == []


@pytest.mark.asyncio
async def test_local_acp_resume_registration_does_not_block_event_loop(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt-nonblocking"
    wt_dir.mkdir()
    session = _stopped_session(
        session_manager,
        tmp_db,
        target_type="local",
        cwd=str(wt_dir),
        worktree_id="wt-nonblocking",
    )
    entered = threading.Event()
    release = threading.Event()
    progressed = False

    def _blocking_register(*_a: Any, **_k: Any) -> bool:
        entered.set()
        assert release.wait(timeout=5.0)
        return True

    def _attach_client(s: Session, **_k: Any) -> bool:
        s.client = mock_acp_client
        return True

    monkeypatch.setattr("agent_bridge.worktree_lineage.register_session", _blocking_register)
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_target_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(session_manager, "_admit_relaunch", AsyncMock())
    monkeypatch.setattr(
        session_manager,
        "_try_reattach_live_host",
        AsyncMock(side_effect=_attach_client),
    )

    async def _concurrent_peer() -> None:
        nonlocal progressed
        while not entered.is_set():
            await asyncio.sleep(0.01)
        progressed = True
        release.set()

    async def _run_resume() -> Session:
        return await session_manager.resume_session(session.session_id, drain=False)

    resume_task: asyncio.Task[Session] = asyncio.create_task(_run_resume())
    peer_task = asyncio.create_task(_concurrent_peer())
    await asyncio.gather(resume_task, peer_task)
    assert progressed is True


@pytest.mark.asyncio
async def test_local_acp_resume_settles_registration_on_cancellation(
    session_manager: SessionManager,
    tmp_db: Database,
    mock_acp_client: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt-cancel"
    wt_dir.mkdir()
    session = _stopped_session(
        session_manager,
        tmp_db,
        target_type="local",
        cwd=str(wt_dir),
        worktree_id="wt-cancel",
    )
    entered = threading.Event()
    finished = threading.Event()

    def _slow_register(*_a: Any, **_k: Any) -> bool:
        entered.set()
        time.sleep(0.08)
        finished.set()
        return True

    def _attach_client(s: Session, **_k: Any) -> bool:
        s.client = mock_acp_client
        return True

    monkeypatch.setattr("agent_bridge.worktree_lineage.register_session", _slow_register)
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_target_hosting", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(session_manager, "_admit_relaunch", AsyncMock())
    monkeypatch.setattr(
        session_manager,
        "_try_reattach_live_host",
        AsyncMock(side_effect=_attach_client),
    )

    async def _run_resume() -> Session:
        return await session_manager.resume_session(session.session_id, drain=False)

    resume_task: asyncio.Task[Session] = asyncio.create_task(_run_resume())
    while not entered.is_set():
        await asyncio.sleep(0.01)
    resume_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resume_task
    assert finished.is_set() is True
