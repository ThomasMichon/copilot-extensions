"""An explicit stop cancels a hosted turn before it detaches (#15752).

A Session Host keeps its child across a DETACH, so a stop that detached first
left the child executing tools after the session read STOPPED. The cancel now
travels through the still-attached relay, the turn settles (bounded), and only
then does the front detach -- reapable when the turn confirmed it ended. A
redeploy, drain or cutover stays detach-only and never cancels.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_host.client import SessionHostClient

import agent_bridge.adopted_turn as adopted_turn
import agent_bridge.queued_recovery as queued_recovery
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

    async def cancel_prompt(*, force: bool = False) -> None:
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
        # The turn has settled to IDLE; the stop has not committed yet (STOPPING).
        # Under Rule 1, both direct and queued sends reject STOPPING and require Resume first.
        assert session.status is SessionStatus.IDLE
        try:
            await mgr.submit_prompt("s1", "direct")
        except ValueError as exc:
            raced.append(str(exc))
        try:
            await mgr.submit_or_queue_prompt("s1", "queued")
        except ValueError as exc:
            raced.append(str(exc))
        order.append(f"detach:{reapable}")

    client.session_host_client.detach = AsyncMock(side_effect=detach)

    await mgr.stop_session("s1")

    assert raced[0].startswith("session_stopping:")
    assert raced[1].startswith("session_stopping:")
    assert prompts == ["long tool run"]
    assert mgr._db.count_pending_prompts("s1") == 0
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
async def test_a_bridge_owned_turn_keeps_cancel_then_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    def __init__(
        self, order: list[str], *, turn: bool | None, settles: bool = True, delay: float = 0.0,
    ) -> None:
        super().__init__(MagicMock(), MagicMock())
        self.order, self.turn, self.settles, self.delay = order, turn, settles, delay
        self.inspected = 0
        self.reliable: bool | None = True  # None: an older Host without the flag

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        self.inspected += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.turn is None:
            return {"state": "unsupported", "reason": "no-inspection-response"}
        snapshot: dict[str, Any] = {"turn_in_flight": self.turn}
        if self.reliable is not None:
            snapshot["turn_tracking_reliable"] = self.reliable
        return {"state": "responsive", "snapshot": snapshot}

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Any:
        return SimpleNamespace(max_seq=0, child_pid=_CHILD_PID, preference_receipt=None)

    async def send_status(self, reapable: bool) -> None:
        self.order.append(f"status:{reapable}")

    async def detach(self, reapable: bool) -> None:
        self.order.append(f"detach:{reapable}")

    async def close(self) -> None:
        return None

    def cancelled(self, *, force: bool = False) -> None:
        self.order.append("cancel")
        if self.settles and self.turn:
            self.turn = False


async def _adopted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, turn: bool | None,
    settles: bool = True, ttl: float = 0.0, on_start: Any = None, running: bool = False,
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
    session.status = SessionStatus.STOPPED
    session.acp_session_id, session.turn_count = "native-1", 1
    mgr._sessions["s1"] = session
    mgr._db.create_session(
        session_id="s1", name="s1", agent_name=None, caller_id=None, target_dir=None,
        target_type="command", status="stopped", now=1, target_json=target.to_json(),
    )
    mgr._db.update_session_acp_id("s1", "native-1")
    rec = HostRecord(
        session_id="s1", port=49_998, host_pid=_HOST_PID, child_pid=_CHILD_PID,
        host_version="test", state_file="host.json", created_at=time.time(), nonce="nonce",
        extra={
            "hosted_transport": "command", "host_process_start": "h",
            "child_process_start": "c",
        },
    )
    assert mgr._host_index is not None
    mgr._host_index.register(rec)
    order: list[str] = []
    host = _Host(order, turn=turn, settles=settles)
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_ensure_forward", AsyncMock())
    monkeypatch.setattr(SessionHostClient, "connect", AsyncMock(return_value=host))
    streams = SimpleNamespace(
        reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock(),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    real = sm.AcpClient

    def adopt(**kwargs: Any) -> Any:
        client: Any = real(**kwargs)

        async def start_streams(*_a: Any, **_kw: Any) -> None:
            if on_start is not None:
                await on_start(client)

        client.start_streams = AsyncMock(side_effect=start_streams)
        return client

    monkeypatch.setattr(sm, "AcpClient", adopt)
    assert await mgr._reattach_one(rec, session, new_status=SessionStatus.IDLE)
    client: Any = session.client
    assert session._prompt_task is None and client.adopted_hosted_turn is True
    client.cancel_prompt = AsyncMock(side_effect=host.cancelled)
    client.shutdown = AsyncMock()
    if running:
        # A live relay: a stop of an unattached client reaches the Host first.
        monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    return mgr, session, client, host


@pytest.fixture
def fast_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(lifecycle, "_STOP_SETTLE_POLL_SECONDS", 0.005)


@pytest.mark.asyncio
async def test_a_restart_adopted_turn_is_cancelled_and_settled_before_the_stop_detaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True, running=True)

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
    mgr, session, _client, host = await _adopted(
        tmp_path, monkeypatch, turn=turn, settles=False, running=True,
    )

    await mgr.stop_session("s1")

    # Cancelled, but never reported ended: custody of the live Host is kept.
    assert host.order == ["cancel", "detach:False"]
    assert session.status is SessionStatus.STOPPED
    assert mgr._host_index is not None and mgr._host_index.get("s1") is not None
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_host_reporting_no_turn_still_gets_the_idempotent_stop_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, _client, host = await _adopted(tmp_path, monkeypatch, turn=False, running=True)

    await mgr.stop_session("s1")

    # No local state decides there is nothing to cancel.
    assert host.order == ["cancel", "detach:True"]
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
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True, running=True)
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
@pytest.mark.parametrize("turn", [True, None], ids=["turn in flight", "uninspectable Host"])
async def test_resync_refuses_an_adopted_turn_the_host_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: bool | None,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=turn)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())

    with pytest.raises(ValueError, match="running a live turn"):
        await mgr.resync_session("s1")

    assert host.order == [] and session.client is client and client.adopted_hosted_turn is True
    assert mgr._host_index is not None and mgr._host_index.get("s1") is not None
    mgr._db.close()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1_000.0]
    monkeypatch.setattr(adopted_turn, "_now", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_a_prompt_to_an_unattached_session_queues_behind_the_turn_its_resume_adopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, first, host = await _adopted(tmp_path, monkeypatch, turn=True)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    # A restarted bridge: nothing is attached; Rule 1 requires explicit resume on STOPPED.
    session.client, session.status = None, SessionStatus.STOPPED
    session._stop_requested = True
    ran: list[str] = []

    async def run_prompt(_session: Session, _turn: int, prompt: str, **_kw: Any) -> None:
        ran.append(prompt)

    monkeypatch.setattr(mgr, "_run_prompt", run_prompt)

    with pytest.raises(ValueError, match="session_stopped:"):
        await mgr.submit_or_queue_prompt("s1", "follow-up")
    await mgr.resume_session("s1")
    queued = await mgr.submit_or_queue_prompt("s1", "follow-up")

    # Explicit resume reattached the Host mid-turn: the prompt waits behind it.
    resumed: Any = session.client
    assert resumed is not None and resumed is not first and resumed.adopted_hosted_turn is True
    assert queued["queued"] is True and ran == [] and session._prompt_task is None
    assert mgr._db.count_pending_prompts("s1") == 1 and session._stop_requested is True
    with pytest.raises(ValueError, match="running, not idle"):
        await mgr.submit_prompt("s1", "direct")
    monkeypatch.setattr(type(resumed), "is_running", property(lambda _self: True))
    host.turn = False
    await mgr.refresh_host_reapable()
    assert session._prompt_task is not None
    await session._prompt_task
    assert ran == ["follow-up"] and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_direct_prompt_to_an_unattached_session_refuses_the_turn_its_resume_adopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, _first, _host = await _adopted(tmp_path, monkeypatch, turn=True)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    session.client, session.status = None, SessionStatus.STOPPED
    monkeypatch.setattr(mgr, "_run_prompt", AsyncMock())

    with pytest.raises(ValueError, match="session_stopped:"):
        await mgr.submit_prompt("s1", "direct")
    await mgr.resume_session("s1")
    with pytest.raises(ValueError, match="running, not idle"):
        await mgr.submit_prompt("s1", "direct")

    assert session.client is not None and session._prompt_task is None
    mgr._db.close()


@pytest.mark.asyncio
async def test_an_uninspectable_adopted_host_holds_queued_prompts_and_backs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: list[float],
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=None)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    ran: list[str] = []

    async def run_prompt(_session: Session, _turn: int, prompt: str, **_kw: Any) -> None:
        ran.append(prompt)

    monkeypatch.setattr(mgr, "_run_prompt", run_prompt)
    asked = host.inspected

    # Unknown is live: admission queues, a direct prompt refuses, delivery waits.
    assert await mgr._hosted_turn_live(session) is True
    queued = await mgr.submit_or_queue_prompt("s1", "follow-up")
    with pytest.raises(ValueError, match="running, not idle"):
        await mgr.submit_prompt("s1", "direct")
    await mgr._drain_pending_prompts(session)
    host.turn = False
    await mgr.refresh_host_reapable()

    # One unanswered inspection backs the Host off: nothing asks it again yet.
    assert queued["queued"] is True and ran == [] and session._prompt_task is None
    assert host.inspected == asked + 1 and client.adopted_hosted_turn is True
    assert not mgr._host_reapable(session)
    clock[0] += adopted_turn.BACKOFF_BASE_S + 1
    await mgr.refresh_host_reapable()
    assert session._prompt_task is not None
    await session._prompt_task
    assert ran == ["follow-up"] and client.adopted_hosted_turn is False
    mgr._db.close()


def _probe(host: _Host) -> tuple[Any, _Host]:
    client = SimpleNamespace(adopted_hosted_turn=True)
    return SimpleNamespace(client=client, _lifecycle_lock=asyncio.Lock()), host


@pytest.mark.asyncio
async def test_the_heartbeat_inspects_unanswering_hosts_at_once_within_one_budget(
    monkeypatch: pytest.MonkeyPatch, clock: list[float],
) -> None:
    monkeypatch.setattr(adopted_turn, "INSPECT_BUDGET_S", 0.2)
    probes = [_probe(_Host([], turn=True, delay=30.0)) for _ in range(10)]
    sessions = [session for session, _ in probes]
    hosts = {id(session): host for session, host in probes}
    manager: Any = SimpleNamespace(_session_host_client=lambda session: hosts[id(session)])

    started = time.monotonic()
    assert await adopted_turn.inspect_due(manager, sessions) == []
    # Ten hung Hosts asked one after another would hold the heartbeat for minutes.
    assert time.monotonic() - started < 2.0
    assert [host.inspected for _, host in probes] == [1] * 10
    assert all(session.client.adopted_hosted_turn is True for session in sessions)

    # Backing off: the next ticks ask none of them.
    assert await adopted_turn.inspect_due(manager, sessions) == []
    assert [host.inspected for _, host in probes] == [1] * 10

    clock[0] += adopted_turn.BACKOFF_BASE_S + 1
    first, second = probes[0][1], probes[1][1]
    first.delay = second.delay = 0.0
    first.turn = False
    assert await adopted_turn.inspect_due(manager, sessions) == [sessions[0]]
    assert sessions[0].client.adopted_hosted_turn is False
    assert not adopted_turn.backed_off(sessions[1].client)  # an answer resets it
    third = sessions[2].client.adopted_turn_backoff
    assert third.failures == 2 and third.until == clock[0] + 2 * adopted_turn.BACKOFF_BASE_S


@pytest.mark.asyncio
async def test_the_heartbeat_skips_an_adopted_host_inside_a_lifecycle_operation(
    clock: list[float],
) -> None:
    session, host = _probe(_Host([], turn=False))
    manager: Any = SimpleNamespace(_session_host_client=lambda _session: host)

    async with session._lifecycle_lock:
        assert await adopted_turn.inspect_due(manager, [session]) == []

    assert host.inspected == 0 and session.client.adopted_hosted_turn is True


# -- review round 6: admission vs. teardown, dead adopted Hosts --------------


def _record_prompts(mgr: SessionManager, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ran: list[str] = []

    async def run_prompt(_session: Session, _turn: int, prompt: str, **_kw: Any) -> None:
        ran.append(prompt)

    monkeypatch.setattr(mgr, "_run_prompt", run_prompt)
    return ran


async def _inspecting(host: _Host, asked: int) -> None:
    while host.inspected == asked:
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "queued"])
async def test_a_stop_starting_during_admission_inspection_refuses_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=False)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    ran = _record_prompts(mgr, monkeypatch)
    host.delay = 0.05
    submit = mgr.submit_or_queue_prompt if queued else mgr.submit_prompt
    admission: asyncio.Future[Any] = asyncio.ensure_future(submit("s1", "follow-up"))
    await _inspecting(host, 0)

    # The stop holds only the lifecycle lock; admission holds the turn-start lock.
    await mgr.stop_session("s1")

    if queued:
        with pytest.raises(ValueError, match="session_stopping|session_stopped"):
            await admission
        assert mgr._db.count_pending_prompts("s1") == 0
    else:
        with pytest.raises(ValueError, match="session_stopping|session_stopped"):
            await admission
    # The stop's cancel (always sent) never precedes a prompt: none was sent.
    assert ran == [] and session._prompt_task is None
    assert session.status is SessionStatus.STOPPED and session.turn_count == 1
    # The kick the teardown deferred never resumes the session it stopped.
    await mgr.refresh_host_reapable()
    assert session.status is SessionStatus.STOPPED and ran == []
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_stop_completing_during_admission_inspection_is_not_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=False)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    resume = AsyncMock()
    monkeypatch.setattr(mgr, "resume_session", resume)
    ran = _record_prompts(mgr, monkeypatch)
    host.delay = 0.2
    admission = asyncio.ensure_future(mgr.submit_prompt("s1", "follow-up"))
    await _inspecting(host, 0)
    host.delay = 0.0

    await mgr.stop_session("s1")  # finished: no teardown is active any more

    with pytest.raises(ValueError, match="session_stopping|session_stopped"):
        await admission
    resume.assert_not_awaited()
    assert ran == [] and session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_queue_drain_racing_a_stop_leaves_the_row_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=False)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    ran = _record_prompts(mgr, monkeypatch)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    host.delay = 0.05
    drain = asyncio.ensure_future(mgr._drain_pending_prompts(session))
    await _inspecting(host, 0)

    await mgr.stop_session("s1")
    await drain

    assert ran == [] and session._prompt_task is None
    assert mgr._db.count_pending_prompts("s1") == 1
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


def test_a_long_run_of_unanswered_inspections_stays_at_the_backoff_cap(clock: list[float]) -> None:
    client = SimpleNamespace(adopted_hosted_turn=True)

    for _ in range(2_000):
        adopted_turn.record_turn_state(client, None)

    backoff: Any = getattr(client, "adopted_turn_backoff")
    assert backoff.failures == 2_000
    assert backoff.until == clock[0] + adopted_turn.BACKOFF_CAP_S


def _host_exited(mgr: SessionManager, monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    """The reattached local Host and its child exit without a word."""
    from agent_bridge import hosted_transport_launch

    monkeypatch.setattr(type(client), "is_running", property(lambda _self: False))
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: False)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: False)
    monkeypatch.setattr(hosted_transport_launch, "hosted_reap_authorized", lambda _rec: True)


def _fenced_recovery(
    mgr: SessionManager, session: Session, monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Stand-in for the resume that retires the dead launch and attaches a new one."""
    resumed: list[str] = []

    async def resume_session(session_id: str, *, drain: bool = True, **_kw: Any) -> Session:
        resumed.append(session_id)
        fresh = MagicMock()
        fresh.is_running, fresh.adopted_hosted_turn = True, False
        session.client, session.status = fresh, SessionStatus.IDLE
        if drain:
            await mgr._drain_pending_prompts(session)
        return session

    monkeypatch.setattr(mgr, "resume_session", resume_session)
    return resumed


