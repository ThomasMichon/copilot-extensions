"""Idle-session reaper + subscriber tracking (#1826, ownership inversion).

The bridge owns session process lifetime by connection + state: an idle,
unwatched session past the TTL is stopped -- freeing its Copilot child while
staying resumable (fresh child + load_session replay). It never touches a
running/mid-turn session (goal 1), one with a live subscriber, or one hosting
active background sub-agents. A front (Neuron Forge) therefore need only
connect/disconnect and never reaps for resource reasons.
"""

from __future__ import annotations

import time
import asyncio
import dataclasses
from unittest.mock import AsyncMock, MagicMock, Mock
from types import SimpleNamespace

import pytest

from agent_bridge import owned_workspace
from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.db import Database
from agent_bridge.models import SessionStatus
from agent_bridge.runtime_custody import RuntimeAdmission
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import Session, SessionBusyError, SessionManager
from agent_bridge.session_resume import _NATIVE_OWNER_CALLER_PREFIX
from agent_bridge.transport import SpawnTarget
from test_runtime_custody import enrolled


def _mgr(tmp_path, *, ttl: float = 0.0) -> SessionManager:
    db = Database(tmp_path / "reap.db")
    return SessionManager(
        db,
        session_host_state_dir=str(tmp_path / "hosts"),
        idle_reap_ttl_seconds=ttl,
    )


def _session(
    mgr: SessionManager,
    sid: str = "s1",
    *,
    status: SessionStatus = SessionStatus.IDLE,
    idle_for: float = 0.0,
    subscribers: int = 0,
    background: bool = False,
    turns: int = 1,
    runtime_admission: RuntimeAdmission | None = None,
) -> Session:
    s = Session(sid, sid, SpawnTarget(type="local", cwd="/tmp/x"))
    s.status = status
    s.turn_count = turns  # >=1 => has resumable state
    s.updated_at = time.time() - idle_for
    s.subscriber_count = subscribers
    s.acp_session_id = f"native-{sid}"
    if background:
        client = MagicMock()
        client.has_active_background_tasks = True
        s.client = client
    mgr._sessions[sid] = s
    mgr.db.create_session(
        sid, sid, None, s.target.cwd, s.target.type, status.value, s.updated_at,
        acp_session_id=s.acp_session_id, target_json=s.target.to_json(),
        runtime_admission=runtime_admission,
    )
    return s


# -- subscriber tracking --------------------------------------------------

def test_add_remove_subscriber_counts(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    _session(mgr, "s1", subscribers=0)
    mgr.add_subscriber("s1")
    mgr.add_subscriber("s1")
    assert mgr._sessions["s1"].subscriber_count == 2
    mgr.remove_subscriber("s1")
    assert mgr._sessions["s1"].subscriber_count == 1
    mgr.remove_subscriber("s1")
    assert mgr._sessions["s1"].subscriber_count == 0
    # clamp at zero
    mgr.remove_subscriber("s1")
    assert mgr._sessions["s1"].subscriber_count == 0


def test_remove_last_subscriber_resets_idle_clock(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    s = _session(mgr, "s1", subscribers=1, idle_for=1000)
    mgr.remove_subscriber("s1")
    # touch() on the last unsubscribe starts the idle-reap TTL from *now*.
    assert time.time() - s.updated_at < 5


def test_subscriber_ops_on_unknown_session_are_noops(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    mgr.add_subscriber("nope")
    mgr.remove_subscriber("nope")  # must not raise


# -- idle reaper decision matrix ------------------------------------------

@pytest.mark.asyncio
async def test_reaper_disabled_when_ttl_zero(tmp_path) -> None:
    mgr = _mgr(tmp_path, ttl=0)
    _session(mgr, "s1", idle_for=99999)
    assert await mgr.sweep_idle_sessions() == 0
    assert mgr._sessions["s1"].status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_stops_idle_unwatched_past_ttl_and_reaps_host(
    tmp_path, monkeypatch
) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    reasons: list[str] = []
    monkeypatch.setattr(
        mgr, "_reap_host_record", lambda rec, reason: reasons.append(reason)
    )
    s = _session(mgr, "s1", idle_for=120, subscribers=0)
    mgr._host_index.register(
        HostRecord(session_id="s1", port=1, host_pid=1, child_pid=1)
    )

    assert await mgr.sweep_idle_sessions() == 1
    assert s.status == SessionStatus.STOPPED  # resumable, not ended
    assert reasons  # the Copilot child was reaped (freed), not merely detached


@pytest.mark.asyncio
async def test_reaper_skips_watched_session(tmp_path) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, "s1", idle_for=120, subscribers=1)
    assert await mgr.sweep_idle_sessions() == 0
    assert s.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_skips_within_ttl(tmp_path) -> None:
    mgr = _mgr(tmp_path, ttl=600)
    s = _session(mgr, "s1", idle_for=120)
    assert await mgr.sweep_idle_sessions() == 0
    assert s.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_never_touches_running_session(tmp_path) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, "s1", status=SessionStatus.RUNNING, idle_for=99999)
    assert await mgr.sweep_idle_sessions() == 0
    assert s.status == SessionStatus.RUNNING


@pytest.mark.asyncio
async def test_reaper_skips_active_background_tasks(tmp_path) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, "s1", idle_for=99999, background=True)
    assert await mgr.sweep_idle_sessions() == 0
    assert s.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_ends_orphaned_zero_turn_session(tmp_path, monkeypatch) -> None:
    # A 0-turn session has no conversation a fresh child could load_session, so a
    # stop would strand an unresumable row holding its Host: the orphan is ended.
    mgr = _mgr(tmp_path, ttl=60)
    reap = Mock(side_effect=lambda rec, _reason: mgr._host_index.remove(rec.session_id))
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    _session(mgr, "s1", idle_for=99999, turns=0)
    mgr._host_index.register(HostRecord(session_id="s1", port=1, host_pid=1, child_pid=1))

    assert await mgr.sweep_idle_sessions() == 1
    reap.assert_called_once()  # its Host was reaped with it
    assert mgr._host_index.get("s1") is None
    assert mgr.get_session("s1") is None


