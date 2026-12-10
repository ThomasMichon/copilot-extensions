"""Focused tests for core_v2 AcpSessionDriver and CoreV2SessionFacade."""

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
    SessionRegistryStore,
    core_v2_enabled_from_env,
)
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TunnelHandle,
    VenueCapabilities,
)
from agent_bridge.session_manager import SessionBusyError
from agent_bridge.session_status import SessionStatus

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
    new_sessions: list[str] = field(default_factory=list)
    loaded_sessions: list[tuple[str, str, bool]] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    cancels: int = 0
    shutdowns: int = 0
    shutdown_errors: list[Exception] = field(default_factory=list)
    transport_lost_reasons: list[str] = field(default_factory=list)
    new_session_id: str = "acp-sess-1"
    connect_gate: asyncio.Event | None = None
    in_new_session: asyncio.Event | None = None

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
        self.new_sessions.append(cwd)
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
        return {"text": f"reply:{text}", "stop_reason": "end_turn"}

    async def cancel_prompt(self) -> None:
        self.cancels += 1

    def mark_transport_lost(self, reason: str) -> None:
        self.transport_lost_reasons.append(reason)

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

    async def open_streams(tracking: Any, **_kwargs: Any) -> Any:
        st = _FakeStreams(tracking_client=tracking)
        opened_streams.append(st)
        return st

    driver = AcpSessionDriver(
        connected,
        AcpDriverConfig(cwd="/workspaces/app", initial_last_acked=5),
        acp_client_factory=lambda **_kw: acp_client,
        streams_opener=open_streams,
        on_transport_lost=lambda: lost_events.append("lost"),
        on_child_exit=lambda code: exit_codes.append(code),
    )

    assert driver.last_acked == 5
    res1 = await driver.run_turn("hello", dedup_key="k1")
    assert res1["text"] == "reply:hello"
    assert res1["acp_session_id"] == "acp-sess-1"
    assert acp_client.new_sessions == ["/workspaces/app"]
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

    # Transport loss and child exit callbacks propagate cleanly.
    opened_streams[0].on_transport_lost()
    assert acp_client.transport_lost_reasons == ["session-host transport dropped"]
    assert lost_events == ["lost"]
    opened_streams[0].on_child_exit(137)
    assert driver.child_exit_code == 137
    assert exit_codes == [137]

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
# CoreV2SessionFacade + SessionRegistryStore tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeLegacySession:
    session_id: str
    status: SessionStatus = SessionStatus.IDLE
    prompts: list[str] = field(default_factory=list)
    interrupts: int = 0
    stopped: bool = False


class _FakeLegacyManager:
    def __init__(self) -> None:
        self.sessions: dict[str, _FakeLegacySession] = {}
        self.reattach_calls = 0
        self.drain_calls = 0
        self.custom_attr = "legacy-ok"

    async def start_session(self, *args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
        sid = session_id or f"legacy-{len(self.sessions) + 1}"
        sess = _FakeLegacySession(session_id=sid)
        self.sessions[sid] = sess
        return sess

    def get_session(self, session_id: str) -> Any:
        return self.sessions.get(session_id)

    def list_sessions(self) -> list[Any]:
        return list(self.sessions.values())

    async def submit_prompt(self, session_id: str, prompt: str, **_kw: Any) -> dict[str, Any]:
        sess = self.sessions[session_id]
        sess.prompts.append(prompt)
        return {"engine": "legacy", "prompt": prompt}

    async def submit_or_queue_prompt(self, session_id: str, prompt: str, **_kw: Any) -> Any:
        return await self.submit_prompt(session_id, prompt)

    async def interrupt_turn(self, session_id: str) -> Any:
        sess = self.sessions[session_id]
        sess.interrupts += 1
        return sess

    async def stop_session(
        self, session_id: str, *, force: bool = False, reap_host: bool = True,
    ) -> None:
        sess = self.sessions[session_id]
        sess.stopped = True
        sess.status = SessionStatus.STOPPED

    async def end_session(self, session_id: str, *, force: bool = False) -> None:
        await self.stop_session(session_id, force=force)

    async def end_session_if_idle(self, session_id: str, *, force: bool = False) -> None:
        await self.stop_session(session_id, force=force)

    async def reattach_session_hosts(self) -> int:
        self.reattach_calls += 1
        return 1

    async def drain(self) -> dict[str, Any]:
        self.drain_calls += 1
        return {"legacy_drained": True}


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
    ) -> None:
        self._connected = connected
        self._last_acked = 0
        self._turn_gate = turn_gate
        self.in_turn = asyncio.Event()
        self.prompts: list[str] = []
        self.interrupts = 0

    @property
    def last_acked(self) -> int:
        return self._last_acked

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.in_turn.set()
        if self._turn_gate is not None:
            await self._turn_gate.wait()
        self._last_acked += 1
        return {
            "engine": "core_v2",
            "prompt": prompt,
            "acp_session_id": f"acp-{self._connected.registration.session_id}",
            "last_acked": self._last_acked,
        }

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def close(self) -> None:
        await self._connected.close()