@pytest.mark.asyncio
async def test_a_reattached_local_host_exiting_abruptly_releases_its_queued_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=True)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    ran = _record_prompts(mgr, monkeypatch)
    assert (await mgr.submit_or_queue_prompt("s1", "follow-up"))["queued"] is True

    _host_exited(mgr, monkeypatch, client)
    host.turn = None  # a dead Host answers nothing
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    await mgr.refresh_host_reapable()

    assert resumed == ["s1"]
    assert session._prompt_task is not None
    await session._prompt_task
    assert ran == ["follow-up"] and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("exited", [True, False], ids=["host exited", "host unresolved"])
async def test_a_prompt_to_a_dead_adopted_client_recovers_before_it_checks_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exited: bool,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=None)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    ran = _record_prompts(mgr, monkeypatch)
    if exited:
        _host_exited(mgr, monkeypatch, client)
    # Otherwise only the connection dropped: the fenced resume decides
    # whether to reattach the still-running Host or hold it pending.
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    asked = host.inspected

    await mgr.submit_prompt("s1", "direct")

    assert resumed == ["s1"] and host.inspected == asked
    assert session._prompt_task is not None
    await session._prompt_task
    assert ran == ["direct"]
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "host_alive", "reap_authorized", "gone"),
    [
        ("local", False, True, True),
        ("local", False, False, False),  # no positive exit evidence: unresolved
        ("local", True, False, False),
        ("codespace", False, True, False),  # a remote launch is never resolved here
    ],
    ids=["local exited", "local unreadable", "local alive", "remote"],
)
async def test_only_a_resolved_launch_turns_a_dead_adopted_client_idle(
    monkeypatch: pytest.MonkeyPatch, clock: list[float],
    boundary: str, host_alive: bool, reap_authorized: bool, gone: bool,
) -> None:
    from agent_bridge import hosted_transport_launch

    monkeypatch.setattr(
        hosted_transport_launch, "hosted_reap_authorized", lambda _rec: reap_authorized,
    )
    rec = SimpleNamespace(
        boundary=boundary, child_pid=_CHILD_PID, extra={"hosted_transport": "command"},
    )
    host = _Host([], turn=None)
    client = SimpleNamespace(adopted_hosted_turn=True, is_running=False)
    session: Any = SimpleNamespace(session_id="s1", client=client)
    manager: Any = SimpleNamespace(
        _host_index=SimpleNamespace(get=lambda _sid: rec),
        _rec_host_alive=lambda _rec: host_alive, _rec_child_alive=lambda _rec: host_alive,
        _session_host_client=lambda _session: host,
    )

    assert await adopted_turn.host_gone(manager, session) is gone
    # Unresolved stays unknown, so live; resolved ended is not live.
    assert await adopted_turn.turn_live(manager, session) is not gone