def _embody(mgr: SessionManager, sid: str = "s1") -> None:
    """A provider embodiment: a 0-turn session that resumes by reattaching its Host."""
    mgr.db.execute_write(
        "INSERT INTO provider_embodiments (key_digest, facts_digest, state, session_id) "
        "VALUES (?, ?, ?, ?)", (f"key-{sid}", "facts", "bound", sid),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [
    "within-ttl", "subscriber", "pending-prompt", "provider-embodiment", "native-owner",
    "allocation", "recovery-held", "runtime-custody",
])
async def test_reaper_keeps_guarded_zero_turn_session(tmp_path, monkeypatch, guard) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    admission = enrolled(mgr.db)[2] if guard == "runtime-custody" else None
    s = _session(
        mgr, "s1", idle_for=10 if guard == "within-ttl" else 120, turns=0,
        subscribers=1 if guard == "subscriber" else 0, runtime_admission=admission,
    )
    if guard == "pending-prompt":
        mgr.db.enqueue_prompt("s1", "queued", time.time())
    elif guard == "provider-embodiment":
        _embody(mgr)
    elif guard == "native-owner":
        s.target = dataclasses.replace(s.target, worktree_id="wt1")
        s.caller_id = _NATIVE_OWNER_CALLER_PREFIX + "wt1"
    elif guard == "allocation":
        monkeypatch.setattr(owned_workspace, "retains_allocation", lambda _s: True)
    elif guard == "recovery-held":
        monkeypatch.setattr(mgr.db, "retained_recovery_held", lambda _sid: True)
    end = AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)

    assert await mgr.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    assert mgr._sessions["s1"] is s and s.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_keeps_zero_turn_direct_ssh_session(tmp_path, monkeypatch) -> None:
    # A process-owned direct SSH session has no Host record yet is not local: never ended.
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, "s1", idle_for=120, turns=0)
    s.target = SpawnTarget(type="ssh", cwd="/tmp/x")
    end = AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)

    assert await mgr.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    assert mgr._sessions["s1"] is s and s.status == SessionStatus.IDLE


