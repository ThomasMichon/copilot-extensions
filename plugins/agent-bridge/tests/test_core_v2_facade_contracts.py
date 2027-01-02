"""Focused contract & regression tests for core_v2 Round 2 fixes (Threads 1-22)."""

from __future__ import annotations

import asyncio
import time
import types
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver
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
    _host: object, _port: object, _reg: HostRegistration, _target: Any,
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

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id)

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

    async def stop_exact_host(
        self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
    ) -> bool:
        await before_dispatch()
        return await self.stop_host(reg)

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
    ws_app = tmp_path / "ws-app"
    ws_app.mkdir()
    target_with_mcp = SpawnTarget(
        type="local",
        cwd=str(ws_app),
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
    assert len(legacy.reattach_kwargs) == 1
    assert 0.0 < legacy.reattach_kwargs[-1]["remote_recovery_timeout"] <= 15.0
    assert legacy.reattach_kwargs[-1]["claim_hosts"] is False
    assert legacy.reattach_kwargs[-1]["recover_cold"] is False
    assert connect_calls[-1] is True  # adopt=True on reattach!

    # Thread 18 + Round 3 #5: non-forced stop refuses active background tasks; force=True stops,
    # and resume_session rebinds permission_callback!
    from agent_bridge.session_manager import SessionBusyError

    with pytest.raises(SessionBusyError):
        await facade2.stop_session("v2-rich", reap_host=False)
    await facade2.stop_session("v2-rich", force=True, reap_host=False)
    new_perm = lambda *_a: None  # noqa: E731
    resumed = await facade2.resume_session("v2-rich", permission_callback=new_perm)
    # _RawHost has no inspect() capability, so fail-closed adopted-turn projection
    # reports RUNNING until a Host reliably confirms turn_in_flight=False.
    assert resumed.status is SessionStatus.RUNNING
    assert facade2._acp_driver_config_for("v2-rich").permission_callback is new_perm

    await facade2.shutdown_core_v2()
    db.close()


def test_transport_builder_guest_argv_env_and_launch_cursor_reset(tmp_path: Path) -> None:
    # Round 5 #16: CodeSpace targets delegate to legacy until relay provisioning is wired;
    # Container targets use container["acp_command"] (never host spawn_command), forward
    # reverse_forwards, pass merged base_env, and carry installation-qualified policy_context!
    cs_target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        spawn_command=["agent-codespaces", "ssh", "my-cs", "--remote-cmd-file", "/tmp/host.sh"],
        codespace={"name": "my-cs", "repo": "org/repo", "acp_command": ["copilot", "--acp", "--guest"]},
    )
    assert supports_core_v2_target(cs_target) is False

    ct_target = SpawnTarget(
        type="command",
        cwd="/workspaces/repo",
        spawn_command=["agent-containers", "ssh", "my-ct", "--remote-cmd-file", "/tmp/host.sh"],
        env={"BASE": "1"},
        copilot_args=["--flag-a"],
        container={
            "name": "my-ct",
            "ssh": {"host_alias": "ct-1234567890ab"},
            "acp_command": ["copilot", "--acp", "--guest"],
            "reverse_forwards": ["9857:127.0.0.1:9857"],
        },
    )
    tr = build_venue_transport(
        "s-ct",
        {
            "target": ct_target.__dict__,
            "cwd": "/workspaces/repo",
            "env_overrides": {"REQ": "2"},
            "copilot_args": ["--flag-b"],
        },
    )
    assert isinstance(tr, DriverRemoteVenueTransport)
    assert tr._child_argv == ("copilot", "--acp", "--guest", "--flag-a", "--flag-b")
    assert tr._base_env == {"BASE": "1", "REQ": "2"}
    assert tr._transport.reverse_forwards() == ["9857:127.0.0.1:9857"]
    assert tr._policy_context is not None and "agent-bridge.receiving-policy" in tr._policy_context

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
        # Round 3 #18: production wiring supplies on_child_exit callback!
        assert driver._on_child_exit is not None
    finally:
        facade._registry.close()
        facade._engine._store.close()