async def _fake_attach(
    _host: str, _port: int, _reg: HostRegistration, _target: Any,
) -> _FakeAttachment:
    return _FakeAttachment(_FakeRawHostClient())


@pytest.mark.asyncio
async def test_facade_preserves_legacy_and_core_v2_sessions_across_flip_and_rollback(
    tmp_path: Path,
) -> None:
    assert core_v2_enabled_from_env({}) is False
    assert core_v2_enabled_from_env({CORE_V2_ENV: "1"}) is True
    assert core_v2_enabled_from_env({CORE_V2_ENV: "true"}) is True
    assert core_v2_enabled_from_env({CORE_V2_ENV: "0"}) is False

    ops_db = tmp_path / "ops.db"
    reg_db = tmp_path / "sessions.db"

    # Existing legacy session before flipping default ON.
    legacy = _FakeLegacyManager()
    await legacy.start_session(session_id="legacy-pre")

    transports: dict[str, _StubVenueTransport] = {}

    def make_transport(sid: str, _meta: Mapping[str, Any]) -> _StubVenueTransport:
        tr = transports.get(sid)
        if tr is None:
            tr = _StubVenueTransport(venue_id=f"local:{sid}")
            transports[sid] = tr
        return tr

    # Phase 1: Default flip ON (enabled=True).
    reconciler1 = RegistrationReconciler(attach_fn=_fake_attach)
    engine1 = SessionEngine(
        ops_db,
        reconciler=reconciler1,
        driver_factory=lambda c: _StubDriver(c),
    )
    registry1 = SessionRegistryStore(reg_db)
    facade1 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine1,
        registry=registry1,
        transport_factory=make_transport,
        enabled=True,
    )

    # New session routes to core_v2; secret is redacted in repr and DB is 0600 on POSIX.
    v2_view = await facade1.start_session(session_id="v2-1", cwd="/ws", dedup_key="start-v2-1")
    assert v2_view.engine_kind == "core_v2"
    assert v2_view.status is SessionStatus.IDLE
    rec = registry1.get("v2-1")
    assert rec is not None and rec.secret_hex not in repr(rec)
    if sys.platform != "win32":
        assert (reg_db.stat().st_mode & 0o077) == 0

    # Starting with an existing legacy session_id refuses collision.
    with pytest.raises(ValueError, match="already owned by legacy"):
        await facade1.start_session(session_id="legacy-pre")

    # Both v2 and pre-existing legacy sessions appear in list_sessions and work seamlessly.
    ids = {s.session_id for s in facade1.list_sessions()}
    assert ids == {"v2-1", "legacy-pre"}
    assert facade1.custom_attr == "legacy-ok"

    r_legacy = await facade1.submit_prompt("legacy-pre", "hi-legacy")
    assert r_legacy == {"engine": "legacy", "prompt": "hi-legacy"}
    r_v2 = await facade1.submit_prompt("v2-1", "hi-v2", dedup_key="p-1")
    assert r_v2["engine"] == "core_v2"
    assert r_v2["acp_session_id"] == "acp-v2-1"

    # Non-destructive drain preserves detached Host on transport!
    await facade1.drain()
    assert legacy.drain_calls == 1
    assert transports["v2-1"].stop_calls == 0
    assert transports["v2-1"].aclose_calls == 1
    assert len(transports["v2-1"].live_regs) == 1

    # Phase 2: Rollback (enabled=False) + bridge restart.
    reconciler2 = RegistrationReconciler(attach_fn=_fake_attach)
    engine2 = SessionEngine(
        ops_db,
        reconciler=reconciler2,
        driver_factory=lambda c: _StubDriver(c),
    )
    registry2 = SessionRegistryStore(reg_db)
    facade2 = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine2,
        registry=registry2,
        transport_factory=make_transport,
        enabled=False,
    )

    # New session after rollback routes to legacy_manager.
    post_rollback = await facade2.start_session(session_id="legacy-post")
    assert post_rollback.session_id == "legacy-post"
    assert registry2.get("legacy-post") is None

    # Passive reattach rediscovers surviving v2-1 Host without launching a duplicate!
    reattached = await facade2.reattach_session_hosts()
    assert reattached == 2  # 1 core_v2 + 1 legacy
    assert transports["v2-1"].launch_calls == 1

    # Persisted v2-1 remains promptable and stoppable even while enabled=False!
    r_v2_after = await facade2.submit_prompt("v2-1", "after-rollback", dedup_key="p-2")
    assert r_v2_after["engine"] == "core_v2"
    stopped_v2 = await facade2.end_session("v2-1", dedup_key="stop-v2-1")
    assert stopped_v2.status is SessionStatus.STOPPED
    assert transports["v2-1"].stop_calls == 1

    # Pre-existing legacy session also remains stoppable.
    await facade2.end_session("legacy-pre")
    assert legacy.sessions["legacy-pre"].stopped is True

    await facade2.drain()


