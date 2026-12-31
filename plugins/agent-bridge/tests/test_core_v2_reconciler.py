"""Focused tests for agent_bridge.core_v2 transports and RegistrationReconciler."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_bridge.core_v2.reconciler import (
    ReconcileOutcome,
    RegistrationReconciler,
    SessionHostTarget,
)
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
    registration_from_driver_hint,
    select_registration,
)
from agent_bridge.session_host import far_side_v2


@dataclass
class _FakeAttachment:
    last_acked: int
    closed: bool = False

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class _FakeTransport:
    venue_id: str = "ssh:box-1"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    awake: bool | None = True
    registrations_by_attempt: list[list[HostRegistration] | Exception] = field(default_factory=list)
    tunnels_opened: list[DirectTunnel] = field(default_factory=list)
    list_calls: int = 0
    awake_calls: int = 0

    async def is_target_awake(self) -> bool | None:
        self.awake_calls += 1
        return self.awake

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        idx = min(self.list_calls, max(0, len(self.registrations_by_attempt) - 1))
        self.list_calls += 1
        if not self.registrations_by_attempt:
            return []
        item = self.registrations_by_attempt[idx]
        if isinstance(item, Exception):
            raise item
        return list(item)

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        tunnel = DirectTunnel(local_host="127.0.0.1", local_port=40000 + len(self.tunnels_opened))
        self.tunnels_opened.append(tunnel)
        return tunnel

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        raise NotImplementedError

    async def stop_host(self, reg: HostRegistration) -> bool:
        return True


def _sample_reg(
    *,
    session_id: str = "sess-1",
    launch_id: str = "a" * 32,
    remote_port: int = 51234,
    host_pid: int = 4321,
    host_start_ticks: int = 9001,
    boot_id: str = "11111111-1111-1111-1111-111111111111",
) -> HostRegistration:
    return HostRegistration(
        session_id=session_id,
        launch_id=launch_id,
        remote_port=remote_port,
        host_pid=host_pid,
        host_start_ticks=host_start_ticks,
        boot_id=boot_id,
    )


def test_registration_from_driver_hint_validates_bounds() -> None:
    hint: dict[str, object] = {
        "launch_id": "b" * 32,
        "port": 44444,
        "host_pid": 99,
        "host_start_ticks": 12345,
    }
    instance: dict[str, object] = {
        "boot_id": "22222222-2222-2222-2222-222222222222",
        "pidns": "pid:[4026531836]",
    }
    reg = registration_from_driver_hint(hint, session_id="s-1", instance=instance)
    assert reg is not None
    assert reg.remote_port == 44444
    assert reg.boot_id == "22222222-2222-2222-2222-222222222222"
    assert reg.pidns == "pid:[4026531836]"

    # Booleans and out-of-range ports are rejected cleanly.
    assert registration_from_driver_hint({**hint, "port": True}, session_id="s-1") is None
    assert registration_from_driver_hint({**hint, "port": 70000}, session_id="s-1") is None
    assert registration_from_driver_hint({**hint, "host_pid": 0}, session_id="s-1") is None


def test_select_registration_pinned_vs_broad_rediscovery() -> None:
    older = _sample_reg(launch_id="1" * 32, host_pid=100, host_start_ticks=50)
    newer = _sample_reg(launch_id="2" * 32, host_pid=200, host_start_ticks=90)
    other = _sample_reg(session_id="sess-other", launch_id="3" * 32)

    assert select_registration([older, newer, other], session_id="sess-1") == newer
    assert select_registration([older, newer], session_id="sess-1", preferred_launch_id="1" * 32) == older
    assert select_registration([older, newer], session_id="sess-1", preferred_launch_id="9" * 32) is None


def test_ssh_drop_rediscovers_and_reconnects_with_last_acked() -> None:
    async def _run() -> None:
        reg = _sample_reg()
        transport = _FakeTransport(
            registrations_by_attempt=[
                TransportUnavailableError("ssh connection dropped"),
                TransportUnavailableError("ssh still down"),
                [reg],
            ]
        )
        seen_cursors: list[int] = []
        sleeps: list[float] = []

        async def fake_attach(
            host: str, port: int, found: HostRegistration, target: SessionHostTarget
        ) -> _FakeAttachment:
            assert host == "127.0.0.1"
            assert found == reg
            seen_cursors.append(target.last_acked)
            return _FakeAttachment(last_acked=target.last_acked)

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        reconciler = RegistrationReconciler(attach_fn=fake_attach)
        target = SessionHostTarget(
            session_id="sess-1",
            secret_hex="f" * 64,
            launch_id=reg.launch_id,
            last_acked=17,
        )
        result = await reconciler.wait_and_reconnect(
            target,
            transport,
            initial_backoff_s=0.25,
            max_backoff_s=1.0,
            max_attempts=5,
            sleep_fn=fake_sleep,
        )
        assert result.outcome is ReconcileOutcome.RECONNECTED
        assert result.connected is not None
        assert seen_cursors == [17]
        assert sleeps == [0.25, 0.5]

        await result.connected.close()
        assert transport.tunnels_opened[0].closed is True
        assert result.connected.attachment.closed is True

    asyncio.run(_run())


def test_stopped_codespace_is_not_woken_by_passive_reconcile() -> None:
    async def _run() -> None:
        transport = _FakeTransport(
            venue_id="codespace:cs-1",
            capabilities=VenueCapabilities(allow_wake_on_reconcile=False),
            awake=False,
            registrations_by_attempt=[[_sample_reg()]],
        )
        reconciler = RegistrationReconciler(attach_fn=lambda *_: asyncio.sleep(0))
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64)

        passive_res = await reconciler.reconcile_once(target, transport, passive=True)
        assert passive_res.outcome is ReconcileOutcome.SKIPPED_SLEEPING
        assert transport.awake_calls == 1
        assert transport.list_calls == 0

    asyncio.run(_run())


def test_absent_registration_on_reachable_target_reports_absent() -> None:
    async def _run() -> None:
        transport = _FakeTransport(registrations_by_attempt=[[]])
        reconciler = RegistrationReconciler(attach_fn=lambda *_: asyncio.sleep(0))
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64)

        res = await reconciler.reconcile_once(target, transport)
        assert res.outcome is ReconcileOutcome.ABSENT
        assert not transport.tunnels_opened

    asyncio.run(_run())


def test_attach_refusal_and_cancellation_always_close_tunnel() -> None:
    async def _run() -> None:
        reg = _sample_reg()
        transport = _FakeTransport(registrations_by_attempt=[[reg]])

        async def refuse_attach(*_: Any) -> Any:
            raise far_side_v2.FarSideError("refused")

        reconciler = RegistrationReconciler(attach_fn=refuse_attach)
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64, launch_id=reg.launch_id)

        res = await reconciler.reconcile_once(target, transport)
        assert res.outcome is ReconcileOutcome.ATTACH_REFUSED
        assert res.reason == "refused"
        assert transport.tunnels_opened[0].closed is True

        # Cancellation during attach also closes its tunnel before re-raising.
        cancel_gate = asyncio.Event()
        entered = asyncio.Event()

        async def hanging_attach(*_: Any) -> Any:
            entered.set()
            await cancel_gate.wait()
            return None

        reconciler_cancel = RegistrationReconciler(attach_fn=hanging_attach)
        task = asyncio.create_task(reconciler_cancel.reconcile_once(target, transport))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert transport.tunnels_opened[1].closed is True

    asyncio.run(_run())


def test_identity_mismatch_refuses_without_opening_tunnel() -> None:
    async def _run() -> None:
        reg = _sample_reg(boot_id="22222222-2222-2222-2222-222222222222")
        transport = _FakeTransport(registrations_by_attempt=[[reg]])
        reconciler = RegistrationReconciler(attach_fn=lambda *_: asyncio.sleep(0))
        target = SessionHostTarget(
            session_id="sess-1",
            secret_hex="f" * 64,
            launch_id=reg.launch_id,
            expected_boot_id="11111111-1111-1111-1111-111111111111",
        )

        res = await reconciler.reconcile_once(target, transport)
        assert res.outcome is ReconcileOutcome.ATTACH_REFUSED
        assert res.reason == "registration-identity-mismatch"
        assert not transport.tunnels_opened

        # Missing boot_id on a registration when target pins expected_boot_id also refuses.
        reg_missing_boot = HostRegistration(
            session_id="sess-1",
            launch_id=reg.launch_id,
            remote_port=51234,
            host_pid=4321,
            host_start_ticks=9001,
            boot_id=None,
        )
        transport_missing = _FakeTransport(registrations_by_attempt=[[reg_missing_boot]])
        res_missing = await reconciler.reconcile_once(target, transport_missing)
        assert res_missing.outcome is ReconcileOutcome.ATTACH_REFUSED
        assert res_missing.reason == "registration-identity-mismatch"
        assert not transport_missing.tunnels_opened

    asyncio.run(_run())


def test_attach_driver_v2_wires_auth_identity_and_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import cast

    from agent_bridge.core_v2.reconciler import attach_driver_v2
    from agent_bridge.session_host import far_side_client

    captured: dict[str, Any] = {}
    sentinel = cast(far_side_client.Attachment, object())

    async def fake_open_attach(
        connect_host: str,
        connect_port: int,
        auth: Any,
        expected: Any,
        *,
        last_acked: int,
        timeout: float,
    ) -> far_side_client.Attachment:
        captured.update(
            connect_host=connect_host,
            connect_port=connect_port,
            auth=auth,
            expected=expected,
            last_acked=last_acked,
            timeout=timeout,
        )
        return sentinel

    monkeypatch.setattr(far_side_client, "open_attach", fake_open_attach)
    reg = _sample_reg(remote_port=52000, host_pid=777, host_start_ticks=888)
    target = SessionHostTarget(session_id="sess-1", secret_hex="a" * 64, launch_id=reg.launch_id, last_acked=42)

    out = asyncio.run(attach_driver_v2("127.0.0.1", 40001, reg, target, timeout=3.0))
    assert out is sentinel
    assert captured["connect_host"] == "127.0.0.1"
    assert captured["connect_port"] == 40001
    assert captured["last_acked"] == 42
    assert captured["auth"].sid == "sess-1"
    assert captured["auth"].launch_id == reg.launch_id
    assert captured["expected"].port == 52000
    assert captured["expected"].host_pid == 777
    assert captured["expected"].host_start_ticks == "888"


def test_connected_host_close_retries_tunnel_after_failure_or_cancellation() -> None:
    from agent_bridge.core_v2.reconciler import ConnectedHost

    @dataclass
    class _FlakyTunnel:
        local_host: str = "127.0.0.1"
        local_port: int = 40001
        attempts: int = 0
        closed: bool = False

        async def close(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("transient close failure")
            if self.attempts == 2:
                raise asyncio.CancelledError()
            self.closed = True

    async def _run() -> None:
        attachment = _FakeAttachment(last_acked=1)
        tunnel = _FlakyTunnel()
        connected = ConnectedHost(registration=_sample_reg(), tunnel=tunnel, attachment=attachment)

        with pytest.raises(OSError, match="transient close failure"):
            await connected.close()
        assert attachment.closed is True
        assert tunnel.closed is False

        with pytest.raises(asyncio.CancelledError):
            await connected.close()
        assert tunnel.closed is False

        await connected.close()
        assert tunnel.closed is True
        assert tunnel.attempts == 3

        # Subsequent close is a no-op once both resources are closed.
        await connected.close()
        assert tunnel.attempts == 3

    asyncio.run(_run())


def test_wait_and_reconnect_validates_positive_backoff_and_clamps_initial_delay() -> None:
    async def _run() -> None:
        transport = _FakeTransport(
            registrations_by_attempt=[
                TransportUnavailableError("down"),
                TransportUnavailableError("still down"),
            ]
        )
        reconciler = RegistrationReconciler(attach_fn=lambda *_: asyncio.sleep(0))
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64)

        with pytest.raises(ValueError, match="positive"):
            await reconciler.wait_and_reconnect(target, transport, initial_backoff_s=0.0, max_backoff_s=1.0)
        with pytest.raises(ValueError, match="positive"):
            await reconciler.wait_and_reconnect(target, transport, initial_backoff_s=0.5, max_backoff_s=0.0)

        sleeps: list[float] = []

        async def record_sleep(delay: float) -> None:
            sleeps.append(delay)

        res = await reconciler.wait_and_reconnect(
            target,
            transport,
            initial_backoff_s=5.0,
            max_backoff_s=1.0,
            max_attempts=2,
            sleep_fn=record_sleep,
        )
        assert res.outcome is ReconcileOutcome.UNREACHABLE
        assert sleeps == [1.0]

    asyncio.run(_run())


def test_unknown_target_awake_state_defers_as_unreachable_without_waking() -> None:
    async def _run() -> None:
        transport = _FakeTransport(
            venue_id="codespace:cs-unknown",
            capabilities=VenueCapabilities(allow_wake_on_reconcile=False),
            awake=None,
            registrations_by_attempt=[[_sample_reg()]],
        )
        reconciler = RegistrationReconciler(attach_fn=lambda *_: asyncio.sleep(0))
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64)

        res = await reconciler.reconcile_once(target, transport, passive=True)
        assert res.outcome is ReconcileOutcome.UNREACHABLE
        assert res.reason == "target-awake-unknown"
        assert transport.awake_calls == 1
        assert transport.list_calls == 0

    asyncio.run(_run())


def test_failed_tunnel_close_after_attach_failure_is_retained_and_settled_before_reopen() -> None:
    @dataclass
    class _RetainedTunnel:
        local_host: str = "127.0.0.1"
        local_port: int = 40001
        fail_closes_remaining: int = 0
        close_calls: int = 0
        closed: bool = False

        async def close(self) -> None:
            self.close_calls += 1
            if self.fail_closes_remaining > 0:
                self.fail_closes_remaining -= 1
                raise OSError("tunnel close failed")
            self.closed = True

    async def _run() -> None:
        reg = _sample_reg()
        created_tunnels: list[_RetainedTunnel] = []

        @dataclass
        class _CustomTransport(_FakeTransport):
            async def open_tunnel(self, r: HostRegistration) -> TunnelHandle:
                fail_n = 2 if not created_tunnels else 0
                t = _RetainedTunnel(local_port=40001 + len(created_tunnels), fail_closes_remaining=fail_n)
                created_tunnels.append(t)
                return t

        transport = _CustomTransport(registrations_by_attempt=[[reg]])
        attach_attempts = 0

        async def attach_fn(*_: Any) -> _FakeAttachment:
            nonlocal attach_attempts
            attach_attempts += 1
            if attach_attempts == 1:
                raise far_side_v2.FarSideError("unavailable")
            return _FakeAttachment(last_acked=0)

        reconciler = RegistrationReconciler(attach_fn=attach_fn)
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64, launch_id=reg.launch_id)

        # Attempt 1: attach fails, tunnel.close() also fails -> tunnel retained.
        r1 = await reconciler.reconcile_once(target, transport)
        assert r1.outcome is ReconcileOutcome.UNREACHABLE
        assert len(created_tunnels) == 1
        assert created_tunnels[0].closed is False

        # Attempt 2: retry of retained tunnel close still fails -> refuses to open a 2nd tunnel.
        r2 = await reconciler.reconcile_once(target, transport)
        assert r2.outcome is ReconcileOutcome.UNREACHABLE
        assert r2.reason == "pending-tunnel-cleanup"
        assert len(created_tunnels) == 1

        # Attempt 3: retained tunnel close succeeds -> opens 2nd tunnel and reconnects cleanly.
        r3 = await reconciler.reconcile_once(target, transport)
        assert r3.outcome is ReconcileOutcome.RECONNECTED
        assert created_tunnels[0].closed is True
        assert len(created_tunnels) == 2
        assert r3.connected is not None
        await r3.connected.close()
        assert created_tunnels[1].closed is True

    asyncio.run(_run())


def test_reconcile_waits_for_concurrent_close_pending_tunnels_before_reopening() -> None:
    close_entered = asyncio.Event()
    release_close = asyncio.Event()

    @dataclass
    class _BlockingTunnel:
        local_host: str = "127.0.0.1"
        local_port: int = 40001
        close_calls: int = 0
        closed: bool = False

        async def close(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise OSError("initial close failed")
            if self.close_calls == 2:
                close_entered.set()
                await release_close.wait()
                raise OSError("second close also failed")
            self.closed = True

    async def _run() -> None:
        reg = _sample_reg()
        created: list[Any] = []

        @dataclass
        class _CustomTransport(_FakeTransport):
            async def open_tunnel(self, r: HostRegistration) -> TunnelHandle:
                if not created:
                    t: TunnelHandle = _BlockingTunnel(local_port=40001)
                else:
                    t = DirectTunnel(local_host="127.0.0.1", local_port=40001 + len(created))
                created.append(t)
                return t

        transport = _CustomTransport(registrations_by_attempt=[[reg]])
        attach_attempts = 0

        async def attach_fn(*_: Any) -> _FakeAttachment:
            nonlocal attach_attempts
            attach_attempts += 1
            if attach_attempts == 1:
                raise far_side_v2.FarSideError("unavailable")
            return _FakeAttachment(last_acked=0)

        reconciler = RegistrationReconciler(attach_fn=attach_fn)
        target = SessionHostTarget(session_id="sess-1", secret_hex="f" * 64, launch_id=reg.launch_id)

        # First reconcile fails attach and fails close -> retains tunnel 1.
        r1 = await reconciler.reconcile_once(target, transport)
        assert r1.outcome is ReconcileOutcome.UNREACHABLE
        assert len(created) == 1

        # Start close_pending_tunnels() which blocks inside tunnel.close() and will fail.
        cleanup_task = asyncio.create_task(reconciler.close_pending_tunnels())
        await asyncio.wait_for(close_entered.wait(), timeout=5.0)

        # Concurrent reconcile_once() must wait for cleanup_task rather than opening a second tunnel.
        reconcile_task = asyncio.create_task(reconciler.reconcile_once(target, transport))
        await asyncio.sleep(0.02)
        assert not reconcile_task.done()
        assert len(created) == 1

        # Let cleanup_task fail; reconcile_task then runs its own retry (call #3 -> succeeds) and opens tunnel 2.
        release_close.set()
        await cleanup_task
        r2 = await asyncio.wait_for(reconcile_task, timeout=5.0)
        assert r2.outcome is ReconcileOutcome.RECONNECTED
        assert created[0].closed is True
        assert len(created) == 2
        assert reconciler._cleanup_locks == {}
        assert r2.connected is not None
        await r2.connected.close()

    asyncio.run(_run())
