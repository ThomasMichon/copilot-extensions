"""Unit tests for the idle-shutdown active-session counter."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from agent_bridge.app import _count_active_sessions
from agent_bridge.models import SessionStatus


@dataclass
class _FakeSession:
    status: object


class _FakeMgr:
    def __init__(self, statuses):
        self._s = [_FakeSession(s) for s in statuses]

    def list_sessions(self):
        return self._s


def test_counts_only_active_statuses_enum():
    mgr = _FakeMgr([
        SessionStatus.RUNNING,
        SessionStatus.IDLE,
        SessionStatus.CREATED,
        SessionStatus.STARTING,
        SessionStatus.STOPPED,
        SessionStatus.ENDED,
        SessionStatus.FAILED,
        SessionStatus.STOPPING,
    ])
    assert _count_active_sessions(mgr) == 4


def test_counts_active_statuses_strings():
    mgr = _FakeMgr(["running", "stopped", "idle", "ended"])
    assert _count_active_sessions(mgr) == 2


def test_zero_when_all_terminal():
    mgr = _FakeMgr([SessionStatus.STOPPED, SessionStatus.ENDED])
    assert _count_active_sessions(mgr) == 0


def test_empty_is_zero():
    assert _count_active_sessions(_FakeMgr([])) == 0

async def _launch_blocked_in_preparation(session_manager, monkeypatch, start):
    """Hold a create/resume inside preparation; return (task, release)."""
    import asyncio

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(*_a, **_k):
        entered.set()
        await release.wait()
        raise RuntimeError("preparation failed")

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", blocked)
    task = asyncio.create_task(start())
    await asyncio.wait_for(entered.wait(), 5)
    return task, release


@pytest.mark.asyncio
async def test_in_flight_create_counts_as_active(session_manager, monkeypatch):
    # A create spends its preparation (worktree resolve, slow Copilot start)
    # before the session is registered; idle shutdown must not fire meanwhile.
    from agent_bridge.transport import SpawnTarget

    task, release = await _launch_blocked_in_preparation(
        session_manager, monkeypatch,
        lambda: session_manager.start_session(SpawnTarget(type="local", cwd=".")),
    )
    assert session_manager.list_sessions() == []
    assert _count_active_sessions(session_manager) == 1
    release.set()
    with pytest.raises(RuntimeError, match="preparation failed"):
        await task
    assert _count_active_sessions(session_manager) == 0


@pytest.mark.asyncio
async def test_resume_counts_as_active_during_writer_preparation(session_manager, monkeypatch):
    # Writer qualification runs before the resume body; idle shutdown must
    # already see the resume as in flight.
    import asyncio

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(*_a, **_k):
        entered.set()
        await release.wait()
        raise RuntimeError("writer preparation failed")

    monkeypatch.setattr("agent_bridge.creation_worktree_writer.continue_session", blocked)
    task = asyncio.create_task(session_manager.resume_session("missing-session"))
    await asyncio.wait_for(entered.wait(), 5)
    assert _count_active_sessions(session_manager) == 1
    release.set()
    with pytest.raises(RuntimeError, match="writer preparation failed"):
        await task
    assert _count_active_sessions(session_manager) == 0