@pytest.mark.asyncio
async def test_round3_platform_driver_cleanup_reconnect_adopt_and_child_exit(
    tmp_path: Path,
) -> None:
    # Windows delegates new unpinned SSH launches; retained rows can still be read.
    assert supports_core_v2_target(None, platform="win32") is False
    assert supports_core_v2_target(SpawnTarget(type="local", cwd="/ws"), platform="darwin") is False
    assert supports_core_v2_target(SpawnTarget(type="local", cwd="/ws"), platform="linux") is True
    ssh = SpawnTarget(type="ssh", host="box", cwd="/ws")
    assert supports_core_v2_target(ssh, platform="linux")
    assert not supports_core_v2_target(ssh, platform="win32")
    assert supports_core_v2_target(ssh, platform="win32", retained_ssh=True)

    # Round 3 #11: AcpSessionDriver retains partially initialized resources when connect AND cleanup fail,
    # preserves cleanup failure, and allows retryable close() to finish cleanup.
    class _PartialClient:
        def __init__(self) -> None:
            self.shutdown_attempts = 0
            self.fail_shutdown_once = True
            self._on_permission: Any = None
            self.auto_approve = True

        async def start_streams(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def new_session(self, **_kw: Any) -> str:
            raise RuntimeError("new_session boom")

        async def shutdown(self) -> None:
            self.shutdown_attempts += 1
            if self.fail_shutdown_once:
                self.fail_shutdown_once = False
                raise OSError("transient shutdown fail")

    class _PartialStreams:
        def __init__(self) -> None:
            self.reader = object()
            self.writer = object()
            self.on_transport_lost: Any = None
            self.on_child_exit: Any = None
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    partial_client = _PartialClient()
    partial_streams = _PartialStreams()
    reg = HostRegistration("s-partial", _LAUNCH_A, 51000, 1234, 50, _BOOT_ID)
    connected = ConnectedHost(
        registration=reg,
        tunnel=DirectTunnel("127.0.0.1", 51000),
        attachment=_Attachment(),
    )

    async def _open_partial(*_a: Any, **_kw: Any) -> Any:
        return partial_streams

    drv = AcpSessionDriver(
        connected,
        AcpDriverConfig(cwd="/ws"),
        acp_client_factory=lambda **_kw: partial_client,
        streams_opener=_open_partial,
    )
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await drv.connect()
    assert drv._acp_client is partial_client
    assert partial_client.shutdown_attempts == 1
    # Retryable close() finishes cleaning up the retained partial client!
    await drv.close()
    assert partial_client.shutdown_attempts == 2
    assert partial_streams.closed is True

    # Round 3 #17 & #18: automatic reconnect completes ACP adoption (adopt=True) before IDLE,
    # and wired child_exit transitions actor to STOPPED and persists STOPPED in registry!
    adopt_flags: list[bool] = []
    tr = _Transport()
    db_path = tmp_path / "wired.db"
    legacy = _LegacyStub()

    class _AdoptTrackingDriver:
        def __init__(self, conn: ConnectedHost, on_exit: Any) -> None:
            self._conn = conn
            self._on_exit = on_exit
            self.last_acked = 0
            self.closed = False
            self.acp_client = types.SimpleNamespace(
                active_background_tasks=[],
                has_active_background_tasks=False,
                _on_permission=None,
                auto_approve=True,
            )

        async def connect(self, *, adopt: bool = False) -> str:
            adopt_flags.append(adopt)
            return f"acp-{self._conn.registration.session_id}"

        async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
            return {"ok": True, "prompt": prompt}

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            self.closed = True
            await self._conn.close()

    facade_ref: list[CoreV2SessionFacade] = []

    def _df(conn: ConnectedHost) -> _AdoptTrackingDriver:
        sid = conn.registration.session_id

        def _exit(code: int) -> None:
            actor = facade_ref[0]._engine.get_actor(sid)
            if actor is not None:
                async def _go() -> None:
                    await actor.on_child_exit(code)
                    facade_ref[0]._sync_record(actor.snapshot(), background_recovery_enabled=False)

                asyncio.get_running_loop().create_task(_go())

        return _AdoptTrackingDriver(conn, _exit)

    engine = SessionEngine(
        tmp_path / "ops-wired.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=_df,
    )
    reg_store = SessionRegistryStore(db_path)
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    facade_ref.append(facade)
    try:
        await facade.start_session(SpawnTarget(type="local", cwd=str(tmp_path)), session_id="s-auto")
        actor = engine.get_actor("s-auto")
        assert actor is not None
        assert adopt_flags == [False]
        # Trigger transport disconnect -> automatic _reconnect_loop MUST call connect(adopt=True)!
        await actor.on_disconnect("ssh-drop")
        for _ in range(50):
            if actor.snapshot().state is SessionState.IDLE and len(adopt_flags) >= 2:
                break
            await asyncio.sleep(0.01)
        assert actor.snapshot().state is SessionState.IDLE
        assert adopt_flags[-1] is True

        # Trigger child exit -> actor transitions STOPPED, closes dead driver, persists STOPPED!
        live_drv = actor.driver
        assert isinstance(live_drv, _AdoptTrackingDriver)
        live_drv._on_exit(1)
        for _ in range(50):
            if actor.snapshot().state is SessionState.STOPPED:
                break
            await asyncio.sleep(0.01)
        assert actor.snapshot().state is SessionState.STOPPED
        assert live_drv.closed is True
        rec = reg_store.get("s-auto")
        assert rec is not None and rec.state is SessionState.STOPPED
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_round3_db_exclusion_interrupt_fence_resume_adopted_usage_native_id_and_ops(
    tmp_path: Path,
) -> None:
    from agent_bridge.models import ContextThresholds
    from agent_bridge.session_manager import DaemonDrainingError, SessionBusyError

    db = Database(tmp_path / "bridge-r3.db")
    db.start_writer()
    legacy = _LegacyStub(db=db)
    legacy._thresholds = ContextThresholds(warning=75, critical=90)  # type: ignore[attr-defined]
    tr = _Transport()
    run_turn_calls: list[str] = []
    fail_next_turn = False
    inspect_response: dict[str, Any] = {
        "state": "responsive",
        "snapshot": {"turn_in_flight": True, "turn_tracking_reliable": True},
    }
    elicitation_calls: list[tuple[str, Any, str]] = []
    permission_calls: list[tuple[str, str]] = []
    resync_replays: list[bool] = []
    facade_box: list[CoreV2SessionFacade] = []

    class _InspectableClient:
        def __init__(self, sid: str) -> None:
            self.sid = sid
            self.active_background_tasks: list[str] = []
            self.has_active_background_tasks = False
            self._on_permission: Any = None
            self.auto_approve = True
            self.adopted_hosted_turn = False

        def resolve_elicitation(
            self, tool_call_id: str, content: Any, *, action: str = "accept", **_kw: Any
        ) -> bool:
            elicitation_calls.append((tool_call_id, content, action))
            return True

        def resolve_permission(self, request_id: str, option_id: str) -> bool:
            permission_calls.append((request_id, option_id))
            return True

    class _InspectableAttachment(_Attachment):
        def __init__(self) -> None:
            super().__init__()
            self.client: Any = self

        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            return dict(inspect_response)

    async def _attach_inspectable(
        _host: object, _port: object, _reg: HostRegistration, _target: Any,
    ) -> _InspectableAttachment:
        return _InspectableAttachment()

    class _RichDriver:
        def __init__(self, conn: ConnectedHost) -> None:
            self._connected = conn
            self.sid = conn.registration.session_id
            self.last_acked = 0
            self.acp_client = _InspectableClient(self.sid)

        def set_permission_callback(self, cb: Any, *, auto_approve: bool | None = None) -> None:
            self.acp_client._on_permission = cb
            if auto_approve is not None:
                self.acp_client.auto_approve = auto_approve

        async def connect(self, *, adopt: bool = False, suppress_replay: bool | None = None) -> str:
            if suppress_replay is False:
                resync_replays.append(True)
                facade_box[0]._reduce_acp_event(
                    self.sid, "agent_message", {"text": "replayed-history", "history_replay": True}
                )
            return f"acp-native-{self.sid}"

        async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
            nonlocal fail_next_turn
            run_turn_calls.append(prompt)
            if fail_next_turn:
                fail_next_turn = False
                raise RuntimeError("pre-send acp init failure")
            return {"ok": True, "prompt": prompt}

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            await self._connected.close()

    reg_db = tmp_path / "core_v2_r3.db"
    engine1 = SessionEngine(
        tmp_path / "ops_r3.db",
        reconciler=RegistrationReconciler(attach_fn=_attach_inspectable),
        driver_factory=_RichDriver,
    )
    facade1 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine1,
        registry=SessionRegistryStore(reg_db),
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    facade_box.append(facade1)

    try:
        # Create WITHOUT permission callback initially.
        v = await facade1.start_session(SpawnTarget(type="local", cwd=str(tmp_path)), session_id="s-r3")
        assert v.acp_session_id == "acp-native-s-r3"

        # Round 3 #1: history-parent row exists in DB for EventLog, but is excluded from legacy
        # list_sessions() AND excluded from legacy gc_eligible_session_ids()!
        facade1._event_log_for("s-r3").append("custom", {"k": "v"})
        db.flush()
        assert db.get_session("s-r3") is not None
        assert all(r["id"] != "s-r3" for r in db.list_sessions())
        assert "s-r3" not in db.gc_eligible_session_ids(["idle", "stopped", "running"], time.time() + 99999)

        # Round 3 #13: resolve v2 session by native ACP ID (preserving exact=True)!
        by_native = facade1.get_session("acp-native-s-r3")
        assert by_native is not None and by_native.session_id == "s-r3"
        assert facade1.get_session("acp-native-s-r3", exact=True) is None

        # Round 3 #2: submit_prompt() followed IMMEDIATELY by interrupt_turn() without yielding
        # drops the unsent turn BEFORE actor.submit() is ever called!
        await facade1.submit_prompt("acp-native-s-r3", "must-never-send")
        await facade1.interrupt_turn("acp-native-s-r3")
        await facade1.wait_turn("s-r3")
        assert "must-never-send" not in run_turn_calls
        assert any(
            e.event == "turn_complete" and e.data.get("stop_reason") == "interrupted"
            for e in facade1._event_log_for("s-r3").get_events(0)
        )

        # Round 3 #7: pre-send/submit failure emits canonical `error` event with `message`!
        fail_next_turn = True
        await facade1.submit_prompt("s-r3", "boom-prompt")
        with pytest.raises(RuntimeError, match="pre-send acp init failure"):
            await facade1.wait_turn("s-r3")
        assert any(
            e.event == "error" and "pre-send acp init failure" in str(e.data.get("message", ""))
            for e in facade1._event_log_for("s-r3").get_events(0)
        )

        # Round 3 #12: ACP events reduce into progress, usage (preserving model on model=None), and thresholds!
        facade1._reduce_acp_event("s-r3", "agent_message", {"text": "PROGRESS: phase=build"})
        facade1._reduce_acp_event(
            "s-r3",
            "usage_update",
            {"context_size": 1000, "context_used": 800, "model": "gpt-5.4"},
        )
        facade1._reduce_acp_event(
            "s-r3",
            "usage_update",
            {"context_size": 1000, "context_used": 820, "model": None},
        )
        view_after_usage = facade1.get_session("s-r3")
        assert view_after_usage.progress.get("phase") == "build"
        assert view_after_usage.usage_model == "gpt-5.4"
        assert view_after_usage.context_used == 820
        assert any(
            e.event == "context_warning" and e.data.get("threshold") == 75
            for e in facade1._event_log_for("s-r3").get_events(0)
        )

        # Round 3 #16 + Round 4 #1: interactive answer_ask_user, answer_permission, and resync_session
        # rebuild the existing DB-backed EventLog in place!
        log_before_resync = facade1._event_log_for("s-r3")
        assert await facade1.answer_ask_user("acp-native-s-r3", "tc-1", {"ok": True}) is True
        assert await facade1.answer_permission("acp-native-s-r3", "req-1", "allow_once") is True
        assert elicitation_calls == [("tc-1", {"ok": True}, "accept")]
        assert permission_calls == [("req-1", "allow_once")]
        rebuilt_cnt = await facade1.resync_session("s-r3")
        assert rebuilt_cnt == 1 and resync_replays == [True]
        assert facade1._event_log_for("s-r3") is log_before_resync

        # Round 3 #14: resume_session refuses worktree_writer on v2 BEFORE side effects!
        with pytest.raises(ValueError, match="worktree_writer"):
            await facade1.resume_session("s-r3", worktree_writer=object())

        # Round 3 #4: resume_session rejects while draining!
        facade1.set_draining(True)
        with pytest.raises(DaemonDrainingError):
            await facade1.resume_session("s-r3")
        facade1.set_draining(False)

        # Round 3 #3 & #15: resume with permission_callback on ALREADY-CONNECTED driver rebinds live
        # client AND persists requires_manual_permission for next restart!
        rebound_cb = lambda *_a: None  # noqa: E731
        await facade1.resume_session("s-r3", permission_callback=rebound_cb)
        actor1 = engine1.get_actor("s-r3")
        assert actor1 is not None and actor1.driver is not None
        assert actor1.driver.acp_client._on_permission is rebound_cb  # type: ignore[attr-defined]

        # Round 3 #9: simulate persisted 'admitted' (never dispatched) + 'dispatched' (unknown send) turns!
        facade1._registry.allocate_turn_index("s-r3", prompt="never-sent-before-crash", dedup_key="dk-admit")
        idx_disp, _ = facade1._registry.allocate_turn_index("s-r3", prompt="sent-before-crash", dedup_key="dk-disp")
        facade1._registry.update_turn_status("s-r3", idx_disp, "dispatched")

        # Round 3 #16: handoff_session spawns fresh v2 successor and detaches predecessor!
        succ = await facade1.handoff_session("s-r3", reason="test-handoff", seed=False)
        assert succ.session_id != "s-r3"
        assert facade1.get_session("s-r3").status is SessionStatus.STOPPED
        assert any(e.event == "session_handoff" for e in facade1._event_log_for("s-r3").get_events(0))

        # Resume s-r3 again so restart sees it active and reattaches.
        await facade1.resume_session("s-r3", drain=False)
        await facade1.shutdown_core_v2()

        # Restart facade2: verify #3 (auto_approve=False), #6 (adopted turn blocks end_session_if_idle),
        # #9 (admitted turn dispatched, dispatched turn marked unknown_interrupted without re-sending),
        # #12 (usage/progress survived restart)!
        engine2 = SessionEngine(
            tmp_path / "ops_r3.db",
            reconciler=RegistrationReconciler(attach_fn=_attach_inspectable),
            driver_factory=_RichDriver,
        )
        facade2 = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=engine2,
            registry=SessionRegistryStore(reg_db),
            transport_factory=lambda _sid, _m: tr,
            enabled=True,
        )
        facade_box[0] = facade2
        assert facade2._acp_driver_config_for("s-r3").auto_approve is False
        restarted_view = facade2.get_session("s-r3")
        assert restarted_view.usage_model == "gpt-5.4"
        assert restarted_view.progress.get("phase") == "build"

        run_turn_calls.clear()
        await facade2.reattach_session_hosts()
        # Round 4 #4 & #8: while adopted Host reports turn_in_flight=True, direct submit_prompt is
        # rejected (AdoptedTurnBusyError), pending/admitted work is held, and end_session_if_idle refuses!
        from agent_bridge.adopted_turn import AdoptedTurnBusyError

        with pytest.raises(AdoptedTurnBusyError):
            await facade2.submit_prompt("s-r3", "blocked-by-adopted-turn")
        with pytest.raises(SessionBusyError):
            await facade2.end_session_if_idle("s-r3")
        assert "never-sent-before-crash" not in run_turn_calls
        assert "sent-before-crash" not in run_turn_calls
        assert len(facade2._registry.list_turns_by_status("s-r3", "unknown_interrupted")) == 1

        # Once Host confirms turn_in_flight=False & turn_tracking_reliable=True, admitted turn drains
        # and end_session_if_idle succeeds & retires the session completely!
        inspect_response = {
            "state": "responsive",
            "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True},
        }
        facade2._schedule_pending_drain("s-r3")
        for _ in range(50):
            if "never-sent-before-crash" in run_turn_calls and not facade2._has_active_turn_task("s-r3"):
                break
            await asyncio.sleep(0.01)
        assert "never-sent-before-crash" in run_turn_calls
        from test_core_v2_routes import _running_incumbent

        actor2 = engine2.get_actor("s-r3")
        assert actor2 is not None and actor2.driver is not None
        async with _running_incumbent() as incumbent:
            setattr(actor2.driver, "acp_client", incumbent)
            ended = await facade2.end_session_if_idle("s-r3")
        assert ended.status is SessionStatus.ENDED
        assert facade2.get_session("s-r3") is None
        assert all(s.session_id != "s-r3" for s in facade2.list_sessions())
        await facade2.shutdown_core_v2()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_round4_ssh_shell_close_adopt_unreachable_interrupt_handoff_and_v2_inspect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host import far_side_client
    from agent_remote_driver.session_host.client import SessionHostClient

    # Round 4 #17: Windows SSH shells delegate to legacy via far_side_ssh_supported().
    assert (
        supports_core_v2_target(
            SpawnTarget(type="ssh", host="win-box", cwd="C:\\ws", ssh_shell="pwsh"),
            platform="linux",
        )
        is False
    )
    assert (
        supports_core_v2_target(
            SpawnTarget(type="ssh", host="win-box", cwd="C:\\ws", ssh_shell="cmd"),
            platform="linux",
        )
        is False
    )
    assert (
        supports_core_v2_target(
            SpawnTarget(type="ssh", host="linux-box", cwd="/ws", ssh_shell="bash"),
            platform="linux",
        )
        is True
    )

    # Round 4 #5 & #6: AcpSessionDriver ignores transport-lost during intentional close()
    # AND sets adopted_hosted_turn=True when connecting with adopt=True!
    transport_lost_callbacks = 0

    def _on_tl() -> None:
        nonlocal transport_lost_callbacks
        transport_lost_callbacks += 1

    class _AdoptClient:
        def __init__(self) -> None:
            self.adopted_hosted_turn = False
            self.adopted_ids: list[str] = []
            self.cancel_force_calls: list[bool] = []
            self._on_permission: Any = None
            self.auto_approve = True

        async def start_streams(self, *_a: Any, **_kw: Any) -> None:
            return None

        def adopt_session(self, sid: str) -> None:
            self.adopted_ids.append(sid)

        async def cancel_prompt(self, *, force: bool = False) -> None:
            self.cancel_force_calls.append(force)

        async def shutdown(self) -> None:
            return None

    class _StreamsThatFireLostOnClose:
        def __init__(self) -> None:
            self.reader = object()
            self.writer = object()
            self.on_transport_lost: Any = None
            self.on_child_exit: Any = None

        async def aclose(self) -> None:
            if callable(self.on_transport_lost):
                self.on_transport_lost()

    adopt_client = _AdoptClient()
    close_streams = _StreamsThatFireLostOnClose()
    reg = HostRegistration("s-r4", _LAUNCH_A, 51000, 1234, 50, _BOOT_ID)
    connected = ConnectedHost(
        registration=reg,
        tunnel=DirectTunnel("127.0.0.1", 51000),
        attachment=_Attachment(),
    )

    async def _open_adopt(*_a: Any, **_kw: Any) -> Any:
        return close_streams

    drv = AcpSessionDriver(
        connected,
        AcpDriverConfig(cwd="/ws", acp_session_id="acp-existing"),
        acp_client_factory=lambda **_kw: adopt_client,
        streams_opener=_open_adopt,
        on_transport_lost=_on_tl,
    )
    await drv.connect(adopt=True)
    assert adopt_client.adopted_ids == ["acp-existing"]
    assert adopt_client.adopted_hosted_turn is True
    # Round 4 #8: interrupt(force=True) forwards force=True to cancel_prompt!
    await drv.interrupt(force=True)
    assert adopt_client.cancel_force_calls == [True]
    # Intentional close() firing on_transport_lost MUST be ignored!
    await drv.close()
    assert transport_lost_callbacks == 0

    # Round 4 #7, #12, #13, #15, #16:
    # - try_reattach() on initial UNREACHABLE starts passive reconnect loop & wakes pending queue
    # - _is_adopted_turn_live() calls authenticated far_side_client.inspect() for real SessionHostClient
    # - handoff_session() preserves requires_manual_permission & synthesizes brief when seed_text=None
    # - interrupt_turn() cancels a prompt queued inside SessionActor before _drain_loop() runs!
    tr = _Transport()
    tr.unreachable = True
    tr.live_regs.append(HostRegistration("s-unreach", _LAUNCH_A, 51000, 1234, 50, _BOOT_ID))
    legacy = _LegacyStub()
    inspect_v2_calls: list[tuple[str, int, str]] = []

    async def _fake_v2_inspect(
        host: str, port: int, auth: Any, expected: Any, *, timeout: float = 1.0
    ) -> dict[str, Any]:
        inspect_v2_calls.append((host, port, auth.launch_id))
        return {
            "state": "responsive",
            "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True},
        }

    monkeypatch.setattr(far_side_client, "inspect", _fake_v2_inspect)

    real_shc = SessionHostClient.__new__(SessionHostClient)
    real_shc._closed = True

    class _RealShcAttachment(_Attachment):
        def __init__(self) -> None:
            super().__init__()
            self.client: Any = real_shc

    async def _attach_real_shc(
        _host: object, _port: object, _reg: HostRegistration, _target: Any
    ) -> _RealShcAttachment:
        return _RealShcAttachment()

    sent_prompts: list[tuple[str, str]] = []
    cancel_force_seen: list[bool] = []

    class _SimpleDriver:
        def __init__(self, conn: ConnectedHost) -> None:
            self._connected = conn
            self.sid = conn.registration.session_id
            self.last_acked = 0
            self.acp_client = types.SimpleNamespace(
                active_background_tasks=[],
                has_active_background_tasks=False,
                adopted_hosted_turn=True,
                _on_permission=None,
                auto_approve=True,
            )

        async def connect(self, *, adopt: bool = False) -> str:
            return f"acp-{self.sid}"

        async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
            sent_prompts.append((self.sid, prompt))
            return {"ok": True}

        async def interrupt(self, *, force: bool = False) -> None:
            cancel_force_seen.append(force)

        async def close(self) -> None:
            await self._connected.close()

    engine = SessionEngine(
        tmp_path / "ops-r4.db",
        reconciler=RegistrationReconciler(attach_fn=_attach_real_shc),
        driver_factory=_SimpleDriver,
    )
    reg_store = SessionRegistryStore(tmp_path / "reg-r4.db")
    reg_store.upsert(
        session_id="s-unreach",
        venue_id="local:test",
        secret_hex="ab" * 32,
        cwd=str(tmp_path),
        state=SessionState.DISCONNECTED,
        launch_id=_LAUNCH_A,
        metadata={"requires_manual_permission": True, "target": {"type": "local", "cwd": str(tmp_path)}},
    )
    reg_store.enqueue_pending_prompt("s-unreach", "wake-after-reconnect")
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    try:
        # Initial passive reattach encounters UNREACHABLE -> starts passive reconnect loop!
        assert await facade.reattach_session_hosts() == 0
        actor = engine.get_actor("s-unreach")
        assert actor is not None and actor._reconnect_task is not None
        # Restore reachability -> reconnect loop succeeds, runs authenticated v2 inspect, & drains queue!
        tr.unreachable = False
        for _ in range(100):
            if ("s-unreach", "wake-after-reconnect") in sent_prompts and not facade._has_active_turn_task("s-unreach"):
                break
            await asyncio.sleep(0.02)
        assert ("s-unreach", "wake-after-reconnect") in sent_prompts
        assert len(inspect_v2_calls) >= 1 and inspect_v2_calls[0][2] == _LAUNCH_A

        # Round 4 #8: interrupt_turn on adopted session forwards force=True!
        facade._adopted_hosts.add("s-unreach")
        await facade.interrupt_turn("s-unreach")
        assert True in cancel_force_seen

        # Round 4 #3 & #13: handoff_session preserves requires_manual_permission (even without callback)
        # AND synthesizes a continuation brief when seed=True, seed_text=None!
        facade._adopted_hosts.discard("s-unreach")
        succ = await facade.handoff_session("s-unreach", reason="context-full", seed=True)
        await facade.wait_turn(succ.session_id)
        assert facade._acp_driver_config_for(succ.session_id).auto_approve is False
        assert any(
            sid == succ.session_id and "Continuing handoff from session s-unreach" in p
            for sid, p in sent_prompts
        )

        # Round 4 #15: interrupt drops a prompt queued inside SessionActor before _drain_loop() runs!
        sent_before = len(sent_prompts)
        facade._turn_generations[succ.session_id] = facade._turn_generations.get(succ.session_id, 0)
        succ_actor = engine.get_actor(succ.session_id)
        assert succ_actor is not None
        submit_coro = asyncio.create_task(
            succ_actor.submit(
                "queued-then-cancelled",
                cancelled_check=lambda: True,
            )
        )
        res = await submit_coro
        assert res.get("stop_reason") == "interrupted"
        assert len(sent_prompts) == sent_before
    finally:
        await facade.shutdown_core_v2()