def _v2_facade(
    monkeypatch, *, turns: int = 0, acp: str | None = "native-v1", idle_for: float = 120.0,
    subscribers: int = 0, pending: int = 0, spy_end: bool = True,
) -> tuple[CoreV2SessionFacade, AsyncMock, AsyncMock]:
    """A ``core_v2`` facade holding one idle local session, its end/stop spied."""
    rec = SimpleNamespace(
        session_id="v1", state=SessionState.IDLE, venue_id="local", turn_count=turns,
        acp_session_id=acp, updated_at=time.time() - idle_for,
    )
    registry = MagicMock()
    registry.get.return_value = rec
    registry.list_all.return_value = [rec]
    registry.count_pending_prompts.return_value = pending
    registry.peek_next_admitted_turn.return_value = None
    registry.list_pending_receipt_turns.return_value = []
    engine = MagicMock()
    engine.get_actor.return_value = None
    legacy = SimpleNamespace(
        sweep_idle_sessions=AsyncMock(return_value=0), _idle_reap_ttl_seconds=60.0,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy, engine=engine, registry=registry, transport_factory=MagicMock(),
    )
    facade._subscriber_state_for("v1").subscriber_count = subscribers
    monkeypatch.setattr(facade, "_has_active_turn_task", lambda _sid: False)
    monkeypatch.setattr(facade, "_oldest_legacy_managed_created_at", lambda _sid: None)
    end, stop = AsyncMock(), AsyncMock()
    if spy_end:
        monkeypatch.setattr(facade, "end_session_if_idle", end)
    monkeypatch.setattr(facade, "stop_session", stop)
    return facade, end, stop


@pytest.mark.asyncio
@pytest.mark.parametrize(("turns", "acp"), [(0, "native-v1"), (1, None)])
async def test_v2_reaper_ends_orphaned_zero_turn_session(monkeypatch, turns, acp) -> None:
    facade, end, stop = _v2_facade(monkeypatch, turns=turns, acp=acp)
    assert await facade.sweep_idle_sessions() == 1
    end.assert_awaited_once()
    assert end.await_args is not None
    assert end.await_args.args == ("v1",)
    busy = end.await_args.kwargs["extra_busy_check"]
    assert busy() is False  # still an eligible orphan
    facade.add_subscriber("v1")
    assert busy() is True  # a late subscriber disqualifies it at the stop decision
    stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_v2_end_rechecks_orphan_after_passive_reattach(monkeypatch) -> None:
    # SSE registration takes no turn lock: a subscriber attaching while the real
    # end_session_if_idle awaits its passive Host probe (which finds the Host
    # ABSENT) must still keep the watched session from being ended.
    facade, _end, _stop = _v2_facade(monkeypatch, spy_end=False)

    async def try_reattach(*, passive: bool) -> None:
        await asyncio.sleep(0)
        facade.add_subscriber("v1")
        actor.state = SessionState.STOPPED
        return None

    async def stop_if_idle(*, dedup_key=None, extra_busy_check=None) -> SimpleNamespace:
        if extra_busy_check is not None and extra_busy_check():
            raise SessionBusyError("v1", [])
        return actor.snapshot()

    actor = SimpleNamespace(
        driver=None, state=SessionState.IDLE, try_reattach=try_reattach,
        stop_if_idle=stop_if_idle,
    )
    actor.snapshot = lambda: SimpleNamespace(state=actor.state)
    retire = Mock()
    monkeypatch.setattr(facade, "_ensure_actor_for_record", AsyncMock(return_value=actor))
    monkeypatch.setattr(facade, "_reconcile_pending_receipt_turns", lambda _sid: None)
    monkeypatch.setattr(facade, "_active_background_tasks", lambda _actor: [])
    monkeypatch.setattr(facade, "_is_adopted_turn_live", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, "_retire_ended_session", retire)

    assert await facade.sweep_idle_sessions() == 0
    retire.assert_not_called()
    facade._registry.remove_session.assert_not_called()
    assert actor.state is SessionState.STOPPED  # the Host probe really ran


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["within-ttl", "subscriber", "pending-prompt"])
async def test_v2_reaper_keeps_guarded_zero_turn_session(monkeypatch, guard) -> None:
    facade, end, stop = _v2_facade(
        monkeypatch, idle_for=10 if guard == "within-ttl" else 120,
        subscribers=1 if guard == "subscriber" else 0,
        pending=1 if guard == "pending-prompt" else 0,
    )
    assert await facade.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_v2_reaper_skips_zero_turn_session_with_held_turn_lock(monkeypatch) -> None:
    # A held turn lock (e.g. a resync) may change subscribers or TTL: skip, do not queue.
    facade, end, stop = _v2_facade(monkeypatch)
    lock = facade._turn_lock_for("v1")
    await lock.acquire()
    try:
        assert await facade.sweep_idle_sessions() == 0
    finally:
        lock.release()
    end.assert_not_awaited()
    stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_reaper_does_not_invert_reattach_prompt_locks(tmp_path, monkeypatch) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, idle_for=120)
    lifecycle_entered, turn_entered = asyncio.Event(), asyncio.Event()

    class ObservedTurnLock(asyncio.Lock):
        async def __aenter__(self) -> None:
            await super().__aenter__()
            turn_entered.set()

    s._turn_start_lock = ObservedTurnLock()
    prompt = AsyncMock(return_value=0)
    stop = AsyncMock(wraps=mgr.stop_session)
    monkeypatch.setattr(mgr, "_submit_prompt_locked", prompt)
    monkeypatch.setattr(mgr, "stop_session", stop)

    async def reattach(_rec, session, *, new_status, send_resume):
        assert session is s and send_resume
        assert session._lifecycle_lock.locked()
        lifecycle_entered.set()
        await turn_entered.wait()
        await mgr.submit_prompt(session.session_id, "Synthetic reattach resume.")
        return True

    monkeypatch.setattr(mgr, "_reattach_one", reattach)
    rec = SimpleNamespace(session_id=s.session_id, boundary="local", resume_on_reattach=True)
    recovery = asyncio.create_task(mgr._reattach_or_note_failure(
        rec, s, keep=SessionStatus.IDLE, codespace_availability={}, now=time.time(),
    ))
    await asyncio.wait_for(lifecycle_entered.wait(), 1)
    sweep = asyncio.create_task(mgr.sweep_idle_sessions())
    recovered, reaped = await asyncio.wait_for(asyncio.gather(recovery, sweep), 1)
    assert recovered is True and reaped == 0
    prompt.assert_awaited_once()
    stop.assert_not_awaited()
    assert not s._turn_start_lock.locked() and not s._lifecycle_lock.locked()
    assert s.status == SessionStatus.IDLE and s.background_recovery_enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("captured", [False, True])
