"""An explicit stop before a restarted bridge reattaches a live Host's turn.

After a restart a live indexed Host has no client until the startup pass
adopts it. An explicit stop in that window reaches the launch (a bounded
reattach) so it can cancel the turn before it commits STOPPED. When the launch
cannot be reached the stop is unconfirmed: nothing is committed, the stop is
recorded on the launch (``pending_stop``) and the daemon retries it; a resume
cancels the owed turn instead of resuming it.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_host.client import SessionHostClient

import agent_bridge.session_lifecycle as lifecycle
import agent_bridge.session_manager as sm
from agent_bridge.db import Database
from agent_bridge.pending_stop import StopUnconfirmedError, is_pending, retry_pending_stops
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_HOST_PID, _CHILD_PID = 999_960, 999_961


class _Host(SessionHostClient):
    """A live Host still running the turn it carried across the restart."""

    def __init__(self, order: list[str]) -> None:
        super().__init__(MagicMock(), MagicMock())
        self.order, self.turn = order, True

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        snapshot = {"turn_in_flight": self.turn, "turn_tracking_reliable": True}
        return {"state": "responsive", "snapshot": snapshot}

    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Any:
        self.order.append("attach")
        return SimpleNamespace(max_seq=0, child_pid=_CHILD_PID, preference_receipt=None)

    async def send_status(self, reapable: bool) -> None:
        self.order.append(f"status:{reapable}")

    async def detach(self, reapable: bool) -> None:
        self.order.append(f"detach:{reapable}")

    async def close(self) -> None:
        return None

    def cancelled(self, *, force: bool = False) -> None:
        self.order.append("cancel")
        self.turn = False


class _Restarted:
    """A session a restarted bridge loaded STOPPED while its Host runs a turn."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_bridge.session_host.host_index import HostRecord

        monkeypatch.setattr(sm, "_cleanup_worktree", AsyncMock())
        monkeypatch.setattr(lifecycle, "_STOP_SETTLE_SECONDS", 0.05)
        monkeypatch.setattr(lifecycle, "_STOP_SETTLE_POLL_SECONDS", 0.005)
        self.mgr = mgr = SessionManager(
            Database(tmp_path / "s.db"), session_host_state_dir=str(tmp_path / "hosts"),
        )
        target = SpawnTarget(type="command", spawn_command=["provider", "--stdio"])
        self.session = session = Session("s1", "s1", target)
        session.status = SessionStatus.STOPPED  # how _rehydrate loads it
        session.acp_session_id, session.turn_count = "native-1", 1
        mgr._sessions["s1"] = session
        mgr._db.create_session(
            session_id="s1", name="s1", agent_name=None, caller_id=None, target_dir=None,
            target_type="command", status="stopped", now=1, target_json=target.to_json(),
        )
        mgr._db.update_session_acp_id("s1", "native-1")
        self.rec = HostRecord(
            session_id="s1", port=49_997, host_pid=_HOST_PID, child_pid=_CHILD_PID,
            host_version="test", state_file="host.json", created_at=time.time(), nonce="nonce",
            extra={
                "hosted_transport": "command", "host_process_start": "h",
                "child_process_start": "c",
            },
        )
        assert mgr._host_index is not None
        mgr._host_index.register(self.rec)
        self.order: list[str] = []
        self.host = _Host(self.order)
        self.reachable = True
        self.host_alive = self.child_alive = True
        self.clients: list[Any] = []
        monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: self.host_alive)
        monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: self.child_alive)
        monkeypatch.setattr(mgr, "_ensure_forward", AsyncMock())

        async def connect(*_a: Any, **_kw: Any) -> _Host:
            if not self.reachable:
                raise ConnectionRefusedError("Host unreachable")
            return self.host

        monkeypatch.setattr(SessionHostClient, "connect", connect)
        self.streams = streams = SimpleNamespace(
            reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock(),
        )
        monkeypatch.setattr(
            "agent_bridge.session_host.acp_adapter.open_acp_streams",
            AsyncMock(return_value=streams),
        )
        real = sm.AcpClient

        def adopt(**kwargs: Any) -> Any:
            client: Any = real(**kwargs)

            async def start_streams(*_a: Any, **_kw: Any) -> None:
                client._host_mode, client._connection = True, MagicMock()

            client.start_streams = AsyncMock(side_effect=start_streams)
            client.cancel_prompt = AsyncMock(side_effect=self.host.cancelled)
            client.shutdown = AsyncMock()
            self.clients.append(client)
            return client

        monkeypatch.setattr(sm, "AcpClient", adopt)
        self.committed = MagicMock(wraps=mgr._db.update_session_stopped)
        monkeypatch.setattr(mgr._db, "update_session_stopped", self.committed)

    def indexed(self) -> Any:
        assert self.mgr._host_index is not None
        return self.mgr._host_index.get("s1")


