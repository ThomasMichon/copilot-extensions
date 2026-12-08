"""An explicit stop cancels a hosted turn before it detaches (#15752).

A Session Host keeps its child across a DETACH, so a stop that detached first
left the child executing tools after the session read STOPPED. The cancel now
travels through the still-attached relay, the turn settles (bounded), and only
then does the front detach -- reapable when the turn confirmed it ended. A
redeploy, drain or cutover stays detach-only and never cancels.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import agent_bridge.session_lifecycle as lifecycle
import agent_bridge.session_manager as sm
from agent_bridge.db import Database
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_HostedTurn = tuple[SessionManager, Session, MagicMock, list[str], list[str]]


def _hosted_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cancel_on_redeploy: bool = False,
    settles: bool = True,
) -> _HostedTurn:
    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = SessionManager(
        Database(tmp_path / "s.db"),
        session_host_state_dir=str(tmp_path / "hosts"),
        cancel_turns_on_redeploy=cancel_on_redeploy,
        graceful_cancel_settle_seconds=0.1,
    )
    sid = "s1"
    mgr._db.create_session(sid, sid, None, str(tmp_path), "command", "running", 1)
    session = Session(sid, sid, SpawnTarget(type="command", cwd=str(tmp_path)))
    session.status = SessionStatus.RUNNING
    session.acp_session_id = "acp-s1"
    order: list[str] = []
    cancelled = asyncio.Event()
    prompts: list[str] = []

    async def send_prompt(prompt: str) -> dict[str, str]:
        prompts.append(prompt)
        await cancelled.wait()
        order.append("settled")
        return {"response_text": "", "stop_reason": "cancelled"}

    async def cancel_prompt() -> None:
        order.append("cancel")
        if settles:
            cancelled.set()

    async def detach(reapable: bool) -> None:
        order.append(f"detach:{reapable}")

    client = MagicMock()
    client.send_prompt = send_prompt
    client.cancel_prompt = AsyncMock(side_effect=cancel_prompt)
    client.shutdown = AsyncMock()
    client.is_running = True
    client.has_active_background_tasks = False
    client._prompt_in_flight = False
    client.session_host_client.detach = AsyncMock(side_effect=detach)
    client.session_host_client.send_status = AsyncMock()
    session.client = client
    mgr._sessions[sid] = session
    mgr._db.create_turn(sid, 0, "long tool run", time.time())
    session._prompt_task = asyncio.create_task(mgr._run_prompt(session, 0, "long tool run"))
    return mgr, session, client, order, prompts


async def _started(prompts: list[str]) -> None:
    while not prompts:
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_explicit_stop_cancels_and_settles_a_hosted_turn_before_detaching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, order, prompts = _hosted_turn(tmp_path, monkeypatch)
    await _started(prompts)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    session._handoff_pending = True
    monkeypatch.setattr(mgr, "_auto_handoff_eligible", lambda _s: True)

    await mgr.stop_session("s1")

    assert order == ["cancel", "settled", "detach:True"]
    assert session.status is SessionStatus.STOPPED
    # The settled turn neither drained the queue nor handed off.
    assert prompts == ["long tool run"]
    assert mgr._db.count_pending_prompts("s1") == 1
    assert session._handoff_pending is True and not mgr._auto_handoff_tasks
    assert session._stop_settling is False
    client.session_host_client.send_status.assert_not_awaited()
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_prompt_racing_the_settled_stop_is_queued_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, order, prompts = _hosted_turn(tmp_path, monkeypatch)
    await _started(prompts)
    raced: list[Any] = []

    async def detach(reapable: bool) -> None:
        # The turn has settled to IDLE; the stop has not committed yet.
        assert session.status is SessionStatus.IDLE
        try:
            await mgr.submit_prompt("s1", "direct")
        except ValueError as exc:
            raced.append(str(exc))
        raced.append(await mgr.submit_or_queue_prompt("s1", "queued"))
        order.append(f"detach:{reapable}")

    client.session_host_client.detach = AsyncMock(side_effect=detach)

    await mgr.stop_session("s1")

    assert raced[0] == "Session s1 is stopping, not idle"
    assert raced[1]["queued"] is True
    assert prompts == ["long tool run"]
    assert mgr._db.count_pending_prompts("s1") == 1
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_turn_that_does_not_settle_detaches_non_reapable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_SECONDS", 0.05)
    mgr, session, _client, order, prompts = _hosted_turn(tmp_path, monkeypatch, settles=False)
    await _started(prompts)

    await mgr.stop_session("s1")

    assert order == ["cancel", "detach:False"]
    task = session._prompt_task
    assert task is not None and task.cancelled()
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_on_redeploy", [False, True])
async def test_redeploy_detach_stays_first_and_never_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_on_redeploy: bool,
) -> None:
    mgr, session, client, order, prompts = _hosted_turn(
        tmp_path, monkeypatch, cancel_on_redeploy=cancel_on_redeploy,
    )
    await _started(prompts)

    await mgr.stop_session(
        "s1", cancel_turn=mgr.cancel_turns_on_redeploy, allow_background_recovery=True,
    )

    # Preserved for reattach: detach first, non-reapable, no settle wait.
    assert order == (["detach:False", "cancel"] if cancel_on_redeploy else ["detach:False"])
    assert "settled" not in order
    assert session.background_recovery_enabled is True
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_bridge_owned_turn_keeps_cancel_then_teardown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, session, client, order, prompts = _hosted_turn(tmp_path, monkeypatch, settles=False)
    client.session_host_client = None
    await _started(prompts)

    await mgr.stop_session("s1")

    assert order == ["cancel"]
    task = session._prompt_task
    assert task is not None and task.cancelled()
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()