@pytest.mark.asyncio
async def test_facade_passive_reattach_respects_stopped_codespace_and_busy_end_guard(
    tmp_path: Path,
) -> None:
    ops_db = tmp_path / "ops.db"
    reg_db = tmp_path / "sessions.db"
    legacy = _FakeLegacyManager()

    # Stopped CodeSpace transport with allow_wake_on_reconcile=False.
    stopped_cs = _StubVenueTransport(
        venue_id="codespace:sleeping",
        capabilities=VenueCapabilities(allow_passive_probe=True, allow_wake_on_reconcile=False),
        awake=False,
    )
    turn_gate = asyncio.Event()
    drivers: list[_StubDriver] = []

    def make_driver(connected: ConnectedHost) -> _StubDriver:
        drv = _StubDriver(connected, turn_gate=turn_gate)
        drivers.append(drv)
        return drv

    active_local = _StubVenueTransport(venue_id="local:busy")
    by_sid = {"cs-sleep": stopped_cs, "v2-busy": active_local}

    registry = SessionRegistryStore(reg_db)
    registry.upsert(
        session_id="cs-sleep",
        venue_id="codespace:sleeping",
        secret_hex="b" * 64,
        cwd="/workspaces/cs",
        state=SessionState.DISCONNECTED,
        launch_id=_LAUNCH_ID,
    )
    engine = SessionEngine(
        ops_db,
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=make_driver,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=registry,
        transport_factory=lambda sid, _m: by_sid[sid],
        enabled=True,
    )

    try:
        # Passive reattach MUST NOT probe or launch on the stopped CodeSpace!
        reattached = await facade.reattach_session_hosts()
        assert reattached == 1  # only legacy's 1; stopped CodeSpace skipped
        assert stopped_cs.list_calls == 0
        assert stopped_cs.launch_calls == 0

        # end_session_if_idle rejects while RUNNING unless force=True.
        await facade.start_session(session_id="v2-busy", cwd="/ws")
        prompt_task = asyncio.create_task(facade.submit_prompt("v2-busy", "long-turn"))
        await drivers[0].in_turn.wait()

        with pytest.raises(SessionBusyError):
            await facade.end_session_if_idle("v2-busy")

        await facade.interrupt_turn("v2-busy")
        assert drivers[0].interrupts == 1
        turn_gate.set()
        await prompt_task

        # Once IDLE, end_session_if_idle succeeds.
        ended = await facade.end_session_if_idle("v2-busy")
        assert ended.status is SessionStatus.STOPPED
    finally:
        await facade.drain()