@pytest.mark.asyncio
async def test_a_failed_recovery_of_an_exited_host_backs_off_and_keeps_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    resume = AsyncMock(side_effect=RuntimeError("spawn failed"))
    monkeypatch.setattr(mgr, "resume_session", resume)

    await mgr.refresh_host_reapable()
    await mgr.refresh_host_reapable()  # inside the backoff: no second attempt

    assert resume.await_count == 1
    assert queued_recovery.owed(session) and not queued_recovery.due(session)
    assert mgr._db.count_pending_prompts("s1") == 1 and session.client is client
    mgr._db.close()


def _resume_waits_for_a_stop(
    mgr: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event, list[str]]:
    """Hold a real resume before its lifecycle lock; record any relaunch it reaches."""
    from agent_bridge import acquisition_gates, hosting_policy

    entered, release, relaunched = asyncio.Event(), asyncio.Event(), []

    async def require_session_hosting(*_a: Any, activate: bool = False, **_kw: Any) -> Any:
        if activate:  # resume's admission, before it waits for the lifecycle lock
            entered.set()
            await release.wait()
        return MagicMock()

    def assert_resume_allowed(_db: Any, session: Session) -> None:
        relaunched.append(session.session_id)
        raise RuntimeError("relaunched a stopped session")

    monkeypatch.setattr(hosting_policy, "require_session_hosting", require_session_hosting)
    monkeypatch.setattr(acquisition_gates, "assert_resume_allowed", assert_resume_allowed)
    return entered, release, relaunched


