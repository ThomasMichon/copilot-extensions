"""Focused tests for agent_bridge.core_v2.actor (SessionActor and SessionEngine)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.actor import (
    SessionDriver,
    SessionEngine,
    SessionState,
    SessionStoppedError,
)
from agent_bridge.core_v2.reconciler import (
    ConnectedHost,
    RegistrationReconciler,
    SessionHostTarget,
)
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
)

_SECRET_A = "a" * 64


@dataclass
class _FakeDriver:
    turns: list[str] = field(default_factory=list)
    last_acked: int = 0
    interrupted: bool = False
    fail_with: Exception | None = None
    gate: asyncio.Event | None = None
    started: asyncio.Event | None = None

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_with is not None:
            err = self.fail_with
            self.fail_with = None
            raise err
        self.turns.append(prompt)
        self.last_acked += 1
        return {"turn": len(self.turns), "prompt": prompt, "last_acked": self.last_acked}

    async def interrupt(self) -> None:
        self.interrupted = True


def _extract_driver(connected: ConnectedHost) -> SessionDriver:
    drv = connected.attachment
    assert isinstance(drv, _FakeDriver)
    return drv


@dataclass
class _FakeVenueTransport:
    venue_id: str = "ssh:remote-1"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    registrations: list[HostRegistration] = field(default_factory=list)
    launch_secrets: dict[str, str] = field(default_factory=dict)
    unavailable_listings: int = 0
    fail_stops: int = 0
    stop_entered: asyncio.Event | None = None
    stop_release: asyncio.Event | None = None
    launches: int = 0
    stops: int = 0
    tunnels: list[DirectTunnel] = field(default_factory=list)

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        if self.unavailable_listings > 0:
            self.unavailable_listings -= 1
            raise TransportUnavailableError("ssh disconnected")
        return [r for r in self.registrations if r.session_id == session_id]

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        tunnel = DirectTunnel(local_host="127.0.0.1", local_port=41000 + len(self.tunnels))
        self.tunnels.append(tunnel)
        return tunnel

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        self.launches += 1
        self.launch_secrets[launch_id] = secret_hex
        reg = HostRegistration(
            session_id=session_id,
            launch_id=launch_id,
            remote_port=51000 + self.launches,
            host_pid=2000 + self.launches,
            host_start_ticks=500 + self.launches,
            boot_id="11111111-1111-1111-1111-111111111111",
        )
        self.registrations.append(reg)
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        if self.stop_entered is not None:
            self.stop_entered.set()
        if self.stop_release is not None:
            await self.stop_release.wait()
        if self.fail_stops > 0:
            self.fail_stops -= 1
            raise TransportUnavailableError("ssh down during stop")
        self.stops += 1
        self.registrations = [r for r in self.registrations if r.launch_id != reg.launch_id]
        return True


def test_ensure_converges_and_replays_same_db_and_key_across_restart_with_secret_check(tmp_path: Path) -> None:
    async def _run() -> None:
        db_path = tmp_path / "engine.db"
        transport = _FakeVenueTransport()
        driver = _FakeDriver()

        async def verifying_attach(
            _host: str, _port: int, reg: HostRegistration, target: SessionHostTarget
        ) -> _FakeDriver:
            assert transport.launch_secrets[reg.launch_id] == target.secret_hex
            return driver

        engine = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=verifying_attach),
        )
        actor = engine.register_session(session_id="sess-1", transport=transport, secret_hex=_SECRET_A)

        s1, s2 = await asyncio.gather(
            actor.ensure(dedup_key="ensure-1"),
            actor.ensure(dedup_key="ensure-1"),
        )
        assert transport.launches == 1
        assert s1.state is SessionState.IDLE
        assert s2.launch_id == s1.launch_id
        assert s1.launch_id is not None

        # Simulate bridge restart: shutdown closes local tunnel WITHOUT stopping remote Host.
        saved_launch_id = s1.launch_id
        await engine.shutdown()
        assert transport.stops == 0
        assert transport.tunnels[0].closed is True

        # New bridge engine against the SAME SQLite DB replays the SAME ensure key and
        # rediscovers/attaches the surviving Host using the restored secret without launching a twin.
        engine2 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=verifying_attach),
        )
        actor2 = engine2.register_session(session_id="sess-1", transport=transport, secret_hex=_SECRET_A)
        snap2 = await actor2.ensure(dedup_key="ensure-1")
        assert transport.launches == 1
        assert snap2.state is SessionState.IDLE
        assert snap2.launch_id == saved_launch_id
        await engine2.shutdown()

    asyncio.run(_run())


def test_submit_deduplicates_matching_keys_and_queues_distinct_prompts_fifo(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        driver = _FakeDriver(started=first_started, gate=release_first)

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return driver

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-fifo", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        t1 = asyncio.create_task(actor.submit("first", dedup_key="p-1"))
        await first_started.wait()
        t1_dup = asyncio.create_task(actor.submit("first", dedup_key="p-1"))
        t2 = asyncio.create_task(actor.submit("second", dedup_key="p-2"))
        t3 = asyncio.create_task(actor.submit("third", dedup_key="p-3"))
        await asyncio.sleep(0.02)

        assert actor.snapshot().state is SessionState.RUNNING
        assert actor.snapshot().queued_prompts == 2

        driver.gate = None
        release_first.set()
        r1, r1_dup, r2, r3 = await asyncio.gather(t1, t1_dup, t2, t3)
        assert driver.turns == ["first", "second", "third"]
        assert r1 == r1_dup
        assert r2["turn"] == 2
        assert r3["turn"] == 3
        assert actor.snapshot().state is SessionState.IDLE
        await engine.shutdown()

    asyncio.run(_run())


def test_ssh_drop_reconnects_via_registration_files_and_drains_queued_prompts(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        seen_cursors: list[int] = []

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, target: SessionHostTarget
        ) -> _FakeDriver:
            seen_cursors.append(target.last_acked)
            return _FakeDriver(last_acked=target.last_acked)

        async def fast_sleep(_delay: float) -> None:
            await asyncio.sleep(0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(
            session_id="sess-drop",
            transport=transport,
            secret_hex=_SECRET_A,
            reconnect_initial_backoff_s=0.01,
            reconnect_max_backoff_s=0.05,
            sleep_fn=fast_sleep,
        )
        await actor.ensure()
        first = await actor.submit("before drop", dedup_key="m-1")
        assert first["last_acked"] == 1

        transport.unavailable_listings = 2
        await actor.on_disconnect("ssh dropped")
        assert actor.snapshot().state is SessionState.DISCONNECTED
        assert transport.stops == 0

        after = await asyncio.wait_for(actor.submit("after reconnect", dedup_key="m-2"), timeout=5.0)
        assert after["prompt"] == "after reconnect"
        assert after["last_acked"] == 2
        assert seen_cursors == [0, 1]
        assert transport.launches == 1
        assert actor.snapshot().state is SessionState.IDLE
        await engine.shutdown()

    asyncio.run(_run())


def test_fresh_host_launch_resets_last_acked_cursor_to_zero(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        seen_cursors: list[int] = []

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, target: SessionHostTarget
        ) -> _FakeDriver:
            seen_cursors.append(target.last_acked)
            return _FakeDriver(last_acked=target.last_acked)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-reset", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()
        await actor.submit("turn 1")
        await actor.submit("turn 2")
        assert actor.snapshot().last_acked == 2

        await actor.stop()
        await actor.ensure()
        assert transport.launches == 2
        assert seen_cursors == [0, 0]
        await engine.shutdown()

    asyncio.run(_run())


def test_stop_retains_host_identity_on_transport_failure_and_allows_retry(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport(fail_stops=1)

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-stop", transport=transport, secret_hex=_SECRET_A)
        snap = await actor.ensure()
        assert snap.launch_id is not None

        # First keyed stop fails while SSH is down -> Host identity stays retained.
        with pytest.raises(RuntimeError, match="ssh down during stop"):
            await actor.stop(dedup_key="stop-1")
        assert actor.snapshot().launch_id == snap.launch_id
        assert transport.stops == 0

        # Retrying the keyed stop finishes termination and clears Host identity.
        s2 = await actor.stop(dedup_key="stop-1", retry_failed=True)
        assert s2.state is SessionState.STOPPED
        assert s2.launch_id is None
        assert transport.stops == 1

        # Subsequent stop calls are idempotent no-ops.
        s3 = await actor.stop(dedup_key="stop-1")
        assert s3.state is SessionState.STOPPED
        assert transport.stops == 1
        with pytest.raises(SessionStoppedError):
            await actor.submit("too late")
        await engine.shutdown()

    asyncio.run(_run())


def test_stop_fences_pre_stop_ensure_and_ensure_during_stop_host(tmp_path: Path) -> None:
    async def _run() -> None:
        stop_entered = asyncio.Event()
        stop_release = asyncio.Event()
        transport = _FakeVenueTransport(stop_entered=stop_entered, stop_release=stop_release)
        attach_entered = asyncio.Event()
        release_attach = asyncio.Event()

        async def slow_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            attach_entered.set()
            await release_attach.wait()
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=slow_attach),
        )
        actor = engine.register_session(session_id="sess-race", transport=transport, secret_hex=_SECRET_A)

        # Ensure #1 enters attach, Ensure #2 queues behind _ensure_lock before stop begins.
        ensure1 = asyncio.create_task(actor.ensure())
        await asyncio.wait_for(attach_entered.wait(), timeout=5.0)
        ensure2 = asyncio.create_task(actor.ensure())
        await asyncio.sleep(0.02)

        # Stop begins and suspends inside stop_host().
        stop_task = asyncio.create_task(actor.stop())
        await asyncio.wait_for(stop_entered.wait(), timeout=5.0)

        # An ensure admitted while stop_host() is suspended is immediately fenced.
        with pytest.raises(SessionStoppedError):
            await actor.ensure()

        release_attach.set()
        stop_release.set()
        await stop_task

        # Both pre-stop ensures (in-flight and queued behind _ensure_lock) must fail as stopped.
        with pytest.raises(SessionStoppedError):
            await ensure1
        with pytest.raises(SessionStoppedError):
            await ensure2
        assert actor.snapshot().state is SessionState.STOPPED
        assert transport.tunnels[0].closed is True
        assert transport.registrations == []
        await engine.shutdown()

    asyncio.run(_run())


def test_submit_revalidates_stopped_state_after_coordinator_acquire(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        acquire_entered = threading.Event()
        release_acquire = threading.Event()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-sub-stop", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        orig_acquire = engine._store.acquire

        def gated_acquire(**kwargs: Any) -> Any:
            if kwargs.get("dedup_key") == "late-submit":
                acquire_entered.set()
                release_acquire.wait(timeout=5.0)
            return orig_acquire(**kwargs)

        engine._store.acquire = gated_acquire  # type: ignore[method-assign]
        submit_task = asyncio.create_task(actor.submit("hello", dedup_key="late-submit"))
        await asyncio.to_thread(acquire_entered.wait, 5.0)

        await actor.stop()
        release_acquire.set()

        with pytest.raises(RuntimeError, match="SessionStoppedError"):
            await submit_task
        assert actor.snapshot().state is SessionState.STOPPED
        assert actor.snapshot().queued_prompts == 0
        engine._store.acquire = orig_acquire  # type: ignore[method-assign]
        await engine.shutdown()

    asyncio.run(_run())


def test_explicit_ensure_cancels_background_reconnect_without_double_attach(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        reconnect_probing = asyncio.Event()
        release_probe = asyncio.Event()
        attach_calls = 0

        async def coordinated_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            nonlocal attach_calls
            attach_calls += 1
            if attach_calls == 2:
                # Reconnect loop's attach attempt pauses here while explicit ensure arrives.
                reconnect_probing.set()
                await release_probe.wait()
            return _FakeDriver()

        async def fast_sleep(_delay: float) -> None:
            await asyncio.sleep(0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=coordinated_attach),
        )
        actor = engine.register_session(
            session_id="sess-coord",
            transport=transport,
            secret_hex=_SECRET_A,
            reconnect_initial_backoff_s=0.01,
            reconnect_max_backoff_s=0.05,
            sleep_fn=fast_sleep,
        )
        await actor.ensure()
        await actor.on_disconnect("ssh dropped")
        await asyncio.wait_for(reconnect_probing.wait(), timeout=5.0)

        # Explicit ensure cancels the background reconnect attempt (closing its tunnel) and attaches cleanly.
        snap = await actor.ensure()
        assert snap.state is SessionState.IDLE
        assert transport.tunnels[1].closed is True
        assert transport.tunnels[2].closed is False
        await engine.shutdown()

    asyncio.run(_run())


def test_engine_shutdown_drains_store_and_surfaces_actor_tunnel_close_failure(tmp_path: Path) -> None:
    @dataclass
    class _FailingCloseTunnel:
        local_host: str = "127.0.0.1"
        local_port: int = 41000
        close_calls: int = 0

        async def close(self) -> None:
            self.close_calls += 1
            raise OSError("tunnel close boom")

    @dataclass
    class _FailingTransport(_FakeVenueTransport):
        async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
            return _FailingCloseTunnel()

    async def _run() -> None:
        transport = _FailingTransport()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-shut", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        with pytest.raises(OSError, match="tunnel close boom"):
            await engine.shutdown()
        assert engine._coordinator._closing is True

    asyncio.run(_run())


def test_lost_launch_response_records_launch_id_and_rediscovers_without_duplicate(tmp_path: Path) -> None:
    @dataclass
    class _DropReplyLaunchTransport(_FakeVenueTransport):
        drop_next_launch_reply: bool = True

        async def launch(
            self,
            *,
            session_id: str,
            launch_id: str,
            secret_hex: str,
            env: Mapping[str, str] | None = None,
        ) -> HostRegistration:
            reg = await super().launch(session_id=session_id, launch_id=launch_id, secret_hex=secret_hex, env=env)
            if self.drop_next_launch_reply:
                self.drop_next_launch_reply = False
                raise TransportUnavailableError("reply lost after remote launch")
            return reg

    async def _run() -> None:
        transport = _DropReplyLaunchTransport()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        # Start with an old missing launch_id so ensure replaces it.
        actor = engine.register_session(
            session_id="sess-lost-reply",
            transport=transport,
            secret_hex=_SECRET_A,
            launch_id="0" * 32,
        )
        with pytest.raises(RuntimeError, match="reply lost"):
            await actor.ensure(dedup_key="ensure-launch")
        assert transport.launches == 1

        # Retry with retry_failed=True must rediscover the running replacement instead of launching a twin.
        snap = await actor.ensure(dedup_key="ensure-launch", retry_failed=True)
        assert transport.launches == 1
        assert snap.state is SessionState.IDLE
        assert snap.launch_id == transport.registrations[0].launch_id
        await engine.shutdown()

    asyncio.run(_run())


def test_pending_stop_replay_and_restored_session_stop_terminate_remote_host(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationStatus, OperationStore

    async def _run() -> None:
        db_path = tmp_path / "engine.db"
        transport = _FakeVenueTransport()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine1 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor1 = engine1.register_session(session_id="sess-restored-stop", transport=transport, secret_hex=_SECRET_A)
        snap1 = await actor1.ensure()
        assert snap1.launch_id is not None
        await engine1.shutdown()

        # Simulate a prior-process PENDING stop key in the same SQLite DB.
        with OperationStore(db_path) as store:
            store.acquire(scope="session:sess-restored-stop", dedup_key="stop-pending", kind="stop", payload={})

        # Fresh engine restores session with launch_id ONLY (no ensure called) and retries the pending stop key.
        engine2 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor2 = engine2.register_session(
            session_id="sess-restored-stop",
            transport=transport,
            secret_hex=_SECRET_A,
            launch_id=snap1.launch_id,
        )
        snap2 = await actor2.stop(dedup_key="stop-pending")
        assert snap2.state is SessionState.STOPPED
        assert snap2.launch_id is None
        assert transport.stops == 1
        assert transport.registrations == []
        await engine2.shutdown()

        with OperationStore(db_path) as check_store:
            rec = check_store.get(scope="session:sess-restored-stop", dedup_key="stop-pending")
            assert rec is not None
            assert rec.status is OperationStatus.SUCCEEDED

    asyncio.run(_run())


def test_overlapping_stops_serialize_and_fence_ensure_until_all_settle(tmp_path: Path) -> None:
    async def _run() -> None:
        stop_entered = asyncio.Event()
        stop_release = asyncio.Event()
        transport = _FakeVenueTransport(stop_entered=stop_entered, stop_release=stop_release)

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-overlap-stop", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        stop1 = asyncio.create_task(actor.stop())
        await asyncio.wait_for(stop_entered.wait(), timeout=5.0)
        stop2 = asyncio.create_task(actor.stop())
        await asyncio.sleep(0.02)

        # Ensure admitted while two overlapping stops are active is fenced.
        with pytest.raises(SessionStoppedError):
            await actor.ensure()

        stop_release.set()
        s1, s2 = await asyncio.gather(stop1, stop2)
        assert s1.state is SessionState.STOPPED
        assert s2.state is SessionState.STOPPED
        assert transport.stops == 1

        # After both stops settle, a fresh ensure cleanly launches a replacement Host whose identity stays intact.
        snap_new = await actor.ensure()
        assert snap_new.state is SessionState.IDLE
        assert snap_new.launch_id is not None
        assert len(transport.registrations) == 1
        await engine.shutdown()

    asyncio.run(_run())


def test_replayed_ensure_finding_absent_host_fails_queued_prompts(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        async def slow_sleep(_delay: float) -> None:
            await asyncio.sleep(10.0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(
            session_id="sess-absent-q",
            transport=transport,
            secret_hex=_SECRET_A,
            reconnect_initial_backoff_s=1.0,
            reconnect_max_backoff_s=5.0,
            sleep_fn=slow_sleep,
        )
        await actor.ensure(dedup_key="ensure-k1")

        # Disconnect while Host disappears on the target, queue a prompt, then replay ensure-k1.
        transport.unavailable_listings = 1
        await actor.on_disconnect("ssh dropped")
        queued_submit = asyncio.create_task(actor.submit("queued during drop"))
        await asyncio.sleep(0.02)
        assert actor.snapshot().queued_prompts == 1

        # Host disappears on the now-reachable target; replaying ensure-k1 finds ABSENT and fails the queued prompt.
        transport.registrations.clear()
        snap = await actor.ensure(dedup_key="ensure-k1")
        assert snap.state is SessionState.STOPPED
        with pytest.raises(SessionStoppedError):
            await asyncio.wait_for(queued_submit, timeout=5.0)
        await engine.shutdown()

    asyncio.run(_run())


def test_engine_shutdown_sweeps_tunnels_retained_by_cancelled_keyed_attach(tmp_path: Path) -> None:
    attach_entered = asyncio.Event()
    release_attach = asyncio.Event()

    @dataclass
    class _RetryCloseTunnel:
        local_host: str = "127.0.0.1"
        local_port: int = 41000
        close_calls: int = 0
        closed: bool = False

        async def close(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise OSError("first close failed on cancel")
            self.closed = True

    async def _run() -> None:
        tunnels: list[_RetryCloseTunnel] = []

        @dataclass
        class _CustomTransport(_FakeVenueTransport):
            async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
                t = _RetryCloseTunnel(local_port=41000 + len(tunnels))
                tunnels.append(t)
                return t

        transport = _CustomTransport()

        async def blocking_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            attach_entered.set()
            await release_attach.wait()
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=blocking_attach),
        )
        actor = engine.register_session(session_id="sess-cancel-sweep", transport=transport, secret_hex=_SECRET_A)

        ensure_task = asyncio.create_task(actor.ensure(dedup_key="ensure-blocking"))
        await asyncio.wait_for(attach_entered.wait(), timeout=5.0)

        # Shutdown cancels the keyed ensure (whose first tunnel close fails and is retained),
        # then runs close_pending_tunnels() which succeeds on the 2nd close call.
        await engine.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await ensure_task
        assert len(tunnels) == 1
        assert tunnels[0].closed is True
        assert tunnels[0].close_calls == 2

    asyncio.run(_run())


def test_submit_preserves_fifo_order_across_delayed_key_acquisition_and_mixed_unkeyed(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        driver = _FakeDriver()
        slow_acquire_entered = threading.Event()
        release_slow_acquire = threading.Event()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return driver

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-order", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        orig_acquire = engine._store.acquire

        def delayed_acquire(**kwargs: Any) -> Any:
            if kwargs.get("dedup_key") == "k-first":
                slow_acquire_entered.set()
                release_slow_acquire.wait(timeout=5.0)
            return orig_acquire(**kwargs)

        engine._store.acquire = delayed_acquire  # type: ignore[method-assign]

        # 1) Keyed submit arrives first but blocks in SQLite acquisition.
        t_first = asyncio.create_task(actor.submit("first-keyed", dedup_key="k-first"))
        await asyncio.to_thread(slow_acquire_entered.wait, 5.0)

        # 2) Unkeyed submit and a faster keyed submit arrive afterward.
        t_second = asyncio.create_task(actor.submit("second-unkeyed"))
        t_third = asyncio.create_task(actor.submit("third-fast-keyed", dedup_key="k-third"))
        await asyncio.sleep(0.03)

        # Neither later prompt may leapfrog the earlier admitted keyed prompt.
        assert driver.turns == []

        release_slow_acquire.set()
        r1, r2, r3 = await asyncio.gather(t_first, t_second, t_third)
        assert driver.turns == ["first-keyed", "second-unkeyed", "third-fast-keyed"]
        assert r1["turn"] == 1
        assert r2["turn"] == 2
        assert r3["turn"] == 3

        # Duplicate replay of k-first does not block later unkeyed submits or replay a turn.
        engine._store.acquire = orig_acquire  # type: ignore[method-assign]
        r1_dup, r4 = await asyncio.gather(
            actor.submit("first-keyed", dedup_key="k-first"),
            actor.submit("fourth-unkeyed"),
        )
        assert r1_dup == r1
        assert r4["turn"] == 4

        # Cancelling a keyed submit waiter while SQLite acquisition is blocked still keeps its FIFO slot
        # ahead of a later unkeyed submit because the underlying coordinator operation is shielded.
        cancel_acq_entered = threading.Event()
        release_cancel_acq = threading.Event()

        def delayed_cancel_acquire(**kwargs: Any) -> Any:
            if kwargs.get("dedup_key") == "k-cancelled-waiter":
                cancel_acq_entered.set()
                release_cancel_acq.wait(timeout=5.0)
            return orig_acquire(**kwargs)

        engine._store.acquire = delayed_cancel_acquire  # type: ignore[method-assign]
        t_cancel = asyncio.create_task(actor.submit("fifth-cancelled-waiter", dedup_key="k-cancelled-waiter"))
        await asyncio.to_thread(cancel_acq_entered.wait, 5.0)
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel

        t_sixth = asyncio.create_task(actor.submit("sixth-after-cancel"))
        await asyncio.sleep(0.03)
        assert driver.turns == ["first-keyed", "second-unkeyed", "third-fast-keyed", "fourth-unkeyed"]

        release_cancel_acq.set()
        r6 = await asyncio.wait_for(t_sixth, timeout=5.0)
        assert r6["turn"] == 6
        assert driver.turns == [
            "first-keyed",
            "second-unkeyed",
            "third-fast-keyed",
            "fourth-unkeyed",
            "fifth-cancelled-waiter",
            "sixth-after-cancel",
        ]
        engine._store.acquire = orig_acquire  # type: ignore[method-assign]
        await engine.shutdown()

    asyncio.run(_run())


def test_stale_driver_oserror_does_not_disconnect_replacement_driver(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        old_turn_started = asyncio.Event()
        release_old_turn = asyncio.Event()
        old_driver = _FakeDriver(
            started=old_turn_started,
            gate=release_old_turn,
            fail_with=OSError("stale socket broken"),
        )
        new_driver = _FakeDriver()
        drivers = [old_driver, new_driver]

        async def attach_fn(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return drivers.pop(0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=attach_fn),
        )
        actor = engine.register_session(session_id="sess-stale-drv", transport=transport, secret_hex=_SECRET_A)
        await actor.ensure()

        # Start turn 1 on old_driver (paused inside run_turn) and queue turn 2 behind it.
        t1 = asyncio.create_task(actor.submit("turn-on-old"))
        await asyncio.wait_for(old_turn_started.wait(), timeout=5.0)
        t2 = asyncio.create_task(actor.submit("turn-on-replacement"))
        await asyncio.sleep(0.02)

        # Simulate a reconnect binding new_driver BEFORE old_driver's run_turn unwinds with OSError.
        assert actor._registration is not None
        replacement_tunnel = DirectTunnel(local_host="127.0.0.1", local_port=49999)
        replacement_conn = ConnectedHost(
            registration=actor._registration,
            tunnel=replacement_tunnel,
            attachment=new_driver,
        )
        actor._bind_connected(replacement_conn)

        # Now let old_driver unwind with OSError; replacement must stay connected and execute turn 2.
        release_old_turn.set()
        with pytest.raises(OSError, match="stale socket broken"):
            await t1
        r2 = await asyncio.wait_for(t2, timeout=5.0)
        assert r2["prompt"] == "turn-on-replacement"
        assert new_driver.turns == ["turn-on-replacement"]
        assert actor.snapshot().state is SessionState.IDLE
        assert replacement_tunnel.closed is False
        await engine.shutdown()

    asyncio.run(_run())


def test_stop_on_restored_actor_without_launch_id_during_rediscovery_terminates_remote_host(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        existing_reg = HostRegistration(
            session_id="sess-restored-nolau",
            launch_id="c" * 32,
            remote_port=55555,
            host_pid=3333,
            host_start_ticks=777,
            boot_id="11111111-1111-1111-1111-111111111111",
        )
        transport = _FakeVenueTransport(registrations=[existing_reg])
        attach_entered = asyncio.Event()
        release_attach = asyncio.Event()

        async def slow_rediscover_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            attach_entered.set()
            await release_attach.wait()
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=slow_rediscover_attach),
        )
        # Restored actor has NO launch_id yet; ensure() discovers existing_reg and pauses in attach.
        actor = engine.register_session(session_id="sess-restored-nolau", transport=transport, secret_hex=_SECRET_A)
        ensure_task = asyncio.create_task(actor.ensure())
        await asyncio.wait_for(attach_entered.wait(), timeout=5.0)

        # Stop runs while ensure() is mid-attach -> must rediscover and terminate existing_reg.
        snap = await actor.stop()
        assert snap.state is SessionState.STOPPED
        assert transport.stops == 1
        assert transport.registrations == []

        release_attach.set()
        with pytest.raises(SessionStoppedError):
            await ensure_task
        assert transport.tunnels[0].closed is True
        await engine.shutdown()

    asyncio.run(_run())


def test_post_launch_unreachable_attach_starts_background_reconnect(tmp_path: Path) -> None:
    from agent_bridge.session_host import far_side_v2

    async def _run() -> None:
        transport = _FakeVenueTransport()
        attempts = 0

        async def flaky_attach(*_: Any) -> _FakeDriver:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise far_side_v2.FarSideError("unavailable")
            return _FakeDriver()

        async def fast_sleep(_delay: float) -> None:
            await asyncio.sleep(0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=flaky_attach),
        )
        actor = engine.register_session(
            session_id="sess-post-unreach",
            transport=transport,
            secret_hex=_SECRET_A,
            reconnect_initial_backoff_s=0.01,
            reconnect_max_backoff_s=0.05,
            sleep_fn=fast_sleep,
        )
        with pytest.raises(TransportUnavailableError, match="unavailable"):
            await actor.ensure()
        assert actor.snapshot().state is SessionState.DISCONNECTED
        res = await asyncio.wait_for(actor.submit("drains after reconnect"), timeout=5.0)
        assert res["prompt"] == "drains after reconnect"
        assert actor.snapshot().state is SessionState.IDLE
        await engine.shutdown()

    asyncio.run(_run())


def test_concurrent_pending_stop_retries_do_not_stop_replacement_host(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationStore

    async def _run() -> None:
        db_path = tmp_path / "engine.db"
        transport = _FakeVenueTransport()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return _FakeDriver()

        engine1 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor1 = engine1.register_session(session_id="sess-pstop-race", transport=transport, secret_hex=_SECRET_A)
        snap1 = await actor1.ensure()
        assert snap1.launch_id is not None
        await engine1.shutdown()

        with OperationStore(db_path) as store:
            store.acquire(scope="session:sess-pstop-race", dedup_key="stop-k", kind="stop", payload={})

        engine2 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor2 = engine2.register_session(
            session_id="sess-pstop-race",
            transport=transport,
            secret_hex=_SECRET_A,
            launch_id=snap1.launch_id,
        )

        # Gate retry #2 right AFTER it reads PENDING from SQLite, while retry #1 finishes stopping
        # Host #1 and a fresh ensure() launches replacement Host #2.
        retry2_read_pending = threading.Event()
        release_retry2 = threading.Event()
        orig_acquire = engine2._store.acquire
        acquire_calls = 0

        def staged_acquire(**kwargs: Any) -> Any:
            nonlocal acquire_calls
            res = orig_acquire(**kwargs)
            if kwargs.get("dedup_key") == "stop-k":
                acquire_calls += 1
                if acquire_calls == 2:
                    retry2_read_pending.set()
                    release_retry2.wait(timeout=5.0)
            return res

        engine2._store.acquire = staged_acquire  # type: ignore[method-assign]
        t_stop1 = asyncio.create_task(actor2.stop(dedup_key="stop-k"))
        t_stop2 = asyncio.create_task(actor2.stop(dedup_key="stop-k"))
        await asyncio.to_thread(retry2_read_pending.wait, 5.0)
        await t_stop1
        assert transport.stops == 1

        # Launch replacement Host #2 before retry #2 resumes with its stale PENDING snapshot.
        engine2._store.acquire = orig_acquire  # type: ignore[method-assign]
        replacement = await actor2.ensure()
        assert replacement.state is SessionState.IDLE
        assert transport.launches == 2

        release_retry2.set()
        await t_stop2
        # Replacement Host #2 must remain alive and untouched.
        assert transport.stops == 1
        assert actor2.snapshot().state is SessionState.IDLE
        assert actor2.snapshot().launch_id == replacement.launch_id
        await engine2.shutdown()

    asyncio.run(_run())


def test_shutdown_drains_blocked_pending_stop_recovery_before_closing_store(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationStore

    async def _run() -> None:
        db_path = tmp_path / "engine.db"
        stop_entered = asyncio.Event()
        stop_release = asyncio.Event()
        reg = HostRegistration(
            session_id="sess-shut-pstop",
            launch_id="d" * 32,
            remote_port=56000,
            host_pid=4444,
            host_start_ticks=888,
            boot_id="11111111-1111-1111-1111-111111111111",
        )
        transport = _FakeVenueTransport(
            registrations=[reg],
            stop_entered=stop_entered,
            stop_release=stop_release,
        )

        async def fake_attach(*_: Any) -> _FakeDriver:
            return _FakeDriver()

        with OperationStore(db_path) as store:
            store.acquire(scope="session:sess-shut-pstop", dedup_key="stop-blocked", kind="stop", payload={})

        engine = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(
            session_id="sess-shut-pstop",
            transport=transport,
            secret_hex=_SECRET_A,
            launch_id=reg.launch_id,
        )
        stop_task = asyncio.create_task(actor.stop(dedup_key="stop-blocked"))
        await asyncio.wait_for(stop_entered.wait(), timeout=5.0)

        # Shutdown cancels and drains the blocked pending-stop recovery cleanly before closing SQLite.
        await engine.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await stop_task
        assert actor._pending_stop_tasks == set()

    asyncio.run(_run())


def test_stop_waits_for_delayed_launch_that_loses_reply_and_terminates_host(tmp_path: Path) -> None:
    launch_entered = asyncio.Event()
    release_launch = asyncio.Event()

    @dataclass
    class _DelayedLostLaunchTransport(_FakeVenueTransport):
        async def launch(
            self,
            *,
            session_id: str,
            launch_id: str,
            secret_hex: str,
            env: Mapping[str, str] | None = None,
        ) -> HostRegistration:
            launch_entered.set()
            await release_launch.wait()
            await super().launch(session_id=session_id, launch_id=launch_id, secret_hex=secret_hex, env=env)
            raise TransportUnavailableError("reply lost after remote launch")

    async def _run() -> None:
        transport = _DelayedLostLaunchTransport()

        async def fake_attach(*_: Any) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-delayed-launch", transport=transport, secret_hex=_SECRET_A)

        ensure_task = asyncio.create_task(actor.ensure())
        await asyncio.wait_for(launch_entered.wait(), timeout=5.0)

        # Stop arrives while launch() is still in flight; it must wait for launch() to settle
        # before listing/stopping registrations so the Host cannot escape termination.
        stop_task = asyncio.create_task(actor.stop(dedup_key="stop-during-launch"))
        await asyncio.sleep(0.02)
        assert not stop_task.done()

        release_launch.set()
        with pytest.raises(TransportUnavailableError, match="reply lost"):
            await ensure_task
        snap = await asyncio.wait_for(stop_task, timeout=5.0)
        assert snap.state is SessionState.STOPPED
        assert transport.stops == 1
        assert transport.registrations == []
        await engine.shutdown()

    asyncio.run(_run())


def test_stale_pending_stop_retry_does_not_trip_stopping_during_replacement_attach(tmp_path: Path) -> None:
    from agent_bridge.core_v2.operations import OperationStore

    async def _run() -> None:
        db_path = tmp_path / "engine.db"
        transport = _FakeVenueTransport()
        attach_calls = 0
        replacement_attach_entered = asyncio.Event()
        release_replacement_attach = asyncio.Event()

        async def staged_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            nonlocal attach_calls
            attach_calls += 1
            if attach_calls == 2:
                replacement_attach_entered.set()
                await release_replacement_attach.wait()
            return _FakeDriver()

        engine1 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=staged_attach),
        )
        actor1 = engine1.register_session(session_id="sess-stale-pstop", transport=transport, secret_hex=_SECRET_A)
        snap1 = await actor1.ensure()
        assert snap1.launch_id is not None
        await engine1.shutdown()

        with OperationStore(db_path) as store:
            store.acquire(scope="session:sess-stale-pstop", dedup_key="stop-stale", kind="stop", payload={})

        engine2 = SessionEngine(
            db_path,
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=staged_attach),
        )
        actor2 = engine2.register_session(
            session_id="sess-stale-pstop",
            transport=transport,
            secret_hex=_SECRET_A,
            launch_id=snap1.launch_id,
        )

        # Gate retry #2 right after acquire() reads PENDING, and also gate its store.get()
        # so replacement attach completes WHILE stale retry #2 is blocked inside store.get().
        retry2_read_pending = threading.Event()
        release_retry2_acquire = threading.Event()
        retry2_in_get = threading.Event()
        release_retry2_get = threading.Event()
        orig_acquire = engine2._store.acquire
        orig_get = engine2._store.get
        acquire_calls = 0
        get_calls = 0

        def staged_acquire(**kwargs: Any) -> Any:
            nonlocal acquire_calls
            res = orig_acquire(**kwargs)
            if kwargs.get("dedup_key") == "stop-stale":
                acquire_calls += 1
                if acquire_calls == 2:
                    retry2_read_pending.set()
                    release_retry2_acquire.wait(timeout=5.0)
            return res

        def staged_get(**kwargs: Any) -> Any:
            nonlocal get_calls
            if kwargs.get("dedup_key") == "stop-stale":
                get_calls += 1
                if get_calls == 2:
                    retry2_in_get.set()
                    release_retry2_get.wait(timeout=5.0)
            return orig_get(**kwargs)

        engine2._store.acquire = staged_acquire  # type: ignore[method-assign]
        engine2._store.get = staged_get  # type: ignore[method-assign]

        t_stop1 = asyncio.create_task(actor2.stop(dedup_key="stop-stale"))
        t_stop2 = asyncio.create_task(actor2.stop(dedup_key="stop-stale"))
        await asyncio.to_thread(retry2_read_pending.wait, 5.0)
        await t_stop1
        assert transport.stops == 1

        # Start replacement ensure (pauses in attach), then let stale retry #2 enter store.get().
        engine2._store.acquire = orig_acquire  # type: ignore[method-assign]
        t_replace = asyncio.create_task(actor2.ensure())
        await asyncio.wait_for(replacement_attach_entered.wait(), timeout=5.0)
        release_retry2_acquire.set()
        await asyncio.to_thread(retry2_in_get.wait, 5.0)

        # While stale retry #2 is blocked inside store.get(), replacement finishes attaching:
        # _stopping must NOT be True, so replacement succeeds and stays IDLE.
        release_replacement_attach.set()
        replacement = await asyncio.wait_for(t_replace, timeout=5.0)
        assert replacement.state is SessionState.IDLE
        assert transport.launches == 2

        release_retry2_get.set()
        await t_stop2
        assert transport.stops == 1
        assert actor2.snapshot().state is SessionState.IDLE
        engine2._store.get = orig_get  # type: ignore[method-assign]
        await engine2.shutdown()

    asyncio.run(_run())


def test_stop_retains_host_identity_when_stop_host_returns_false(tmp_path: Path) -> None:
    @dataclass
    class _FalseOnceStopTransport(_FakeVenueTransport):
        return_false_stops: int = 1

        async def stop_host(self, reg: HostRegistration) -> bool:
            if self.return_false_stops > 0:
                self.return_false_stops -= 1
                return False
            return await super().stop_host(reg)

    async def _run() -> None:
        transport = _FalseOnceStopTransport()

        async def fake_attach(*_: Any) -> _FakeDriver:
            return _FakeDriver()

        engine = SessionEngine(
            tmp_path / "engine.db",
            driver_factory=_extract_driver,
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-false-stop", transport=transport, secret_hex=_SECRET_A)
        snap = await actor.ensure()
        assert snap.launch_id is not None

        # First keyed stop returns False -> identity retained and operation fails so retry can terminate.
        with pytest.raises(RuntimeError, match="not confirmed"):
            await actor.stop(dedup_key="stop-false")
        assert actor.snapshot().launch_id == snap.launch_id
        assert len(transport.registrations) == 1

        # Explicit keyed retry completes termination cleanly.
        stopped = await actor.stop(dedup_key="stop-false", retry_failed=True)
        assert stopped.state is SessionState.STOPPED
        assert stopped.launch_id is None
        assert transport.stops == 1
        assert transport.registrations == []
        await engine.shutdown()

    asyncio.run(_run())
