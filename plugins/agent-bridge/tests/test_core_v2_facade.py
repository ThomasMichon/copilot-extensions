"""Focused tests for core_v2 AcpSessionDriver, SessionActor, and CoreV2SessionFacade."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver
from agent_bridge.core_v2.actor import SessionEngine, SessionState
from agent_bridge.core_v2.facade import (
    CORE_V2_ENV,
    CoreV2SessionFacade,
    core_v2_enabled_from_env,
    create_core_v2_facade,
)
from agent_bridge.core_v2.operations import OperationConflictError
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TunnelHandle,
    VenueCapabilities,
)
from agent_bridge.db import Database
from agent_bridge.models import ServiceConfig, StartSessionResponse
from agent_bridge.prompt_models import SubmitPromptResponse
from agent_bridge.routes.sessions import _session_info
from agent_bridge.session_manager import DaemonDrainingError, SessionBusyError
from agent_bridge.session_prompts import SessionNotRunningError, SessionStoppedError
from agent_bridge.session_runtime import session_manager_from_config
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_LAUNCH_ID = "a" * 32


@dataclass
class _FakeRawHostClient:
    acked: list[int] = field(default_factory=list)
    written: list[bytes] = field(default_factory=list)
    child_alive: bool = True
    child_exit_code: int = 0
    closed: bool = False

    async def frames(self) -> AsyncIterator[tuple[int, bytes]]:
        if False:
            yield 0, b""

    async def ack(self, seq: int) -> None:
        self.acked.append(seq)

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        return {
            "state": "responsive",
            "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True},
        }

    async def write(self, data: bytes) -> None:
        self.written.append(data)

    async def close(self) -> None:
        self.closed = True


@dataclass
class _FakeHello:
    max_seq: int = 0
    child_pid: int = 4321


@dataclass
class _FakeAttachment:
    client: _FakeRawHostClient
    hello: _FakeHello = field(default_factory=_FakeHello)
    generation: str = "gen-1"


@dataclass
class _FakeStreams:
    tracking_client: Any
    reader: Any = field(default_factory=object)
    writer: Any = field(default_factory=object)
    on_transport_lost: Any = None
    on_child_exit: Any = None
    close_errors: list[Exception] = field(default_factory=list)
    close_calls: int = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        if self.close_errors:
            raise self.close_errors.pop(0)


@dataclass
class _FakeAcpClient:
    started_streams: list[tuple[Any, Any, int | None]] = field(default_factory=list)
    new_sessions: list[tuple[str, list[dict[str, Any]] | None]] = field(default_factory=list)
    loaded_sessions: list[tuple[str, str, bool]] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    cancels: int = 0
    shutdowns: int = 0
    shutdown_errors: list[Exception] = field(default_factory=list)
    send_prompt_errors: list[Exception] = field(default_factory=list)
    transport_lost_calls: int = 0
    host_child_exits: list[int] = field(default_factory=list)
    callback_order: list[str] = field(default_factory=list)
    new_session_id: str = "acp-sess-1"
    connect_gate: asyncio.Event | None = None
    in_new_session: asyncio.Event | None = None
    is_running: bool = True

    async def start_streams(
        self,
        reader: Any,
        writer: Any,
        *,
        child_pid: int | None = None,
    ) -> None:
        self.started_streams.append((reader, writer, child_pid))

    async def new_session(
        self,
        *,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> str:
        self.new_sessions.append((cwd, mcp_servers))
        if self.in_new_session is not None:
            self.in_new_session.set()
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        return self.new_session_id

    async def load_session(
        self,
        *,
        cwd: str,
        session_id: str,
        suppress_replay: bool = True,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.loaded_sessions.append((cwd, session_id, suppress_replay))

    async def send_prompt(self, text: str) -> dict[str, Any]:
        self.prompts.append(text)
        if self.send_prompt_errors:
            raise self.send_prompt_errors.pop(0)
        return {"text": f"reply:{text}", "stop_reason": "end_turn"}

    async def cancel_prompt(self) -> None:
        self.cancels += 1

    # Matches real AcpClient.mark_transport_lost(self) -> None (zero arguments).
    def mark_transport_lost(self) -> None:
        self.transport_lost_calls += 1
        self.is_running = False
        self.callback_order.append("client.mark_transport_lost")

    def mark_host_child_exited(self, exit_code: int) -> None:
        self.host_child_exits.append(exit_code)
        self.is_running = False
        self.callback_order.append(f"client.mark_host_child_exited:{exit_code}")

    async def shutdown(self) -> None:
        self.shutdowns += 1
        if self.shutdown_errors:
            raise self.shutdown_errors.pop(0)


@pytest.mark.asyncio
async def test_acp_session_driver_connects_tracks_cursor_routes_callbacks_and_detaches() -> None:
    raw_client = _FakeRawHostClient()
    reg = HostRegistration("sess-1", _LAUNCH_ID, 51234, 4321, 9001, _BOOT_ID)
    tunnel = DirectTunnel("127.0.0.1", 51234)
    connected = ConnectedHost(
        registration=reg,
        tunnel=tunnel,
        attachment=_FakeAttachment(raw_client),
    )

    opened_streams: list[_FakeStreams] = []
    acp_client = _FakeAcpClient()
    lost_events: list[str] = []
    exit_codes: list[int] = []
    persisted_acp_ids: list[str] = []

    async def open_streams(tracking: Any, **_kwargs: Any) -> Any:
        st = _FakeStreams(tracking_client=tracking)
        opened_streams.append(st)
        return st

    def on_child_exit(code: int) -> None:
        acp_client.callback_order.append(f"external.on_child_exit:{code}")
        exit_codes.append(code)

    driver = AcpSessionDriver(
        connected,
        AcpDriverConfig(
            cwd="/workspaces/app",
            initial_last_acked=5,
            on_acp_session_id=persisted_acp_ids.append,
        ),
        acp_client_factory=lambda **_kw: acp_client,
        streams_opener=open_streams,
        on_transport_lost=lambda: lost_events.append("lost"),
        on_child_exit=on_child_exit,
    )

    assert driver.last_acked == 5
    res1 = await driver.run_turn("hello", dedup_key="k1")
    assert res1["text"] == "reply:hello"
    assert res1["acp_session_id"] == "acp-sess-1"
    assert persisted_acp_ids == ["acp-sess-1"]
    assert acp_client.new_sessions == [("/workspaces/app", None)]
    assert acp_client.started_streams[0][2] == 4321

    # Simulate ACKed frames advancing last_acked monotonically.
    await opened_streams[0].tracking_client.ack(12)
    await opened_streams[0].tracking_client.ack(9)  # out-of-order lower seq doesn't regress cursor
    assert driver.last_acked == 12

    # Second turn reuses existing connection without re-creating session.
    res2 = await driver.run_turn("world")
    assert res2["last_acked"] == 12
    assert len(acp_client.new_sessions) == 1

    await driver.interrupt()
    assert acp_client.cancels == 1

    # Transport loss (0-arg) and child exit (forwarded BEFORE external callback) propagate cleanly.
    opened_streams[0].on_transport_lost()
    assert acp_client.transport_lost_calls == 1
    assert lost_events == ["lost"]

    opened_streams[0].on_child_exit(137)
    assert driver.child_exit_code == 137
    assert acp_client.host_child_exits == [137]
    assert exit_codes == [137]
    assert acp_client.callback_order[-2:] == [
        "client.mark_host_child_exited:137",
        "external.on_child_exit:137",
    ]

    # Retryable close: if AcpClient.shutdown fails once, streams and host still close,
    # and a retry finishes AcpClient.shutdown without double-closing streams/tunnel.
    acp_client.shutdown_errors.append(RuntimeError("transient shutdown"))
    with pytest.raises(RuntimeError, match="transient shutdown"):
        await driver.close()
    assert opened_streams[0].close_calls == 1
    assert tunnel.closed is True
    assert raw_client.closed is True

    await driver.close()
    assert acp_client.shutdowns == 2
    assert opened_streams[0].close_calls == 1


@pytest.mark.asyncio
async def test_acp_driver_replays_early_child_exit_and_persists_id_before_first_prompt() -> None:
    raw_client = _FakeRawHostClient()
    reg = HostRegistration("sess-early", _LAUNCH_ID, 51234, 4321, 9001, _BOOT_ID)
    connected = ConnectedHost(
        registration=reg,
        tunnel=DirectTunnel("127.0.0.1", 51234),
        attachment=_FakeAttachment(raw_client),
    )

    gate = asyncio.Event()
    entered = asyncio.Event()
    acp_client = _FakeAcpClient(
        connect_gate=gate,
        in_new_session=entered,
        new_session_id="acp-before-prompt",
        send_prompt_errors=[RuntimeError("prompt failed mid-turn")],
    )
    streams_box: list[_FakeStreams] = []
    persisted: list[str] = []

    async def open_streams(tracking: Any, **_kwargs: Any) -> Any:
        st = _FakeStreams(tracking_client=tracking)
        streams_box.append(st)
        return st

    driver = AcpSessionDriver(
        connected,
        AcpDriverConfig(cwd="/ws", on_acp_session_id=persisted.append),
        acp_client_factory=lambda **_kw: acp_client,
        streams_opener=open_streams,
    )

    turn_task = asyncio.create_task(driver.run_turn("first prompt"))
    await entered.wait()
    # Child exits BEFORE _acp_client is published by connect().
    streams_box[0].on_child_exit(42)
    gate.set()

    with pytest.raises(RuntimeError, match="prompt failed mid-turn"):
        await turn_task

    # Both: ACP session ID was persisted BEFORE send_prompt failed, AND early child exit was forwarded.
    assert persisted == ["acp-before-prompt"]
    assert acp_client.host_child_exits == [42]
    await driver.close()


@pytest.mark.asyncio
async def test_acp_session_driver_loads_existing_session_and_handles_close_during_connect(
) -> None:
    raw_client = _FakeRawHostClient()
    reg = HostRegistration("sess-2", _LAUNCH_ID, 51234, 4321, 9001, _BOOT_ID)
    tunnel = DirectTunnel("127.0.0.1", 51234)
    connected = ConnectedHost(
        registration=reg,
        tunnel=tunnel,
        attachment=_FakeAttachment(raw_client),
    )

    acp_client = _FakeAcpClient()

    async def open_streams(tracking: Any, **_kwargs: Any) -> Any:
        return _FakeStreams(tracking_client=tracking)

    driver = AcpSessionDriver(
        connected,
        AcpDriverConfig(cwd="/workspaces/app", acp_session_id="existing-acp-42"),
        acp_client_factory=lambda **_kw: acp_client,
        streams_opener=open_streams,
    )
    assert await driver.connect() == "existing-acp-42"
    assert acp_client.loaded_sessions == [("/workspaces/app", "existing-acp-42", True)]
    assert acp_client.new_sessions == []
    await driver.close()

    # Concurrent close during connect tears down partial resources and refuses publication.
    gate = asyncio.Event()
    entered = asyncio.Event()
    blocking_client = _FakeAcpClient(connect_gate=gate, in_new_session=entered)
    streams_box: list[_FakeStreams] = []

    async def open_streams_2(tracking: Any, **_kwargs: Any) -> Any:
        st = _FakeStreams(tracking_client=tracking)
        streams_box.append(st)
        return st

    connected2 = ConnectedHost(
        registration=reg,
        tunnel=DirectTunnel("127.0.0.1", 51234),
        attachment=_FakeAttachment(_FakeRawHostClient()),
    )
    driver2 = AcpSessionDriver(
        connected2,
        AcpDriverConfig(cwd="/workspaces/app"),
        acp_client_factory=lambda **_kw: blocking_client,
        streams_opener=open_streams_2,
    )
    task = asyncio.create_task(driver2.connect())
    await entered.wait()
    await driver2.close()
    gate.set()
    with pytest.raises(RuntimeError, match="closed"):
        await task
    assert blocking_client.shutdowns == 1
    assert streams_box[0].close_calls == 1


# ---------------------------------------------------------------------------
# SessionActor / SessionEngine lifecycle regression tests (Threads 3 & 4)
# ---------------------------------------------------------------------------


@dataclass
class _StubVenueTransport:
    venue_id: str
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    awake: bool | None = True
    live_regs: list[HostRegistration] = field(default_factory=list)
    launch_calls: int = 0
    stop_calls: int = 0
    list_calls: int = 0
    aclose_calls: int = 0

    async def is_target_awake(self) -> bool | None:
        return self.awake

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        self.list_calls += 1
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
        reg = HostRegistration(
            session_id=session_id,
            launch_id=launch_id,
            remote_port=52000 + self.launch_calls,
            host_pid=8000 + self.launch_calls,
            host_start_ticks=1000,
            boot_id=_BOOT_ID,
        )
        self.live_regs.append(reg)
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self.stop_calls += 1
        self.live_regs = [r for r in self.live_regs if r.launch_id != reg.launch_id]
        return True

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _StubDriver:
    def __init__(
        self,
        connected: ConnectedHost,
        *,
        turn_gate: asyncio.Event | None = None,
        close_errors: list[Exception] | None = None,
        interrupt_error: Exception | None = None,
        on_acp_session_id: Any = None,
        prompt_error: Exception | None = None,
    ) -> None:
        self._connected = connected
        self._last_acked = 0
        self._turn_gate = turn_gate
        self._close_errors = list(close_errors or [])
        self._interrupt_error = interrupt_error
        self._on_acp_session_id = on_acp_session_id
        self._prompt_error = prompt_error
        self.in_turn = asyncio.Event()
        self.prompts: list[str] = []
        self.interrupts = 0
        self.close_calls = 0

    @property
    def last_acked(self) -> int:
        return self._last_acked

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        acp_sid = f"acp-{self._connected.registration.session_id}"
        if self._on_acp_session_id is not None:
            self._on_acp_session_id(acp_sid)
        self.prompts.append(prompt)
        self.in_turn.set()
        if self._turn_gate is not None:
            await self._turn_gate.wait()
        if self._prompt_error is not None:
            raise self._prompt_error
        self._last_acked += 1
        return {
            "engine": "core_v2",
            "prompt": prompt,
            "acp_session_id": acp_sid,
            "last_acked": self._last_acked,
        }

    async def interrupt(self) -> None:
        self.interrupts += 1
        if self._interrupt_error is not None:
            raise self._interrupt_error

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_errors:
            raise self._close_errors.pop(0)
        await self._connected.close()


async def _fake_attach(
    _host: str, _port: int, _reg: HostRegistration, _target: Any,
) -> _FakeAttachment:
    return _FakeAttachment(_FakeRawHostClient())


@pytest.mark.asyncio
async def test_engine_shutdown_calls_driver_close_and_retains_failed_cleanup_for_retry(
    tmp_path: Path,
) -> None:
    transport = _StubVenueTransport(venue_id="local:shutdown")
    drivers: list[_StubDriver] = []

    def make_driver(connected: ConnectedHost) -> _StubDriver:
        drv = _StubDriver(connected, close_errors=[RuntimeError("driver close failed once")])
        drivers.append(drv)
        return drv

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=make_driver,
    )
    actor = engine.register_session(
        session_id="s-close",
        transport=transport,
        secret_hex="c" * 64,
    )
    await actor.ensure()
    assert len(drivers) == 1

    # First shutdown invokes driver.close() and surfaces the transient error while retaining driver.
    with pytest.raises(RuntimeError, match="driver close failed once"):
        await engine.shutdown()
    assert drivers[0].close_calls == 1
    assert actor.driver is drivers[0]

    # Retrying engine.shutdown() completes driver.close() cleanly and clears driver.
    await engine.shutdown()
    assert drivers[0].close_calls == 2
    assert actor.driver is None


@pytest.mark.asyncio
async def test_passive_reattach_cancels_background_reconnect_without_leaking_connection(
    tmp_path: Path,
) -> None:
    transport = _StubVenueTransport(venue_id="local:race")
    opened_tunnels: list[DirectTunnel] = []

    async def tracking_open_tunnel(reg: HostRegistration) -> TunnelHandle:
        t = DirectTunnel("127.0.0.1", reg.remote_port)
        opened_tunnels.append(t)
        return t

    transport.open_tunnel = tracking_open_tunnel  # type: ignore[method-assign]
    sleep_entered = asyncio.Event()
    sleep_release = asyncio.Event()

    async def fake_sleep(_s: float) -> None:
        sleep_entered.set()
        await sleep_release.wait()

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _StubDriver(c),
    )
    actor = engine.register_session(
        session_id="s-race",
        transport=transport,
        secret_hex="d" * 64,
        sleep_fn=fake_sleep,
    )
    await actor.ensure()
    unreachable = True

    orig_list = transport.list_registrations

    async def flaky_list(session_id: str) -> list[HostRegistration]:
        if unreachable:
            from agent_bridge.core_v2.transports import TransportUnavailableError

            raise TransportUnavailableError("ssh still down")
        return await orig_list(session_id)

    transport.list_registrations = flaky_list  # type: ignore[method-assign]

    # Trigger disconnect -> background _reconnect_loop probes (UNREACHABLE) and pauses in fake_sleep.
    await actor.on_disconnect("ssh-dropped")
    await sleep_entered.wait()
    assert actor.snapshot().state is SessionState.DISCONNECTED

    # Transport recovers; passive try_reattach cancels the background loop cleanly before probing.
    unreachable = False
    snap = await actor.try_reattach(passive=True)
    assert snap is not None and snap.state is SessionState.IDLE
    sleep_release.set()
    await asyncio.sleep(0)

    # Exactly one active tunnel remains open; no leaked duplicate tunnel.
    open_count = sum(1 for t in opened_tunnels if not t.closed)
    assert open_count == 1
    await engine.shutdown()


# ---------------------------------------------------------------------------
# CoreV2SessionFacade + SessionRegistryStore + production wiring tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeLegacySession:
    session_id: str
    status: SessionStatus = SessionStatus.IDLE
    prompts: list[str] = field(default_factory=list)
    interrupts: int = 0
    stopped: bool = False
    stop_calls: list[dict[str, Any]] = field(default_factory=list)


class _FakeLegacyManager:
    def __init__(self) -> None:
        self.sessions: dict[str, _FakeLegacySession] = {}
        self.reattach_calls = 0
        self.drain_calls = 0
        self.is_draining = False
        self._cancel_turns_on_redeploy = False
        self.custom_attr = "legacy-ok"
        self.db = self

    def get_session(self, session_id: str) -> Any:
        return self.sessions.get(session_id)

    def set_draining(self, value: bool, **_kw: Any) -> None:
        self.is_draining = bool(value)

    async def start_session(
        self,
        *args: Any,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> Any:
        sid = session_id or f"legacy-{len(self.sessions) + 1}"
        sess = _FakeLegacySession(session_id=sid)
        self.sessions[sid] = sess
        return sess

    def list_sessions(self) -> list[Any]:
        return list(self.sessions.values())

    async def submit_prompt(self, session_id: str, prompt: str, **_kw: Any) -> int:
        sess = self.sessions[session_id]
        idx = len(sess.prompts)
        sess.prompts.append(prompt)
        return idx

    async def submit_or_queue_prompt(self, session_id: str, prompt: str, **_kw: Any) -> dict[str, Any]:
        idx = await self.submit_prompt(session_id, prompt)
        return {"queued": False, "turn_index": idx, "status": "running"}

    async def interrupt_turn(self, session_id: str) -> Any:
        sess = self.sessions[session_id]
        sess.interrupts += 1
        return sess

    async def stop_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        reap_host: bool = False,
        cancel_turn: bool = True,
        allow_background_recovery: bool | None = None,
        _automatic_reap: bool = False,
        expected_native_session_id: str | None = None,
        _pending_retry: bool = False,
    ) -> None:
        sess = self.sessions[session_id]
        sess.stopped = True
        sess.status = SessionStatus.STOPPED
        sess.stop_calls.append({
            "force": force,
            "reap_host": reap_host,
            "cancel_turn": cancel_turn,
            "allow_background_recovery": allow_background_recovery,
            "_automatic_reap": _automatic_reap,
            "expected_native_session_id": expected_native_session_id,
            "_pending_retry": _pending_retry,
        })

    async def end_session(self, session_id: str, *, force: bool = False) -> None:
        await self.stop_session(session_id, force=force, reap_host=True)

    async def end_session_if_idle(self, session_id: str, *, force: bool = False) -> None:
        await self.stop_session(session_id, force=force, reap_host=True)

    async def reattach_session_hosts(self) -> int:
        self.reattach_calls += 1
        return 1

    async def drain(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.drain_calls += 1
        self.is_draining = True
        return {"legacy_drained": True}


@pytest.mark.asyncio
async def test_facade_preserves_legacy_and_core_v2_sessions_across_flip_and_rollback(
    tmp_path: Path,
) -> None:
    assert core_v2_enabled_from_env({}) is True
    assert core_v2_enabled_from_env({CORE_V2_ENV: "1"}) is True
    assert core_v2_enabled_from_env({CORE_V2_ENV: "true"}) is True
    assert core_v2_enabled_from_env({CORE_V2_ENV: "0"}) is False
    assert core_v2_enabled_from_env({CORE_V2_ENV: "false"}) is False

    ops_db = tmp_path / "ops.db"
    reg_db = tmp_path / "sessions.db"

    legacy = _FakeLegacyManager()
    await legacy.start_session(session_id="legacy-pre")

    transports: dict[str, _StubVenueTransport] = {}
    captured_meta: dict[str, dict[str, Any]] = {}

    def make_transport(sid: str, meta: Mapping[str, Any]) -> _StubVenueTransport:
        captured_meta[sid] = dict(meta)
        tr = transports.get(sid)
        if tr is None:
            tr = _StubVenueTransport(venue_id=f"local:{sid}")
            transports[sid] = tr
        return tr

    registry1 = SessionRegistryStore(reg_db)
    reconciler1 = RegistrationReconciler(attach_fn=_fake_attach)
    engine1 = SessionEngine(
        ops_db,
        reconciler=reconciler1,
        driver_factory=lambda c: _StubDriver(
            c,
            on_acp_session_id=lambda acp_sid: registry1.update_acp_session_id(
                c.registration.session_id, acp_sid
            ),
        ),
    )
    facade1 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine1,
        registry=registry1,
        transport_factory=make_transport,
        enabled=True,
    )

    # Positional SpawnTarget + structured options are forwarded and serialized cleanly (Thread 9).
    ws_project = str(tmp_path / "ws-project")
    (tmp_path / "ws-project").mkdir()
    target = SpawnTarget(
        type="local",
        cwd=ws_project,
        explicit_cwd=True,
        worktree_id="wt-1",
        project="demo",
    )
    perm_cb = object()
    v2_view = await facade1.start_session(
        target,
        agent_name="demo-agent",
        caller_id="caller-1",
        permission_callback=perm_cb,
        mcp_servers=[{"type": "stdio", "name": "m1", "command": "mcp"}],
        copilot_args=["--extra"],
        env_overrides={"FOO": "bar"},
        session_id="v2-1",
        dedup_key="start-v2-1",
    )
    assert v2_view.engine_kind == "core_v2"
    assert v2_view.status is SessionStatus.IDLE
    assert v2_view.target.cwd == ws_project
    assert v2_view.target.worktree_id == "wt-1"
    assert captured_meta["v2-1"]["mcp_servers"] == [{"type": "stdio", "name": "m1", "command": "mcp"}]
    assert captured_meta["v2-1"]["env_overrides"] == {"FOO": "bar"}
    assert captured_meta["v2-1"]["copilot_args"] == ["--extra"]

    # Existing HTTP route serializers accept CoreV2SessionView without AttributeError (Thread 5).
    start_resp = StartSessionResponse(
        session_id=v2_view.session_id,
        name=v2_view.name,
        status=v2_view.status,
    )
    assert start_resp.session_id == "v2-1"
    info = _session_info(v2_view, None)
    assert info.session_id == "v2-1"
    assert info.target_dir == ws_project
    assert info.worktree_id == "wt-1"
    assert info.agent_name == "demo-agent"

    rec = registry1.get("v2-1")
    assert rec is not None and rec.secret_hex not in repr(rec)
    if sys.platform != "win32":
        assert (reg_db.stat().st_mode & 0o077) == 0

    with pytest.raises(ValueError, match="already owned by legacy"):
        await facade1.start_session(session_id="legacy-pre", cwd=ws_project)

    ids = {s.session_id for s in facade1.list_sessions()}
    assert ids == {"v2-1", "legacy-pre"}
    assert facade1.custom_attr == "legacy-ok"

    # submit_prompt returns int turn_index compatible with SubmitPromptResponse (Thread 11).
    legacy_turn = await facade1.submit_prompt("legacy-pre", "hi-legacy")
    assert legacy_turn == 0
    v2_turn = await facade1.submit_prompt("v2-1", "hi-v2", dedup_key="p-1")
    assert v2_turn == 0
    resp_model = SubmitPromptResponse(turn_index=v2_turn, status=SessionStatus.RUNNING, session_id="v2-1")
    assert resp_model.turn_index == 0
    # Idempotent retry with same dedup_key returns the same int turn_index without re-running.
    assert await facade1.submit_prompt("v2-1", "hi-v2", dedup_key="p-1") == 0
    result = await facade1.wait_turn("v2-1")
    assert result is not None and result["acp_session_id"] == "acp-v2-1"
    # Event log captured canonical turn lifecycle events.
    ev_names = [e.event for e in v2_view.event_log.get_events(0)]
    assert "user_message" in ev_names and "session_state_changed" in ev_names and "turn_complete" in ev_names

    # Reversible drain keeps stores open & readable, refuses new submits, and undrain restores (Thread 18).
    await facade1.drain()
    assert legacy.drain_calls == 1
    assert facade1.get_session("v2-1") is not None
    with pytest.raises(DaemonDrainingError):
        await facade1.submit_prompt("v2-1", "during-drain")
    facade1.set_draining(False)

    # Final non-destructive shutdown preserves detached Host on transport.
    await facade1.shutdown_core_v2()
    assert transports["v2-1"].stop_calls == 0
    assert transports["v2-1"].aclose_calls == 1
    assert len(transports["v2-1"].live_regs) == 1

    # Phase 2: Rollback (enabled=False) + bridge restart.
    registry2 = SessionRegistryStore(reg_db)
    reconciler2 = RegistrationReconciler(attach_fn=_fake_attach)
    engine2 = SessionEngine(
        ops_db,
        reconciler=reconciler2,
        driver_factory=lambda c: _StubDriver(c),
    )
    facade2 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine2,
        registry=registry2,
        transport_factory=make_transport,
        enabled=False,
    )

    # Persisted CoreV2SessionView serializes cleanly even before reattach.
    restarted_view = facade2.get_session("v2-1")
    assert _session_info(restarted_view, None).target_dir == ws_project

    # New session after rollback routes to legacy_manager.
    post_rollback = await facade2.start_session(session_id="legacy-post")
    assert post_rollback.session_id == "legacy-post"
    assert registry2.get("legacy-post") is None

    # Passive reattach rediscovers surviving v2-1 Host without launching a duplicate.
    reattached = await facade2.reattach_session_hosts()
    assert reattached == 2
    assert transports["v2-1"].launch_calls == 1

    # Persisted v2-1 remains promptable and stoppable even while enabled=False.
    turn_after = await facade2.submit_prompt("v2-1", "after-rollback", dedup_key="p-2")
    assert turn_after == 1
    await facade2.wait_turn("v2-1")

    # stop_session defaults to reap_host=False for both legacy and v2 (Threads 14, 15, 16).
    await facade2.stop_session(
        "legacy-pre",
        cancel_turn=False,
        allow_background_recovery=True,
        expected_native_session_id="nat-1",
    )
    assert legacy.sessions["legacy-pre"].stop_calls[-1]["reap_host"] is False
    assert legacy.sessions["legacy-pre"].stop_calls[-1]["cancel_turn"] is False
    assert legacy.sessions["legacy-pre"].stop_calls[-1]["allow_background_recovery"] is True
    assert legacy.sessions["legacy-pre"].stop_calls[-1]["expected_native_session_id"] == "nat-1"

    # Detach via stop_session(reap_host=False) reports STOPPED, preserves Host, and stays resumable!
    detached = await facade2.stop_session("v2-1")
    assert detached.status is SessionStatus.STOPPED
    assert transports["v2-1"].stop_calls == 0
    assert len(transports["v2-1"].live_regs) == 1
    # Explicit submit resumes the detached actor without hitting a closed-actor error.
    resumed_turn = await facade2.submit_prompt("v2-1", "resume-after-detach")
    assert resumed_turn == 2
    await facade2.wait_turn("v2-1")

    # end_session reaps the Host and retires the session from active registries!
    stopped_v2 = await facade2.end_session("v2-1", dedup_key="stop-v2-1")
    assert stopped_v2.status is SessionStatus.ENDED
    assert transports["v2-1"].stop_calls == 1
    assert facade2.get_session("v2-1") is None
    assert all(s.session_id != "v2-1" for s in facade2.list_sessions())

    await facade2.shutdown_core_v2()


@pytest.mark.asyncio
async def test_facade_create_key_dedup_without_session_id_and_conflict_rejection(
    tmp_path: Path,
) -> None:
    legacy = _FakeLegacyManager()
    transport = _StubVenueTransport(venue_id="local:shared")
    facade = create_core_v2_facade(
        legacy_manager=legacy,
        db_path=tmp_path / "core_v2.db",
        enabled=True,
        transport_factory=lambda _sid, _meta: transport,
    )
    # Replace engine reconciler with fake attach for hermetic test.
    facade._engine._reconciler = RegistrationReconciler(attach_fn=_fake_attach)
    facade._engine._driver_factory = lambda c: _StubDriver(c)

    try:
        ws_a = tmp_path / "ws-a"
        ws_b = tmp_path / "ws-diff"
        ws_a.mkdir()
        ws_b.mkdir()
        t1 = SpawnTarget(type="local", cwd=str(ws_a))
        v1 = await facade.start_session(t1, agent_name="a1", dedup_key="create-k1")
        v2 = await facade.start_session(t1, agent_name="a1", dedup_key="create-k1")
        assert v1.session_id == v2.session_id
        assert transport.launch_calls == 1

        # Conflicting create payload for same dedup_key raises OperationConflictError.
        with pytest.raises(OperationConflictError):
            await facade.start_session(
                SpawnTarget(type="local", cwd=str(ws_b)),
                agent_name="a1",
                dedup_key="create-k1",
            )
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_facade_native_binding_no_resume_exact_stop_and_durable_pending_queue(
    tmp_path: Path,
) -> None:
    reg_db = tmp_path / "core_v2.db"
    legacy = _FakeLegacyManager()
    transport = _StubVenueTransport(venue_id="local:q")
    turn_gate = asyncio.Event()
    drivers: list[_StubDriver] = []

    registry1 = SessionRegistryStore(reg_db)
    engine1 = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _register_driver(
            drivers,
            _StubDriver(
                c,
                turn_gate=turn_gate,
                on_acp_session_id=lambda acp_sid: registry1.update_acp_session_id(
                    c.registration.session_id, acp_sid
                ),
            ),
        ),
    )
    facade1 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine1,
        registry=registry1,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )

    await facade1.start_session(session_id="v2-q", cwd=str(tmp_path))

    # Native-session binding enforced before sending (Thread 10).
    with pytest.raises(ValueError, match="expected_native_mismatch"):
        await facade1.submit_prompt(
            "v2-q", "nope", expected_native_session_id="wrong-native-id"
        )
    assert drivers == [] or all(not d.prompts for d in drivers)

    # Exact-stop refuses mismatched native ID and Host-backed detach cleanly (Thread 15).
    with pytest.raises(ValueError, match="expected_native_mismatch"):
        await facade1.stop_session("v2-q", expected_native_session_id="wrong-native-id")

    # Start busy turn -> submit_prompt rejects 409; submit_or_queue_prompt returns queued immediately (Thread 13).
    turn0 = await facade1.submit_prompt("v2-q", "turn-0")
    assert turn0 == 0
    await drivers[0].in_turn.wait()

    with pytest.raises(ValueError, match="not idle"):
        await facade1.submit_prompt("v2-q", "busy-reject")

    q1 = await facade1.submit_or_queue_prompt("v2-q", "queued-1", caller_id="c1", dedup_key="qk-1")
    q2 = await facade1.submit_or_queue_prompt("v2-q", "queued-2", caller_id="c1", dedup_key="qk-2")
    assert q1["queued"] is True and q1["position"] == 1
    assert q2["queued"] is True and q2["position"] == 2
    assert len(facade1.list_pending_queue("v2-q")) == 2

    # end_session_if_idle refuses when running OR when durable queue is non-empty (Thread 17).
    with pytest.raises(SessionBusyError):
        await facade1.end_session_if_idle("v2-q")

    # Simulate restart while queued prompts are still persisted in SQLite!
    await facade1.shutdown_core_v2()

    registry2 = SessionRegistryStore(reg_db)
    turn_gate2 = asyncio.Event()
    turn_gate2.set()
    drivers2: list[_StubDriver] = []
    engine2 = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _register_driver(drivers2, _StubDriver(c, turn_gate=turn_gate2)),
    )
    facade2 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine2,
        registry=registry2,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    try:
        # Queued prompts survived restart and are visible in list_pending_queue!
        surviving = facade2.list_pending_queue("v2-q")
        assert [row["prompt"] for row in surviving] == ["queued-1", "queued-2"]

        # Even while IDLE/DISCONNECTED before drain, end_session_if_idle refuses because queue is non-empty!
        with pytest.raises(SessionBusyError):
            await facade2.end_session_if_idle("v2-q")

        # Reattach drains durable queued prompts FIFO.
        await facade2.reattach_session_hosts()
        for _ in range(50):
            if facade2.list_pending_queue("v2-q") == [] and not facade2._has_active_turn_task("v2-q"):
                break
            await asyncio.sleep(0.01)
        assert facade2.list_pending_queue("v2-q") == []
        assert drivers2[0].prompts == ["queued-1", "queued-2"]

        # Exact-stop with matching native ID refuses cleanly because Host-backed detach is unavailable.
        with pytest.raises(ValueError, match="native_stop_detach_unavailable"):
            await facade2.stop_session("v2-q", expected_native_session_id="acp-v2-q")

        # no_resume on STOPPED session raises SessionStoppedError.
        await facade2.stop_session("v2-q", reap_host=False)
        with pytest.raises(SessionStoppedError):
            await facade2.submit_prompt("v2-q", "blocked", no_resume=True)
    finally:
        await facade2.shutdown_core_v2()


def _register_driver(bucket: list[_StubDriver], drv: _StubDriver) -> _StubDriver:
    bucket.append(drv)
    return drv


@pytest.mark.asyncio
async def test_restored_disconnected_codespace_skips_passive_wake_then_recovers_on_explicit_prompt(
    tmp_path: Path,
) -> None:
    ops_db = tmp_path / "ops.db"
    reg_db = tmp_path / "sessions.db"
    legacy = _FakeLegacyManager()

    stopped_cs = _StubVenueTransport(
        venue_id="codespace:sleeping",
        capabilities=VenueCapabilities(allow_passive_probe=True, allow_wake_on_reconcile=False),
        awake=False,
    )
    registry = SessionRegistryStore(reg_db)
    registry.upsert(
        session_id="cs-sleep",
        venue_id="codespace:sleeping",
        secret_hex="b" * 64,
        cwd=str(tmp_path),
        state=SessionState.DISCONNECTED,
        launch_id=_LAUNCH_ID,
    )
    engine = SessionEngine(
        ops_db,
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _StubDriver(c),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=registry,
        transport_factory=lambda _sid, _m: stopped_cs,
        enabled=True,
    )

    try:
        # Passive reattach MUST NOT probe or wake the sleeping CodeSpace (Thread 7).
        reattached = await facade.reattach_session_hosts()
        assert reattached == 1  # only legacy's 1
        assert stopped_cs.list_calls == 0
        assert stopped_cs.launch_calls == 0
        actor = engine.get_actor("cs-sleep")
        assert actor is not None and actor.snapshot().state is SessionState.DISCONNECTED

        # no_resume refuses disconnected session without waking.
        with pytest.raises(SessionNotRunningError):
            await facade.submit_prompt("cs-sleep", "no-wake", no_resume=True)

        # Target becomes reachable: explicit prompt recovers the preserved DISCONNECTED session!
        stopped_cs.awake = True
        turn_idx = await facade.submit_prompt("cs-sleep", "wake-and-run")
        assert turn_idx == 0
        res = await facade.wait_turn("cs-sleep")
        assert res is not None and res["prompt"] == "wake-and-run"
        assert stopped_cs.launch_calls == 1
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_drain_runs_legacy_even_when_v2_interrupt_raises(tmp_path: Path) -> None:
    legacy = _FakeLegacyManager()
    legacy._cancel_turns_on_redeploy = True
    transport = _StubVenueTransport(venue_id="local:drain-err")
    turn_gate = asyncio.Event()
    drivers: list[_StubDriver] = []

    registry = SessionRegistryStore(tmp_path / "sessions.db")
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda c: _register_driver(
            drivers,
            _StubDriver(c, turn_gate=turn_gate, interrupt_error=RuntimeError("v2 interrupt boom")),
        ),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=registry,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    try:
        await facade.start_session(session_id="v2-err", cwd=str(tmp_path))
        await facade.submit_prompt("v2-err", "running")
        await drivers[0].in_turn.wait()

        # Even though v2 interrupt raises, legacy.drain() STILL runs and the error propagates (Thread 19).
        with pytest.raises(RuntimeError, match="v2 interrupt boom"):
            await facade.drain(timeout=0.05, poll=0.01)
        assert legacy.drain_calls == 1
        assert legacy.is_draining is True
        turn_gate.set()
        await facade.wait_turn("v2-err")
    finally:
        await facade.shutdown_core_v2()


def test_session_manager_from_config_wires_core_v2_on_env_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "bridge.db"
    cfg = ServiceConfig(db_path=str(db_path))
    db = Database(db_path)
    try:
        # Explicit opt-out (AGENT_BRIDGE_CORE_V2=0) with no v2 state -> plain legacy SessionManager.
        monkeypatch.setenv(CORE_V2_ENV, "0")
        mgr_off = session_manager_from_config(db, cfg, defer_rehydrate=True)
        assert not isinstance(mgr_off, CoreV2SessionFacade)

        # Default (env unset) -> wrapped in CoreV2SessionFacade(enabled=True).
        monkeypatch.delenv(CORE_V2_ENV, raising=False)
        mgr_on = session_manager_from_config(db, cfg, defer_rehydrate=True)
        assert isinstance(mgr_on, CoreV2SessionFacade)
        assert mgr_on.core_v2_enabled is True
        # Persist a v2 session record to simulate active usage before rollback.
        mgr_on._registry.upsert(
            session_id="v2-persisted",
            venue_id="local",
            secret_hex="e" * 64,
            cwd=str(tmp_path),
            state=SessionState.DISCONNECTED,
        )
        mgr_on._registry.close()
        mgr_on._engine._store.close()

        # Rollback (AGENT_BRIDGE_CORE_V2=0) with persisted v2 session -> still wrapped with enabled=False!
        monkeypatch.setenv(CORE_V2_ENV, "0")
        mgr_rb = session_manager_from_config(db, cfg, defer_rehydrate=True)
        assert isinstance(mgr_rb, CoreV2SessionFacade)
        assert mgr_rb.core_v2_enabled is False
        assert mgr_rb.get_session("v2-persisted") is not None
        mgr_rb._registry.close()
        mgr_rb._engine._store.close()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_facade_stop_reap_and_end_deregister_acp_live_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from agent_bridge.core_v2 import facade_native_compat
    from agent_bridge.session_manager import SessionManager

    pid_tokens: dict[int, str] = {
        10101: "birth-10101",
        20202: "birth-20202",
        30303: "birth-30303",
        40404: "birth-40404",
        50505: "birth-50505",
    }
    monkeypatch.setattr(
        facade_native_compat,
        "_local_process_birth_token",
        lambda pid: pid_tokens.get(pid),
    )

    next_pids = iter([10101, 20202, 30303, 40404, 50505])

    def make_driver(c: Any) -> _StubDriver:
        c.attachment.hello.child_pid = next(next_pids)
        return _StubDriver(
            c,
            on_acp_session_id=lambda acp_sid: registry.update_acp_session_id(
                c.registration.session_id, acp_sid
            ),
        )

    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db, defer_rehydrate=True)
    transport = _StubVenueTransport(venue_id="local:live-clean")
    reg_db = tmp_path / "core_v2.db"
    ops_db = tmp_path / "ops.db"
    registry = SessionRegistryStore(reg_db)
    engine = SessionEngine(
        ops_db,
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=make_driver,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=registry,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )
    facade2: CoreV2SessionFacade | None = None
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        await facade.start_session(session_id="v2-stop", cwd=str(ws))
        await facade.submit_prompt("v2-stop", "hi")
        await facade.wait_turn("v2-stop")
        rec = registry.get("v2-stop")
        assert rec is not None and rec.acp_session_id == "acp-v2-stop"

        # Simulate extension's pinned `Date.now()/1000 - process.uptime()` value.
        db.register_live_session(
            "acp-v2-stop",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-stop",
            repo="repo",
            branch="main",
            pid=10101,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_100.35,
        )
        assert db.get_live_session("acp-v2-stop") is not None

        # Detach (reap_host=False) leaves the child running and does not deregister.
        await facade.stop_session("v2-stop", reap_host=False)
        assert db.get_live_session("acp-v2-stop") is not None

        # Reaping the Host with a dedup_key deregisters the stopped child's exact verified row.
        await facade.stop_session("v2-stop", reap_host=True, dedup_key="stop-v2-stop-1")
        assert db.get_live_session("acp-v2-stop") is None

        # Resume launches a replacement Host (pid=20202) that registers + receives a pending message.
        await facade.resume_session("v2-stop")
        db.register_live_session(
            "acp-v2-stop",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-stop",
            repo="repo",
            branch="main",
            pid=20202,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_200.15,
        )
        db.enqueue_live_message(
            "acp-v2-stop",
            sender="peer",
            kind="steer",
            body="keep me",
            now=time.time(),
        )
        # Replaying the original completed stop dedup_key must NOT deregister the replacement Host.
        replayed = await facade.stop_session("v2-stop", reap_host=True, dedup_key="stop-v2-stop-1")
        assert replayed.status is SessionStatus.IDLE
        assert db.get_live_session("acp-v2-stop") is not None
        assert len(db.list_pending_live_messages("acp-v2-stop")) == 1

        # An interactive replacement process reusing PID 20202 with a new birth token and
        # timestamp only 0.1s later must survive stopping and ending the old Bridge record.
        db.deregister_live_session("acp-v2-stop", pid=20202, process_started_at=1_700_000_200.15)
        pid_tokens[20202] = "birth-20202-reused"
        db.register_live_session(
            "acp-v2-stop",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-stop",
            repo="repo",
            branch="main",
            pid=20202,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_200.25,
        )
        db.enqueue_live_message(
            "acp-v2-stop",
            sender="operator",
            kind="steer",
            body="interactive msg",
            now=time.time(),
        )
        await facade.end_session("v2-stop")
        surviving = db.get_live_session("acp-v2-stop")
        assert surviving is not None and surviving["pid"] == 20202
        assert len(db.list_pending_live_messages("acp-v2-stop")) == 1

        # Even if the original ACP child never registered while alive, a replacement process
        # reusing its PID 0.1s later (new OS birth token) must never be inferred & deleted at teardown.
        await facade.start_session(session_id="v2-unreg", cwd=str(ws))
        await facade.submit_prompt("v2-unreg", "hi")
        await facade.wait_turn("v2-unreg")
        pid_tokens[30303] = "birth-30303-reused"
        db.register_live_session(
            "acp-v2-unreg",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-unreg",
            repo="repo",
            branch="main",
            pid=30303,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_300.1,
        )
        db.enqueue_live_message(
            "acp-v2-unreg",
            sender="operator",
            kind="steer",
            body="reused pid msg",
            now=time.time(),
        )
        await facade.end_session("v2-unreg")
        assert db.get_live_session("acp-v2-unreg") is not None
        assert len(db.list_pending_live_messages("acp-v2-unreg")) == 1

        # end_session_if_idle cleans up when the live row matches the stopped ACP child (pid=40404).
        await facade.start_session(session_id="v2-idle", cwd=str(ws))
        await facade.submit_prompt("v2-idle", "hi")
        await facade.wait_turn("v2-idle")
        db.register_live_session(
            "acp-v2-idle",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-idle",
            repo="repo",
            branch="main",
            pid=40404,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_400.2,
        )
        assert db.get_live_session("acp-v2-idle") is not None
        await facade.end_session_if_idle("v2-idle")
        assert db.get_live_session("acp-v2-idle") is None

        # Detach -> daemon restart (empty in-memory cache, STOPPED record skipped at startup) -> end_session
        # must still recover persisted verified child identity and deregister the live_sessions row.
        await facade.start_session(session_id="v2-restart", cwd=str(ws))
        await facade.submit_prompt("v2-restart", "hi")
        await facade.wait_turn("v2-restart")
        db.register_live_session(
            "acp-v2-restart",
            machine="test-host",
            cwd=str(ws),
            worktree_id="wt-restart",
            repo="repo",
            branch="main",
            pid=50505,
            role=None,
            now=time.time(),
            process_started_at=1_700_000_500.4,
        )
        await facade.stop_session("v2-restart", reap_host=False)
        await facade.shutdown_core_v2()

        registry2 = SessionRegistryStore(reg_db)
        engine2 = SessionEngine(
            ops_db,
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
        assert db.get_live_session("acp-v2-restart") is not None
        await facade2.end_session("v2-restart")
        assert db.get_live_session("acp-v2-restart") is None
    finally:
        if facade2 is not None:
            await facade2.shutdown_core_v2()
        else:
            await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_session_host_spawn_child_marks_acp_session_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_remote_driver.session_host import launcher

    captured_env: dict[str, str] = {}

    async def fake_exec(*_args: Any, **kwargs: Any) -> Any:
        captured_env.update(kwargs["env"])
        return SimpleNamespace(pid=42, stdin=None, stdout=None, stderr=None)

    monkeypatch.setenv("AGENT_BRIDGE_REMOTE_DRIVER_ROOT", "/tmp/interactive-driver")
    monkeypatch.setenv("COPILOT_DRIVER_HEADED_CLIENT", "1")
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher, "capture_stderr", lambda proc, _log: proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    await launcher._spawn_child(["copilot", "--acp", "--stdio"], str(tmp_path), {})
    assert captured_env.get("AGENT_BRIDGE_ACP_SESSION") == "1"
    assert "AGENT_BRIDGE_REMOTE_DRIVER_ROOT" not in captured_env
    assert "COPILOT_DRIVER_HEADED_CLIENT" not in captured_env