# An explicit stop renews the durable stop token, which recovery admission
# already checks; a shutdown detach renews nothing, so only the resume pin
# (checked under the lifecycle lock) keeps it from relaunching.
_STOPS = pytest.mark.parametrize(
    "detach", [False, True], ids=["explicit stop", "shutdown detach"],
)


async def _stop_while_resume_waits(
    mgr: SessionManager, entered: asyncio.Event, release: asyncio.Event, *, detach: bool,
) -> None:
    await entered.wait()
    await mgr.stop_session("s1", allow_background_recovery=True if detach else None)
    release.set()


@pytest.mark.asyncio
@_STOPS
async def test_a_stop_landing_before_a_pinned_recovery_resume_keeps_the_session_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detach: bool,
) -> None:
    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    entered, release, relaunched = _resume_waits_for_a_stop(mgr, monkeypatch)

    await asyncio.gather(
        mgr.refresh_host_reapable(),
        _stop_while_resume_waits(mgr, entered, release, detach=detach),
    )
    await mgr.refresh_host_reapable()  # nor does a later heartbeat resume it

    assert relaunched == [] and session.status is SessionStatus.STOPPED
    assert mgr._db.count_pending_prompts("s1") == 1
    mgr._db.close()


@pytest.mark.asyncio
@_STOPS
@pytest.mark.parametrize("queued", [False, True], ids=["implicit resume", "queued kick"])
async def test_a_stop_landing_before_a_prompts_resume_keeps_the_session_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool, detach: bool,
) -> None:
    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    _host_exited(mgr, monkeypatch, client)
    if queued:  # Rule 1: dormant STOPPED sessions reject new prompts instead of auto-resuming.
        await mgr.stop_session("s1")
        mgr._db.enqueue_prompt("s1", "earlier follow-up", time.time())
        assert session.status is SessionStatus.STOPPED
        with pytest.raises(ValueError, match="session_stopped:"):
            await mgr.submit_or_queue_prompt("s1", "follow-up")
        assert mgr._db.count_pending_prompts("s1") == 1
        assert session.status is SessionStatus.STOPPED
        mgr._db.close()
        return
    ran = _record_prompts(mgr, monkeypatch)
    entered, release, relaunched = _resume_waits_for_a_stop(mgr, monkeypatch)

    admission: asyncio.Future[Any] = asyncio.ensure_future(mgr.submit_prompt("s1", "follow-up"))
    await _stop_while_resume_waits(mgr, entered, release, detach=detach)

    with pytest.raises(ValueError, match="stopping, not idle|superseded"):
        await admission
    assert relaunched == [] and ran == [] and session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["refused interrupt", "turn cancel"])
