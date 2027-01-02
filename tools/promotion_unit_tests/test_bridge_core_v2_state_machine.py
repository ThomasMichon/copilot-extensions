"""Promotion-gated functional & invariant tests for ``agent-bridge`` ``core_v2`` state machine.

Exercises the real ``OperationStore``, ``AsyncOperationCoordinator``, ``SessionActor``,
``SessionEngine``, ``RegistrationReconciler``, and ``session_activity`` quiescence
contracts in-process using a socket-free deterministic event loop so every PR and
``dev -> main`` promotion validates these behaviors without flakiness.
"""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field
import heapq
import importlib
from pathlib import Path
import sqlite3
import sys
import types
from typing import Any, TypeVar

import pytest

ROOT = Path(__file__).resolve().parents[2]
_T = TypeVar("_T")
_BOOT_ID = "11111111-1111-1111-1111-111111111111"


def _load_source_module(monkeypatch: pytest.MonkeyPatch, name: str, rel_path: str) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class _StubSessionBusyError(RuntimeError):
    def __init__(self, session_id: str, busy_items: list[str] | None = None) -> None:
        super().__init__(f"session {session_id} busy: {busy_items}")
        self.session_id = session_id
        self.busy_items = list(busy_items or [])


@pytest.fixture(autouse=True)
def _bridge_core_v2_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load pure ``agent_bridge.core_v2`` & ``session_activity`` without native ctypes/SSH modules."""
    pkg = types.ModuleType("agent_bridge")
    pkg.__path__ = [str(ROOT / "plugins/agent-bridge/src/agent_bridge")]
    monkeypatch.setitem(sys.modules, "agent_bridge", pkg)

    core_pkg = types.ModuleType("agent_bridge.core_v2")
    core_pkg.__path__ = [str(ROOT / "plugins/agent-bridge/src/agent_bridge/core_v2")]
    monkeypatch.setitem(sys.modules, "agent_bridge.core_v2", core_pkg)

    sh_pkg = types.ModuleType("agent_bridge.session_host")
    setattr(
        sh_pkg,
        "far_side_client",
        types.SimpleNamespace(ATTACH_TIMEOUT_S=10.0, Attachment=Any, AttachRefusedError=RuntimeError),
    )
    setattr(
        sh_pkg,
        "far_side_v2",
        types.SimpleNamespace(AttachRefusedError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "agent_bridge.session_host", sh_pkg)

    tr_stub = types.ModuleType("agent_bridge.transport")
    setattr(tr_stub, "SpawnTarget", type("SpawnTarget", (), {}))
    monkeypatch.setitem(sys.modules, "agent_bridge.transport", tr_stub)

    sm_stub = types.ModuleType("agent_bridge.session_manager")
    setattr(sm_stub, "SessionBusyError", _StubSessionBusyError)
    monkeypatch.setitem(sys.modules, "agent_bridge.session_manager", sm_stub)

    base = "plugins/agent-bridge/src/agent_bridge/"
    for mod_name, rel in (
        ("agent_bridge.session_status", base + "session_status.py"),
        ("agent_bridge.session_activity", base + "session_activity.py"),
        ("agent_bridge.core_v2.operations", base + "core_v2/operations.py"),
        ("agent_bridge.core_v2.transports", base + "core_v2/transports.py"),
        ("agent_bridge.core_v2.reconciler", base + "core_v2/reconciler.py"),
        ("agent_bridge.core_v2.actor_types", base + "core_v2/actor_types.py"),
        ("agent_bridge.core_v2.actor_lifecycle", base + "core_v2/actor_lifecycle.py"),
        ("agent_bridge.core_v2.actor", base + "core_v2/actor.py"),
        ("agent_bridge.core_v2.engine", base + "core_v2/engine.py"),
    ):
        _load_source_module(monkeypatch, mod_name, rel)


def _mod(name: str) -> Any:
    return importlib.import_module(name)


class _DeterministicLoop(asyncio.BaseEventLoop):
    """Socket-free, thread-free event loop for deterministic in-process unit testing."""

    _ready: Any
    _scheduled: Any
    _clock_resolution: float

    def __init__(self) -> None:
        super().__init__()
        self._now = 0.0

    def time(self) -> float:
        return self._now

    def _write_to_self(self) -> None:
        return None

    def _process_events(self, event_list: Any) -> None:
        return None

    def run_in_executor(self, executor: Any, func: Any, *args: Any) -> asyncio.Future[Any]:  # type: ignore[override]
        fut: asyncio.Future[Any] = self.create_future()
        try:
            fut.set_result(func(*args))
        except BaseException as exc:
            fut.set_exception(exc)
        return fut

    def _run_once(self) -> None:
        if not self._ready and self._scheduled:
            while self._scheduled and self._scheduled[0]._cancelled:
                heapq.heappop(self._scheduled)
            if self._scheduled:
                when = self._scheduled[0]._when
                if when > self._now:
                    self._now = when
        end_time = self._now + self._clock_resolution
        while self._scheduled:
            handle = self._scheduled[0]
            if handle._when >= end_time:
                break
            handle = heapq.heappop(self._scheduled)
            handle._scheduled = False
            self._ready.append(handle)
        count = len(self._ready)
        for _ in range(count):
            handle = self._ready.popleft()
            if not handle._cancelled:
                handle._run()


def _run(coro: Coroutine[Any, Any, _T]) -> _T:
    loop = _DeterministicLoop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        finally:
            loop.close()
            asyncio.set_event_loop(None)


@dataclass
class _FakeTransport:
    venue_id: str = "local:unit"
    awake: bool | None = True
    live_regs: list[Any] = field(default_factory=list)
    launch_count: int = 0
    stop_count: int = 0
    list_calls: int = 0
    capabilities: Any = field(default_factory=lambda: _mod("agent_bridge.core_v2.transports").VenueCapabilities())

    async def is_target_awake(self) -> bool | None:
        return self.awake

    async def list_registrations(self, session_id: str) -> list[Any]:
        self.list_calls += 1
        return [r for r in self.live_regs if r.session_id == session_id]

    async def list_registrations_for_end(self, session_id: str) -> list[Any]:
        return await self.list_registrations(session_id)

    async def open_tunnel(self, reg: Any) -> Any:
        return _mod("agent_bridge.core_v2.transports").DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> Any:
        self.launch_count += 1
        reg_cls = _mod("agent_bridge.core_v2.transports").HostRegistration
        reg = reg_cls(session_id, launch_id, 52000 + self.launch_count, 4242, 10, _BOOT_ID)
        self.live_regs = [r for r in self.live_regs if r.session_id != session_id] + [reg]
        return reg

    async def stop_host(self, reg: Any) -> bool:
        self.stop_count += 1
        self.live_regs = [r for r in self.live_regs if r.session_id != reg.session_id]
        return True


class _FakeDriver:
    def __init__(
        self,
        connected: Any,
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self._connected = connected
        self._gate = gate
        self._started = started
        self.last_acked = 0
        self.prompts: list[str] = []
        self.interrupted = 0
        self.closed = False

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            await self._gate.wait()
        self.last_acked += 1
        self.prompts.append(prompt)
        return {"prompt": prompt, "seq": self.last_acked}

    async def interrupt(self, *, force: bool = False) -> None:
        self.interrupted += 1

    async def close(self) -> None:
        self.closed = True
        await self._connected.close()


async def _attach_ok(_host: str, _port: int, _reg: Any, _target: Any) -> Any:
    return types.SimpleNamespace(
        client=types.SimpleNamespace(close=lambda: asyncio.sleep(0)),
        hello=types.SimpleNamespace(max_seq=0, child_pid=4242),
    )


def test_operation_coordinator_deduplicates_converges_and_rejects_payload_mismatch(tmp_path: Path) -> None:
    ops = _mod("agent_bridge.core_v2.operations")
    store = ops.OperationStore(tmp_path / "ops.db")
    coordinator = ops.AsyncOperationCoordinator(store)
    calls = 0

    async def scenario() -> None:
        nonlocal calls
        gate = asyncio.Event()

        async def work() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"count": calls}

        t1 = asyncio.create_task(
            coordinator.run(
                scope="s1", dedup_key="k-same", kind="submit", payload={"prompt": "hello"}, fn=work,
            ),
        )
        t2 = asyncio.create_task(
            coordinator.run(
                scope="s1", dedup_key="k-same", kind="submit", payload={"prompt": "hello"}, fn=work,
            ),
        )
        await asyncio.sleep(0)
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert calls == 1
        assert r1.record.result == {"count": 1}
        assert r2.record.result == {"count": 1}

        replay = await coordinator.run(
            scope="s1", dedup_key="k-same", kind="submit", payload={"prompt": "hello"}, fn=work,
        )
        assert calls == 1
        assert replay.executed is False
        assert replay.record.result == {"count": 1}

        with pytest.raises(ops.OperationConflictError):
            await coordinator.run(
                scope="s1", dedup_key="k-same", kind="submit", payload={"prompt": "different"}, fn=work,
            )

    _run(scenario())


@pytest.mark.parametrize("pending", [False, True])
def test_keyed_idle_absence_does_not_stop_a_later_host(tmp_path: Path, pending: bool) -> None:
    async def scenario() -> None:
        engine = _mod("agent_bridge.core_v2.engine").SessionEngine(tmp_path / "engine.db", driver_factory=_FakeDriver)
        sid, key = "conditional-absent-end", "old-end-key"
        transport = _FakeTransport()
        try:
            actor = engine.register_session(session_id=sid, transport=transport, secret_hex="a" * 64)
            assert await actor.try_reattach(passive=True) is None and actor.last_reattach_absent
            if pending:
                engine._store.acquire(scope=f"session:{sid}", dedup_key=key, kind="end-stop", payload={"launch_id": None})
            later = await transport.launch(session_id=sid, launch_id="b" * 32, secret_hex="a" * 64)
            with pytest.raises(RuntimeError, match="session-end-target-unconfirmed"):
                await actor._stop_for_end(dedup_key=key, launch_id=None, admit=lambda: None, if_idle=True)
            assert transport.live_regs == [later] and transport.stop_count == 0
        finally:
            await engine.shutdown()

    _run(scenario())


def test_reconcile_completed_end_after_actor_restart_never_stops_replacement(tmp_path: Path) -> None:
    async def scenario() -> None:
        state = _mod("agent_bridge.core_v2.actor_types").SessionState
        engine = _mod("agent_bridge.core_v2.engine").SessionEngine(tmp_path / "engine.db", driver_factory=_FakeDriver)
        sid, original = "restored-ended-session", "a" * 32
        transport = _FakeTransport()
        try:
            actor = engine.register_session(
                session_id=sid, transport=transport, secret_hex="a" * 64,
                launch_id=original, initial_state=state.DISCONNECTED,
            )
            later = await transport.launch(session_id=sid, launch_id="b" * 32, secret_hex="a" * 64)
            with pytest.raises(RuntimeError, match="session-end-launch-changed"):
                await actor._reconcile_ended_launch(original)
            assert actor.snapshot().launch_id == original and transport.live_regs == [later]
            transport.live_regs.clear()
            stopped = await actor._reconcile_ended_launch(original)
            assert stopped.state is state.STOPPED and stopped.launch_id is None and transport.stop_count == 0
        finally:
            await engine.shutdown()

    _run(scenario())


def test_stopped_receipt_refuses_while_real_passive_attach_owns_startup(tmp_path: Path) -> None:
    async def scenario() -> None:
        state = _mod("agent_bridge.core_v2.actor_types").SessionState
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_attach(_host: Any, _port: Any, _reg: Any, _target: Any) -> object:
            entered.set()
            await release.wait()
            return object()

        reconciler = _mod("agent_bridge.core_v2.reconciler").RegistrationReconciler(attach_fn=hold_attach)
        engine = _mod("agent_bridge.core_v2.engine").SessionEngine(
            tmp_path / "engine.db", driver_factory=_FakeDriver, reconciler=reconciler,
        )
        sid, original = "held-passive-attach", "c" * 32
        transport = _FakeTransport()
        try:
            actor = engine.register_session(
                session_id=sid, transport=transport, secret_hex="a" * 64,
                launch_id=original, initial_state=state.DISCONNECTED,
            )
            # Reconciliation has already selected this registration; the next
            # authority listing is empty until the held attachment returns.
            await transport.launch(session_id=sid, launch_id=original, secret_hex="a" * 64)
            attach = asyncio.create_task(actor.try_reattach(passive=True))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                transport.live_regs.clear()
                assert actor._ensure_lock.locked() and not actor.is_starting
                with pytest.raises(RuntimeError, match="session-end-launch-changed"):
                    await actor._reconcile_ended_launch(original)
                assert actor.snapshot().launch_id == original and actor.snapshot().state is state.DISCONNECTED
                assert actor.driver is None and actor._registration is None and transport.stop_count == 0
            finally:
                release.set()
                await attach
        finally:
            await engine.shutdown()

    _run(scenario())


def test_session_actor_four_state_transitions_fifo_order_and_idempotent_stop(tmp_path: Path) -> None:
    actor_types = _mod("agent_bridge.core_v2.actor_types")
    engine_mod = _mod("agent_bridge.core_v2.engine")
    reconciler_mod = _mod("agent_bridge.core_v2.reconciler")
    SessionState = actor_types.SessionState

    drivers: list[_FakeDriver] = []

    async def scenario() -> None:
        gate = asyncio.Event()
        started = asyncio.Event()
        transport = _FakeTransport()

        def make_driver(conn: Any) -> _FakeDriver:
            drv = _FakeDriver(conn, gate=gate, started=started)
            drivers.append(drv)
            return drv

        engine = engine_mod.SessionEngine(
            tmp_path / "ops.db",
            reconciler=reconciler_mod.RegistrationReconciler(attach_fn=_attach_ok),
            driver_factory=make_driver,
        )
        actor = engine.register_session(
            session_id="s-life",
            transport=transport,
            secret_hex="ab" * 32,
            initial_state=SessionState.STOPPED,
        )
        assert actor.snapshot().state is SessionState.STOPPED

        snap = await actor.ensure(dedup_key="create-1")
        assert snap.state is SessionState.IDLE
        assert transport.launch_count == 1

        # Concurrent matching ensure converges onto the single live host.
        snap_again = await actor.ensure(dedup_key="create-1")
        assert snap_again.launch_id == snap.launch_id
        assert transport.launch_count == 1

        # Distinct concurrent prompts queue FIFO while matching dedup_key converges.
        t1 = asyncio.create_task(actor.submit("first", dedup_key="p-1"))
        t1_dup = asyncio.create_task(actor.submit("first", dedup_key="p-1"))
        t2 = asyncio.create_task(actor.submit("second", dedup_key="p-2"))
        await started.wait()
        assert actor.snapshot().state is SessionState.RUNNING
        assert actor.has_pending_work() is True

        gate.set()
        res1, res1_dup, res2 = await asyncio.gather(t1, t1_dup, t2)
        assert res1 == res1_dup == {"prompt": "first", "seq": 1}
        assert res2 == {"prompt": "second", "seq": 2}
        assert drivers[0].prompts == ["first", "second"]
        assert actor.snapshot().state is SessionState.IDLE
        assert actor.snapshot().last_acked == 2

        # Stop is idempotent across repeats.
        stopped1 = await actor.stop(dedup_key="stop-1")
        stopped2 = await actor.stop(dedup_key="stop-1")
        assert stopped1.state is SessionState.STOPPED
        assert stopped2.state is SessionState.STOPPED
        assert transport.stop_count == 1
        await engine.shutdown()

    _run(scenario())


def test_session_actor_disconnect_rediscovers_registration_and_preserves_nowake_codespace(
    tmp_path: Path,
) -> None:
    actor_types = _mod("agent_bridge.core_v2.actor_types")
    engine_mod = _mod("agent_bridge.core_v2.engine")
    reconciler_mod = _mod("agent_bridge.core_v2.reconciler")
    SessionState = actor_types.SessionState

    async def scenario() -> None:
        transport = _FakeTransport()
        engine = engine_mod.SessionEngine(
            tmp_path / "ops.db",
            reconciler=reconciler_mod.RegistrationReconciler(attach_fn=_attach_ok),
            driver_factory=lambda conn: _FakeDriver(conn),
        )
        actor = engine.register_session(
            session_id="s-recon",
            transport=transport,
            secret_hex="cd" * 32,
            initial_state=SessionState.STOPPED,
            reconnect_initial_backoff_s=0.01,
            reconnect_max_backoff_s=0.05,
        )
        initial = await actor.ensure(dedup_key="boot")
        assert initial.state is SessionState.IDLE
        assert transport.launch_count == 1

        # Simulate transport drop while target SessionHost stays registered.
        await actor.on_disconnect("ssh dropped")
        assert actor.snapshot().state is SessionState.DISCONNECTED

        reattached = await actor.try_reattach(passive=True)
        assert reattached is not None
        assert reattached.state is SessionState.IDLE
        assert reattached.launch_id == initial.launch_id
        assert transport.launch_count == 1  # rediscovered, never duplicated

        res = await actor.submit("after-reconnect", dedup_key="post-1")
        assert res["prompt"] == "after-reconnect"

        # Passive reattach against a stopped CodeSpace (awake=False, allow_wake_on_reconcile=False)
        # must skip registration discovery entirely and never wake or launch the target.
        transports_mod = _mod("agent_bridge.core_v2.transports")
        cs_transport = _FakeTransport(
            venue_id="codespace:asleep",
            awake=False,
            capabilities=transports_mod.VenueCapabilities(allow_wake_on_reconcile=False),
        )
        cs_actor = engine.register_session(
            session_id="s-cs",
            transport=cs_transport,
            secret_hex="ef" * 32,
            initial_state=SessionState.DISCONNECTED,
        )
        assert await cs_actor.try_reattach(passive=True) is None
        assert cs_transport.list_calls == 0
        assert cs_transport.launch_count == 0
        assert cs_actor.snapshot().state is SessionState.DISCONNECTED
        await engine.shutdown()

    _run(scenario())


def _make_quiescence_subject(
    *,
    status: Any,
    reattach_pending: bool = False,
    adopted_turn: bool = False,
    bg_tasks: list[str] | None = None,
    bg_shells: list[str] | None = None,
    schedules: list[str] | None = None,
    queued_prompts: int = 0,
    pending_interaction: bool = False,
    subscription_db: sqlite3.Connection | None = None,
) -> tuple[Any, Any]:
    client = types.SimpleNamespace(
        active_background_tasks=list(bg_tasks or []),
        active_background_shells=list(bg_shells or []),
        active_schedules=list(schedules or []),
        adopted_hosted_turn=adopted_turn,
        pending_ask_user=(lambda: [{"id": "ask-1"}] if pending_interaction else []),
        pending_permissions=(lambda: []),
        _prompt_in_flight=False,
    )
    session = types.SimpleNamespace(
        session_id="s-q",
        acp_session_id="acp-s-q",
        status=status,
        stopping=False,
        _stopping_count=0,
        _stop_settling=False,
        _stop_requested=True,
        reattach_pending=reattach_pending,
        adopted_turn=adopted_turn,
        active_background_tasks=[],
        active_background_shells=[],
        active_schedules=[],
        has_active_background_tasks=bool(bg_tasks),
        queued_prompts=queued_prompts,
        client=client,
        public_state=lambda: (status, status.value == "idle", "connected"),
    )
    db_obj = (
        types.SimpleNamespace(
            execute_read=lambda sql, params=(): subscription_db.execute(sql, params).fetchall(),
        )
        if subscription_db is not None
        else None
    )
    manager = types.SimpleNamespace(
        _reattach_pending=set(),
        _adopted_hosts=set(),
        _db=db_obj,
        db=db_obj,
    )
    return session, manager


def _session_busy_error_cls(monkeypatch: pytest.MonkeyPatch) -> type[Exception]:
    try:
        return _mod("agent_bridge.session_manager").SessionBusyError  # type: ignore[no-any-return]
    except ModuleNotFoundError:
        class _SessionBusyError(RuntimeError):
            def __init__(self, session_id: str, busy_items: list[str] | None = None) -> None:
                super().__init__(f"session {session_id} busy: {busy_items}")
                self.session_id = session_id
                self.busy_items = list(busy_items or [])

        stub = types.ModuleType("agent_bridge.session_manager")
        setattr(stub, "SessionBusyError", _SessionBusyError)
        monkeypatch.setitem(sys.modules, "agent_bridge.session_manager", stub)
        return _SessionBusyError


@pytest.mark.parametrize(
    ("obligation", "expected_reason", "kwargs"),
    [
        ("reattach_pending", "reattach_pending", {"reattach_pending": True}),
        ("adopted_turn", "adopted_turn", {"adopted_turn": True}),
        ("active_background_tasks", "background_tasks", {"bg_tasks": ["agent-1"]}),
        ("active_background_shells", "background_shells", {"bg_shells": ["shell-1"]}),
        ("active_schedules", "active_schedules", {"schedules": ["sched-7"]}),
        ("pending_queue", "pending_queue", {"queued_prompts": 1}),
        ("pending_interaction", "pending_interaction", {"pending_interaction": True}),
    ],
)
def test_every_async_obligation_blocks_quiescence_and_conditional_stop(
    monkeypatch: pytest.MonkeyPatch,
    obligation: str,
    expected_reason: str,
    kwargs: dict[str, Any],
) -> None:
    activity = _mod("agent_bridge.session_activity")
    SessionStatus = _mod("agent_bridge.session_status").SessionStatus
    SessionBusyError = _session_busy_error_cls(monkeypatch)

    session, manager = _make_quiescence_subject(status=SessionStatus.IDLE, **kwargs)
    q = activity.evaluate_session_quiescence(session, manager)
    assert q.quiescent is False, f"{obligation} must prevent quiescence"
    assert expected_reason in q.busy_reasons

    with pytest.raises(SessionBusyError):
        activity.assert_not_busy_for_stop(session, manager, if_quiescent=True, reap_host=True)


def test_active_status_subscription_blocks_quiescence_and_clear_idle_allows_conditional_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activity = _mod("agent_bridge.session_activity")
    SessionStatus = _mod("agent_bridge.session_status").SessionStatus
    SessionBusyError = _session_busy_error_cls(monkeypatch)

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE bridge_status_subscriptions ("
        "id TEXT PRIMARY KEY, watcher TEXT NOT NULL, watched TEXT NOT NULL, "
        "active INTEGER NOT NULL DEFAULT 1)"
    )
    conn.execute(
        "INSERT INTO bridge_status_subscriptions (id, watcher, watched, active) "
        "VALUES ('sub-1', 's-q', 'peer-2', 1)"
    )
    conn.commit()
    try:
        session, manager = _make_quiescence_subject(
            status=SessionStatus.IDLE,
            subscription_db=conn,
        )
        q = activity.evaluate_session_quiescence(session, manager)
        assert q.quiescent is False
        assert "active_subscriptions" in q.busy_reasons
        with pytest.raises(SessionBusyError):
            activity.assert_not_busy_for_stop(session, manager, if_quiescent=True, reap_host=True)

        # Once the subscription is cleared and all other obligations are absent, IDLE is quiescent.
        conn.execute("DELETE FROM bridge_status_subscriptions")
        conn.commit()
        q_clear = activity.evaluate_session_quiescence(session, manager)
        assert q_clear.quiescent is True
        assert q_clear.busy_reasons == []
        activity.assert_not_busy_for_stop(session, manager, if_quiescent=True, reap_host=True)
    finally:
        conn.close()