async def test_idle_reaper_preserves_original_native_custody(tmp_path, monkeypatch, captured):
    mgr = _mgr(tmp_path, ttl=60)
    owner, _producer, admission = enrolled(mgr.db)
    s = _session(mgr, idle_for=120, runtime_admission=admission)
    if captured:
        s._native_turn_transport = object()
    mgr._host_index.register(HostRecord(session_id=s.session_id, port=1, host_pid=1, child_pid=1))
    stop = AsyncMock(wraps=mgr.stop_session)
    reap = Mock()
    monkeypatch.setattr(mgr, "stop_session", stop)
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    before = mgr.db.runtime_epoch(owner)
    assert not mgr._host_reapable(s)
    assert await mgr.sweep_idle_sessions() == 0
    stop.assert_not_awaited()
    reap.assert_not_called()
    assert s.status == SessionStatus.IDLE
    assert mgr._host_index.get(s.session_id) is not None
    assert mgr.db.runtime_epoch(owner) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn-lock", "lifecycle-lock", "final-reap"])
async def test_idle_reaper_rechecks_custody_after_scheduling(tmp_path, monkeypatch, boundary):
    mgr = _mgr(tmp_path, ttl=60)
    s = _session(mgr, idle_for=120)
    mgr._host_index.register(HostRecord(session_id=s.session_id, port=1, host_pid=1, child_pid=1))
    reap = Mock()
    quiesce = AsyncMock()
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    monkeypatch.setattr(mgr, "_quiesce_session", quiesce)
    if boundary == "final-reap":
        async def acquire_during_quiesce(*_args, **_kwargs):
            s._native_turn_transport = object()
        quiesce.side_effect = acquire_during_quiesce
        assert await mgr.sweep_idle_sessions() == 0
    else:
        lock = s._turn_start_lock if boundary == "turn-lock" else s._lifecycle_lock
        entered = asyncio.Event()
        if boundary == "lifecycle-lock":
            request_stop = mgr.db.request_cold_recovery_stop
            def requested(*args, **kwargs):
                entered.set()
                return request_stop(*args, **kwargs)
            monkeypatch.setattr(mgr.db, "request_cold_recovery_stop", requested)
        await lock.acquire()
        async def stop_after_turn_lock() -> None:
            async with s._turn_start_lock:
                await mgr.stop_session(s.session_id, reap_host=True, _automatic_reap=True)

        task = asyncio.create_task(
            mgr.sweep_idle_sessions() if boundary == "turn-lock" else stop_after_turn_lock(),
        )
        try:
            if boundary == "turn-lock":
                await asyncio.sleep(0)
            else:
                await asyncio.wait_for(entered.wait(), 5)
            s._native_turn_transport = object()
        finally:
            lock.release()
        if boundary == "turn-lock":
            assert await asyncio.wait_for(task, 5) == 0
        else:
            from agent_bridge.runtime_custody import RuntimeCustodyError

            with pytest.raises(RuntimeCustodyError, match="Automatic Host reaping"):
                await asyncio.wait_for(task, 5)
        quiesce.assert_not_awaited()
    reap.assert_not_called()
    assert mgr._host_index.get(s.session_id) is not None