async def test_a_teardown_that_stops_nothing_leaves_a_raced_prompts_session_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    from agent_bridge.turn_admission import teardown_fence

    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    _host_exited(mgr, monkeypatch, client)
    ran = _record_prompts(mgr, monkeypatch)
    entered, release, relaunched = _resume_waits_for_a_stop(mgr, monkeypatch)
    admission = asyncio.ensure_future(mgr.submit_or_queue_prompt("s1", "follow-up"))
    await entered.wait()
    if cancel:  # an ACP cancel commits its fence on entry but stops nothing
        with teardown_fence(session):
            pass
    else:  # the exited Host runs no turn: the interrupt's fence never commits
        await mgr.interrupt_turn("s1")
    release.set()

    assert (await admission)["queued"] is True
    # The refused resume undid its in-memory STOPPED mark; nothing was stopped.
    assert relaunched == [] and ran == [] and session.status is SessionStatus.IDLE
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    await mgr.refresh_host_reapable()  # the deferred kick recovers and delivers it
    assert resumed == ["s1"] and session._prompt_task is not None
    await session._prompt_task
    assert ran == ["follow-up"] and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_resume_pin_binds_only_the_task_that_set_it() -> None:
    from agent_bridge import turn_admission

    session = SimpleNamespace(session_id="s1", _teardown_epoch=0, _teardowns=0)

    async def resume_check() -> None:
        turn_admission.require_resume_epoch(session)

    with turn_admission.resume_epoch(session, 0):
        session._teardown_epoch = 1  # a teardown began after the decision
        with pytest.raises(turn_admission.TeardownRacedError):
            await resume_check()
        # A task created in the block copies the context, not the pin.
        await asyncio.create_task(resume_check())
    await resume_check()  # unpinned once the block exits


# -- review round 7: the send boundary, idle evidence, init binding, retries --


class _Conn:
    """The ACP connection under a real client: records what reaches the agent."""

    def __init__(self, order: list[str]) -> None:
        self.order, self.cancelled = order, asyncio.Event()

    async def prompt(self, **_kw: Any) -> Any:
        self.order.append("prompt")
        await self.cancelled.wait()
        return SimpleNamespace(stop_reason="cancelled")

    async def cancel(self, **_kw: Any) -> None:
        self.order.append("cancel")
        self.cancelled.set()


async def _real_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[SessionManager, Session, Any, _Host]:
    """A reattached session whose real client sends over a recording connection."""
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=False)
    monkeypatch.setattr(type(client), "is_running", property(lambda _self: True))
    del client.cancel_prompt  # the real, idempotent ACP cancel
    client._connection = _Conn(host.order)
    return mgr, session, client, host


_TEARDOWNS = pytest.mark.parametrize(
    "teardown", ["stop", "interrupt", "acp cancel", "redeploy cancel", "redeploy detach"],
)
# Unfenced cancels: they leave the session running, so the turn ends idle.
_UNFENCED = ("interrupt", "acp cancel", "redeploy cancel")


async def _tear_down(mgr: SessionManager, teardown: str) -> None:
    from agent_bridge.acp_agent import BridgeAgent

    if teardown == "stop":
        await mgr.stop_session("s1")
    elif teardown == "interrupt":
        await mgr.interrupt_turn("s1")
    elif teardown == "acp cancel":
        await BridgeAgent(mgr).cancel("s1")
    elif teardown == "redeploy cancel":
        mgr._cancel_turns_on_redeploy = True
        await mgr.graceful_cancel_for_redeploy(settle_timeout=0.1)
    else:
        await mgr.stop_session("s1", cancel_turn=False, allow_background_recovery=True)


@pytest.mark.asyncio
@_TEARDOWNS
async def test_a_teardown_right_after_the_prompt_task_starts_drops_its_unsent_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, teardown: str,
) -> None:
    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)

    await mgr.submit_prompt("s1", "follow-up")  # the task exists; it has not run
    task = session._prompt_task
    assert task is not None and "prompt" not in host.order
    await _tear_down(mgr, teardown)
    with contextlib.suppress(BaseException):
        await task

    # Never sent after (or without) the cancel: the turn ends cancelled.
    assert "prompt" not in host.order
    if teardown != "redeploy detach":
        assert "cancel" in host.order
        turn = mgr._db.get_turn("s1", 1)
        assert turn is not None and turn["stop_reason"] == "cancelled"
    assert session.status is (
        SessionStatus.IDLE if teardown in _UNFENCED else SessionStatus.STOPPED
    )
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_dropped_turn_does_not_close_the_next_turns_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)
    await mgr.submit_prompt("s1", "dropped")
    await mgr.interrupt_turn("s1")

    await mgr.submit_prompt("s1", "next")
    assert session._prompt_task is not None
    await session._prompt_task

    assert host.order.count("prompt") == 1 and session.status is SessionStatus.IDLE
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_refused_resync_leaves_an_admitted_prompt_sendable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy
    from agent_bridge import turn_admission as gates

    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    await mgr.submit_prompt("s1", "follow-up")  # committed; its prompt is not sent yet
    task = session._prompt_task
    assert task is not None and "prompt" not in host.order
    epoch = gates.admission_epoch(session)

    with pytest.raises(ValueError, match="running a live turn"):
        await mgr.resync_session("s1")

    # The refusal fenced nothing: the turn's own prompt still goes out.
    assert gates.admission_epoch(session) == epoch and not gates.teardown_active(session)
    while "prompt" not in host.order:
        await asyncio.sleep(0)
    assert not task.done() and session.status is SessionStatus.RUNNING
    await mgr.interrupt_turn("s1")
    mgr._db.close()


async def _admitted(mgr: SessionManager, session: Session, host: _Host) -> asyncio.Task[Any]:
    await mgr.submit_prompt("s1", "follow-up")  # committed; its prompt is not sent yet
    task = session._prompt_task
    assert task is not None and "prompt" not in host.order
    return task


