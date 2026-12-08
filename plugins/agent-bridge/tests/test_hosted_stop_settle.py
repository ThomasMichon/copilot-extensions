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
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_host.client import SessionHostClient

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


# -- a turn adopted across a bridge restart ----------------------------------
#
# After a restart ``_reattach_one`` adopts the live Host with no local prompt
# task, so the turn the Host still runs is invisible to the local task state.
# An explicit stop cancels it and confirms its settle from the Host itself;
# unconfirmed, the Host stays non-reapable (custody retained).

_HOST_PID, _CHILD_PID = 999_970, 999_971


class _Host(SessionHostClient):
    """A reattached Host whose protocol-observed turn state the test scripts."""

    def __init__(self, order: list[str], *, turn: bool | None, settles: bool = True) -> None:
        super().__init__(MagicMock(), MagicMock())
        self.order, self.turn, self.settles = order, turn, settles

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        if self.turn is None:
            return {"state": "unsupported", "reason": "no-inspection-response"}
        return {"state": "responsive", "snapshot": {"turn_in_flight": self.turn}}

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Any:
        return SimpleNamespace(max_seq=0, child_pid=_CHILD_PID, preference_receipt=None)

    async def send_status(self, reapable: bool) -> None:
        self.order.append(f"status:{reapable}")

    async def detach(self, reapable: bool) -> None:
        self.order.append(f"detach:{reapable}")

    async def close(self) -> None:
        return None

    def cancelled(self) -> None:
        self.order.append("cancel")
        if self.settles and self.turn:
            self.turn = False


async def _adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, turn: bool | None,
    settles: bool = True, ttl: float = 0.0,
) -> tuple[SessionManager, Session, Any, _Host]:
    """A command session a restarted bridge reattached while its Host runs a turn."""
    from agent_bridge.session_host.host_index import HostRecord

    monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
    mgr = SessionManager(
        Database(tmp_path / "s.db"), session_host_state_dir=str(tmp_path / "hosts"),
        idle_reap_ttl_seconds=ttl,
    )
    target = SpawnTarget(type="command", spawn_command=["provider", "--stdio"])
    session = Session("s1", "s1", target)
    session.status, session.acp_session_id, session.turn_count = SessionStatus.STOPPED, "native-1", 1
    mgr._sessions["s1"] = session
    mgr._db.create_session(
        session_id="s1", name="s1", agent_name=None, caller_id=None, target_dir=None,
        target_type="command", status="stopped", now=1, target_json=target.to_json(),
    )
    mgr._db.update_session_acp_id("s1", "native-1")
    rec = HostRecord(
        session_id="s1", port=49_998, host_pid=_HOST_PID, child_pid=_CHILD_PID,
        host_version="test", state_file="host.json", created_at=time.time(), nonce="nonce",
        extra={"hosted_transport": "command", "host_process_start": "h", "child_process_start": "c"},
    )
    assert mgr._host_index is not None
    mgr._host_index.register(rec)
    order: list[str] = []
    host = _Host(order, turn=turn, settles=settles)
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_ensure_forward", AsyncMock())
    monkeypatch.setattr(SessionHostClient, "connect", AsyncMock(return_value=host))
    streams = SimpleNamespace(reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock())
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    real = sm.AcpClient

    def adopt(**kwargs: Any) -> Any:
        client: Any = real(**kwargs)
        client.start_streams = AsyncMock()
        return client

    monkeypatch.setattr(sm, "AcpClient", adopt)
    assert await mgr._reattach_one(rec, session, new_status=SessionStatus.IDLE)
    client: Any = session.client
    assert session._prompt_task is None and client.adopted_hosted_turn is True
    client.cancel_prompt = AsyncMock(side_effect=host.cancelled)
    client.shutdown = AsyncMock()
    return mgr, session, client, host


@pytest.fixture
def fast_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_POLL_SECONDS", 0.005)


@pytest.mark.asyncio
async def test_a_restart_adopted_turn_is_cancelled_and_settled_before_the_stop_detaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True)

    await mgr.stop_session("s1")

    assert host.order == ["cancel", "detach:True"] and host.turn is False
    assert client.adopted_hosted_turn is False
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast_settle")
@pytest.mark.parametrize("turn", [True, None], ids=["never settles", "uninspectable Host"])
async def test_an_unconfirmed_adopted_turn_keeps_the_host_non_reapable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: bool | None,
) -> None:
    mgr, session, _client, host = await _adopted(tmp_path, monkeypatch, turn=turn, settles=False)

    await mgr.stop_session("s1")

    # Cancelled, but never reported ended: custody of the live Host is kept.
    assert host.order == ["cancel", "detach:False"]
    assert session.status is SessionStatus.STOPPED
    assert mgr._host_index is not None and mgr._host_index.get("s1") is not None
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_host_reporting_no_turn_is_stopped_without_a_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, _client, host = await _adopted(tmp_path, monkeypatch, turn=False)

    await mgr.stop_session("s1")

    assert host.order == ["detach:True"]
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_redeploy_detach_of_an_adopted_turn_never_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, _session, _client, host = await _adopted(tmp_path, monkeypatch, turn=True)

    await mgr.stop_session("s1", cancel_turn=False, allow_background_recovery=True)

    assert host.order == ["detach:False"] and host.turn is True
    mgr._db.close()


@pytest.mark.asyncio
async def test_an_adopted_turn_is_never_idle_reaped_until_the_host_reports_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True, ttl=1.0)
    session.updated_at = time.time() - 100

    assert await mgr.sweep_idle_sessions() == 0
    await mgr.refresh_host_reapable()
    host.turn = False
    await mgr.refresh_host_reapable()

    assert host.order == ["status:False", "status:True"]
    assert client.adopted_hosted_turn is False and mgr._host_reapable(session)
    assert session.status is SessionStatus.IDLE
    mgr._db.close()


@pytest.mark.asyncio
async def test_interrupt_cancels_an_adopted_turn_and_keeps_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())

    assert await mgr.interrupt_turn("s1") is session

    assert host.order == ["cancel"] and client.adopted_hosted_turn is False
    assert mgr._db.count_pending_prompts("s1") == 0
    assert session.status is SessionStatus.IDLE and session.client is client
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_prompt_waits_behind_an_adopted_turn_and_the_heartbeat_delivers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    ran: list[str] = []

    async def run_prompt(_session: Session, _turn: int, prompt: str, **_kw: Any) -> None:
        ran.append(prompt)

    monkeypatch.setattr(mgr, "_run_prompt", run_prompt)

    queued = await mgr.submit_or_queue_prompt("s1", "follow-up")
    with pytest.raises(ValueError, match="running, not idle"):
        await mgr.submit_prompt("s1", "direct")
    await mgr.refresh_host_reapable()

    assert queued["queued"] is True and ran == [] and session._prompt_task is None
    host.turn = False
    await mgr.refresh_host_reapable()
    assert session._prompt_task is not None
    await session._prompt_task

    assert ran == ["follow-up"] and client.adopted_hosted_turn is False
    assert mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
async def test_resync_refuses_an_adopted_turn_the_host_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())

    with pytest.raises(ValueError, match="running a live turn"):
        await mgr.resync_session("s1")

    assert host.order == [] and session.client is client and client.adopted_hosted_turn is True
    assert mgr._host_index is not None and mgr._host_index.get("s1") is not None
    mgr._db.close()
