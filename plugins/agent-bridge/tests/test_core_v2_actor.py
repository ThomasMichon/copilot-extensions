"""Focused tests for agent_bridge.core_v2.actor (SessionActor and SessionEngine)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agent_bridge.core_v2.actor import (
    SessionEngine,
    SessionState,
    SessionStoppedError,
)
from agent_bridge.core_v2.reconciler import (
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


@dataclass
class _FakeVenueTransport:
    venue_id: str = "ssh:remote-1"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    registrations: list[HostRegistration] = field(default_factory=list)
    unavailable_listings: int = 0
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
        self.stops += 1
        self.registrations = [r for r in self.registrations if r.launch_id != reg.launch_id]
        return True


def test_ensure_converges_concurrent_duplicates_and_rediscovers_existing_host(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        driver = _FakeDriver()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return driver

        engine = SessionEngine(
            tmp_path / "engine.db",
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-1", transport=transport)

        # Concurrent keyed ensure calls converge on a single launch.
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

        # New bridge engine rediscovers the running Host from registration files without launching a twin.
        engine2 = SessionEngine(
            tmp_path / "engine2.db",
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor2 = engine2.register_session(
            session_id="sess-1",
            transport=transport,
            launch_id=saved_launch_id,
        )
        snap2 = await actor2.ensure(dedup_key="ensure-after-restart")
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
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-fifo", transport=transport)
        await actor.ensure()

        t1 = asyncio.create_task(actor.submit("first", dedup_key="p-1"))
        await first_started.wait()
        # Duplicate of p-1 converges on t1; distinct p-2 and p-3 queue strictly FIFO.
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
        drivers: list[_FakeDriver] = []

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, target: SessionHostTarget
        ) -> _FakeDriver:
            seen_cursors.append(target.last_acked)
            drv = _FakeDriver(last_acked=target.last_acked)
            drivers.append(drv)
            return drv

        async def fast_sleep(_delay: float) -> None:
            await asyncio.sleep(0)

        engine = SessionEngine(
            tmp_path / "engine.db",
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(
            session_id="sess-drop",
            transport=transport,
            reconnect_initial_backoff_s=0.01,
            reconnect_max_backoff_s=0.05,
            sleep_fn=fast_sleep,
        )
        await actor.ensure()
        first = await actor.submit("before drop", dedup_key="m-1")
        assert first["last_acked"] == 1

        # Simulate SSH drop: next two list_registrations fail, Host stays alive on target.
        transport.unavailable_listings = 2
        await actor.on_disconnect("ssh dropped")
        assert actor.snapshot().state is SessionState.DISCONNECTED
        assert transport.stops == 0

        # Submit a new prompt while disconnected; it queues and drains once reconnected.
        after = await asyncio.wait_for(actor.submit("after reconnect", dedup_key="m-2"), timeout=5.0)
        assert after["prompt"] == "after reconnect"
        assert after["last_acked"] == 2
        assert seen_cursors == [0, 1]
        assert transport.launches == 1
        assert actor.snapshot().state is SessionState.IDLE
        await engine.shutdown()

    asyncio.run(_run())


def test_stop_is_idempotent_and_rejects_subsequent_submits(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
        driver = _FakeDriver()

        async def fake_attach(
            _host: str, _port: int, _reg: HostRegistration, _target: SessionHostTarget
        ) -> _FakeDriver:
            return driver

        engine = SessionEngine(
            tmp_path / "engine.db",
            reconciler=RegistrationReconciler(attach_fn=fake_attach),
        )
        actor = engine.register_session(session_id="sess-stop", transport=transport)
        await actor.ensure()

        s1 = await actor.stop(dedup_key="stop-1")
        s2 = await actor.stop(dedup_key="stop-1")
        s3 = await actor.stop()
        assert s1.state is SessionState.STOPPED
        assert s2.state is SessionState.STOPPED
        assert s3.state is SessionState.STOPPED
        assert transport.stops == 1

        with pytest.raises(SessionStoppedError):
            await actor.submit("too late")
        await engine.shutdown()

    asyncio.run(_run())


def test_stop_racing_ensure_stays_stopped_and_closes_connection(tmp_path: Path) -> None:
    async def _run() -> None:
        transport = _FakeVenueTransport()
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
            reconciler=RegistrationReconciler(attach_fn=slow_attach),
        )
        actor = engine.register_session(session_id="sess-race", transport=transport)

        ensure_task = asyncio.create_task(actor.ensure())
        await asyncio.wait_for(attach_entered.wait(), timeout=5.0)
        await actor.stop()
        release_attach.set()

        with pytest.raises(SessionStoppedError):
            await ensure_task
        assert actor.snapshot().state is SessionState.STOPPED
        assert transport.tunnels[0].closed is True
        assert transport.stops >= 1
        assert transport.registrations == []
        await engine.shutdown()

    asyncio.run(_run())