async def _sent(host: _Host) -> None:
    while "prompt" not in host.order:
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["discharged stop retry", "busy end", "pending end"])
async def test_a_teardown_refused_after_its_fence_leaves_an_admitted_prompt_sendable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str,
) -> None:
    from agent_bridge import turn_admission as gates

    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)
    task = await _admitted(mgr, session, host)

    if refusal == "discharged stop retry":
        # A pending stop's retry whose debt a resume already discharged.
        await mgr.stop_session("s1", force=True, _pending_retry=True)
    elif refusal == "busy end":
        with monkeypatch.context() as busy:
            busy.setattr(Session, "has_active_background_tasks", property(lambda _s: True))
            with pytest.raises(sm.SessionBusyError):
                await mgr.end_session("s1")
    else:
        # Refused inside both the end's and its owned teardown's fences.
        assert mgr._host_index is not None and mgr._host_index.remove("s1")
        mgr._remote_recovery_inconclusive.add("s1")
        monkeypatch.setattr(mgr, "_recover_remote_host_records", AsyncMock(side_effect=OSError))
        with pytest.raises(sm.RemoteHostRecoveryPendingError):
            await mgr.end_session("s1")

    # The refusal committed nothing: the turn's own prompt still goes out.
    assert not gates.teardown_active(session)
    await _sent(host)
    assert not task.done() and session.status is SessionStatus.RUNNING
    assert "cancel" not in host.order
    await mgr.interrupt_turn("s1")
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_stop_waiting_on_the_lifecycle_lock_cancels_after_a_prompt_sent_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import turn_admission as gates

    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)
    await session._lifecycle_lock.acquire()  # another lifecycle operation is running
    await _admitted(mgr, session, host)
    stop = asyncio.create_task(mgr.stop_session("s1"))

    await _sent(host)  # the undecided stop refuses admission but drops nothing
    assert not stop.done() and gates.teardown_active(session)
    session._lifecycle_lock.release()
    await stop

    # Once committed, the stop's cancel follows the prompt that went out.
    sent = [step for step in host.order if not step.startswith("status:")]
    assert sent == ["prompt", "cancel", "detach:True"]
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_stop_after_the_prompt_was_sent_cancels_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, _client, host = await _real_send(tmp_path, monkeypatch)
    await mgr.submit_prompt("s1", "follow-up")
    while "prompt" not in host.order:
        await asyncio.sleep(0)

    await mgr.stop_session("s1")

    sent = [step for step in host.order if not step.startswith("status:")]
    assert sent == ["prompt", "cancel", "detach:True"]
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


@pytest.mark.asyncio
async def test_an_idle_hosted_stop_still_sends_the_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, host = await _real_send(tmp_path, monkeypatch)
    client.adopted_hosted_turn = False  # no turn this bridge knows of
    client._prompt_complete = True  # its last local turn completed

    await mgr.stop_session("s1")

    assert host.order == ["cancel", "detach:True"]
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


def test_a_send_gate_covers_only_its_turns_own_prompt() -> None:
    from agent_bridge import turn_admission as gates

    session = SimpleNamespace(session_id="s1", _teardown_epoch=0, _teardowns=0)

    async def turn_then_handoff_brief() -> None:
        gates.check_send_boundary()  # the turn's own prompt is sent
        session._teardown_epoch += 1  # a stop after it was sent
        gates.drop_unsent_turn(session)
        gates.check_send_boundary()  # a later send from the task is unaffected

    async def handoff_brief() -> None:
        gates.check_send_boundary()

    async def dropped_turn_then_handoff_brief() -> None:
        with pytest.raises(gates.PromptSendDropped):
            gates.check_send_boundary()  # the dropped turn's own prompt
        # The handoff its settle schedules inherits the context: it still sends.
        await asyncio.create_task(handoff_brief())

    async def run() -> None:
        gates.check_send_boundary()  # no committed turn: no gate
        with gates.send_gate(session, gates.admission_epoch(session)):
            sent = asyncio.create_task(turn_then_handoff_brief())
        await sent
        with gates.send_gate(session, gates.admission_epoch(session)):
            unsent = asyncio.create_task(turn_then_handoff_brief())
        gates.drop_unsent_turn(session)
        with pytest.raises(gates.PromptSendDropped):
            await unsent
        with gates.send_gate(session, gates.admission_epoch(session)):
            dropped = asyncio.create_task(dropped_turn_then_handoff_brief())
        gates.drop_unsent_turn(session)
        await dropped

    asyncio.run(run())


@pytest.mark.parametrize(
    ("turn", "reliable", "state"),
    [
        (True, True, True),
        (True, None, True),
        (False, True, False),
        (False, None, None),  # an older Host could have missed a split prompt
        (False, False, None),  # this Host lost a frame it could not parse
    ],
    ids=["busy", "older busy", "idle", "older idle", "lost tracking"],
)
def test_only_reliable_turn_tracking_is_idle_evidence(
    turn: bool, reliable: bool | None, state: bool | None,
) -> None:
    host = _Host([], turn=turn)
    host.reliable = reliable

    assert asyncio.run(adopted_turn.hosted_turn_state(host)) is state


@pytest.mark.asyncio
@pytest.mark.parametrize("reliable", [True, None], ids=["reliable", "older Host"])
async def test_an_older_host_reporting_no_turn_keeps_the_adopted_turn_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reliable: bool | None,
) -> None:
    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=False)
    host.reliable = reliable

    await mgr.refresh_host_reapable()

    assert client.adopted_hosted_turn is (reliable is None)
    assert mgr._host_reapable(session) is (reliable is not None)
    mgr._db.close()


@pytest.mark.asyncio
async def test_a_permission_during_reattach_initialization_carries_the_native_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forwarded: list[str] = []

    async def on_permission(session_id: str, *_a: Any) -> Any:
        forwarded.append(session_id)
        return MagicMock()

    async def permission_during_init(client: Any) -> None:
        client._on_permission = on_permission
        await client._handle_permission_request([], SimpleNamespace(title="tool"))

    await _adopted(tmp_path, monkeypatch, turn=True, on_start=permission_during_init)

    assert forwarded == ["native-1"]


