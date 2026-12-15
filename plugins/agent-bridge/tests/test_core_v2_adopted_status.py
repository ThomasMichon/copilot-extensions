"""Regression tests for core_v2 adopted-host status projection and heartbeat reconciliation."""

from __future__ import annotations

import asyncio
import types
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge import adopted_turn
from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TunnelHandle,
    VenueCapabilities,
)
from agent_bridge.routes import sessions as sessions_route
from agent_bridge.session_status import SessionStatus

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_LAUNCH_A = "a" * 32


@dataclass
class _InspectableHost:
    turn_in_flight: bool = True
    turn_tracking_reliable: bool = True
    responsive: bool = True
    inspect_calls: int = 0
    closed: bool = False

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        self.inspect_calls += 1
        if not self.responsive:
            raise TimeoutError("host unreachable")
        return {
            "state": "responsive",
            "snapshot": {
                "turn_in_flight": self.turn_in_flight,
                "turn_tracking_reliable": self.turn_tracking_reliable,
            },
        }

    async def close(self) -> None:
        self.closed = True


@dataclass
class _Attachment:
    client: _InspectableHost
    hello: Any = field(default_factory=lambda: type("H", (), {"max_seq": 0, "child_pid": 4242})())


@dataclass
class _Transport:
    venue_id: str = "local:test"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    live_regs: list[HostRegistration] = field(default_factory=list)

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        return [r for r in self.live_regs if r.session_id == session_id]

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        return DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        reg = HostRegistration(session_id, launch_id, 52000, 4242, 10, _BOOT_ID)
        self.live_regs = [r for r in self.live_regs if r.session_id != session_id] + [reg]
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self.live_regs = [r for r in self.live_regs if r.session_id != reg.session_id]
        return True


class _Driver:
    def __init__(self, connected: ConnectedHost, sent: list[tuple[str, str]]) -> None:
        self._connected = connected
        self._sid = connected.registration.session_id
        self._sent = sent
        self.last_acked = 0
        self.acp_client = types.SimpleNamespace(
            active_background_tasks=[],
            has_active_background_tasks=False,
            adopted_hosted_turn=False,
            _on_permission=None,
            auto_approve=True,
        )

    async def connect(self, *, adopt: bool = False) -> str:
        if adopt:
            self.acp_client.adopted_hosted_turn = True
        return f"acp-{self._sid}"

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self._sent.append((self._sid, prompt))
        return {"ok": True}

    async def interrupt(self, *, force: bool = False) -> None:
        return None

    async def close(self) -> None:
        await self._connected.close()


class _LegacyStub:
    def __init__(self) -> None:
        self._draining = False
        self._db = None
        self.db = types.SimpleNamespace(get_session=lambda _sid: None)
        self._sessions: dict[str, Any] = {}

    def heartbeat_work_pending(self) -> bool:
        return False

    async def refresh_host_reapable(self) -> None:
        return None

    async def reattach_session_hosts(self, **_kw: Any) -> int:
        return 0

    def list_sessions(self) -> list[Any]:
        return []

    def get_session(self, _sid: str, **_kw: Any) -> Any:
        return None


def _build_facade(
    tmp_path: Path,
    host: _InspectableHost,
    *,
    sid: str = "v2-adopted-1",
    sent: list[tuple[str, str]] | None = None,
) -> tuple[CoreV2SessionFacade, _Transport, list[tuple[str, str]]]:
    sent_prompts = sent if sent is not None else []
    transport = _Transport(
        live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)]
    )

    async def _attach(_h: str, _p: int, _reg: HostRegistration, _target: Any) -> _Attachment:
        return _Attachment(client=host)

    reg = SessionRegistryStore(tmp_path / "reg.db")
    reg.upsert(
        session_id=sid,
        venue_id="local:test",
        secret_hex="ab" * 32,
        cwd=str(tmp_path),
        state=SessionState.IDLE,
        launch_id=_LAUNCH_A,
        acp_session_id=f"acp-{sid}",
        metadata={"name": sid, "target": {"type": "local", "cwd": str(tmp_path)}},
    )
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=lambda conn: _Driver(conn, sent_prompts),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(),
        engine=engine,
        registry=reg,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    return facade, transport, sent_prompts


