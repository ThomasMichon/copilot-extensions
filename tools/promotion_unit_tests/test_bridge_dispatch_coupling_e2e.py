"""Promotion-gated end-to-end coupling tests wiring real ``SupervisorV2`` to real ``SessionEngine``.

Connects the actual ``agent-dispatch/core_v2`` SQLite task store and supervisor
directly to the actual ``agent-bridge/core_v2`` ``SessionEngine``/``SessionActor``
and ``session_activity`` quiescence evaluator (zero mocks of either state machine,
zero sockets, zero threads) so cross-machine invariants stay locked across PRs
and ``dev -> main`` promotions.
"""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field
import heapq
import importlib
from pathlib import Path
import sys
import types
from typing import Any, TypeVar

import pytest

ROOT = Path(__file__).resolve().parents[2]
_T = TypeVar("_T")
_BOOT_ID = "22222222-2222-2222-2222-222222222222"


class _StubSessionBusyError(RuntimeError):
    def __init__(self, session_id: str, busy_items: list[str] | None = None) -> None:
        super().__init__(f"session {session_id} busy: {busy_items}")
        self.session_id = session_id
        self.busy_items = list(busy_items or [])


def _load_source_module(monkeypatch: pytest.MonkeyPatch, name: str, rel_path: str) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _e2e_core_v2_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load real ``agent_bridge.core_v2`` and ``agent_dispatch.core_v2`` without native ctypes/SSH modules."""
    libs_root = ROOT / "libs"
    if libs_root.is_dir():
        for lib_src in sorted(p for p in libs_root.glob("*/src") if p.is_dir()):
            monkeypatch.syspath_prepend(str(lib_src))
    monkeypatch.syspath_prepend(str(ROOT / "plugins/agent-dispatch/src"))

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


@dataclass
class _VenueTransport:
    venue_id: str = "local:e2e"
    live_regs: list[Any] = field(default_factory=list)
    unreachable: bool = False
    launch_count: int = 0
    stop_count: int = 0
    capabilities: Any = field(default_factory=lambda: _mod("agent_bridge.core_v2.transports").VenueCapabilities())

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[Any]:
        if self.unreachable:
            raise _mod("agent_bridge.core_v2.transports").TransportUnavailableError("ssh unreachable")
        return [r for r in self.live_regs if r.session_id == session_id]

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
        reg = reg_cls(session_id, launch_id, 53000 + self.launch_count, 5151, 10, _BOOT_ID)
        self.live_regs = [r for r in self.live_regs if r.session_id != session_id] + [reg]
        return reg

    async def stop_host(self, reg: Any) -> bool:
        self.stop_count += 1
        self.live_regs = [r for r in self.live_regs if r.session_id != reg.session_id]
        return True


class _ImmediateDriver:
    def __init__(self, connected: Any) -> None:
        self._connected = connected
        self.last_acked = 0
        self.prompts: list[str] = []

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self.last_acked += 1
        self.prompts.append(prompt)
        return {"prompt": prompt, "seq": self.last_acked}

    async def interrupt(self, *, force: bool = False) -> None:
        return None

    async def close(self) -> None:
        await self._connected.close()


async def _attach_ok(_h: str, _p: int, _reg: Any, _t: Any) -> Any:
    return types.SimpleNamespace(
        client=types.SimpleNamespace(close=lambda: asyncio.sleep(0)),
        hello=types.SimpleNamespace(max_seq=0, child_pid=5151),
    )


class _RealBridgeAdapter:
    """In-process adapter coupling real ``SupervisorV2`` directly to real ``SessionEngine``."""

    def __init__(self, tmp_path: Path) -> None:
        self.loop = _DeterministicLoop()
        self.transport = _VenueTransport()
        self.drivers: dict[str, _ImmediateDriver] = {}
        self.bg_shells: dict[str, list[str]] = {}
        self.on_before_park: Any = None
        self._dedup_to_sid: dict[str, str] = {}
        self._seq = 0

        engine_mod = _mod("agent_bridge.core_v2.engine")
        reconciler_mod = _mod("agent_bridge.core_v2.reconciler")

        def make_driver(conn: Any) -> _ImmediateDriver:
            drv = _ImmediateDriver(conn)
            self.drivers[conn.registration.session_id] = drv
            return drv

        self.engine = engine_mod.SessionEngine(
            tmp_path / "bridge_ops.db",
            reconciler=reconciler_mod.RegistrationReconciler(attach_fn=_attach_ok),
            driver_factory=make_driver,
        )

    def run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        asyncio.set_event_loop(self.loop)
        try:
            return self.loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)

    def close(self) -> None:
        self.run(self.engine.shutdown())
        self.loop.close()

    def _session_view(self, sid: str) -> tuple[Any, Any]:
        SessionStatus = _mod("agent_bridge.session_status").SessionStatus
        SessionState = _mod("agent_bridge.core_v2.actor_types").SessionState
        actor = self.engine.get_actor(sid)
        assert actor is not None
        snap = actor.snapshot()
        mapping = {
            SessionState.IDLE: SessionStatus.IDLE,
            SessionState.RUNNING: SessionStatus.RUNNING,
            SessionState.DISCONNECTED: SessionStatus.RUNNING,
            SessionState.STOPPED: SessionStatus.STOPPED,
        }
        status = mapping[snap.state]
        liveness = "disconnected" if snap.state is SessionState.DISCONNECTED else "connected"
        client = types.SimpleNamespace(
            active_background_tasks=[],
            active_background_shells=list(self.bg_shells.get(sid, [])),
            active_schedules=[],
            adopted_hosted_turn=False,
            _pending_permissions={},
            _prompt_in_flight=(snap.state is SessionState.RUNNING),
        )
        session = types.SimpleNamespace(
            session_id=sid,
            acp_session_id=f"acp-{sid}",
            status=status,
            state=snap.state,
            stopping=snap.stopping,
            _stopping_count=0,
            _stop_settling=False,
            _stop_requested=True,
            reattach_pending=False,
            adopted_turn=False,
            active_background_tasks=[],
            active_background_shells=[],
            active_schedules=[],
            has_active_background_tasks=False,
            queued_prompts=snap.queued_prompts,
            client=client,
            public_state=lambda: (status, status is SessionStatus.IDLE, liveness),
        )
        manager = types.SimpleNamespace(_reattach_pending=set(), _adopted_hosts=set(), _db=None, db=None)
        return session, manager

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> Any:
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        SessionState = _mod("agent_bridge.core_v2.actor_types").SessionState
        sid = self._dedup_to_sid.get(dedup_key)
        if sid is None:
            self._seq += 1
            sid = f"v2-e2e-{self._seq}"
            self._dedup_to_sid[dedup_key] = sid
            self.engine.register_session(
                session_id=sid,
                transport=self.transport,
                secret_hex="11" * 32,
                initial_state=SessionState.STOPPED,
            )
        actor = self.engine.get_actor(sid)
        assert actor is not None
        self.run(actor.ensure(dedup_key=dedup_key))
        self.run(actor.submit(prompt, dedup_key=f"{dedup_key}:initial"))
        return types_mod.BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> Any:
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        activity = _mod("agent_bridge.session_activity")
        actor = self.engine.get_actor(bridge_session_id)
        if actor is None:
            return None
        snap = actor.snapshot()
        session, manager = self._session_view(bridge_session_id)
        q = activity.evaluate_session_quiescence(session, manager)
        return types_mod.BridgeSessionStatus(
            session_id=bridge_session_id,
            state=snap.state.value,
            pending_queue_count=snap.queued_prompts,
            quiescent=q.quiescent,
            active_background_shells=tuple(q.active_background_shells),
            busy_reasons=tuple(q.busy_reasons),
        )

    def park_session(
        self,
        bridge_session_id: str,
        *,
        dedup_key: str,
        if_quiescent: bool = False,
    ) -> None:
        activity = _mod("agent_bridge.session_activity")
        SessionBusyError = _mod("agent_bridge.session_manager").SessionBusyError
        DispatchBusyError = _mod("agent_dispatch.core_v2.models").BridgeSessionBusyError
        if callable(self.on_before_park):
            self.on_before_park(bridge_session_id)
        actor = self.engine.get_actor(bridge_session_id)
        if actor is None:
            return
        session, manager = self._session_view(bridge_session_id)
        try:
            activity.assert_not_busy_for_stop(
                session, manager, if_quiescent=if_quiescent, reap_host=True,
            )
        except SessionBusyError as exc:
            raise DispatchBusyError(str(exc)) from exc
        self.run(actor.stop(dedup_key=dedup_key))

    def resume_session(self, bridge_session_id: str, *, dedup_key: str | None = None) -> Any:
        types_mod = _mod("agent_dispatch.core_v2.supervisor_types")
        actor = self.engine.get_actor(bridge_session_id)
        assert actor is not None
        self.run(actor.ensure(dedup_key=dedup_key or f"resume:{bridge_session_id}"))
        return types_mod.BridgeSessionRef(session_id=bridge_session_id, worktree_id=None)

    def submit_prompt(
        self,
        bridge_session_id: str,
        prompt: str,
        *,
        idempotency_key: str | None = None,
        queue: bool = True,
        caller_id: str | None = None,
    ) -> None:
        SessionState = _mod("agent_bridge.core_v2.actor_types").SessionState
        ResumeReq = _mod("agent_dispatch.core_v2.models").BridgeSessionResumeRequiredError
        actor = self.engine.get_actor(bridge_session_id)
        assert actor is not None
        snap = actor.snapshot()
        if snap.state is SessionState.STOPPED or snap.stopping:
            raise ResumeReq(f"session {bridge_session_id} is {snap.state.value}", state=snap.state.value)
        self.run(actor.submit(prompt, dedup_key=idempotency_key))

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        actor = self.engine.get_actor(bridge_session_id)
        if actor is not None:
            self.run(actor.stop(dedup_key=dedup_key))

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        sid = self._dedup_to_sid.get(dedup_key)
        if sid is not None:
            self.stop_session(sid, dedup_key=stop_dedup_key)
        return True


def _stub_session_busy_error(monkeypatch: Any) -> type[Exception]:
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


def test_e2e_quiescence_blocks_park_toctou_recovers_and_wake_resumes_real_actor(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    _stub_session_busy_error(monkeypatch)
    models = _mod("agent_dispatch.core_v2.models")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    SupervisorV2 = _mod("agent_dispatch.core_v2.supervisor").SupervisorV2
    SessionState = _mod("agent_bridge.core_v2.actor_types").SessionState
    Status = models.TaskStatusV2

    adapter = _RealBridgeAdapter(tmp_path)
    try:
        sup = SupervisorV2(
            store=store,
            bridge=adapter,
            supervisor_id="sup-e2e",
            repo="o/r",
            auto_suspend_on_idle=True,
            idle_suspend_grace_seconds=5.0,
        )
        task = store.create_task(repo="o/r", prompt="turn 1", dedup_key="e2e-1", now=100.0).task
        sup.run_cycle(now=101.0)
        att = store.active_attachment(task.id)
        assert att is not None
        sid = att.bridge_session_id
        actor = adapter.engine.get_actor(sid)
        assert actor is not None and actor.snapshot().state is SessionState.IDLE
        assert adapter.drivers[sid].prompts == ["turn 1"]

        # 1. Active background shell keeps real Bridge non-quiescent -> Supervisor keeps STARTED.
        adapter.bg_shells[sid] = ["shell-42"]
        sup.run_cycle(now=110.0)
        sup.run_cycle(now=125.0)
        assert store.get_task(task.id).status is Status.STARTED
        assert actor.snapshot().state is SessionState.IDLE

        # 2. TOCTOU race: status poll sees quiescent=True, then a background shell starts
        #    before park_session(if_quiescent=True) runs -> real assert_not_busy_for_stop
        #    rejects -> Supervisor restores STARTED and real SessionActor stays alive!
        adapter.bg_shells[sid] = []
        raced = [False]

        def inject_shell_before_park(target_sid: str) -> None:
            if not raced[0]:
                raced[0] = True
                adapter.bg_shells[target_sid] = ["shell-race"]

        adapter.on_before_park = inject_shell_before_park
        sup.run_cycle(now=130.0)  # records idle_since
        sup.run_cycle(now=140.0)  # tries conditional park -> 409 -> restores STARTED
        assert raced[0] is True
        assert store.get_task(task.id).status is Status.STARTED
        assert actor.snapshot().state is SessionState.IDLE

        # 3. Clear obligation -> Supervisor cleanly parks real SessionActor to STOPPED.
        adapter.on_before_park = None
        adapter.bg_shells[sid] = []
        sup.run_cycle(now=150.0)
        sup.run_cycle(now=160.0)
        assert store.get_task(task.id).status is Status.SUSPENDED
        assert actor.snapshot().state is SessionState.STOPPED

        # 4. Steer wakes suspended task -> real Bridge rejects send on STOPPED -> Supervisor
        #    resumes real SessionActor -> delivers steer -> second turn executes on real driver!
        wake = store.update_or_wake_task(
            repo="o/r", dedup_key="e2e-1", steer_body="turn 2 steer", sender="ci", now=170.0,
        )
        assert wake is not None and wake.action == "woke_suspended"
        sup.run_cycle(now=171.0)
        assert store.get_task(task.id).status is Status.STARTED
        assert actor.snapshot().state is SessionState.IDLE
        assert any("turn 2 steer" in p for p in adapter.drivers[sid].prompts)

        # 5. Complete task -> recurring task with same dedup_key launches fresh cleanly.
        t_cur = store.get_task(task.id)
        assert t_cur is not None
        store.complete_task(t_cur.id, worker=t_cur.owner, result={"done": True}, now=180.0)
        sup.run_cycle(now=181.0)
        recurring = store.create_task(repo="o/r", prompt="round 2", dedup_key="e2e-1", now=190.0)
        assert recurring.created is True
        sup.run_cycle(now=191.0)
        rec_row = store.get_task(recurring.task.id)
        assert rec_row is not None and rec_row.status is Status.STARTED
        att2 = store.active_attachment(recurring.task.id)
        assert att2 is not None and att2.bridge_session_id != sid
        assert adapter.drivers[att2.bridge_session_id].prompts == ["round 2"]
    finally:
        adapter.close()


def test_e2e_transport_drop_reattaches_real_actor_without_duplicate_launch(tmp_path: Path) -> None:
    models = _mod("agent_dispatch.core_v2.models")
    store = _mod("agent_dispatch.core_v2.store").TaskStoreV2(tmp_path / "tasks.db")
    SupervisorV2 = _mod("agent_dispatch.core_v2.supervisor").SupervisorV2
    SessionState = _mod("agent_bridge.core_v2.actor_types").SessionState
    Status = models.TaskStatusV2

    adapter = _RealBridgeAdapter(tmp_path)
    try:
        sup = SupervisorV2(
            store=store, bridge=adapter, supervisor_id="sup-recon", repo="o/r",
        )
        task = store.create_task(repo="o/r", prompt="work", dedup_key="recon-1", now=100.0).task
        sup.run_cycle(now=101.0)
        att = store.active_attachment(task.id)
        assert att is not None
        sid = att.bridge_session_id
        actor = adapter.engine.get_actor(sid)
        assert actor is not None
        assert adapter.transport.launch_count == 1

        # Drop transport mid-task while SSH is transiently unreachable ->
        # actor stays DISCONNECTED -> Supervisor observes non-quiescent without killing or
        # duplicating -> SSH recovers -> reconciler reattaches to surviving HostRegistration.
        adapter.transport.unreachable = True
        adapter.run(actor.on_disconnect("ssh dropped"))
        assert actor.snapshot().state is SessionState.DISCONNECTED
        sup.run_cycle(now=105.0)
        assert store.get_task(task.id).status is Status.STARTED
        assert adapter.transport.launch_count == 1

        adapter.transport.unreachable = False
        reattached = adapter.run(actor.try_reattach(passive=True))
        assert reattached is not None and reattached.state is SessionState.IDLE
        assert adapter.transport.launch_count == 1
        sup.run_cycle(now=110.0)
        assert store.get_task(task.id).status is Status.STARTED
    finally:
        adapter.close()