@pytest.mark.asyncio
async def test_an_exhausted_queue_recovery_stays_owed_until_it_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy

    mgr, session, client, host = await _adopted(tmp_path, monkeypatch, turn=None)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    launch = AsyncMock(side_effect=RuntimeError("spawn failed"))
    monkeypatch.setattr(mgr, "_resume_via_new_remote_host", launch)
    now = [time.time()]
    monkeypatch.setattr(queued_recovery, "_now", lambda: now[0])

    await mgr.refresh_host_reapable()  # the real resume ladder fails

    # Exhausted: STOPPED with no client at all -- not mistaken for a recovery.
    assert session.client is None and session.status is SessionStatus.STOPPED
    assert queued_recovery.owed(session) and not queued_recovery.due(session)
    assert mgr._db.count_pending_prompts("s1") == 1
    owed_state = queued_recovery.state(session)
    assert owed_state is not None
    first, (_, retry_at) = launch.await_count, owed_state
    first_backoff = retry_at - now[0]
    assert first > 0  # the real ladder ran and failed
    await mgr.refresh_host_reapable()  # inside the backoff: no new attempt
    assert launch.await_count == first

    now[0] = retry_at
    await mgr.refresh_host_reapable()  # due: retried, failed again, backs off longer
    assert launch.await_count == 2 * first and session.client is None
    owed_state = queued_recovery.state(session)
    assert owed_state is not None
    failures, retry_at = owed_state
    assert failures == 2 and retry_at - now[0] > first_backoff
    assert mgr._db.count_pending_prompts("s1") == 1

    resumed = _fenced_recovery(mgr, session, monkeypatch)
    ran = _record_prompts(mgr, monkeypatch)
    owed_state = queued_recovery.state(session)
    assert owed_state is not None
    now[0] = owed_state[1]
    await mgr.refresh_host_reapable()
    assert session._prompt_task is not None
    await session._prompt_task

    assert resumed == ["s1"] and ran == ["queued follow-up"]
    assert not queued_recovery.owed(session) and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
async def test_an_explicit_stop_retires_an_owed_queue_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    monkeypatch.setattr(mgr, "resume_session", AsyncMock(side_effect=RuntimeError("down")))
    await mgr.refresh_host_reapable()
    assert queued_recovery.owed(session)

    await mgr.stop_session("s1")
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    monkeypatch.setattr(queued_recovery, "_now", lambda: time.time() + 3_600)
    await mgr.refresh_host_reapable()

    assert not queued_recovery.owed(session) and resumed == []
    assert session.status is SessionStatus.STOPPED
    mgr._db.close()


async def _exhausted_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[SessionManager, Session]:
    """A queue recovery whose real resume failed: STOPPED, no client, no Host record."""
    from agent_bridge import hosting_policy

    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    monkeypatch.setattr(
        mgr, "_resume_via_new_remote_host", AsyncMock(side_effect=RuntimeError("spawn failed")),
    )
    await mgr.refresh_host_reapable()
    assert mgr._host_index is not None and mgr._host_index.get("s1") is None
    assert session.client is None and session.status is SessionStatus.STOPPED
    assert queued_recovery.owed(session) and not queued_recovery.due(session)
    return mgr, session


async def _restarted(tmp_path: Path) -> tuple[SessionManager, Session]:
    """A new bridge over the same durable state, after its startup reattach pass."""
    mgr = SessionManager(
        Database(tmp_path / "s.db"), session_host_state_dir=str(tmp_path / "hosts"),
    )
    await mgr.reattach_session_hosts()
    return mgr, mgr._sessions["s1"]


@pytest.mark.asyncio
async def test_a_restart_during_a_queue_recoverys_backoff_still_delivers_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, _session = await _exhausted_recovery(tmp_path, monkeypatch)
    old._db.close()  # restarted inside the backoff: the in-memory marker is gone

    mgr, session = await _restarted(tmp_path)

    assert session.status is SessionStatus.STOPPED and session.client is None
    assert queued_recovery.owed(session) and queued_recovery.due(session)
    assert mgr.heartbeat_work_pending()
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    ran = _record_prompts(mgr, monkeypatch)
    await mgr.refresh_host_reapable()
    assert session._prompt_task is not None
    await session._prompt_task

    assert resumed == ["s1"] and ran == ["queued follow-up"]
    assert not queued_recovery.owed(session) and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["host", "lock", "resume", "disconnected-idle"])
@pytest.mark.parametrize("stopped", [False, True])
async def test_startup_queue_waits_for_a_temporary_owner_then_rechecks_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocker: str, stopped: bool,
) -> None:
    mgr, session = await _exhausted_recovery(tmp_path, monkeypatch)
    queued_recovery.settle(session)  # Simulate the restart's loss of the retry marker.
    index = mgr._host_index
    assert index is not None and index.get("s1") is None
    original_get = index.get
    if blocker == "host":
        monkeypatch.setattr(index, "get", lambda sid: object() if sid == "s1" else original_get(sid))
    else:
        await session._lifecycle_lock.acquire()
        if blocker in ("resume", "disconnected-idle"):
            session.status = SessionStatus.STARTING

    assert queued_recovery.restore(mgr) == 1
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    ran = _record_prompts(mgr, monkeypatch)
    await mgr.refresh_host_reapable()
    assert resumed == ran == []
    assert queued_recovery.owed(session)

    if blocker == "host":
        monkeypatch.setattr(index, "get", original_get)
    else:
        session.status = (
            SessionStatus.IDLE if blocker == "disconnected-idle" else SessionStatus.STOPPED
        )
        session._lifecycle_lock.release()
    if stopped:
        await mgr.stop_session("s1")
    else:
        assert mgr.heartbeat_work_pending()
    await mgr.refresh_host_reapable()
    if not stopped:
        assert session._prompt_task is not None
        await session._prompt_task
        assert resumed == ["s1"] and ran == ["queued follow-up"]
    else:
        assert resumed == ran == []
    assert mgr._db.count_pending_prompts("s1") == int(stopped)
    assert not queued_recovery.owed(session)
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit stop", "dormant"])
async def test_a_restart_does_not_recover_a_queue_whose_session_was_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    old, _session = await _exhausted_recovery(tmp_path, monkeypatch)
    if explicit:
        await old.stop_session("s1")
    else:
        await old.stop_session("s1", cancel_turn=False, allow_background_recovery=False)
    old._db.close()

    mgr, session = await _restarted(tmp_path)
    resumed = _fenced_recovery(mgr, session, monkeypatch)
    monkeypatch.setattr(queued_recovery, "_now", lambda: time.time() + 3_600)
    await mgr.refresh_host_reapable()

    assert not queued_recovery.owed(session) and not mgr.heartbeat_work_pending()
    assert resumed == [] and session.status is SessionStatus.STOPPED
    assert mgr._db.count_pending_prompts("s1") == 1
    mgr._db.close()


