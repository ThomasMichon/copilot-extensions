from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import os
import signal
import subprocess
import sys
from typing import Any, cast

import pytest

import ssh_manager.relay_channel as relay_mod
from ssh_manager.config_sources import SSHConfig
from ssh_manager.relay_channel import (
    RelayPreflightDenied,
    SupervisedRelayForward,
    _SettleResult,
)


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stderr: asyncio.StreamReader | None = None


async def test_settle_preserves_bounded_raw_tail_without_changing_legacy_error_text() -> None:
    relay = SupervisedRelayForward(SSHConfig(host_alias="fixture"), 41001, ready_timeout=0.01)
    proc = _FakeProc(123)
    proc.stderr = asyncio.StreamReader()
    proc.stderr.feed_data(b"remote port forwarding ")
    result = await relay._wait_settled(cast(asyncio.subprocess.Process, proc))
    assert result.ready and not result.remote_forward_failed
    assert result.stderr == "remote port forwarding"
    assert result.raw_tail == "remote port forwarding "
    assert "raw_tail" not in repr(result)


def test_pid_change_callback_tracks_establish_restart_and_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = [_FakeProc(111), _FakeProc(222)]
    seen: list[tuple[int | None, str | None]] = []

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return procs.pop(0)

    async def fake_wait_settled(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        return _SettleResult(True, "", False)

    async def fake_kill(self: SupervisedRelayForward, proc: _FakeProc) -> None:
        proc.returncode = -9

    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", fake_wait_settled)
    monkeypatch.setattr(SupervisedRelayForward, "_kill", fake_kill)

    forward = SupervisedRelayForward(
        SSHConfig(host_alias="box"),
        41000,
        on_pid_change=lambda: seen.append(
            (forward.process_pid, forward.process_birth_identity)
        ),
    )

    async def exercise() -> None:
        await forward.establish()
        await forward._cancel_process()
        await forward.establish()

    asyncio.run(exercise())

    assert seen[0] == (111, "id-111")
    assert (None, None) in seen
    assert seen[-1] == (222, "id-222")


class _KillableProc(_FakeProc):
    args: tuple[Any, ...]
    env: dict[str, str] | None
    killed = False

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _supervised(
    monkeypatch: pytest.MonkeyPatch, *, gate: Callable[[], Awaitable[bool]] | None = None,
    **options: Any,
) -> tuple[SupervisedRelayForward, list[_KillableProc]]:
    """A relay whose spawned ssh 'dies' on demand, with fake spawn/kill."""
    spawned: list[_KillableProc] = []

    async def fake_spawn(*_args: Any, **kwargs: Any) -> _KillableProc:
        proc = _KillableProc(1000 + len(spawned))
        proc.args = _args
        proc.env = kwargs.get("env")
        spawned.append(proc)
        return proc

    async def fake_wait_settled(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        return _SettleResult(True, "", False)

    async def fake_kill(self: SupervisedRelayForward, proc: _FakeProc) -> None:
        proc.returncode = -9

    async def fast_sleep(self: SupervisedRelayForward, _delay: float) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", fake_wait_settled)
    monkeypatch.setattr(SupervisedRelayForward, "_kill", fake_kill)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", fast_sleep)
    relay = SupervisedRelayForward(
        SSHConfig(host_alias="box"), 41000, reconnect_gate=gate, **options,
    )
    return relay, spawned


@pytest.mark.parametrize("host,prefix", [
    (None, ""), ("127.0.0.1", "127.0.0.1:"),
    ("localhost", "localhost:"), ("::1", "[::1]:"),
])
async def test_fixed_reverse_bind_and_target_survive_monitor_reconnect(
    monkeypatch: pytest.MonkeyPatch, host: str | None, prefix: str,
) -> None:
    relay, spawned = _supervised(
        monkeypatch, remote_bind_host=host, host_port=24107,
    )
    try:
        await relay.start()
        spawned[0].returncode = 255
        await _settle(lambda: len(spawned) == 2)
        for proc in spawned:
            index = proc.args.index("-R")
            assert proc.args[index + 1] == prefix + "41000:127.0.0.1:24107"
            assert "ExitOnForwardFailure=yes" in proc.args
        assert relay._established_host_port == 24107
    finally:
        await relay.stop()


@pytest.mark.parametrize("options", [
    {"remote_bind_host": "0.0.0.0"}, {"remote_bind_host": "*"},
    {"remote_bind_host": "[::1]"}, {"remote_bind_host": "127.0.0.1:22"},
    {"remote_bind_host": ""}, {"host_port": True}, {"host_port": "22"},
    {"host_port": 0}, {"host_port": 65536},
    {"host_port": 24107, "host_port_resolver": lambda: 24108},
])
def test_explicit_reverse_endpoint_rejects_ambiguous_or_unsafe_bindings(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SupervisedRelayForward(SSHConfig(host_alias="box"), 41000, **options)


@pytest.mark.parametrize("port", [True, "41000", 0, 65536])
@pytest.mark.parametrize("options", [{"remote_bind_host": "127.0.0.1"}, {"host_port": 24107}])
def test_explicit_reverse_bind_rejects_invalid_remote_port(port: Any, options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SupervisedRelayForward(SSHConfig(host_alias="box"), port, **options)


async def _settle(predicate: Callable[[], bool], *, attempts: int = 200) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


async def test_monitor_retires_instead_of_reconnecting_to_stopped_venue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate_calls: list[bool] = []

    async def gate() -> bool:
        gate_calls.append(True)
        return False

    relay, spawned = _supervised(monkeypatch, gate=gate)
    await relay.start()
    assert len(spawned) == 1
    spawned[0].returncode = 255  # the venue stopped; ssh exited

    await _settle(lambda: relay.retired)

    assert gate_calls
    assert len(spawned) == 1, "must not reconnect (and so re-wake) the venue"
    assert relay.is_alive is False
    task = relay._monitor_task
    assert task is None or task.done()
    await relay.stop()


async def test_monitor_skips_reconnect_while_gate_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[RuntimeError | bool] = [RuntimeError("api down"), RuntimeError("api down"), True]

    async def gate() -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    relay, spawned = _supervised(monkeypatch, gate=gate)
    await relay.start()
    spawned[0].returncode = 255

    await _settle(lambda: len(spawned) == 2)

    assert answers == []
    assert relay.retired is False
    assert relay.is_alive is True
    await relay.stop()


async def test_monitor_without_gate_still_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, spawned = _supervised(monkeypatch)
    await relay.start()
    spawned[0].returncode = 255

    await _settle(lambda: len(spawned) == 2)

    assert relay.is_alive is True
    await relay.stop()


async def test_reconnect_gate_fault_does_not_log_raw_provider_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def gate() -> bool:
        raise RuntimeError("private-provider-value")
    relay, spawned = _supervised(monkeypatch, gate=gate)
    assert await relay._reconnect_allowed() is None
    assert not spawned
    assert "inconclusive" in caplog.text
    assert "private-provider-value" not in caplog.text


async def test_stop_nowait_cancels_monitor_and_kills_owned_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, spawned = _supervised(monkeypatch)
    await relay.start()
    proc = spawned[0]
    sweeps: list[SupervisedRelayForward] = []
    def sweep(self: SupervisedRelayForward) -> int:
        sweeps.append(self)
        return 0
    monkeypatch.setattr(
        SupervisedRelayForward, "_kill_owned_descendants",
        sweep,
    )
    monitor = relay._monitor_task

    relay.stop_nowait()
    relay.stop_nowait()  # idempotent

    await _settle(lambda: not relay._cleanup_tasks)
    assert proc.killed is True
    assert sweeps, "surviving ProxyCommand descendants must be swept"
    assert relay._proc is None
    assert relay._monitor_task is None
    assert monitor is not None
    assert monitor.cancelled() or monitor.done()
    # A stopped relay never reconnects, even if the monitor were to run again.
    assert await relay._reconnect_allowed() is False
    assert len(spawned) == 1


async def test_spawned_ssh_carries_the_supervisor_owner_token(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, spawned = _supervised(monkeypatch)
    await relay.establish()

    assert spawned[0].env is not None
    assert spawned[0].env[relay_mod._OWNER_ENV] == relay._owner_token
    other, _ = _supervised(monkeypatch)
    assert other._owner_token != relay._owner_token
    await relay.stop()


@pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or not hasattr(os, "pidfd_open")
    or not hasattr(signal, "pidfd_send_signal"),
    reason="owner-token sweep is Linux-only",
)
def test_owner_sweep_kills_only_processes_carrying_its_token() -> None:
    relay = SupervisedRelayForward(SSHConfig(host_alias="box"), 41000)
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    # An orphaned ProxyCommand child that outlived its ssh root.
    ours = subprocess.Popen(
        sleeper, env={**os.environ, relay_mod._OWNER_ENV: relay._owner_token},
    )
    stranger = subprocess.Popen(
        sleeper, env={**os.environ, relay_mod._OWNER_ENV: "someone-else"},
    )
    try:
        assert relay._kill_owned_descendants() == 1
        assert ours.wait(timeout=10) == -9
        assert stranger.poll() is None
    finally:
        for proc in (ours, stranger):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


async def test_teardown_sweeps_descendants_after_root_exited(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, spawned = _supervised(monkeypatch)
    await relay.establish()
    proc = spawned[0]
    proc.returncode = 255  # root gone; a ProxyCommand child may survive
    sweeps: list[SupervisedRelayForward] = []
    def sweep(self: SupervisedRelayForward) -> int:
        sweeps.append(self)
        return 0
    monkeypatch.setattr(
        SupervisedRelayForward, "_kill_owned_descendants",
        sweep,
    )

    await relay.stop()

    assert sweeps == [relay]
async def test_gated_reconnect_rechecks_gate_before_each_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [True, False, False]

    async def gate() -> bool:
        return answers.pop(0)

    relay, spawned = _supervised(monkeypatch, gate=gate)

    async def bind_fails(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        return _SettleResult(False, "remote port forwarding failed", True)

    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", bind_fails)

    assert await relay._restart_with_backoff("process exited") is False

    assert len(spawned) == 1, "a stopped venue must not get a second attempt"
    assert relay.retired is True


def test_owner_sweep_is_a_noop_without_pidfd_send_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = SupervisedRelayForward(SSHConfig(host_alias="box"), 41000)
    monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    monkeypatch.setattr(
        os, "scandir",
        lambda *_a: (_ for _ in ()).throw(AssertionError("must not scan")),
    )

    assert relay._kill_owned_descendants() == 0


async def test_terminate_releases_owner_even_if_sweep_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, spawned = _supervised(monkeypatch)
    await relay.establish()
    released: list[_FakeProc] = []

    def broken_sweep(self: SupervisedRelayForward) -> int:
        raise RuntimeError("boom")

    async def fake_cleanup(proc: _FakeProc, **_kw: Any) -> None:
        released.append(proc)

    monkeypatch.setattr(SupervisedRelayForward, "_kill_owned_descendants", broken_sweep)
    monkeypatch.setattr(relay_mod, "run_process_cleanup", fake_cleanup)

    await relay.stop()

    assert released == [spawned[0]]


async def test_definitive_stop_seen_on_inner_retry_is_final(monkeypatch: pytest.MonkeyPatch) -> None:
    # True to start reconnecting, then a definitive "stopped" on the retry
    # gate, then "running" again: the supervisor must stay retired.
    answers = [True, False, True, True]

    async def gate() -> bool:
        return answers.pop(0)

    relay, spawned = _supervised(monkeypatch, gate=gate)

    async def bind_fails(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        return _SettleResult(False, "remote port forwarding failed", True)

    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", bind_fails)

    assert await relay._restart_with_backoff("process exited") is False

    assert relay.retired is True
    assert answers == [True, True], "no gate re-check after a definitive stop"
    assert len(spawned) == 1


@pytest.mark.parametrize("bad_interval", [True, False, 0, -5.0, float("nan"), float("inf"), "60"])
def test_preflight_validation_rejects_invalid_retry_intervals(bad_interval: Any) -> None:
    with pytest.raises(ValueError, match="preflight_retry_interval"):
        SupervisedRelayForward(
            SSHConfig(host_alias="box"), 41000, preflight_retry_interval=bad_interval,
        )
    with pytest.raises(ValueError, match="retry_after"):
        RelayPreflightDenied("denied", retry_after=bad_interval)


@pytest.mark.parametrize("bad_result", [True, False, "100", float("nan"), float("inf")])
async def test_establish_rejects_invalid_preflight_return_without_spawning_ssh(
    monkeypatch: pytest.MonkeyPatch, bad_result: Any,
) -> None:
    async def gate() -> Any:
        return bad_result

    relay, spawned = _supervised(monkeypatch, preflight_gate=gate)
    with pytest.raises(ValueError, match="finite monotonic deadline"):
        await relay.establish()
    assert not spawned
    assert relay.auth_deadline is None


async def test_establish_denies_explicit_or_already_expired_preflight_without_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]

    async def denied_gate() -> float | None:
        raise RelayPreflightDenied("auth token missing", retry_after=45.0)

    relay, spawned = _supervised(monkeypatch, preflight_gate=denied_gate)
    monkeypatch.setattr(relay, "_now", lambda: clock[0])
    with pytest.raises(RelayPreflightDenied, match="auth token missing") as err:
        await relay.establish()
    assert err.value.retry_after == 45.0
    assert not spawned
    assert relay.preflight_blocked is True
    assert relay.last_preflight_error == "auth token missing"
    assert relay.auth_deadline is None

    async def expired_gate() -> float | None:
        return 100.0  # <= now

    relay2, spawned2 = _supervised(monkeypatch, preflight_gate=expired_gate)
    monkeypatch.setattr(relay2, "_now", lambda: clock[0])
    with pytest.raises(RelayPreflightDenied, match="already expired"):
        await relay2.establish()
    assert not spawned2
    assert relay2.preflight_blocked is True
    assert relay2.auth_deadline is None


async def test_establish_terminates_child_if_preflight_deadline_expires_during_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]

    async def gate() -> float | None:
        return 100.5

    relay, spawned = _supervised(monkeypatch, preflight_gate=gate)
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def slow_settle(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        clock[0] = 101.0
        return _SettleResult(True, "", False)

    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", slow_settle)

    with pytest.raises(RelayPreflightDenied, match="expired during establish"):
        await relay.establish()
    assert len(spawned) == 1
    assert spawned[0].returncode == -9
    assert relay.is_alive is False
    assert relay.auth_deadline is None
    assert relay.preflight_blocked is True


async def test_start_backs_off_on_initial_preflight_denial_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    sleeps: list[float] = []
    outcomes: list[Exception | float | None] = [
        RelayPreflightDenied("login needed"),
        RelayPreflightDenied("still waiting", retry_after=90.0),
        1300.0,
    ]

    async def gate() -> float | None:
        item = outcomes.pop(0) if outcomes else 1300.0
        if isinstance(item, Exception):
            raise item
        return item

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        preflight_retry_interval=60.0,
        monitor_interval=15.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def recording_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", recording_sleep)

    try:
        await relay.start()
        assert not spawned, "initial preflight denial must not spawn ssh"
        assert relay.is_alive is False
        assert relay.preflight_blocked is True
        assert relay.last_preflight_error == "login needed"
        assert relay.auth_deadline is None

        await _settle(lambda: relay.is_alive)
        assert len(spawned) == 1
        assert relay.preflight_blocked is False
        assert relay.last_preflight_error is None
        assert relay.auth_deadline == 1300.0
        assert sleeps[:2] == [60.0, 90.0]
    finally:
        await relay.stop()
    assert relay.auth_deadline is None
    assert relay.preflight_blocked is False


async def test_monitor_proactively_tears_down_at_auth_deadline_and_handles_renewal_or_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    outcomes: list[Exception | float | None] = [
        104.0,  # shorter than monitor_interval=15.0: monitor must wake at 4.0s
        RelayPreflightDenied("cached token expired"),
        200.0,
    ]

    async def gate() -> float | None:
        item = outcomes.pop(0) if outcomes else 200.0
        if isinstance(item, Exception):
            raise item
        return item

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        preflight_retry_interval=60.0,
        monitor_interval=15.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        assert relay.auth_deadline == 104.0
        first = spawned[0]

        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert first.returncode == -9, "expired forward must be torn down before re-preflight"
        assert relay.auth_deadline == 200.0
        assert relay.preflight_blocked is False
        assert sleeps[0] == pytest.approx(4.0)
        assert sleeps[1] == pytest.approx(60.0)
    finally:
        await relay.stop()


async def test_reconnect_gate_retires_relay_waiting_on_preflight_without_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preflight_calls = 0

    async def preflight() -> float | None:
        nonlocal preflight_calls
        preflight_calls += 1
        raise RelayPreflightDenied("token absent")

    async def reconnect() -> bool:
        return False

    relay, spawned = _supervised(
        monkeypatch,
        gate=reconnect,
        preflight_gate=preflight,
        preflight_retry_interval=30.0,
    )
    try:
        await relay.start()
        await _settle(lambda: relay.retired)
        assert preflight_calls == 1, "retired relay must not re-run preflight"
        assert not spawned
        assert relay.preflight_blocked is False
        assert relay.auth_deadline is None
    finally:
        await relay.stop()


async def test_preflight_redaction_withholds_private_error_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private-edge-host.internal"

    async def denied() -> float | None:
        raise RelayPreflightDenied(f"token for {secret} expired", retry_after=42.0)

    relay, spawned = _supervised(
        monkeypatch, preflight_gate=denied, redact_diagnostics=True,
    )
    with caplog.at_level("WARNING", logger="ssh-manager.relay"):
        with pytest.raises(RelayPreflightDenied) as err:
            await relay.establish()
    assert err.value.retry_after is None
    assert secret not in str(err.value)
    assert err.value.__cause__ is None
    assert relay.last_preflight_error is not None
    assert secret not in relay.last_preflight_error
    assert secret not in caplog.text
    assert not spawned

    sleeps: list[float] = []
    outcomes: list[Exception | float | None] = [
        RelayPreflightDenied(f"token for {secret} expired", retry_after=42.0),
        None,
    ]

    async def recovering() -> float | None:
        item = outcomes.pop(0) if outcomes else None
        if isinstance(item, Exception):
            raise item
        return item

    relay_start, spawned_start = _supervised(
        monkeypatch, preflight_gate=recovering, redact_diagnostics=True,
    )

    async def rec_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", rec_sleep)
    with caplog.at_level("WARNING", logger="ssh-manager.relay"):
        try:
            await relay_start.start()
            await _settle(lambda: relay_start.is_alive)
        finally:
            await relay_start.stop()
    assert sleeps[:1] == [42.0]
    assert len(spawned_start) == 1
    assert secret not in caplog.text

    async def boom() -> float | None:
        raise RuntimeError(f"unexpected failure for {secret}")

    relay2, spawned2 = _supervised(
        monkeypatch, preflight_gate=boom, redact_diagnostics=True,
    )
    with pytest.raises(ConnectionError) as err2:
        await relay2.establish()
    assert secret not in str(err2.value)
    assert err2.value.__cause__ is None
    assert not spawned2


async def test_repeated_start_on_live_forward_preserves_auth_deadline_and_enforces_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    outcomes: list[float | None] = [104.0, 200.0]

    async def gate() -> float | None:
        return outcomes.pop(0) if outcomes else 200.0

    relay, spawned = _supervised(
        monkeypatch, preflight_gate=gate, monitor_interval=15.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        assert relay.auth_deadline == 104.0
        first = spawned[0]

        # Repeated start while still alive and before deadline must keep the deadline.
        clock[0] = 101.0
        await relay.start()
        assert len(spawned) == 1
        assert relay.auth_deadline == 104.0

        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert first.returncode == -9
        assert relay.auth_deadline == 200.0

        # Repeated start after deadline already passed must tear down and re-preflight.
        second = spawned[1]
        outcomes.append(350.0)
        clock[0] = 250.0
        await relay.start()
        assert second.returncode == -9
        assert len(spawned) == 3
        assert relay.auth_deadline == 350.0
    finally:
        await relay.stop()


async def test_pending_serving_probe_is_cancelled_at_auth_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    probe_started = asyncio.Event()
    probe_cleaned = asyncio.Event()
    outcomes: list[float | None] = [105.0, 200.0]

    async def gate() -> float | None:
        return outcomes.pop(0) if outcomes else 200.0

    async def blocking_probe() -> bool:
        probe_started.set()
        try:
            await asyncio.Event().wait()
            return True
        finally:
            probe_cleaned.set()

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        serving_probe=blocking_probe,
        monitor_interval=2.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        first = spawned[0]
        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert probe_started.is_set()
        await asyncio.wait_for(probe_cleaned.wait(), 2.0)
        assert first.returncode == -9
        assert relay.auth_deadline == 200.0
        # First monitor sleep is monitor_interval=2.0, then probe timer bounds remaining 3.0s.
        assert sleeps[:2] == [pytest.approx(2.0), pytest.approx(3.0)]
    finally:
        await relay.stop()


async def test_failed_teardown_retains_auth_deadline_and_retries_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    terminate_attempts = 0
    outcomes: list[float | None] = [104.0, 200.0]

    async def gate() -> float | None:
        return outcomes.pop(0) if outcomes else 200.0

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        monitor_interval=15.0,
        backoff_base=2.0,
        backoff_max=10.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay
        await asyncio.sleep(0)

    orig_terminate = relay._terminate

    async def flaky_terminate(proc: asyncio.subprocess.Process) -> None:
        nonlocal terminate_attempts
        terminate_attempts += 1
        if terminate_attempts <= 2:
            assert relay.auth_deadline == 104.0
            raise OSError("transient teardown failure")
        await orig_terminate(proc)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)
    monkeypatch.setattr(relay, "_terminate", flaky_terminate)

    try:
        await relay.start()
        assert len(spawned) == 1
        first = spawned[0]
        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert terminate_attempts == 3
        assert first.returncode == -9
        assert relay.auth_deadline == 200.0
        # Initial wake at 4.0s, then exponential backoff 2.0s and 4.0s (never 0.0s spin).
        assert sleeps[:3] == [pytest.approx(4.0), pytest.approx(2.0), pytest.approx(4.0)]
    finally:
        await relay.stop()


async def test_startup_expiry_failed_terminate_retains_deadline_and_tears_down_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    outcomes: list[float | None] = [100.5, 250.0]
    terminate_attempts = 0
    settle_calls = 0

    async def gate() -> float | None:
        return outcomes.pop(0) if outcomes else 250.0

    relay, spawned = _supervised(monkeypatch, preflight_gate=gate)
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def expiring_first_settle(
        self: SupervisedRelayForward, proc: _FakeProc,
    ) -> _SettleResult:
        nonlocal settle_calls
        settle_calls += 1
        if settle_calls == 1:
            clock[0] = 101.0
        return _SettleResult(True, "", False)

    orig_terminate = relay._terminate

    async def flaky_terminate(proc: asyncio.subprocess.Process) -> None:
        nonlocal terminate_attempts
        terminate_attempts += 1
        if terminate_attempts == 1:
            raise OSError("cleanup failed during startup expiry")
        await orig_terminate(proc)

    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", expiring_first_settle)
    monkeypatch.setattr(relay, "_terminate", flaky_terminate)

    try:
        with pytest.raises(OSError, match="cleanup failed"):
            await relay.establish()
        assert len(spawned) == 1
        assert spawned[0].returncode is None
        assert relay.is_alive is True
        assert relay.auth_deadline == 100.5

        # Subsequent establish() / start() must not accept the expired retained child.
        await relay.start()
        assert terminate_attempts == 2
        assert spawned[0].returncode == -9
        assert len(spawned) == 2
        assert relay.is_alive is True
        assert relay.auth_deadline == 250.0
    finally:
        await relay.stop()


async def test_repeated_start_wakes_sleeping_monitor_for_shorter_auth_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    long_sleep_entered = asyncio.Event()
    long_sleep_cancelled = asyncio.Event()
    outcomes: list[Exception | float | None] = [
        RelayPreflightDenied("waiting for login", retry_after=60.0),
        104.0,
        200.0,
    ]

    async def gate() -> float | None:
        item = outcomes.pop(0) if outcomes else 200.0
        if isinstance(item, Exception):
            raise item
        return item

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        monitor_interval=15.0,
        preflight_retry_interval=60.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def custom_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        if delay == 60.0:
            long_sleep_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                long_sleep_cancelled.set()
                raise
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", custom_sleep)

    try:
        await relay.start()
        assert not spawned
        await asyncio.wait_for(long_sleep_entered.wait(), 2.0)

        # Repeated start() succeeds with a 4s deadline while monitor is in its 60s sleep.
        await relay.start()
        assert len(spawned) == 1
        first = spawned[0]
        assert relay.auth_deadline == 104.0

        await asyncio.wait_for(long_sleep_cancelled.wait(), 2.0)
        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert first.returncode == -9
        assert relay.auth_deadline == 200.0
        assert sleeps[:2] == [pytest.approx(60.0), pytest.approx(4.0)]
    finally:
        await relay.stop()


async def test_expired_forward_tears_down_before_stalled_probe_cleanup_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    probe_cleanup_entered = asyncio.Event()
    release_probe_cleanup = asyncio.Event()
    probe_cleanup_done = asyncio.Event()
    outcomes: list[float | None] = [105.0, 200.0]

    async def gate() -> float | None:
        return outcomes.pop(0) if outcomes else 200.0

    async def stalled_cleanup_probe() -> bool:
        try:
            await asyncio.Event().wait()
            return True
        finally:
            probe_cleanup_entered.set()
            await release_probe_cleanup.wait()
            probe_cleanup_done.set()

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=gate,
        serving_probe=stalled_cleanup_probe,
        monitor_interval=2.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        first = spawned[0]

        # Expired forward must already be torn down while probe cleanup is still blocked.
        await _settle(lambda: first.returncode == -9)
        await asyncio.wait_for(probe_cleanup_entered.wait(), 2.0)
        assert not probe_cleanup_done.is_set()
        assert relay._probe_tasks, "pending probe cleanup must remain owned by the relay"

        release_probe_cleanup.set()
        await asyncio.wait_for(probe_cleanup_done.wait(), 2.0)
        await _settle(lambda: not relay._probe_tasks)
    finally:
        release_probe_cleanup.set()
        await relay.stop()


@pytest.mark.parametrize("mode", ["reconnect-gate", "ssh-failure"])
async def test_repeated_start_interrupts_reconnect_backoffs_for_shorter_deadline(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    backoff_entered = asyncio.Event()
    backoff_cancelled = asyncio.Event()
    fail_establish = False
    gate_inconclusive = mode == "reconnect-gate"
    outcomes: list[float | None] = (
        [500.0, 500.0, 104.0, 300.0] if mode == "ssh-failure" else [500.0, 104.0, 300.0]
    )

    async def preflight() -> float | None:
        return outcomes.pop(0) if outcomes else 300.0

    async def reconnect() -> bool:
        if gate_inconclusive:
            raise RuntimeError("gate inconclusive")
        return True

    relay, spawned = _supervised(
        monkeypatch,
        gate=reconnect if mode == "reconnect-gate" else None,
        preflight_gate=preflight,
        monitor_interval=1.0,
        backoff_base=30.0,
        backoff_max=30.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def custom_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        if delay == 30.0:
            backoff_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                backoff_cancelled.set()
                raise
        clock[0] += delay
        await asyncio.sleep(0)

    orig_wait_settled = SupervisedRelayForward._wait_settled

    async def flaky_settle(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        if fail_establish:
            proc.returncode = 255
            raise ConnectionError("ssh transport failed")
        return await orig_wait_settled(self, cast(asyncio.subprocess.Process, proc))

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", custom_sleep)
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", flaky_settle)

    try:
        await relay.start()
        assert len(spawned) == 1
        fail_establish = mode == "ssh-failure"
        spawned[0].returncode = 255
        await asyncio.wait_for(backoff_entered.wait(), 2.0)

        # Clear transient failure and replace via repeated start() with a 4s deadline.
        fail_establish = False
        gate_inconclusive = False
        await relay.start()
        replacement = spawned[-1]
        assert relay.auth_deadline == 104.0

        await asyncio.wait_for(backoff_cancelled.wait(), 2.0)
        await _settle(lambda: replacement.returncode == -9 and relay.is_alive)
        assert relay.auth_deadline == 300.0
    finally:
        await relay.stop()


@pytest.mark.parametrize(
    ("initial_deadline", "replacement_deadline"),
    [
        (110.0, 103.0),  # earlier replacement deadline must not outlive 103.0
        (105.0, 130.0),  # later replacement deadline must not be killed at 105.0
    ],
)
async def test_forward_replacement_during_blocked_probe_rearms_deadline(
    monkeypatch: pytest.MonkeyPatch,
    initial_deadline: float,
    replacement_deadline: float,
) -> None:
    clock = [100.0]
    probe_calls = 0
    replaced = asyncio.Event()
    first_probe_entered = asyncio.Event()
    first_probe_cancelled = asyncio.Event()
    outcomes: list[float | None] = [initial_deadline, replacement_deadline, 400.0]

    async def preflight() -> float | None:
        return outcomes.pop(0) if outcomes else 400.0

    async def blocking_probe() -> bool:
        nonlocal probe_calls
        probe_calls += 1
        current_call = probe_calls
        if current_call == 1:
            first_probe_entered.set()
            try:
                await asyncio.Event().wait()
                return True
            except asyncio.CancelledError:
                first_probe_cancelled.set()
                raise
        return True

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=preflight,
        serving_probe=blocking_probe,
        monitor_interval=1.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def custom_sleep(self: SupervisedRelayForward, delay: float) -> None:
        if first_probe_entered.is_set() and not replaced.is_set():
            # Hold the old probe's expiry timer until replacement runs.
            await asyncio.Event().wait()
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", custom_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        first = spawned[0]
        await asyncio.wait_for(first_probe_entered.wait(), 2.0)

        # Simulate first forward expiring/dying and repeated start() replacing it.
        first.returncode = 255
        replaced.set()
        await relay.start()
        assert len(spawned) == 2
        second = spawned[1]
        assert relay.auth_deadline == replacement_deadline

        await asyncio.wait_for(first_probe_cancelled.wait(), 2.0)
        if replacement_deadline > initial_deadline:
            # Advancing past the old 105.0 deadline must NOT kill the 130.0 successor.
            await _settle(lambda: clock[0] > initial_deadline)
            assert second.returncode is None
        await _settle(lambda: second.returncode == -9 and relay.is_alive)
        assert clock[0] >= replacement_deadline
        assert relay.auth_deadline == 400.0
    finally:
        await relay.stop()


async def test_concurrent_establish_and_teardown_serialize_without_untracked_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    preflight_entered = asyncio.Event()
    release_preflight = asyncio.Event()
    terminate_entered = asyncio.Event()
    release_terminate = asyncio.Event()
    preflight_calls = 0

    async def blocking_preflight() -> float | None:
        nonlocal preflight_calls
        preflight_calls += 1
        if preflight_calls == 1:
            preflight_entered.set()
            await release_preflight.wait()
            return 105.0
        return 250.0

    relay, spawned = _supervised(monkeypatch, preflight_gate=blocking_preflight)
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    orig_terminate = relay._terminate
    pause_terminate = False

    async def gated_terminate(proc: asyncio.subprocess.Process) -> None:
        if pause_terminate:
            terminate_entered.set()
            await release_terminate.wait()
        await orig_terminate(proc)

    monkeypatch.setattr(relay, "_terminate", gated_terminate)

    try:
        # 1. Overlapping establish() / start() calls suspended in preflight must
        # serialize so only one child is spawned and tracked.
        first_task = asyncio.create_task(relay.establish())
        await asyncio.wait_for(preflight_entered.wait(), 2.0)
        second_task = asyncio.create_task(relay.establish())
        await asyncio.sleep(0)
        release_preflight.set()
        await asyncio.gather(first_task, second_task)
        assert len(spawned) == 1
        assert preflight_calls == 1
        first = spawned[0]
        assert relay.process_pid == first.pid

        # 2. A suspended expiry teardown must finish before a concurrent establish()
        # installs its successor, so the teardown cannot clobber the new child.
        clock[0] = 110.0
        pause_terminate = True
        teardown_task = asyncio.create_task(relay._cancel_process())
        await asyncio.wait_for(terminate_entered.wait(), 2.0)
        replacement_task = asyncio.create_task(relay.establish())
        await asyncio.sleep(0)
        assert len(spawned) == 1, "successor must not spawn while teardown is still in flight"
        pause_terminate = False
        release_terminate.set()
        await asyncio.gather(teardown_task, replacement_task)
        assert first.returncode == -9
        assert len(spawned) == 2
        assert relay.process_pid == spawned[1].pid
        assert relay.is_alive is True
        assert relay.auth_deadline == 250.0
    finally:
        release_preflight.set()
        release_terminate.set()
        await relay.stop()


async def test_direct_establish_after_denied_start_wakes_sleeping_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    long_sleep_entered = asyncio.Event()
    long_sleep_cancelled = asyncio.Event()
    outcomes: list[Exception | float | None] = [
        RelayPreflightDenied("denied", retry_after=60.0),
        104.0,
        200.0,
    ]

    async def preflight() -> float | None:
        item = outcomes.pop(0) if outcomes else 200.0
        if isinstance(item, Exception):
            raise item
        return item

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=preflight,
        monitor_interval=15.0,
        preflight_retry_interval=60.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def custom_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        if delay == 60.0:
            long_sleep_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                long_sleep_cancelled.set()
                raise
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", custom_sleep)

    try:
        await relay.start()
        assert not spawned
        await asyncio.wait_for(long_sleep_entered.wait(), 2.0)

        # Direct establish() (not start()) must wake the sleeping monitor.
        await relay.establish()
        assert len(spawned) == 1
        first = spawned[0]
        assert relay.auth_deadline == 104.0

        await asyncio.wait_for(long_sleep_cancelled.wait(), 2.0)
        await _settle(lambda: len(spawned) == 2 and relay.is_alive)
        assert first.returncode == -9
        assert relay.auth_deadline == 200.0
        assert sleeps[:2] == [pytest.approx(60.0), pytest.approx(4.0)]
    finally:
        await relay.stop()


async def test_paused_reconnect_gate_false_does_not_retire_concurrent_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    gate_entered = asyncio.Event()
    release_gate = asyncio.Event()
    gate_calls = 0
    outcomes: list[float | None] = [500.0, 104.0, 300.0]

    async def preflight() -> float | None:
        return outcomes.pop(0) if outcomes else 300.0

    async def reconnect() -> bool:
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 1:
            gate_entered.set()
            await release_gate.wait()
            return False
        return True

    relay, spawned = _supervised(
        monkeypatch,
        gate=reconnect,
        preflight_gate=preflight,
        monitor_interval=1.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        clock[0] += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)

    try:
        await relay.start()
        assert len(spawned) == 1
        spawned[0].returncode = 255
        await asyncio.wait_for(gate_entered.wait(), 2.0)

        # Concurrent start() installs a live successor while reconnect_gate is paused.
        await relay.start()
        assert len(spawned) == 2
        successor = spawned[1]
        assert relay.auth_deadline == 104.0

        # Even while the old reconnect_gate stays blocked, the monitor must wake
        # and enforce the successor's 104.0 expiry before release_gate is set.
        await _settle(lambda: successor.returncode == -9 and relay.is_alive)
        assert not release_gate.is_set()
        assert relay.retired is False
        assert relay.auth_deadline == 300.0
        release_gate.set()
    finally:
        release_gate.set()
        await relay.stop()


async def test_stale_monitor_restart_does_not_cancel_successor_from_concurrent_establish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    preflight_entered = asyncio.Event()
    release_preflight = asyncio.Event()
    preflight_calls = 0

    async def preflight() -> float | None:
        nonlocal preflight_calls
        preflight_calls += 1
        if preflight_calls == 1:
            return 500.0
        if preflight_calls == 2:
            preflight_entered.set()
            await release_preflight.wait()
            return 250.0
        raise RelayPreflightDenied("later retry denied")

    relay, spawned = _supervised(
        monkeypatch, preflight_gate=preflight, monitor_interval=1.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    try:
        await relay.establish()
        assert len(spawned) == 1
        first = spawned[0]
        first.returncode = 255
        observed_generation = relay._generation
        observed_proc = relay._proc

        # Foreground establish() acquires the lifecycle lock and pauses in preflight.
        fg_task = asyncio.create_task(relay.establish())
        await asyncio.wait_for(preflight_entered.wait(), 2.0)

        # Monitor queues _restart_with_backoff() for the exited first child.
        relay._pending_restart_target = (observed_generation, observed_proc)
        monitor_restart = asyncio.create_task(
            relay._restart_with_backoff("process exited"),
        )
        await asyncio.sleep(0)
        release_preflight.set()
        await fg_task
        assert await monitor_restart is True

        assert len(spawned) == 2
        assert spawned[1].returncode is None
        assert relay.is_alive is True
        assert relay.auth_deadline == 250.0
        assert preflight_calls == 2
    finally:
        release_preflight.set()
        await relay.stop()


async def test_stop_nowait_during_paused_preflight_aborts_without_spawning_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preflight_entered = asyncio.Event()
    release_preflight = asyncio.Event()

    async def paused_preflight() -> float | None:
        preflight_entered.set()
        await release_preflight.wait()
        return 500.0

    relay, spawned = _supervised(monkeypatch, preflight_gate=paused_preflight)
    monkeypatch.setattr(relay, "_now", lambda: 100.0)

    start_task = asyncio.create_task(relay.start())
    try:
        await asyncio.wait_for(preflight_entered.wait(), 2.0)
        relay.stop_nowait()
        release_preflight.set()
        await start_task
        assert not spawned, "stop_nowait() during preflight must prevent ssh spawn"
        assert relay.is_alive is False
        assert relay._monitor_task is None
    finally:
        release_preflight.set()
        await relay.stop()


async def test_stop_during_paused_preflight_completes_without_releasing_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preflight_entered = asyncio.Event()
    never_released = asyncio.Event()

    async def paused_preflight() -> float | None:
        preflight_entered.set()
        await never_released.wait()
        return 500.0

    relay, spawned = _supervised(monkeypatch, preflight_gate=paused_preflight)
    monkeypatch.setattr(relay, "_now", lambda: 100.0)

    start_task = asyncio.create_task(relay.start())
    try:
        await asyncio.wait_for(preflight_entered.wait(), 2.0)
        # stop() must cancel the pending preflight and return without releasing the gate.
        await asyncio.wait_for(relay.stop(), 2.0)
        await asyncio.wait_for(start_task, 2.0)
        assert not spawned
        assert relay.is_alive is False
        assert relay._monitor_task is None
    finally:
        never_released.set()
        await relay.stop()


async def test_redacted_preflight_gate_cancellation_cleanup_failure_withholds_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "private-token-cleanup-secret.internal"
    gate_entered = asyncio.Event()
    never_released = asyncio.Event()

    async def failing_cleanup_gate() -> float | None:
        gate_entered.set()
        try:
            await never_released.wait()
            return 500.0
        finally:
            raise RuntimeError(f"cleanup leaked {secret}")

    relay, spawned = _supervised(
        monkeypatch, preflight_gate=failing_cleanup_gate, redact_diagnostics=True,
    )
    monkeypatch.setattr(relay, "_now", lambda: 100.0)

    with caplog.at_level("WARNING", logger="ssh-manager.relay"):
        start_task = asyncio.create_task(relay.start())
        await asyncio.wait_for(gate_entered.wait(), 2.0)
        retained = list(relay._probe_tasks)
        assert retained, "pending gate task must be retained"
        relay.stop_nowait()
        await asyncio.wait_for(start_task, 2.0)
        await asyncio.wait_for(asyncio.wait(retained), 2.0)

    assert not spawned
    assert not retained[0].cancelled()
    stored = retained[0].exception()
    assert stored is not None
    assert secret not in str(stored)
    assert secret not in repr(stored)
    assert stored.__cause__ is None
    assert secret not in caplog.text


async def test_finite_reverse_forward_monitor_restarts_after_child_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssh_manager.reverse_candidates as rev_mod
    from ssh_manager.reverse_candidates import (
        FiniteReverseForward,
        ReverseAttempt,
        ReverseEndpoint,
        ReverseEvidence,
    )

    spawned: list[_KillableProc] = []

    async def fake_spawn(*_args: Any, **kwargs: Any) -> _KillableProc:
        proc = _KillableProc(2000 + len(spawned))
        proc.args = _args
        proc.env = kwargs.get("env")
        spawned.append(proc)
        return proc

    async def fake_wait_settled(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        return _SettleResult(True, "", False)

    async def fake_kill(self: SupervisedRelayForward, proc: _FakeProc) -> None:
        proc.returncode = -9

    async def fast_sleep(self: SupervisedRelayForward, _delay: float) -> None:
        await asyncio.sleep(0)

    async def fake_observer(attempt: ReverseAttempt) -> ReverseEvidence:
        return ReverseEvidence(attempt.attempt_id, "ready", "readiness")

    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(rev_mod, "create_ssh_subprocess", fake_spawn)
    monkeypatch.setattr(relay_mod, "process_identity", lambda pid: f"id-{pid}")
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", fake_wait_settled)
    monkeypatch.setattr(SupervisedRelayForward, "_kill", fake_kill)
    monkeypatch.setattr(SupervisedRelayForward, "_sleep", fast_sleep)

    forward = FiniteReverseForward(
        SSHConfig(host_alias="box"),
        (ReverseEndpoint("127.0.0.1", 41001), ReverseEndpoint("127.0.0.1", 41002)),
        request_id="req-monitor-restart",
        observe=fake_observer,
        monitor_interval=0.01,
    )
    try:
        await forward.start()
        assert len(spawned) == 1
        spawned[0].returncode = 255
        await _settle(lambda: len(spawned) == 2 and forward.is_alive)
        assert forward.is_alive is True
    finally:
        await forward.stop()


async def test_stop_during_spawn_retains_child_on_failed_teardown_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn_entered = asyncio.Event()
    release_spawn = asyncio.Event()
    spawned: list[_KillableProc] = []
    terminate_attempts = 0

    async def slow_spawn(*_args: Any, **kwargs: Any) -> _KillableProc:
        spawn_entered.set()
        await release_spawn.wait()
        proc = _KillableProc(3000 + len(spawned))
        proc.args = _args
        proc.env = kwargs.get("env")
        spawned.append(proc)
        return proc

    relay, _ = _supervised(monkeypatch)
    monkeypatch.setattr(relay_mod, "create_ssh_subprocess", slow_spawn)
    orig_terminate = relay._terminate

    async def flaky_terminate(proc: asyncio.subprocess.Process) -> None:
        nonlocal terminate_attempts
        terminate_attempts += 1
        if terminate_attempts == 1:
            raise OSError("first teardown failed")
        await orig_terminate(proc)

    monkeypatch.setattr(relay, "_terminate", flaky_terminate)

    start_task = asyncio.create_task(relay.start())
    await asyncio.wait_for(spawn_entered.wait(), 2.0)
    relay.stop_nowait()
    release_spawn.set()
    with pytest.raises(OSError, match="first teardown failed"):
        await start_task

    assert len(spawned) == 1
    assert spawned[0].returncode is None
    assert relay.process_pid == spawned[0].pid

    # Subsequent stop() must find the retained child and terminate it cleanly.
    await relay.stop()
    assert terminate_attempts == 2
    assert spawned[0].returncode == -9
    assert relay.is_alive is False


async def test_failed_teardown_of_not_ready_child_is_retried_not_treated_as_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settle_calls = 0
    terminate_attempts = 0

    relay, spawned = _supervised(monkeypatch, monitor_interval=0.01)

    async def flaky_settle(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        nonlocal settle_calls
        settle_calls += 1
        if settle_calls == 2:
            return _SettleResult(False, "remote port forwarding failed", True)
        return _SettleResult(True, "", False)

    orig_terminate = relay._terminate

    async def flaky_terminate(proc: asyncio.subprocess.Process) -> None:
        nonlocal terminate_attempts
        terminate_attempts += 1
        if terminate_attempts == 2:
            # Fail teardown of the not-ready child so it remains alive.
            raise OSError("not-ready teardown failed")
        await orig_terminate(proc)

    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", flaky_settle)
    monkeypatch.setattr(relay, "_terminate", flaky_terminate)

    try:
        await relay.start()
        assert len(spawned) == 1
        spawned[0].returncode = 255

        # Monitor must retry cleaning up the not-ready child and establish a 3rd ready child.
        await _settle(lambda: len(spawned) == 3 and relay.is_alive)
        assert spawned[1].returncode == -9
        assert spawned[2].returncode is None
        assert relay.process_pid == spawned[2].pid
    finally:
        await relay.stop()


def test_compute_monitor_delay_saturates_large_failure_counts_without_overflow() -> None:
    from ssh_manager.relay_preflight import bounded_backoff, compute_monitor_delay

    assert bounded_backoff(1.0, 30.0, 1025) == 30.0
    assert bounded_backoff(1.0, 30.0, 100_000) == 30.0
    assert compute_monitor_delay(
        is_alive=True,
        auth_deadline=100.0,
        now=lambda: 150.0,
        monitor_interval=15.0,
        backoff_base=1.0,
        backoff_max=30.0,
        teardown_failures=2000,
    ) == 30.0


async def test_queued_start_aborts_after_intervening_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate_entered = asyncio.Event()
    never_released = asyncio.Event()

    async def paused_preflight() -> float | None:
        gate_entered.set()
        await never_released.wait()
        return 500.0

    relay, spawned = _supervised(monkeypatch, preflight_gate=paused_preflight)
    monkeypatch.setattr(relay, "_now", lambda: 100.0)

    first_start = asyncio.create_task(relay.start())
    await asyncio.wait_for(gate_entered.wait(), 2.0)
    queued_start = asyncio.create_task(relay.start())
    await asyncio.sleep(0)

    await asyncio.wait_for(relay.stop(), 2.0)
    await asyncio.wait_for(asyncio.gather(first_start, queued_start), 2.0)
    assert not spawned
    assert relay.is_alive is False
    assert relay._monitor_task is None
    assert relay._stopped is True


async def test_failed_teardown_ssh_backoff_is_bounded_by_remaining_auth_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [100.0]
    sleeps: list[float] = []
    settle_calls = 0
    terminate_attempts = 0
    outcomes: list[float | None] = [500.0, 104.0, 300.0]

    async def preflight() -> float | None:
        return outcomes.pop(0) if outcomes else 300.0

    relay, spawned = _supervised(
        monkeypatch,
        preflight_gate=preflight,
        monitor_interval=1.0,
        backoff_base=30.0,
        backoff_max=30.0,
    )
    monkeypatch.setattr(relay, "_now", lambda: clock[0])

    async def advancing_sleep(self: SupervisedRelayForward, delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay
        await asyncio.sleep(0)

    async def flaky_settle(self: SupervisedRelayForward, proc: _FakeProc) -> _SettleResult:
        nonlocal settle_calls
        settle_calls += 1
        if settle_calls == 2:
            return _SettleResult(False, "remote port forwarding failed", True)
        return _SettleResult(True, "", False)

    orig_terminate = relay._terminate

    async def flaky_terminate(proc: asyncio.subprocess.Process) -> None:
        nonlocal terminate_attempts
        terminate_attempts += 1
        if terminate_attempts == 2:
            raise OSError("not-ready teardown failed")
        await orig_terminate(proc)

    monkeypatch.setattr(SupervisedRelayForward, "_sleep", advancing_sleep)
    monkeypatch.setattr(SupervisedRelayForward, "_wait_settled", flaky_settle)
    monkeypatch.setattr(relay, "_terminate", flaky_terminate)

    try:
        await relay.start()
        assert len(spawned) == 1
        spawned[0].returncode = 255
        await _settle(lambda: len(spawned) == 3 and relay.is_alive)
        # Backoff (30s) must be capped to remaining auth lifetime (3.0s at t=101 -> 104).
        assert any(delay == pytest.approx(3.0) for delay in sleeps), sleeps
        assert 30.0 not in sleeps
        assert spawned[1].returncode == -9
    finally:
        await relay.stop()


async def test_redacted_preflight_failure_inside_except_handler_never_chains_caller_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller_secret = "caller-sensitive-context-sk-987654"
    driver_secret = "driver-sensitive-token-sk-123456"

    async def failing_gate() -> float | None:
        raise RuntimeError(f"driver boom {driver_secret}")

    relay, spawned = _supervised(
        monkeypatch, preflight_gate=failing_gate, redact_diagnostics=True,
    )
    retained: list[asyncio.Task[Any]] = []
    orig_retain = relay._retain_probe_task

    def spy_retain(task: asyncio.Task[Any]) -> None:
        retained.append(task)
        orig_retain(task)

    monkeypatch.setattr(relay, "_retain_probe_task", spy_retain)

    try:
        raise ValueError(f"outer {caller_secret}")
    except ValueError:
        with pytest.raises(ConnectionError) as err:
            await relay.establish()

    assert not spawned
    assert caller_secret not in str(err.value)
    assert driver_secret not in str(err.value)
    assert err.value.__context__ is None
    assert err.value.__cause__ is None
    assert retained
    stored = retained[0].exception()
    assert stored is not None
    assert stored.__context__ is None
    assert stored.__cause__ is None
    assert caller_secret not in repr(stored)
    assert driver_secret not in repr(stored)
