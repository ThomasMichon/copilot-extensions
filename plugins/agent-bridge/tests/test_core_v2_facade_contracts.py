"""Focused contract & regression tests for core_v2 Round 2 fixes (Threads 1-22)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.acp_driver import AcpSessionDriver
from agent_bridge.core_v2.actor import SessionState, SessionStoppedError
from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transport_builder import (
    build_venue_transport,
    supports_core_v2_target,
)
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
)
from agent_bridge.core_v2.wiring import create_core_v2_facade
from agent_bridge.db import Database
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_LAUNCH_A = "a" * 32
_LAUNCH_B = "b" * 32


@dataclass
class _RawHost:
    closed: bool = False

    async def frames(self) -> Any:
        if False:
            yield 0, b""

    async def ack(self, _seq: int) -> None:
        return None

    async def write(self, _data: bytes) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


@dataclass
class _Attachment:
    client: _RawHost = field(default_factory=_RawHost)
    hello: Any = field(default_factory=lambda: type("H", (), {"max_seq": 0, "child_pid": 999})())


async def _fake_attach(
    _host: str, _port: int, _reg: HostRegistration, _target: Any,
) -> _Attachment:
    return _Attachment()


@dataclass
class _Transport:
    venue_id: str = "local:test"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    live_regs: list[HostRegistration] = field(default_factory=list)
    launch_calls: int = 0
    stop_calls: int = 0
    unreachable: bool = False
    launch_gate: asyncio.Event | None = None
    in_launch: asyncio.Event | None = None

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        if self.unreachable:
            raise TransportUnavailableError("ssh down")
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
        self.launch_calls += 1
        if self.in_launch is not None:
            self.in_launch.set()
        if self.launch_gate is not None:
            await self.launch_gate.wait()
        reg = HostRegistration(
            session_id=session_id,
            launch_id=launch_id,
            remote_port=53000 + self.launch_calls,
            host_pid=9000 + self.launch_calls,
            host_start_ticks=100,
            boot_id=_BOOT_ID,
        )
        self.live_regs.append(reg)
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self.stop_calls += 1
        self.live_regs = [r for r in self.live_regs if r.launch_id != reg.launch_id]
        return True

    async def aclose(self) -> None:
        return None


class _ConnectDriver:
    def __init__(
        self,
        connected: ConnectedHost,
        *,
        emit_turn_complete_to: Any = None,
        turn_gate: asyncio.Event | None = None,
        on_connect: list[bool] | None = None,
    ) -> None:
        self._connected = connected
        self._last_acked = 0
        self._emit = emit_turn_complete_to
        self._turn_gate = turn_gate
        self._on_connect = on_connect
        self.in_turn = asyncio.Event()
        self.prompts: list[str] = []
        self.interrupts = 0
        self.acp_client = type("C", (), {"active_background_tasks": ["bg-agent-1"]})()

    @property
    def last_acked(self) -> int:
        return self._last_acked

    async def connect(self, *, adopt: bool = False) -> str:
        if self._on_connect is not None:
            self._on_connect.append(adopt)
        return f"acp-{self._connected.registration.session_id}"

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.in_turn.set()
        if self._turn_gate is not None:
            await self._turn_gate.wait()
        self._last_acked += 1
        if self._emit is not None:
            self._emit("turn_complete", {"stop_reason": "end_turn"})
        return {"stop_reason": "end_turn", "acp_session_id": f"acp-{self._connected.registration.session_id}"}

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def close(self) -> None:
        await self._connected.close()


class _LegacyStub:
    def __init__(self, db: Database | None = None) -> None:
        self._db = db
        self.is_draining = False
        self._cancel_turns_on_redeploy = False
        self.start_calls: list[tuple[Any, dict[str, Any]]] = []
        self.get_exact_calls: list[tuple[str, bool]] = []
        self.reattach_kwargs: list[dict[str, Any]] = []
        self.resume_calls: list[str] = []
        self.sessions: dict[str, Any] = {}

    def _change_drain_gate(self, value: bool, *, reason: str | None = None, source: str | None = None) -> None:
        self.is_draining = bool(value)

    def set_draining(self, value: bool, *, reason: str | None = None, source: str | None = None) -> None:
        self._change_drain_gate(value, reason=reason, source=source)

    def set_private_draining(self, value: bool) -> None:
        self._change_drain_gate(value, source="private")

    async def start_session(self, *args: Any, **kwargs: Any) -> Any:
        self.start_calls.append((args, kwargs))
        sid = kwargs.get("creation_session_id") or f"legacy-{len(self.start_calls)}"
        obj = type("LegacySess", (), {"session_id": sid, "status": SessionStatus.IDLE})()
        self.sessions[sid] = obj
        return obj

    def get_session(self, session_id: str, *, exact: bool = False) -> Any:
        self.get_exact_calls.append((session_id, exact))
        return self.sessions.get(session_id)

    def list_sessions(self) -> list[Any]:
        return list(self.sessions.values())

    async def reattach_session_hosts(
        self,
        *,
        remote_recovery_timeout: float = 60.0,
        claim_hosts: bool = True,
        recover_cold: bool = True,
    ) -> int:
        self.reattach_kwargs.append({
            "remote_recovery_timeout": remote_recovery_timeout,
            "claim_hosts": claim_hosts,
            "recover_cold": recover_cold,
        })
        return 0

    async def resume_session(self, session_id: str, *_args: Any, **_kwargs: Any) -> Any:
        self.resume_calls.append(session_id)
        return self.sessions[session_id]

    async def drain(self, **_kw: Any) -> dict[str, Any]:
        self.set_draining(True)
        return {"drained": True, "clean": True}


@pytest.mark.asyncio
async def test_detach_racing_inflight_ensure_never_stops_host(tmp_path: Path) -> None:
    gate = asyncio.Event()
    entered = asyncio.Event()
    transport = _Transport(launch_gate=gate, in_launch=entered)
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _ConnectDriver(c),
    )
    actor = engine.register_session(session_id="s-detach-race", transport=transport, secret_hex="a" * 64)

    ensure_task = asyncio.create_task(actor.ensure())
    await entered.wait()
    snap = await actor.detach(cancel_turn=False)
    assert snap.state is SessionState.STOPPED
    gate.set()

    with pytest.raises(SessionStoppedError):
        await ensure_task
    # Thread 1: detach must NEVER call stop_host() on the raced launch!
    assert transport.stop_calls == 0
    assert len(transport.live_regs) == 1
    await engine.shutdown()


@pytest.mark.asyncio
async def test_try_reattach_restores_background_reconnect_after_unsuccessful_probe(
    tmp_path: Path,
) -> None:
    transport = _Transport()
    sleep_calls = 0
    first_sleep = asyncio.Event()
    resumed_sleep = asyncio.Event()

    async def fake_sleep(_delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            first_sleep.set()
            await asyncio.sleep(10.0)
        else:
            resumed_sleep.set()
            await asyncio.sleep(0.01)

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _ConnectDriver(c),
    )
    actor = engine.register_session(
        session_id="s-reconn",
        transport=transport,
        secret_hex="b" * 64,
        sleep_fn=fake_sleep,
    )
    await actor.ensure()
    transport.unreachable = True
    await actor.on_disconnect("ssh down")
    await first_sleep.wait()

    # Passive probe fails (still unreachable) -> must restore background reconnect loop (Thread 6)!
    assert await actor.try_reattach(passive=True) is None
    await asyncio.wait_for(resumed_sleep.wait(), timeout=2.0)

    # Now SSH recovers -> restored background loop automatically reattaches!
    transport.unreachable = False
    for _ in range(50):
        if actor.snapshot().state is SessionState.IDLE:
            break
        await asyncio.sleep(0.02)
    assert actor.snapshot().state is SessionState.IDLE
    await engine.shutdown()


@pytest.mark.asyncio
async def test_round2_facade_contracts_permissions_model_mcp_events_resume_drain_and_delegation(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "bridge.db")
    db.start_writer()
    legacy = _LegacyStub(db=db)
    transport = _Transport()
    connect_calls: list[bool] = []
    turn_gate = asyncio.Event()
    turn_gate.set()

    facade_box: list[CoreV2SessionFacade] = []

    def make_driver(connected: ConnectedHost) -> _ConnectDriver:
        sid = connected.registration.session_id
        return _ConnectDriver(
            connected,
            emit_turn_complete_to=lambda et, data: facade_box[0]._event_log_for(sid).append(et, data),
            turn_gate=turn_gate,
            on_connect=connect_calls,
        )

    reg_db = tmp_path / "core_v2.db"
    registry1 = SessionRegistryStore(reg_db)
    engine1 = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=make_driver,
    )
    facade1 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine1,
        registry=registry1,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    facade_box.append(facade1)

    # Threads 10 & 22: unsupported targets & creation_before_launch delegate cleanly to legacy!
    remote_acp = SpawnTarget(type="remote-acp", cwd="/ws")
    assert supports_core_v2_target(remote_acp) is False
    await facade1.start_session(remote_acp, agent_name="remote:foo")
    assert len(legacy.start_calls) == 1

    owner_target = SpawnTarget(type="local", project="my-proj", explicit_cwd=False)
    assert supports_core_v2_target(owner_target) is False
    await facade1.start_session(owner_target)
    assert len(legacy.start_calls) == 2

    await facade1.start_session(
        SpawnTarget(type="local", cwd="/ws"),
        creation_session_id="pre-1",
        creation_before_launch=lambda: None,
    )
    assert len(legacy.start_calls) == 3

    with pytest.raises(ValueError, match="not supported by core_v2"):
        await facade1.start_session(remote_acp, use_core_v2=True)

    # Thread 11: get_session(exact=True) forwards exact to legacy.
    assert facade1.get_session("legacy-1", exact=True) is not None
    assert legacy.get_exact_calls[-1] == ("legacy-1", True)

    # Threads 2, 5, 8, 16, 19: start_session persists permission posture, model/effort, target.mcp_servers,
    # connects ACP immediately (persisting acp_session_id!), and exposes status view fields.
    target_with_mcp = SpawnTarget(
        type="local",
        cwd="/ws/app",
        mcp_servers=[{"type": "stdio", "name": "t-mcp", "command": "mcp"}],
    )
    v = await facade1.start_session(
        target_with_mcp,
        session_id="v2-rich",
        permission_callback=lambda *_a: None,
        model="gpt-5",
        effort="high",
    )
    assert v.acp_session_id == "acp-v2-rich"
    assert connect_calls == [False]
    assert dict(v.progress) == {}
    assert v.active_background_tasks == ["bg-agent-1"]
    assert v._prompt_task is None

    # Thread 12: driver emitted turn_complete -> facade does NOT emit a duplicate turn_complete!
    await facade1.submit_prompt("v2-rich", "hello", dedup_key="dk-1")
    await facade1.wait_turn("v2-rich")
    completions = [e for e in v.event_log.get_events(0) if e.event == "turn_complete"]
    assert len(completions) == 1
    assert completions[0].data.get("stop_reason") == "end_turn"

    # Thread 13 & 14: queue during drain, verify replayed dedup_key doesn't enqueue/stall,
    # and releasing drain gate wakes the queued prompt!
    await facade1.drain()
    replayed = await facade1.submit_or_queue_prompt("v2-rich", "hello", dedup_key="dk-1")
    assert replayed["queued"] is False and replayed["turn_index"] == 0
    queued = await facade1.submit_or_queue_prompt("v2-rich", "after-undrain", dedup_key="dk-2")
    assert queued["queued"] is True
    assert len(facade1.list_pending_queue("v2-rich")) == 1
    facade1.set_draining(False)
    for _ in range(50):
        if facade1.list_pending_queue("v2-rich") == [] and not facade1._has_active_turn_task("v2-rich"):
            break
        await asyncio.sleep(0.01)
    assert facade1.list_pending_queue("v2-rich") == []

    # Thread 15: interrupt_turn clears pending prompts and emits queue_cleared.
    turn_gate.clear()
    await facade1.submit_prompt("v2-rich", "long")
    await facade1.submit_or_queue_prompt("v2-rich", "drop-on-interrupt")
    assert len(facade1.list_pending_queue("v2-rich")) == 1
    await facade1.interrupt_turn("v2-rich")
    assert facade1.list_pending_queue("v2-rich") == []
    assert any(e.event == "queue_cleared" for e in v.event_log.get_events(0))
    turn_gate.set()
    await facade1.wait_turn("v2-rich")

    # Thread 17: drain() reports v2_preserved in detach-only mode, and waits in cancel mode.
    turn_gate.clear()
    await facade1.submit_prompt("v2-rich", "inflight")
    await asyncio.sleep(0.02)
    drain_summary = await facade1.drain(timeout=0.05, poll=0.01)
    assert "v2-rich" in drain_summary.get("v2_preserved", [])
    facade1.set_draining(False)
    turn_gate.set()
    await facade1.wait_turn("v2-rich")

    # Flush DB events before restart simulation (Thread 7).
    db.flush()
    event_count_before = len(v.event_log.get_events(0))
    assert event_count_before >= 3
    await facade1.shutdown_core_v2()

    # Restart simulation: check Thread 2 (auto_approve=False), Thread 3 (reattach kwargs),
    # Thread 5 (model/effort), Thread 7 (EventLog rehydration), Thread 8 (target.mcp_servers),
    # Thread 16 (adopt=True on reattach), Thread 18 (resume_session).
    registry2 = SessionRegistryStore(reg_db)
    engine2 = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=make_driver,
    )
    facade2 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine2,
        registry=registry2,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    facade_box[0] = facade2

    cfg_after_restart = facade2._acp_driver_config_for("v2-rich")
    assert cfg_after_restart.auto_approve is False  # Thread 2: no silent auto-approve!
    assert cfg_after_restart.model_override == "gpt-5"  # Thread 5
    assert cfg_after_restart.effort_override == "high"  # Thread 5
    assert cfg_after_restart.mcp_servers == ({"type": "stdio", "name": "t-mcp", "command": "mcp"},)  # Thread 8

    # Thread 7: EventLog rehydrated from DB with monotonic IDs!
    rehydrated_events = facade2._event_log_for("v2-rich").get_events(0)
    assert len(rehydrated_events) == event_count_before

    # Thread 3 & 16: reattach_session_hosts forwards kwargs and adopts ACP!
    reattached = await facade2.reattach_session_hosts(
        recover_cold=False, claim_hosts=False, remote_recovery_timeout=15.0
    )
    assert reattached == 1
    assert legacy.reattach_kwargs[-1] == {
        "remote_recovery_timeout": 15.0,
        "claim_hosts": False,
        "recover_cold": False,
    }
    assert connect_calls[-1] is True  # adopt=True on reattach!

    # Thread 18: stop then resume_session rebinds permission_callback!
    await facade2.stop_session("v2-rich", reap_host=False)
    new_perm = lambda *_a: None  # noqa: E731
    resumed = await facade2.resume_session("v2-rich", permission_callback=new_perm)
    assert resumed.status is SessionStatus.IDLE
    assert facade2._acp_driver_config_for("v2-rich").permission_callback is new_perm

    await facade2.shutdown_core_v2()
    db.close()


def test_transport_builder_guest_argv_env_and_launch_cursor_reset(tmp_path: Path) -> None:
    # Thread 20 & 21: CodeSpace uses codespace["acp_command"] (NEVER host spawn_command)
    # and passes merged base_env into DriverRemoteVenueTransport!
    cs_target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        spawn_command=["agent-codespaces", "ssh", "my-cs", "--remote-cmd-file", "/tmp/host.sh"],
        env={"BASE": "1"},
        copilot_args=["--flag-a"],
        codespace={"name": "my-cs", "repo": "org/repo", "acp_command": ["copilot", "--acp", "--guest"]},
    )
    tr = build_venue_transport(
        "s-cs",
        {
            "target": cs_target.__dict__,
            "cwd": "/workspaces/repo",
            "env_overrides": {"REQ": "2"},
            "copilot_args": ["--flag-b"],
        },
    )
    assert isinstance(tr, DriverRemoteVenueTransport)
    assert tr._child_argv == ("copilot", "--acp", "--guest", "--flag-a", "--flag-b")
    assert tr._base_env == {"BASE": "1", "REQ": "2"}

    # Thread 9: create_core_v2_facade resets initial_last_acked to 0 when launch_id changes!
    legacy = _LegacyStub()
    db_path = tmp_path / "v2.db"
    facade = create_core_v2_facade(
        legacy_manager=legacy,
        db_path=db_path,
        enabled=True,
        transport_factory=lambda _sid, _m: _Transport(),
    )
    try:
        facade._registry.upsert(
            session_id="s-cursor",
            venue_id="local",
            secret_hex="f" * 64,
            cwd="/ws",
            state=SessionState.DISCONNECTED,
            launch_id=_LAUNCH_A,
            last_acked=99,
        )
        new_reg = HostRegistration("s-cursor", _LAUNCH_B, 51000, 1234, 50, _BOOT_ID)
        connected_new = ConnectedHost(
            registration=new_reg,
            tunnel=DirectTunnel("127.0.0.1", 51000),
            attachment=_Attachment(),
        )
        driver = facade._engine._driver_factory(connected_new)
        assert isinstance(driver, AcpSessionDriver)
        assert driver.last_acked == 0
    finally:
        facade._registry.close()
        facade._engine._store.close()