# -- review round 8: the heartbeat gate, interrupt vs. admission --------------


@pytest.mark.asyncio
async def test_the_heartbeat_wakes_for_a_due_queue_recovery_with_no_client_or_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import hosting_policy
    from agent_bridge.heartbeat_loop import HeartbeatHooks, run_heartbeat_loop

    mgr, session, client, _host = await _adopted(tmp_path, monkeypatch, turn=None)
    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    mgr._db.enqueue_prompt("s1", "queued follow-up", time.time())
    _host_exited(mgr, monkeypatch, client)
    monkeypatch.setattr(
        mgr, "_resume_via_new_remote_host", AsyncMock(side_effect=RuntimeError("spawn failed")),
    )
    now = [time.time()]
    monkeypatch.setattr(queued_recovery, "_now", lambda: now[0])
    await mgr.refresh_host_reapable()  # the real resume ladder fails
    assert mgr._host_index is not None
    mgr._host_index.remove("s1")
    # Nothing but the owed recovery is left: no client, no Host record.
    assert session.client is None and session.status is SessionStatus.STOPPED
    assert mgr._host_index.get("s1") is None and queued_recovery.owed(session)
    assert not mgr.heartbeat_work_pending()  # inside the backoff: stays idle

    resumed = _fenced_recovery(mgr, session, monkeypatch)
    ran = _record_prompts(mgr, monkeypatch)
    hooks = HeartbeatHooks(
        interval=lambda: 0.0, idle_interval=lambda: 3_600.0,
        backoff=AsyncMock(return_value=False), recover_cold=AsyncMock(),
        maintenance_ready=lambda: True,
    )
    state = SimpleNamespace(cold_recovery_ready=True, cold_recovery_full_pass_at=time.monotonic())
    loop = asyncio.create_task(run_heartbeat_loop(mgr, state, hooks))
    try:
        for _ in range(50):
            await asyncio.sleep(0)
        assert resumed == []  # still inside the backoff
        owed_state = queued_recovery.state(session)
        assert owed_state is not None
        now[0] = owed_state[1]
        assert mgr.heartbeat_work_pending()

        async def delivered() -> None:
            while session._prompt_task is None:
                await asyncio.sleep(0)
            await session._prompt_task

        await asyncio.wait_for(delivered(), timeout=5.0)
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop

    assert resumed == ["s1"] and ran == ["queued follow-up"]
    assert not queued_recovery.owed(session) and mgr._db.count_pending_prompts("s1") == 0
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "queued"])
async def test_an_admission_during_an_adopted_interrupts_inspection_is_not_sent_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queued: bool,
) -> None:
    mgr, session, client, host = await _real_send(tmp_path, monkeypatch)
    client.adopted_hosted_turn = True
    release = asyncio.Event()

    async def inspect(*, timeout: float = 1.0) -> dict[str, Any]:
        host.inspected += 1
        live = host.inspected == 1
        if live:  # the interrupt's inspection answers late: its turn was live
            await release.wait()
        snapshot = {"turn_in_flight": live, "turn_tracking_reliable": True}
        return {"state": "responsive", "snapshot": snapshot}

    monkeypatch.setattr(host, "inspect", inspect)
    interrupt = asyncio.ensure_future(mgr.interrupt_turn("s1"))
    await _inspecting(host, 0)

    # The admission finds the turn ended, while the interrupt still decides.
    if queued:
        result = await mgr.submit_or_queue_prompt("s1", "follow-up")
        assert result["queued"] is True
    else:
        with pytest.raises(ValueError, match="stopping, not idle"):
            await mgr.submit_prompt("s1", "follow-up")
    await asyncio.sleep(0.05)
    release.set()
    assert await interrupt is session

    # The interrupt's cancel is never followed by (or aimed at) a new prompt.
    assert "prompt" not in host.order and host.order.count("cancel") == 1
    assert session._prompt_task is None and session.status is SessionStatus.IDLE
    assert mgr._db.count_pending_prompts("s1") == 0  # queue cleared if cancelled
    mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("teardown", ["interrupt", "acp cancel"])
async def test_a_turn_admitted_while_the_cancel_is_written_is_not_cancelled_by_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, teardown: str,
) -> None:
    mgr, session, client, host = await _real_send(tmp_path, monkeypatch)
    conn, release, writing = client._connection, asyncio.Event(), asyncio.Event()

    async def slow_cancel(**_kw: Any) -> None:
        writing.set()
        await release.wait()
        host.order.append("cancel")
        conn.cancelled.set()

    conn.cancel = slow_cancel
    await mgr.submit_prompt("s1", "dropped")  # committed, not yet sent
    dropped = session._prompt_task
    assert dropped is not None
    cancel = asyncio.ensure_future(_tear_down(mgr, teardown))
    await writing.wait()
    await dropped  # the dropped turn settles while the cancel is written
    assert session.status is SessionStatus.IDLE

    with pytest.raises(ValueError, match="stopping, not idle"):
        await mgr.submit_prompt("s1", "next")
    release.set()
    await cancel

    assert host.order.count("prompt") == 0 and session._prompt_task is dropped
    await mgr.submit_prompt("s1", "after")  # admitted once the cancel is written
    while "prompt" not in host.order:
        await asyncio.sleep(0)
    assert [s for s in host.order if s in ("prompt", "cancel")] == ["cancel", "prompt"]
    conn.cancelled.set()
    assert session._prompt_task is not None
    await session._prompt_task
    mgr._db.close()