@pytest.fixture
def restarted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    world = _Restarted(tmp_path, monkeypatch)
    yield world
    world.mgr._db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["no client", "transport lost"])
async def test_a_stop_before_reattachment_reaches_the_host_and_cancels_its_turn(
    restarted: _Restarted, transport: str,
) -> None:
    if transport == "transport lost":
        stale = MagicMock(is_running=False, has_active_background_tasks=False)
        stale.shutdown = AsyncMock()
        restarted.session.client = stale

    await restarted.mgr.stop_session("s1")

    assert restarted.order == ["attach", "cancel", "detach:True"]
    assert restarted.host.turn is False
    assert restarted.session.status is SessionStatus.STOPPED
    restarted.committed.assert_called_once()
    assert restarted.session.background_recovery_enabled is False
    rec = restarted.indexed()
    assert rec is not None and not is_pending(rec)


@pytest.mark.asyncio
async def test_an_unreachable_host_leaves_the_stop_unconfirmed_and_owed(
    restarted: _Restarted,
) -> None:
    restarted.reachable = False

    with pytest.raises(StopUnconfirmedError, match=r"^stop_unconfirmed: s1: "):
        await restarted.mgr.stop_session("s1")

    # Nothing committed: the stop is owed to the launch, never reported done.
    assert restarted.order == [] and restarted.host.turn is True
    assert restarted.session.client is None
    assert is_pending(restarted.indexed())
    # Dormant, so the startup pass never resumes the turn the stop was for.
    assert restarted.session.background_recovery_enabled is False
    restarted.committed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["heartbeat recovery", "startup pass"])
