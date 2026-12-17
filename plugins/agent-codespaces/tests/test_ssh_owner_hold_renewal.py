"""Controlled-time and consumer-level tests for SSH Connection Owner hold renewal (#14902)."""

from __future__ import annotations

import argparse
import asyncio
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
import ssh_manager

from agent_codespaces import (
    __main__ as cli,
    connection_owner as owner,
    owner_hold_renewal as renewal,
)


@pytest.fixture
def owner_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(owner, "OWNER_FILE", tmp_path / "connection-owner.json")
    monkeypatch.setattr(owner, "_LOCK_FILE", tmp_path / "connection-owner.lock")
    monkeypatch.setattr(owner, "LIVE_FILE", tmp_path / "connection-owner.live.json")
    monkeypatch.setattr(owner, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(owner, "ensure_runtime_dir", lambda: None)
    return tmp_path


class _FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start
        self._lock = threading.Lock()

    def time(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self.now += seconds
            return self.now


class _FakeConn:
    config = types.SimpleNamespace()


class _FakeLock:
    def __init__(self, target: str, op: str | None = None) -> None:
        self.target = target
        self.released = False

    def acquire(self, force: bool = False) -> None:
        return None

    def release(self) -> None:
        self.released = True


def _ssh_args(name: str = "cs-long", *, timeout: float = 7200.0) -> argparse.Namespace:
    return argparse.Namespace(
        name=name,
        no_relay=False,
        remote_cmd="sleep 3900",
        stdio=False,
        force=False,
        force_claim=False,
        no_provision=True,
        timeout=timeout,
    )


def _wire_ssh_harness(
    monkeypatch: pytest.MonkeyPatch,
    manager: Any,
    *,
    defer: bool = True,
) -> dict[str, int]:
    monkeypatch.setenv("AGENT_CODESPACES_DISABLE_CLAIM", "1")
    monkeypatch.setattr(cli, "CodespaceSource", lambda *a, **k: object())

    import agent_codespaces.coordination as coordination
    import agent_codespaces.lifecycle as lifecycle
    import agent_codespaces.relay_launch as relay_launch
    import agent_codespaces.relay_token as relay_token

    monkeypatch.setattr(lifecycle, "account_for_codespace", lambda _name: None)
    monkeypatch.setattr(
        "agent_codespaces.gh_account.credential_account_for_codespace",
        lambda _name: None,
    )
    monkeypatch.setattr(
        cli,
        "load_merged_config",
        lambda *a, **k: types.SimpleNamespace(
            credentials=types.SimpleNamespace(
                ado_host=None, feed_token_env=None, relay_port=3000,
            ),
            connection_owner=types.SimpleNamespace(
                enabled=True, reconcile_interval=15.0,
            ),
        ),
    )
    monkeypatch.setattr(relay_launch, "effective_relay_port", lambda _cfg: 3000)

    async def _serving(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(relay_launch, "ssh_relay_serving", _serving)
    monkeypatch.setattr(cli, "_clear_status_quietly", lambda _name: None)
    monkeypatch.setattr(coordination, "owner_ref", lambda **_k: None)
    monkeypatch.setattr(cli, "_relay_listening", lambda _port, timeout=0.5: True)
    monkeypatch.setattr(relay_token, "token_for", lambda _name, **_kw: "tok")
    monkeypatch.setattr(ssh_manager, "ConnectionManager", lambda: manager)
    monkeypatch.setattr(ssh_manager, "TargetLock", _FakeLock)
    monkeypatch.setattr(owner, "should_defer_to_owner", lambda *a, **k: defer)

    async def _served(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(owner, "await_owner_relay", _served)
    monkeypatch.setattr(owner, "owner_relay_port", lambda _name: 3000)

    async def _fence_ok(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(cli, "_check_cross_harness_fence", _fence_ok)

    async def _noop_async(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(cli, "_provision_relay_helpers", _noop_async)
    monkeypatch.setattr(cli, "_verify_remote_auth", _noop_async)

    counters = {"own_relay": 0}

    async def _start_own_relay(*_a: Any, **_k: Any) -> types.SimpleNamespace:
        counters["own_relay"] += 1
        return types.SimpleNamespace(stop=_noop_async)

    monkeypatch.setattr(cli, "_start_supervised_relay", _start_own_relay)
    return counters


def test_controlled_time_renewal_survives_ttl_boundary_and_expires_without_renewal(
    owner_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(time, "time", clock.time)

    # Control: an unrenewed tenant expires once time advances past DEFAULT_TTL (3600s).
    owner.hold("cs-unrenewed", "ssh:1")
    clock.advance(owner.DEFAULT_TTL + 10.0)
    assert owner.get_hold("cs-unrenewed") is None

    # With OwnerHoldLease renewing before expiry, the tenant remains live past DEFAULT_TTL.
    lease = renewal.OwnerHoldLease("cs-renewed", "ssh:2", interval=60.0)
    assert lease.acquire() is True
    try:
        clock.advance(2000.0)
        assert lease._renew_once() is True
        clock.advance(2000.0)  # +4000s total (> 3600s DEFAULT_TTL)
        hold = owner.get_hold("cs-renewed")
        assert hold is not None
        assert "ssh:2" in hold.live_tenants()
        assert hold.should_hold() is True
        assert lease._renew_once() is True
        assert lease.renewals == 2
    finally:
        lease.close()

    assert owner.get_hold("cs-renewed") is None


def test_close_preserves_other_tenants_and_pinned_hold(owner_store: Path) -> None:
    owner.hold("cs-shared", "dispatch:other", pin=True)
    lease = renewal.OwnerHoldLease("cs-shared", "ssh:mine", interval=60.0)
    assert lease.acquire() is True
    assert lease._renew_once() is True
    lease.close()
    lease.close()  # idempotent

    hold = owner.get_hold("cs-shared")
    assert hold is not None
    assert hold.pinned is True
    assert "dispatch:other" in hold.tenants
    assert "ssh:mine" not in hold.tenants


def test_renewal_surfaces_exceptions_and_lost_tenant_explicitly(
    owner_store: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    attempts = 0
    seen_errors: list[str] = []

    def flaky_heartbeat(codespace: str, tenant: str) -> owner.OwnerHold | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("lock busy")
        return owner.heartbeat(codespace, tenant)

    lease = renewal.OwnerHoldLease(
        "cs-flaky", "ssh:flaky", interval=60.0,
        heartbeat_fn=flaky_heartbeat,
        on_failure=seen_errors.append,
    )
    assert lease.acquire() is True
    try:
        # Transient exception is surfaced explicitly, but renewal continues and recovers.
        assert lease._renew_once() is True
        assert lease.failures == 1
        assert lease.lost is False
        assert any("lock busy" in msg for msg in seen_errors)

        assert lease._renew_once() is True
        assert lease.renewals == 1

        # If the tenant disappears externally, renewal surfaces the loss and stops.
        owner.release("cs-flaky", "ssh:flaky")
        assert lease._renew_once() is False
        assert lease.lost is True
        assert lease.failures == 2
        assert any("no longer active" in msg for msg in seen_errors)
    finally:
        lease.close()

    # Default stderr surfacing when no custom on_failure callback is provided.
    stderr_lease = renewal.OwnerHoldLease(
        "cs-stderr", "ssh:stderr", interval=60.0,
        heartbeat_fn=lambda _cs, _t: None,
    )
    assert stderr_lease.acquire() is True
    try:
        assert stderr_lease._renew_once() is False
    finally:
        stderr_lease.close()
    assert "[WARN]" in capsys.readouterr().err


def test_ssh_remote_cmd_renews_owner_hold_past_ttl_and_releases_on_success(
    owner_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(renewal, "DEFAULT_RENEW_INTERVAL", 0.02)

    # Unpinned sole SSH tenant (no other tenants or pins) -- the exact #14902 case.
    real_heartbeat = owner.heartbeat
    renewed_twice = threading.Event()
    heartbeat_calls: list[str] = []

    def spy_heartbeat(codespace: str, tenant: str, ttl: float = owner.DEFAULT_TTL) -> owner.OwnerHold | None:
        heartbeat_calls.append(tenant)
        # Advance the controlled clock by 2000s on each renewal so 2 ticks exceed 3600s TTL.
        clock.advance(2000.0)
        res = real_heartbeat(codespace, tenant, ttl=ttl)
        if len(heartbeat_calls) >= 2:
            renewed_twice.set()
        return res

    monkeypatch.setattr(owner, "heartbeat", spy_heartbeat)

    class _LongRunningManager:
        def __init__(self) -> None:
            self.disconnected = False

        async def ensure_connected(self, *_a: Any, **_k: Any) -> _FakeConn:
            return _FakeConn()

        async def disconnect(self, _name: str) -> None:
            self.disconnected = True

        async def exec_command(self, *_a: Any, **_k: Any) -> types.SimpleNamespace:
            assert await asyncio.to_thread(renewed_twice.wait, 3.0), "expected >=2 renewals"
            live_hold = owner.get_hold("cs-long")
            assert live_hold is not None
            assert live_hold.pinned is False
            ssh_tenants = [t for t in live_hold.live_tenants() if t.startswith("ssh:")]
            assert len(ssh_tenants) == 1
            return types.SimpleNamespace(exit_code=0, stdout="done\n", stderr="", timed_out=False)

    manager = _LongRunningManager()
    _wire_ssh_harness(monkeypatch, manager)

    rc = cli._cmd_ssh(_ssh_args("cs-long"))
    assert rc == 0
    assert manager.disconnected is True

    # After completion: sole SSH tenant is released (hold removed) and no further renewals fire.
    count_after_exit = len(heartbeat_calls)
    assert count_after_exit >= 2
    assert owner.get_hold("cs-long") is None

    threading.Event().wait(0.08)
    assert len(heartbeat_calls) == count_after_exit


@pytest.mark.parametrize("outcome", ["timeout", "cancelled", "connect-failure"])
def test_ssh_stops_renewal_and_releases_hold_on_error_paths(
    owner_store: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    monkeypatch.setattr(renewal, "DEFAULT_RENEW_INTERVAL", 0.02)
    monkeypatch.setattr(cli, "_SSH_BOOT_TIMEOUT", 0.05)
    owner.hold("cs-err", "dispatch:peer", pin=True)

    real_heartbeat = owner.heartbeat
    heartbeat_calls: list[str] = []
    saw_renewal = threading.Event()

    def spy_heartbeat(codespace: str, tenant: str, ttl: float = owner.DEFAULT_TTL) -> owner.OwnerHold | None:
        heartbeat_calls.append(tenant)
        saw_renewal.set()
        return real_heartbeat(codespace, tenant, ttl=ttl)

    monkeypatch.setattr(owner, "heartbeat", spy_heartbeat)

    class _FailingManager:
        async def ensure_connected(self, *_a: Any, **_k: Any) -> _FakeConn:
            if outcome == "connect-failure":
                raise ConnectionError("boot failed")
            return _FakeConn()

        async def disconnect(self, _name: str) -> None:
            return None

        async def exec_command(self, *_a: Any, **_k: Any) -> types.SimpleNamespace:
            if outcome == "timeout":
                await asyncio.to_thread(saw_renewal.wait, 1.0)
                await asyncio.sleep(5.0)
            if outcome == "cancelled":
                await asyncio.to_thread(saw_renewal.wait, 1.0)
                raise asyncio.CancelledError
            return types.SimpleNamespace(exit_code=0, stdout="", stderr="", timed_out=False)

    _wire_ssh_harness(monkeypatch, _FailingManager())
    args = _ssh_args("cs-err", timeout=0.15 if outcome == "timeout" else 60.0)

    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            cli._cmd_ssh(args)
    else:
        rc = cli._cmd_ssh(args)
        assert rc == (124 if outcome == "timeout" else 1)

    count_after = len(heartbeat_calls)
    hold = owner.get_hold("cs-err")
    assert hold is not None
    assert hold.pinned is True
    assert "dispatch:peer" in hold.tenants
    assert not any(t.startswith("ssh:") for t in hold.tenants)

    # Confirm renewal loop genuinely stopped.
    threading.Event().wait(0.08)
    assert len(heartbeat_calls) == count_after


def test_ssh_hold_acquire_failure_falls_back_to_own_relay_without_renewal(
    owner_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(renewal, "DEFAULT_RENEW_INTERVAL", 0.01)

    def fail_hold(*_a: Any, **_k: Any) -> owner.OwnerHold:
        raise RuntimeError("owner store unavailable")

    heartbeat_called = False
    release_called = False

    def spy_heartbeat(*_a: Any, **_k: Any) -> owner.OwnerHold | None:
        nonlocal heartbeat_called
        heartbeat_called = True
        return None

    def spy_release(*_a: Any, **_k: Any) -> owner.OwnerHold | None:
        nonlocal release_called
        release_called = True
        return None

    monkeypatch.setattr(owner, "hold", fail_hold)
    monkeypatch.setattr(owner, "heartbeat", spy_heartbeat)
    monkeypatch.setattr(owner, "release", spy_release)

    class _OkManager:
        async def ensure_connected(self, *_a: Any, **_k: Any) -> _FakeConn:
            return _FakeConn()

        async def disconnect(self, _name: str) -> None:
            return None

        async def exec_command(self, *_a: Any, **_k: Any) -> types.SimpleNamespace:
            await asyncio.sleep(0.05)
            return types.SimpleNamespace(exit_code=0, stdout="ok\n", stderr="", timed_out=False)

    counters = _wire_ssh_harness(monkeypatch, _OkManager())
    assert cli._cmd_ssh(_ssh_args("cs-fallback")) == 0
    assert counters["own_relay"] == 1
    assert heartbeat_called is False
    assert release_called is False


def test_thread_start_failure_still_releases_hold_on_close(
    owner_store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    lease = renewal.OwnerHoldLease("cs-thread-fail", "ssh:tf", interval=60.0)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        lease.acquire()
    # Hold was placed before Thread.start() failed; close() must NOT raise on join()
    # and must release the tenant cleanly.
    assert owner.get_hold("cs-thread-fail") is not None
    lease.close()
    assert owner.get_hold("cs-thread-fail") is None