@pytest.mark.asyncio
async def test_reattached_busy_host_projects_running_until_heartbeat_confirms_idle(
    tmp_path: Path,
) -> None:
    host = _InspectableHost(turn_in_flight=True, turn_tracking_reliable=True)
    facade, _transport, sent = _build_facade(tmp_path, host, sid="v2-busy-adopt")

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = facade
    app.state.config = types.SimpleNamespace(
        max_sessions=16,
        context_warning_thresholds=(0.8,),
    )

    try:
        reattached = await facade.reattach_session_hosts()
        assert reattached == 1
        assert "v2-busy-adopt" in facade._adopted_hosts
        assert facade.heartbeat_work_pending() is True

        # Both facade view AND HTTP GET /api/v1/sessions/{sid} must project RUNNING.
        view = facade.get_session("v2-busy-adopt")
        assert view is not None
        assert view.status is SessionStatus.RUNNING

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            resp = await client.get("/api/v1/sessions/v2-busy-adopt")
            assert resp.status_code == 200
            assert resp.json()["status"] == "running"

            # Queue a prompt behind the adopted turn.
            facade._registry.enqueue_pending_prompt("v2-busy-adopt", "after-adopted-turn")

            # Heartbeat while turn is still in flight keeps status=running and does not drain.
            await facade.refresh_host_reapable()
            assert (await client.get("/api/v1/sessions/v2-busy-adopt")).json()["status"] == "running"
            assert sent == []

            # Once Host reports turn_in_flight=False + reliable, heartbeat clears mark,
            # transitions status to idle, and drains the queued prompt!
            host.turn_in_flight = False
            await facade.refresh_host_reapable()
            assert "v2-busy-adopt" not in facade._adopted_hosts
            assert facade.heartbeat_work_pending() is False
            for _ in range(50):
                if ("v2-busy-adopt", "after-adopted-turn") in sent and not facade._has_active_turn_task("v2-busy-adopt"):
                    break
                await asyncio.sleep(0.02)
            assert ("v2-busy-adopt", "after-adopted-turn") in sent
            assert (await client.get("/api/v1/sessions/v2-busy-adopt")).json()["status"] == "idle"
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_reattached_already_idle_host_settles_immediately_on_reattach(
    tmp_path: Path,
) -> None:
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-idle-adopt")
    try:
        assert await facade.reattach_session_hosts() == 1
        assert "v2-idle-adopt" not in facade._adopted_hosts
        view = facade.get_session("v2-idle-adopt")
        assert view is not None
        assert view.status is SessionStatus.IDLE
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_unreliable_or_unreachable_adopted_host_stays_running_and_backs_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(adopted_turn, "_now", lambda: clock[0])

    # Unresponsive Host stays RUNNING and backs off between heartbeat ticks.
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True, responsive=False)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-backoff-adopt")
    try:
        assert await facade.reattach_session_hosts() == 1
        assert facade.get_session("v2-backoff-adopt").status is SessionStatus.RUNNING
        calls_after_reattach = host.inspect_calls
        assert calls_after_reattach == 1

        # Inside backoff window: heartbeat does not hammer the unresponsive Host.
        await facade.refresh_host_reapable()
        assert host.inspect_calls == calls_after_reattach
        assert facade.get_session("v2-backoff-adopt").status is SessionStatus.RUNNING

        # Advance clock past backoff; Host answers but without reliable tracking -> stays RUNNING!
        clock[0] += adopted_turn.BACKOFF_BASE_S + 1.0
        host.responsive = True
        host.turn_tracking_reliable = False
        await facade.refresh_host_reapable()
        assert host.inspect_calls == calls_after_reattach + 1
        assert facade.get_session("v2-backoff-adopt").status is SessionStatus.RUNNING

        # Advance clock past second backoff; Host now confirms reliable idle -> settles!
        clock[0] += adopted_turn.BACKOFF_BASE_S * 2 + 1.0
        host.turn_tracking_reliable = True
        await facade.refresh_host_reapable()
        assert facade.get_session("v2-backoff-adopt").status is SessionStatus.IDLE
        assert "v2-backoff-adopt" not in facade._adopted_hosts
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_interrupt_and_resume_adopted_turn_status_projection(
    tmp_path: Path,
) -> None:
    host = _InspectableHost(turn_in_flight=True, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-int-adopt")
    try:
        assert await facade.reattach_session_hosts() == 1
        assert facade.get_session("v2-int-adopt").status is SessionStatus.RUNNING

        # Interrupt forwards cancellation without waiting; while Host still reports
        # turn_in_flight=True, adopted marks stay live (RUNNING) until settled.
        interrupted_busy = await facade.interrupt_turn("v2-int-adopt")
        assert interrupted_busy.status is SessionStatus.RUNNING
        assert "v2-int-adopt" in facade._adopted_hosts

        # Once Host reports turn_in_flight=False, interrupt/heartbeat clears marks -> IDLE.
        host.turn_in_flight = False
        interrupted_idle = await facade.interrupt_turn("v2-int-adopt")
        assert interrupted_idle.status is SessionStatus.IDLE
        assert "v2-int-adopt" not in facade._adopted_hosts

        # Detach without reaping while Host is idle -> resume reattaches and settles to IDLE.
        host.turn_in_flight = False
        await facade.stop_session("v2-int-adopt", force=True, reap_host=False)
        resumed_idle = await facade.resume_session("v2-int-adopt")
        assert resumed_idle.status is SessionStatus.IDLE

        # Detach without reaping while Host is busy -> resume reattaches and projects RUNNING.
        host.turn_in_flight = True
        await facade.stop_session("v2-int-adopt", force=True, reap_host=False)
        resumed_busy = await facade.resume_session("v2-int-adopt")
        assert resumed_busy.status is SessionStatus.RUNNING
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_heartbeat_skips_starting_resume_and_discards_stale_probe_after_driver_swap(
    tmp_path: Path,
) -> None:
    """Lifecycle races: heartbeat during resume must not clear marks, and stale probes must not clear a replacement driver."""
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    class _GatedHost(_InspectableHost):
        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            self.inspect_calls += 1
            if self.inspect_calls == 2:
                probe_started.set()
                await release_probe.wait()
            return {
                "state": "responsive",
                "snapshot": {
                    "turn_in_flight": self.turn_in_flight,
                    "turn_tracking_reliable": self.turn_tracking_reliable,
                },
            }

    host = _GatedHost(turn_in_flight=True, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-race-adopt")
    try:
        # 1. Heartbeat during resume (record still STOPPED while _starting_scope is active)
        # must NOT strip adopted marks.
        assert await facade.reattach_session_hosts() == 1
        rec = facade._require_record("v2-race-adopt")
        facade._registry.upsert(
            session_id=rec.session_id,
            venue_id=rec.venue_id,
            secret_hex=rec.secret_hex,
            cwd=rec.cwd,
            state=SessionState.STOPPED,
            launch_id=rec.launch_id,
            acp_session_id=rec.acp_session_id,
            metadata=rec.metadata,
        )
        with facade._starting_scope("v2-race-adopt"):
            await facade.refresh_host_reapable()
            assert "v2-race-adopt" in facade._adopted_hosts
        facade._registry.upsert(
            session_id=rec.session_id,
            venue_id=rec.venue_id,
            secret_hex=rec.secret_hex,
            cwd=rec.cwd,
            state=SessionState.IDLE,
            launch_id=rec.launch_id,
            acp_session_id=rec.acp_session_id,
            metadata=rec.metadata,
        )

        # 2. If driver is replaced while a heartbeat probe is awaiting an old idle reply,
        # the stale idle result must NOT clear the replacement's _adopted_hosts entry.
        host.turn_in_flight = False
        hb_task = asyncio.create_task(facade.refresh_host_reapable())
        await asyncio.wait_for(probe_started.wait(), timeout=2.0)

        actor = facade._engine.get_actor("v2-race-adopt")
        assert actor is not None
        replacement_driver = types.SimpleNamespace(
            _connected=None,
            acp_client=types.SimpleNamespace(adopted_hosted_turn=True),
        )
        orig_driver = actor._driver
        actor._driver = replacement_driver
        release_probe.set()
        await hb_task
        assert "v2-race-adopt" in facade._adopted_hosts
        assert replacement_driver.acp_client.adopted_hosted_turn is True
        actor._driver = orig_driver
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_stop_completing_during_resume_adopted_inspection_does_not_reenable_recovery(
    tmp_path: Path,
) -> None:
    """If stop_session completes during resume's adopted-turn probe, resume must fence before _sync_record."""
    from agent_bridge.core_v2.actor_types import SessionStoppedError

    probe_entered = asyncio.Event()
    release_probe = asyncio.Event()

    class _SlowResumeHost(_InspectableHost):
        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            self.inspect_calls += 1
            probe_entered.set()
            await release_probe.wait()
            return {
                "state": "responsive",
                "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True},
            }

    host = _SlowResumeHost(turn_in_flight=False, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-stop-race")
    try:
        await facade.stop_session("v2-stop-race", force=True, reap_host=False, allow_background_recovery=False)
        resume_task = asyncio.create_task(facade.resume_session("v2-stop-race", drain=False))
        await asyncio.wait_for(probe_entered.wait(), timeout=2.0)
        # Concurrent stop completes while resume is awaiting _is_adopted_turn_live().
        await facade.stop_session("v2-stop-race", force=True, reap_host=True, allow_background_recovery=False)
        release_probe.set()
        with pytest.raises(SessionStoppedError):
            await resume_task
        rec = facade._registry.get("v2-stop-race")
        assert rec is not None
        assert rec.state is SessionState.STOPPED
        assert rec.background_recovery_enabled is False
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_stale_resume_probe_does_not_clear_second_resume_adopted_mark(
    tmp_path: Path,
) -> None:
    """If stop + second resume replaces the driver while an old resume probe awaits idle, keep the replacement's mark."""
    from agent_bridge.core_v2.actor_types import SessionStoppedError

    first_probe_entered = asyncio.Event()
    release_first_probe = asyncio.Event()

    class _TwoResumeHost(_InspectableHost):
        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            self.inspect_calls += 1
            if self.inspect_calls == 1:
                first_probe_entered.set()
                await release_first_probe.wait()
                return {
                    "state": "responsive",
                    "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True},
                }
            # Second resume observes a busy Host.
            return {
                "state": "responsive",
                "snapshot": {"turn_in_flight": True, "turn_tracking_reliable": True},
            }

    host = _TwoResumeHost(turn_in_flight=True, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-second-resume")
    try:
        await facade.stop_session("v2-second-resume", force=True, reap_host=False)
        first_resume = asyncio.create_task(facade.resume_session("v2-second-resume", drain=False))
        await asyncio.wait_for(first_probe_entered.wait(), timeout=2.0)

        # Concurrent stop + second resume completes with a busy replacement driver.
        await facade.stop_session("v2-second-resume", force=True, reap_host=False)
        second_view = await facade.resume_session("v2-second-resume", drain=False)
        assert second_view.status is SessionStatus.RUNNING
        assert "v2-second-resume" in facade._adopted_hosts

        # First resume's stale idle probe returns: must NOT clear the replacement's _adopted_hosts entry!
        release_first_probe.set()
        with pytest.raises(SessionStoppedError):
            await first_resume
        assert "v2-second-resume" in facade._adopted_hosts
        assert facade.get_session("v2-second-resume").status is SessionStatus.RUNNING
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_reattach_respects_exhausted_deadline_and_cancels_probes_on_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted recovery timeout defers inspection to heartbeat; cancelling inspection cancels probes."""
    from agent_bridge.core_v2 import facade_ops

    probe_started = asyncio.Event()
    probe_cancelled = asyncio.Event()

    class _BlockingHost(_InspectableHost):
        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            self.inspect_calls += 1
            probe_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                probe_cancelled.set()
                raise
            return {"state": "responsive", "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True}}

    host = _BlockingHost(turn_in_flight=True, turn_tracking_reliable=True)
    facade, _transport, _sent = _build_facade(tmp_path, host, sid="v2-budget-cancel")
    try:
        # Advance only facade_ops._monotonic (never shared time.monotonic used by asyncio)
        # past deadline once attachment finishes so inspection defers to heartbeat.
        clock = [100.0]
        monkeypatch.setattr(facade_ops, "_monotonic", lambda: clock[0])
        orig_attach = facade._engine._reconciler._attach_fn

        async def _slow_attach(*a: Any, **kw: Any) -> Any:
            res = await orig_attach(*a, **kw)
            clock[0] += 10.0
            return res

        facade._engine._reconciler._attach_fn = _slow_attach
        reattached = await facade.reattach_session_hosts(remote_recovery_timeout=1.0)
        assert reattached == 1
        assert host.inspect_calls == 0
        assert "v2-budget-cancel" in facade._adopted_hosts
        assert facade.get_session("v2-budget-cancel").status is SessionStatus.RUNNING

        # Cancelling an in-flight heartbeat inspection cancels and cleans up probe tasks.
        hb = asyncio.create_task(facade.refresh_host_reapable())
        await asyncio.wait_for(probe_started.wait(), timeout=2.0)
        hb.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hb
        await asyncio.wait_for(probe_cancelled.wait(), timeout=2.0)
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_heartbeat_during_passive_reattach_preserves_mark_when_acp_connect_fails(
    tmp_path: Path,
) -> None:
    """When passive reattach has a live IDLE actor while durable row is still STOPPED,
    a concurrent heartbeat must inspect the Host (not strip the mark) even if ACP connect fails."""
    connect_entered = asyncio.Event()
    release_connect = asyncio.Event()

    class _FailingConnectDriver(_Driver):
        def __init__(self, connected: ConnectedHost, sent: list[tuple[str, str]]) -> None:
            super().__init__(connected, sent)
            self.acp_client = None  # type: ignore[assignment]

        async def connect(self, *, adopt: bool = False) -> str:
            connect_entered.set()
            await release_connect.wait()
            raise RuntimeError("acp connect failed")

    host = _InspectableHost(turn_in_flight=True, turn_tracking_reliable=True)
    sid = "v2-reattach-race"
    transport = _Transport(
        live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)]
    )

    async def _attach(_h: str, _p: int, _reg: HostRegistration, _target: Any) -> _Attachment:
        return _Attachment(client=host)

    reg = SessionRegistryStore(tmp_path / "reg-reattach-race.db")
    reg.upsert(
        session_id=sid,
        venue_id="local:test",
        secret_hex="ab" * 32,
        cwd=str(tmp_path),
        state=SessionState.STOPPED,
        launch_id=_LAUNCH_A,
        acp_session_id=f"acp-{sid}",
        background_recovery_enabled=True,
        metadata={"name": sid, "target": {"type": "local", "cwd": str(tmp_path)}},
    )
    engine = SessionEngine(
        tmp_path / "ops-reattach-race.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=lambda conn: _FailingConnectDriver(conn, []),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(),
        engine=engine,
        registry=reg,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    try:
        reattach_task = asyncio.create_task(facade.reattach_session_hosts(remote_recovery_timeout=5.0))
        await asyncio.wait_for(connect_entered.wait(), timeout=2.0)

        # Durable row is still STOPPED while live actor is IDLE and ACP connect is pending.
        rec = facade._registry.get(sid)
        assert rec is not None and rec.state is SessionState.STOPPED
        await facade.refresh_host_reapable()
        assert host.inspect_calls >= 1
        assert sid in facade._adopted_hosts

        # ACP connect fails -> no client mark installed, yet _adopted_hosts remains intact!
        release_connect.set()
        assert await reattach_task == 1
        assert sid in facade._adopted_hosts
        view = facade.get_session(sid)
        assert view is not None and view.status is SessionStatus.RUNNING
    finally:
        await facade.shutdown_core_v2()