# -- dormant STOPPED Session Host backstop --------------------------------

def _dormant(
    mgr: SessionManager, monkeypatch, *, idle_for: float = 120.0, boundary: str = "local",
    extra: dict | None = None, runtime_admission: RuntimeAdmission | None = None,
) -> tuple[Session, Mock]:
    """A plainly stopped session whose local Session Host outlived its stop."""
    s = _session(
        mgr, status=SessionStatus.STOPPED, idle_for=idle_for,
        runtime_admission=runtime_admission,
    )
    s.background_recovery_enabled = False
    mgr._host_index.register(HostRecord(
        session_id=s.session_id, port=1, host_pid=1, child_pid=1, boundary=boundary,
        extra=dict(extra or {}),
    ))
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    reap = Mock(side_effect=lambda rec, _reason: mgr._host_index.remove(rec.session_id))
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    monkeypatch.setattr(mgr, "stop_session", AsyncMock())
    return s, reap


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "turns"), [
    ({}, 1), ({"hosted_transport": True}, 1), ({}, 0),
])
async def test_reaper_frees_dormant_stopped_local_host(
    tmp_path, monkeypatch, extra, turns,
) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    s, reap = _dormant(mgr, monkeypatch, extra=extra)
    s.turn_count = turns  # an unprotected 0-turn Host owes no reattach either

    assert await mgr.sweep_idle_sessions() == 1
    reap.assert_called_once()
    assert reap.call_args.args[1] == "dormant stopped reap"
    mgr.stop_session.assert_not_awaited()  # already stopped: no second stop
    # The Host is gone, so a resume cannot reattach it: it starts a fresh child
    # and load_session replays the persisted conversation.
    assert mgr._host_index.get(s.session_id) is None
    assert s.status == SessionStatus.STOPPED
    assert not s._lifecycle_lock.locked()
    assert await mgr.sweep_idle_sessions() == 0  # nothing left to reap


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [
    "redeploy-detach", "zero-turn-embodiment", "within-ttl", "subscriber", "pending-stop",
    "retiring", "lifecycle-lock", "turn-lock", "native-transport", "runtime-custody",
    "remote-boundary", "attached-client",
])
async def test_reaper_keeps_guarded_dormant_stopped_host(tmp_path, monkeypatch, guard) -> None:
    mgr = _mgr(tmp_path, ttl=60)
    admission = enrolled(mgr.db)[2] if guard == "runtime-custody" else None
    s, reap = _dormant(
        mgr, monkeypatch,
        idle_for=10 if guard == "within-ttl" else 120,
        boundary="ssh" if guard == "remote-boundary" else "local",
        extra={"pending-stop": {"pending_stop": True}, "retiring": {"retiring": True}}.get(guard),
        runtime_admission=admission,
    )
    if guard == "redeploy-detach":
        s.background_recovery_enabled = True
    elif guard == "zero-turn-embodiment":
        s.turn_count = 0  # a 0-turn provider embodiment resumes by reattaching its Host
        _embody(mgr, s.session_id)
    elif guard == "subscriber":
        s.subscriber_count = 1
    elif guard == "native-transport":
        s._native_turn_transport = object()
    elif guard == "attached-client":
        s.client = MagicMock(has_active_background_tasks=False)
    held = {"lifecycle-lock": s._lifecycle_lock, "turn-lock": s._turn_start_lock}.get(guard)
    if held is not None:
        await held.acquire()
    try:
        assert await mgr.sweep_idle_sessions() == 0
    finally:
        if held is not None:
            held.release()
    reap.assert_not_called()
    mgr.stop_session.assert_not_awaited()
    assert mgr._host_index.get(s.session_id) is not None
    assert s.status == SessionStatus.STOPPED