"""Unit tests for the idle-shutdown active-session counter."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

import pytest

from agent_bridge.app import _count_active_sessions
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@dataclass
class _FakeSession:
    status: object


class _FakeMgr:
    def __init__(self, statuses: list[object]) -> None:
        self._s = [_FakeSession(s) for s in statuses]

    def list_sessions(self) -> list[_FakeSession]:
        return self._s


def _count(statuses: list[object]) -> int:
    return _count_active_sessions(cast(SessionManager, _FakeMgr(statuses)))


def test_counts_only_active_statuses_enum() -> None:
    assert _count([
        SessionStatus.RUNNING,
        SessionStatus.IDLE,
        SessionStatus.CREATED,
        SessionStatus.STARTING,
        SessionStatus.STOPPED,
        SessionStatus.ENDED,
        SessionStatus.FAILED,
        SessionStatus.STOPPING,
    ]) == 4


def test_counts_active_statuses_strings() -> None:
    assert _count(["running", "stopped", "idle", "ended"]) == 2


def test_zero_when_all_terminal() -> None:
    assert _count([SessionStatus.STOPPED, SessionStatus.ENDED]) == 0


def test_empty_is_zero() -> None:
    assert _count([]) == 0


async def _blocked_launch(
    monkeypatch: pytest.MonkeyPatch, blocked_target: str, start: Callable[[], Awaitable[Any]],
) -> tuple[asyncio.Task[Any], asyncio.Event]:
    """Hold a create/resume at ``blocked_target``; return (task, release)."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked(*_a: Any, **_k: Any) -> Any:
        entered.set()
        await release.wait()
        raise RuntimeError("preparation failed")

    monkeypatch.setattr(blocked_target, blocked)
    task: asyncio.Task[Any] = asyncio.ensure_future(start())
    await asyncio.wait_for(entered.wait(), 5)
    return task, release


@pytest.mark.asyncio
async def test_in_flight_create_counts_as_active(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A create spends its preparation (worktree resolve, slow Copilot start)
    # before the session is registered; idle shutdown must not fire meanwhile.
    task, release = await _blocked_launch(
        monkeypatch, "agent_bridge.hosting_policy.require_target_hosting",
        lambda: session_manager.start_session(SpawnTarget(type="local", cwd=".")),
    )
    assert session_manager.list_sessions() == []
    assert _count_active_sessions(session_manager) == 1
    release.set()
    with pytest.raises(RuntimeError, match="preparation failed"):
        await task
    assert _count_active_sessions(session_manager) == 0


@pytest.mark.asyncio
async def test_resume_counts_as_active_during_writer_preparation(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Writer qualification runs before the resume body; idle shutdown must
    # already see the resume as in flight.
    task, release = await _blocked_launch(
        monkeypatch, "agent_bridge.creation_worktree_writer.continue_session",
        lambda: session_manager.resume_session("missing-session"),
    )
    assert _count_active_sessions(session_manager) == 1
    release.set()
    with pytest.raises(RuntimeError, match="preparation failed"):
        await task
    assert _count_active_sessions(session_manager) == 0