async def test_the_owed_stop_is_retried_until_it_cancels_the_turn(
    restarted: _Restarted, driver: str,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True

    if driver == "heartbeat recovery":
        await restarted.mgr.recover_disconnected_hosts()
    else:
        await restarted.mgr.reattach_session_hosts(remote_recovery_timeout=1.0, recover_cold=False)

    assert restarted.order == ["attach", "cancel", "detach:True"]
    assert restarted.session.status is SessionStatus.STOPPED
    assert not is_pending(restarted.indexed())
    assert restarted.session.background_recovery_enabled is False


@pytest.mark.asyncio
async def test_a_failing_retry_backs_off_and_keeps_the_stop_owed(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    stops = AsyncMock(wraps=restarted.mgr.stop_session)
    monkeypatch.setattr(restarted.mgr, "stop_session", stops)

    assert await retry_pending_stops(restarted.mgr) == 0
    assert await retry_pending_stops(restarted.mgr) == 0  # backing off

    assert stops.await_count == 1
    assert is_pending(restarted.indexed()) and restarted.order == []



# -- review round 10: owed stops reach their launches under one pass budget ----


def _more_sessions(world: _Restarted, count: int) -> list[str]:
    """Add live stopped launches until ``count`` sessions (``s1`` first) exist."""
    import dataclasses

    sids = [f"s{i}" for i in range(1, count + 1)]
    index = world.mgr._host_index
    assert index is not None
    for i, sid in enumerate(sids[1:], start=2):
        session = Session(sid, sid, world.session.target)
        session.status, session.acp_session_id, session.turn_count = (
            SessionStatus.STOPPED, f"native-{i}", 1,
        )
        world.mgr._sessions[sid] = session
        world.mgr._db.create_session(
            session_id=sid, name=sid, agent_name=None, caller_id=None, target_dir=None,
            target_type="command", status="stopped", now=1,
            target_json=world.session.target.to_json(),
        )
        index.register(dataclasses.replace(
            world.rec, session_id=sid, port=world.rec.port - i, nonce=f"nonce-{i}",
        ))
    return sids


async def _owe_stops(world: _Restarted, count: int) -> list[str]:
    """Leave an unconfirmed stop owed to ``count`` live launches (``s1`` first)."""
    sids = _more_sessions(world, count)
    index = world.mgr._host_index
    assert index is not None
    world.reachable = False
    for sid in sids:
        with pytest.raises(StopUnconfirmedError):
            await world.mgr.stop_session(sid)
    world.reachable = True
    assert all(is_pending(index.get(sid)) for sid in sids)
    return sids


@pytest.mark.asyncio
async def test_hanging_owed_stops_cost_one_pass_budget_and_are_never_doubled(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import owned_passes

    sids = await _owe_stops(restarted, 3)
    gate, reached = asyncio.Event(), []

    async def hang(sid: str, **_kw: Any) -> None:
        reached.append(sid)
        await gate.wait()

    monkeypatch.setattr(restarted.mgr, "stop_session", hang)
    started = time.monotonic()
    assert await asyncio.wait_for(retry_pending_stops(restarted.mgr, budget=0.05), 2.0) == 0
    assert time.monotonic() - started < 1.0
    assert sorted(reached) == sids  # every launch reached at once, not one by one

    # A later pass leaves the reaches still running alone: never two per launch.
    assert await retry_pending_stops(restarted.mgr, budget=0.05) == 0
    assert sorted(reached) == sids
    assert all(owned_passes.running(restarted.mgr, "pending_stop", sid) for sid in sids)
    assert restarted.mgr._remote_reap_tasks  # the daemon is not idle while they run

    # Shutdown cancels them; each stop stays owed to its launch.
    assert await owned_passes.cancel_all(restarted.mgr) == 3
    assert not any(owned_passes.running(restarted.mgr, "pending_stop", sid) for sid in sids)
    index = restarted.mgr._host_index
    assert index is not None and all(is_pending(index.get(sid)) for sid in sids)
    assert not restarted.mgr._remote_reap_tasks


@pytest.mark.asyncio
async def test_a_pass_cancelled_while_it_waits_leaves_its_reaches_accounted_for(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import owned_passes

    sids = await _owe_stops(restarted, 2)
    gate, reached = asyncio.Event(), []

    async def hang(sid: str, **_kw: Any) -> None:
        reached.append(sid)
        await gate.wait()

    monkeypatch.setattr(restarted.mgr, "stop_session", hang)
    # The startup or heartbeat pass is itself cancelled inside its budget wait.
    pass_task = asyncio.create_task(retry_pending_stops(restarted.mgr, budget=3_600))
    while sorted(reached) != sids:
        await asyncio.sleep(0)
    pass_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pass_task

    # Its reaches keep running, and the daemon still counts them as work in flight.
    reaches = {t for t in restarted.mgr._remote_reap_tasks if not t.done()}
    assert len(reaches) == len(sids)
    assert all(owned_passes.running(restarted.mgr, "pending_stop", sid) for sid in sids)
    gate.set()
    await asyncio.gather(*reaches)
    assert not restarted.mgr._remote_reap_tasks


@pytest.mark.asyncio
async def test_hanging_owed_stops_never_hold_up_the_heartbeat_or_queued_delivery(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    from agent_bridge import owned_passes
    from agent_bridge.heartbeat_loop import HeartbeatHooks, run_heartbeat_loop

    sids = await _owe_stops(restarted, 3)
    monkeypatch.setattr(owned_passes, "PASS_BUDGET_S", 0.05)
    reached: list[str] = []

    async def hang(_rec: Any, session: Session, **_kw: Any) -> bool:
        reached.append(session.session_id)  # each reach waits out _REACH_SECONDS (20s)
        await asyncio.sleep(3_600)
        return True

    monkeypatch.setattr(restarted.mgr, "_reattach_one", hang)
    delivered = asyncio.Event()
    # The step after recovery: queued delivery and the reapable refresh.
    monkeypatch.setattr(
        restarted.mgr, "refresh_host_reapable", AsyncMock(side_effect=lambda: delivered.set()),
    )
    hooks = HeartbeatHooks(
        interval=lambda: 0.0, idle_interval=lambda: 3_600.0,
        backoff=AsyncMock(return_value=False), recover_cold=AsyncMock(),
        maintenance_ready=lambda: True,
    )
    state = SimpleNamespace(cold_recovery_ready=False)
    loop = asyncio.create_task(run_heartbeat_loop(restarted.mgr, state, hooks))
    try:
        await asyncio.wait_for(delivered.wait(), timeout=2.0)
        await asyncio.sleep(0.2)  # later ticks start no second reach
        assert sorted(reached) == sids
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await owned_passes.cancel_all(restarted.mgr)
    index = restarted.mgr._host_index
    assert index is not None and all(is_pending(index.get(sid)) for sid in sids)
    restarted.committed.assert_not_called()


@pytest.mark.asyncio
async def test_the_startup_pass_reaches_owed_stops_within_its_budget(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import owned_passes

    sids = await _owe_stops(restarted, 3)
    reached: list[str] = []

    async def hang(sid: str, **_kw: Any) -> None:
        reached.append(sid)
        await asyncio.sleep(3_600)

    monkeypatch.setattr(restarted.mgr, "stop_session", hang)
    started = time.monotonic()
    await asyncio.wait_for(
        restarted.mgr.reattach_session_hosts(remote_recovery_timeout=0.2, recover_cold=False),
        timeout=2.0,
    )
    assert time.monotonic() - started < 1.0
    assert sorted(reached) == sids
    await owned_passes.cancel_all(restarted.mgr)
    index = restarted.mgr._host_index
    assert index is not None and all(is_pending(index.get(sid)) for sid in sids)


@pytest.mark.asyncio
async def test_a_hanging_held_queue_recovery_never_holds_up_the_others(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import owned_passes

    sids = _more_sessions(restarted, 3)
    monkeypatch.setattr(owned_passes, "PASS_BUDGET_S", 0.05)
    kicked: list[str] = []
    notified: list[str] = []

    async def kick(session: Session) -> None:
        kicked.append(session.session_id)
        if session.session_id == "s1":  # its recovery relaunch hangs
            await asyncio.sleep(3_600)

    async def notify(session: Session) -> None:
        notified.append(session.session_id)

    monkeypatch.setattr(restarted.mgr, "_kick_held_queue", kick)
    monkeypatch.setattr(restarted.mgr, "_notify_host_reapable", notify)

    await asyncio.wait_for(restarted.mgr.refresh_host_reapable(), timeout=2.0)
    assert sorted(kicked) == sids and sorted(notified) == sids
    await asyncio.wait_for(restarted.mgr.refresh_host_reapable(), timeout=2.0)
    assert kicked.count("s1") == 1 and kicked.count("s2") == 2  # never two per session
    assert await owned_passes.cancel_all(restarted.mgr) == 1


@pytest.mark.asyncio
async def test_a_resume_cancels_the_owed_turn_instead_of_resuming_it(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    submitted = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "submit_prompt", submitted)
    stops = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "stop_session", stops)
    restarted.session.background_recovery_enabled = True  # a resume re-enabled it

    # A resumed session no longer owes the stop; the retry leaves it alone.
    assert await retry_pending_stops(restarted.mgr) == 0
    stops.assert_not_awaited()
    assert await restarted.mgr._reattach_one(
        restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE, send_resume=True,
    )

    assert restarted.order == ["attach", "cancel"]
    submitted.assert_not_awaited()  # no "Resume" for the turn the stop was owed
    assert not is_pending(restarted.indexed())


@pytest.mark.asyncio
async def test_a_cancel_that_cannot_be_sent_keeps_the_owed_stop_for_the_next_reattach(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    submitted = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "submit_prompt", submitted)
    restarted.session.background_recovery_enabled = True
    real_cancel = restarted.host.cancelled

    def lost(*, force: bool = False) -> None:
        raise ConnectionResetError("transport lost")

    restarted.host.cancelled = lost  # type: ignore[method-assign]
    with pytest.raises(LaunchFencePendingError, match=r"\(stop\)"):
        await restarted.mgr._reattach_one(
            restarted.indexed(), restarted.session,
            new_status=SessionStatus.IDLE, send_resume=True,
        )
    # Nothing published: no prompt can reach the launch ahead of the cancel.
    assert restarted.session.client is None
    assert restarted.session.status is SessionStatus.STOPPED
    assert is_pending(restarted.indexed()) and restarted.host.turn is True
    submitted.assert_not_awaited()

    restarted.host.cancelled = real_cancel  # type: ignore[method-assign]
    assert await restarted.mgr._reattach_one(
        restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE, send_resume=True,
    )
    assert restarted.order == ["attach", "attach", "cancel"]
    assert not is_pending(restarted.indexed()) and restarted.host.turn is False
    submitted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "error"])
async def test_a_stop_mark_that_cannot_be_cleared_publishes_nothing_until_it_is(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    import agent_bridge.pending_stop as pending_stop

    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    submitted = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "submit_prompt", submitted)
    restarted.session.background_recovery_enabled = True
    real_mark = pending_stop.mark

    async def unclearable(manager: Any, session_id: str, rec: Any, value: bool) -> Any:
        if value is False:
            if failure == "refused":
                raise LaunchFencePendingError(session_id, "flush", standing=rec)
            raise OSError("index write failed")
        return await real_mark(manager, session_id, rec, value)

    monkeypatch.setattr(pending_stop, "mark", unclearable)
    with pytest.raises(LaunchFencePendingError):
        await restarted.mgr._reattach_one(
            restarted.indexed(), restarted.session,
            new_status=SessionStatus.IDLE, send_resume=True,
        )
    # The cancel was written, but the stop is still owed: nothing is published,
    # so no new turn starts that the next reattach's owed cancel would kill.
    assert restarted.order == ["attach", "cancel"] and restarted.host.turn is False
    assert restarted.session.client is None
    assert restarted.session.status is SessionStatus.STOPPED
    assert is_pending(restarted.indexed())

    monkeypatch.setattr(pending_stop, "mark", real_mark)
    assert await restarted.mgr._reattach_one(
        restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE, send_resume=True,
    )
    # The cancel is idempotent; only once the mark is cleared is the client published.
    assert restarted.order == ["attach", "cancel", "attach", "cancel"]
    assert not is_pending(restarted.indexed())
    assert restarted.session.client is restarted.clients[-1]
    assert cast(SessionStatus, restarted.session.status) is SessionStatus.IDLE
    submitted.assert_not_awaited()

    # A later reconnect owes nothing, so it never cancels the next turn.
    restarted.host.turn = True
    restarted.session.client = None
    assert await restarted.mgr._reattach_one(
        restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE,
    )
    assert restarted.order[-1] == "attach" and restarted.host.turn is True


@pytest.fixture
def admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from repository_policy import require_agent_hosting

    guest = tmp_path / "policy-checkout"
    (guest / ".git").mkdir(parents=True)

    async def query(_target: SpawnTarget, *, operation: str) -> dict[str, Any]:
        return {**require_agent_hosting(guest, operation=operation).to_dict(), "allowed": True}

    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)


async def _owed_after_its_turn_ended(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    """An owed stop whose turn already ended; the reattach's cancel write is held."""
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    restarted.host.turn = False  # nothing in flight: only the owed cancel guards it
    entered, release = asyncio.Event(), asyncio.Event()
    write = restarted.host.cancelled

    async def held(*, force: bool = False) -> None:
        entered.set()
        await release.wait()
        write(force=force)

    restarted.host.cancelled = held  # type: ignore[assignment,method-assign]

    async def send_prompt(_client: Any, prompt: str) -> dict[str, str]:
        restarted.order.append(f"prompt:{prompt}")
        return {"response_text": "", "stop_reason": "end_turn"}

    monkeypatch.setattr("agent_bridge.acp_client.AcpClient.send_prompt", send_prompt)
    return entered, release


async def _settled(session: Session) -> None:
    for _ in range(200):
        task = session._prompt_task
        if task is None or task.done():
            return
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", ["direct", "queued"])
async def test_no_prompt_reaches_a_resumed_launch_before_its_owed_cancel(
    restarted: _Restarted, admitted: None, monkeypatch: pytest.MonkeyPatch, submit: str,
) -> None:
    entered, release = await _owed_after_its_turn_ended(restarted, monkeypatch)
    mgr, session = restarted.mgr, restarted.session
    if submit == "queued":
        mgr._db.enqueue_prompt("s1", "earlier", time.time())

    async def resumed() -> Any:
        return await mgr.resume_session("s1", drain=False)

    async def submitted() -> Any:
        if submit == "direct":
            return await mgr.submit_prompt("s1", "raced")
        return await mgr.submit_or_queue_prompt("s1", "raced")

    resume = asyncio.create_task(resumed())
    await asyncio.wait_for(entered.wait(), timeout=5)
    raced = asyncio.create_task(submitted())
    for _ in range(50):
        await asyncio.sleep(0)

    # The cancel is owed and unwritten: no client, no IDLE, nothing sent.
    assert restarted.order == ["attach"]
    assert session.client is None and session.status is SessionStatus.STOPPED
    release.set()
    await asyncio.wait_for(resume, timeout=5)
    await asyncio.wait_for(raced, timeout=5)
    await _settled(session)
    if submit == "queued":
        await mgr._drain_pending_prompts(session)  # the heartbeat's held-queue kick
        await _settled(session)
        await mgr._drain_pending_prompts(session)
        await _settled(session)

    expected = ["prompt:raced"] if submit == "direct" else ["prompt:earlier", "prompt:raced"]
    sent = [step for step in restarted.order if not step.startswith("status:")]
    assert sent == ["attach", "cancel", *expected]
    assert not is_pending(restarted.indexed())


@pytest.mark.asyncio
async def test_an_agent_that_exits_before_the_owed_cancel_settles_the_launch(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    restarted.session.background_recovery_enabled = True
    reap = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "_reap_launch", reap)

    def exited(*, force: bool = False) -> None:
        restarted.streams.child_exit_code = 0
        raise ConnectionResetError("agent exited")

    restarted.host.cancelled = exited  # type: ignore[method-assign]

    assert not await restarted.mgr._reattach_one(
        restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE,
    )
    # The owed turn ended with its agent: the launch is settled, not left owed.
    reap.assert_awaited_once()
    assert restarted.session.client is None
    assert restarted.session.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_owing_and_settling_a_stop_never_stall_the_loop_on_a_contended_index(
    restarted: _Restarted, contended_host_index: Any,
) -> None:
    index = restarted.mgr._host_index
    restarted.reachable = False
    async with contended_host_index(index) as held:
        with pytest.raises(StopUnconfirmedError):
            await asyncio.wait_for(restarted.mgr.stop_session("s1"), timeout=10)
        assert held.released  # the owed mark waited for the lock off the loop
    assert is_pending(restarted.indexed())

    restarted.reachable = True
    restarted.session.background_recovery_enabled = True
    async with contended_host_index(index) as held:
        assert await asyncio.wait_for(restarted.mgr._reattach_one(
            restarted.indexed(), restarted.session, new_status=SessionStatus.IDLE,
        ), timeout=10)
        assert held.released  # and so did clearing it before the publish

    assert restarted.order == ["attach", "cancel"]
    assert not is_pending(restarted.indexed())
    assert restarted.session.status is SessionStatus.IDLE


@pytest.mark.asyncio
async def test_a_retry_that_loses_the_race_with_a_resume_leaves_it_to_the_resume(
    restarted: _Restarted,
) -> None:
    restarted.reachable = False
    with pytest.raises(StopUnconfirmedError):
        await restarted.mgr.stop_session("s1")
    restarted.reachable = True
    restarted.session.background_recovery_enabled = True  # resumed after the retry was picked

    await restarted.mgr.stop_session("s1", force=True, _pending_retry=True)

    assert restarted.order == [] and is_pending(restarted.indexed())
    restarted.committed.assert_not_called()


@pytest.mark.asyncio
async def test_a_reattach_without_an_owed_stop_never_cancels(restarted: _Restarted) -> None:
    assert await restarted.mgr._reattach_one(
        restarted.rec, restarted.session, new_status=SessionStatus.IDLE,
    )

    assert restarted.order == ["attach"] and restarted.host.turn is True


@pytest.mark.asyncio
async def test_a_stop_of_a_dormant_session_never_wakes_its_detached_host(
    restarted: _Restarted,
) -> None:
    restarted.session.background_recovery_enabled = False

    await restarted.mgr.stop_session("s1")

    assert restarted.order == [] and not restarted.clients
    assert restarted.session.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_launch_whose_agent_exited_has_no_turn_to_reach(restarted: _Restarted) -> None:
    restarted.child_alive = False

    await restarted.mgr.stop_session("s1")

    assert restarted.order == [] and not is_pending(restarted.indexed())
    assert restarted.session.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_local_host_gone_while_its_agent_runs_is_unconfirmed(
    restarted: _Restarted,
) -> None:
    restarted.host_alive = False

    with pytest.raises(StopUnconfirmedError, match="reap_host"):
        await restarted.mgr.stop_session("s1")

    assert restarted.order == [] and is_pending(restarted.indexed())


@pytest.mark.asyncio
async def test_a_retained_acquisition_owner_keeps_the_stop_unconfirmed(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acquisition_launch_owner.session_association",
        lambda _mgr, _session: object(),
    )

    with pytest.raises(StopUnconfirmedError, match="acquisition owner"):
        await restarted.mgr.stop_session("s1")

    assert restarted.order == [] and is_pending(restarted.indexed())


@pytest.mark.asyncio
async def test_an_unreachable_host_bounds_the_stop(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.pending_stop as pending_stop

    monkeypatch.setattr(pending_stop, "_REACH_SECONDS", 0.05)

    async def hang(*_a: Any, **_kw: Any) -> bool:
        await asyncio.sleep(10)
        return True

    monkeypatch.setattr(restarted.mgr, "_reattach_one", hang)

    with pytest.raises(StopUnconfirmedError, match="did not answer in time"):
        await asyncio.wait_for(restarted.mgr.stop_session("s1"), timeout=5)

    assert is_pending(restarted.indexed())


@pytest.mark.asyncio
async def test_an_interrupt_before_reattachment_fails_loud(restarted: _Restarted) -> None:
    with pytest.raises(StopUnconfirmedError, match=r"^interrupt_unconfirmed: s1: "):
        await restarted.mgr.interrupt_turn("s1")

    assert restarted.order == [] and restarted.session.background_recovery_enabled is True


@pytest.mark.asyncio
async def test_a_wedged_session_owed_a_stop_is_never_resynced(
    restarted: _Restarted, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.pending_stop import mark

    await mark(restarted.mgr, "s1", restarted.rec, True)
    restarted.session.status = SessionStatus.RUNNING
    resync = AsyncMock()
    monkeypatch.setattr(restarted.mgr, "resync_session", resync)

    assert await restarted.mgr.reconcile_wedged_running(now=time.time() + 10_000) == 0

    resync.assert_not_awaited()


def test_the_cli_reports_a_stop_the_daemon_could_not_confirm_as_unconfirmed() -> None:
    from agent_bridge import session_stop
    from agent_bridge.client import BridgeClientError

    class _Daemon:
        def get_session(self, _sid: str) -> dict[str, Any]:
            return {"status": "idle", "turn_count": 1}

        def stop_session(self, _sid: str, **_kw: Any) -> None:
            raise BridgeClientError(409, "stop_unconfirmed: s1: its Session Host did not answer")

    doc = session_stop.run_stop(_Daemon(), "s1")

    # Owed and retried by the daemon: not the busy refusal (exit 75).
    assert doc["outcome"] == "unconfirmed" and "did not answer" in doc["error"]
