"""Tests for the supervised credential-relay reverse-forward channel."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ssh_manager import SSHConfig, SupervisedRelayForward


@pytest.fixture(autouse=True)
def _plain_subprocess_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """These relay-channel tests fake asyncio subprocesses directly."""
    monkeypatch.setattr("agent_procutil._is_windows", lambda: False)


class _FakeStderr:
    def __init__(self, data: bytes = b"") -> None:
        self._chunks = [data] if data else []

    async def read(self, _limit: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _FakeProcess:
    def __init__(self, *, returncode: int | None = None, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stderr = _FakeStderr(stderr)
        self.stdout = SimpleNamespace()
        self.killed = False
        self.communicated = False
        self._waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        if returncode is not None:
            self._waiter.set_result(returncode)

    async def wait(self) -> int:
        return await self._waiter

    async def communicate(self) -> tuple[bytes, bytes]:
        self.communicated = True
        await self.wait()
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.set_exit(-9)

    def set_exit(self, returncode: int = 255) -> None:
        self.returncode = returncode
        if not self._waiter.done():
            self._waiter.set_result(returncode)


def _as_process(proc: _FakeProcess) -> asyncio.subprocess.Process:
    return cast("asyncio.subprocess.Process", proc)


def _ssh_options(argv: list[str]) -> list[str]:
    """Every ``-o`` value in ``argv``, each taken from its own ``-o`` pair.

    A trailing ``-o`` with no value is a malformed command line, reported as
    an assertion failure rather than escaping as ``StopIteration``.
    """
    options: list[str] = []
    args = iter(argv)
    for arg in args:
        if arg == "-o":
            value = next(args, None)
            if value is None:
                raise AssertionError(f"dangling -o at the end of ssh argv: {argv!r}")
            options.append(value)
    return options


def _config() -> SSHConfig:
    return SSHConfig(
        host_alias="cs-one",
        user="codespace",
        port=2222,
        identity_file="id_ed25519",
        config_file="ssh_config",
        extra_options={
            "ControlMaster": "auto",
            "ControlPath": "cm-%r@%h:%p",
            "ControlPersist": "yes",
            "UserKnownHostsFile": "known_hosts",
        },
    )


async def _wait_for(predicate: Any, *, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")


@pytest.mark.asyncio
async def test_argv_shape_reverse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    proc = _FakeProcess()

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return proc

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(_config(), 51234, ready_timeout=0.01)

    await relay.establish()
    await relay.stop()

    argv = list(calls[0][0])
    assert "-N" in argv
    assert "-R" in argv
    assert "51234:127.0.0.1:51234" in argv
    assert "-L" not in argv
    options = _ssh_options(argv)
    # The channel carries only the relay, so a failed remote bind ends ssh and
    # the monitor re-establishes it (a quiet CodeSpace hides the warning).
    assert "ExitOnForwardFailure=yes" in options
    assert "ServerAliveInterval=30" in options
    assert "UserKnownHostsFile=known_hosts" in options
    # Never multiplexed: exactly the forced control options, in order, and
    # none of the config's ControlMaster/ControlPath/ControlPersist values.
    control = [option for option in options if option.lower().startswith("control")]
    assert control == ["ControlMaster=no", "ControlPath=none", "ControlPersist=no"]
    assert calls[0][1]["stdout"] is asyncio.subprocess.DEVNULL
    assert proc.communicated is True


def test_ssh_options_reports_a_dangling_option_as_an_assertion() -> None:
    assert _ssh_options(["ssh", "-o", "A=1", "-N", "-o", "B=2"]) == ["A=1", "B=2"]
    with pytest.raises(AssertionError, match="dangling -o"):
        _ssh_options(["ssh", "-o", "A=1", "-o"])


@pytest.mark.asyncio
async def test_stop_closes_transport_for_already_exited_process() -> None:
    proc = _FakeProcess(returncode=0)

    await SupervisedRelayForward._kill(_as_process(proc))

    assert proc.killed is False
    assert proc.communicated is True


@pytest.mark.asyncio
async def test_self_heals_when_process_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = [_FakeProcess(), _FakeProcess()]
    calls: list[tuple[str, ...]] = []

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs[len(calls) - 1]

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, monitor_interval=0.01, ready_timeout=0.01,
    )

    await relay.start()
    procs[0].set_exit()
    await _wait_for(lambda: len(calls) == 2)
    await asyncio.sleep(0.05)
    await relay.stop()

    assert procs[0].killed is False
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_backoff_grows_caps_and_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = SupervisedRelayForward(
        _config(), 51234, backoff_base=0.5, backoff_max=1.0,
    )
    outcomes = [
        ConnectionError("one"),
        ConnectionError("two"),
        ConnectionError("three"),
        None,
        ConnectionError("after reset"),
        None,
    ]
    sleeps: list[float] = []

    async def establish() -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        relay._proc = _as_process(_FakeProcess())

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(relay, "establish", establish)
    monkeypatch.setattr(relay, "_sleep", sleep)

    await relay._restart_with_backoff("test")
    await relay._restart_with_backoff("test")

    assert sleeps == [0.5, 1.0, 1.0, 0.5]


@pytest.mark.asyncio
async def test_serving_probe_false_reestablishes(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = [_FakeProcess(), _FakeProcess()]
    calls: list[tuple[str, ...]] = []
    probe_results = [False, True, True]

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs[len(calls) - 1]

    async def probe() -> bool:
        return probe_results.pop(0) if probe_results else True

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(),
        51234,
        monitor_interval=0.01,
        ready_timeout=0.01,
        serving_probe=probe,
    )

    await relay.start()
    await _wait_for(lambda: len(calls) == 2)
    await asyncio.sleep(0.05)
    await relay.stop()

    assert procs[0].killed is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_serving_probe_true_does_not_reestablish(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    probe_calls = 0

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return _FakeProcess()

    async def probe() -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return True

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(),
        51234,
        monitor_interval=0.01,
        ready_timeout=0.01,
        serving_probe=probe,
    )

    await relay.start()
    await asyncio.sleep(0.05)
    await relay.stop()

    assert len(calls) == 1
    assert probe_calls > 0


@pytest.mark.asyncio
async def test_stop_cancels_monitor_and_process_idempotently(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProcess()

    async def fake_create(*_args: Any, **_kwargs: Any) -> Any:
        return proc

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, monitor_interval=0.01, ready_timeout=0.01,
    )

    await relay.start()
    await relay.stop()
    await relay.stop()

    assert proc.killed is True
    assert relay.is_alive is False
    assert relay._monitor_task is None


@pytest.mark.asyncio
async def test_establish_failure_raises_with_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProcess(returncode=255, stderr=b"remote bind denied")

    async def fake_create(*_args: Any, **_kwargs: Any) -> Any:
        return proc

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(_config(), 51234, ready_timeout=0.01)
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(relay, "_sleep", sleep)

    with pytest.raises(ConnectionError, match="remote bind denied"):
        await relay.establish()
    # An early exit is retried (it is almost always the bind), within the bound.
    assert len(sleeps) == 3


@pytest.mark.asyncio
async def test_a_quiet_early_exit_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    # Under LogLevel=quiet, ExitOnForwardFailure can end ssh with no marker at all.
    procs = [_FakeProcess(returncode=255), _FakeProcess()]
    calls: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs[len(calls) - 1]

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(_config(), 51234, ready_timeout=0.01, backoff_base=0.1)
    monkeypatch.setattr(relay, "_sleep", sleep)

    await relay.establish()
    await relay.stop()

    assert len(calls) == 2 and sleeps == [2.0]


@pytest.mark.asyncio
async def test_establish_retries_remote_forward_failure_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = b"Warning: remote port forwarding failed for listen port 51234\n"
    procs = [_FakeProcess(stderr=warning), _FakeProcess()]
    calls: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs[len(calls) - 1]

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, ready_timeout=0.01, backoff_base=0.1,
    )
    monkeypatch.setattr(relay, "_sleep", sleep)

    await relay.establish()
    await relay.stop()

    assert len(calls) == 2
    assert procs[0].killed is True
    assert procs[1].killed is True
    assert sleeps == [2.0]


@pytest.mark.asyncio
async def test_establish_raises_after_bounded_remote_forward_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = b"remote port forwarding failed for listen port 51234\r\n"
    procs = [_FakeProcess(stderr=warning) for _ in range(4)]
    calls: list[tuple[str, ...]] = []
    sleeps: list[float] = []

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return procs[len(calls) - 1]

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, ready_timeout=0.01, backoff_base=0.1,
    )
    monkeypatch.setattr(relay, "_sleep", sleep)

    with pytest.raises(ConnectionError, match="remote port forwarding failed"):
        await relay.establish()

    assert len(calls) == 4
    assert all(proc.killed for proc in procs)
    assert sleeps == [2.0, 2.0, 2.0]


@pytest.mark.asyncio
async def test_live_process_with_remote_forward_failure_is_not_ready(
) -> None:
    proc = _FakeProcess(stderr=b"Remote port forwarding failed for listen port 51234\n")
    relay = SupervisedRelayForward(_config(), 51234, ready_timeout=0.01)

    settled = await relay._wait_settled(_as_process(proc))

    assert settled.ready is False
    assert settled.remote_forward_failed is True
    assert "Remote port forwarding failed" in settled.stderr
    assert proc.returncode is None


@pytest.mark.asyncio
async def test_read_stderr_available_swallows_asyncio_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A timed-out stderr poll must be swallowed, not raised (dotfiles #1549).

    On Python <=3.10 ``asyncio.wait_for`` raises ``asyncio.TimeoutError`` -- a
    ``concurrent.futures.TimeoutError``, NOT the builtin ``TimeoutError`` -- so
    the handler must name it explicitly. A bare ``except (TimeoutError, OSError)``
    let a routine "no stderr yet" poll escape and degraded relay establish to
    auth-light on 3.10 venues (the mesh runs 3.11 so it hid there).
    """
    async def _raise_asyncio_timeout(coro: Any = None, *_args: Any, **_kwargs: Any) -> None:
        if coro is not None and hasattr(coro, "close"):
            coro.close()  # avoid 'coroutine never awaited' warning
        raise asyncio.TimeoutError

    monkeypatch.setattr(
        "ssh_manager.relay_channel.asyncio.wait_for", _raise_asyncio_timeout
    )
    proc = _FakeProcess()

    out = await SupervisedRelayForward._read_stderr_available(_as_process(proc), timeout=0.01)

    assert out == ""


@pytest.mark.asyncio
async def test_wait_settled_ready_when_stderr_poll_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_wait_settled`` must settle ready when every stderr poll times out.

    Regression for dotfiles #1549: an uncaught ``asyncio.TimeoutError`` from the
    stderr poll used to escape ``establish`` and fail the reverse-forward.
    """
    async def _raise_asyncio_timeout(coro: Any = None, *_args: Any, **_kwargs: Any) -> None:
        if coro is not None and hasattr(coro, "close"):
            coro.close()  # avoid 'coroutine never awaited' warning
        raise asyncio.TimeoutError

    monkeypatch.setattr(
        "ssh_manager.relay_channel.asyncio.wait_for", _raise_asyncio_timeout
    )
    proc = _FakeProcess()
    relay = SupervisedRelayForward(_config(), 51234, ready_timeout=0.01)

    settled = await relay._wait_settled(_as_process(proc))

    assert settled.ready is True
    assert settled.remote_forward_failed is False


@pytest.mark.asyncio
async def test_asymmetric_host_port_from_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host_port_resolver re-targets the -R host side while the CodeSpace
    listen port stays stable (dotfiles #855)."""
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    proc = _FakeProcess()

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return proc

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, ready_timeout=0.01, host_port_resolver=lambda: 60437,
    )

    await relay.establish()
    await relay.stop()

    argv = list(calls[0][0])
    assert "51234:127.0.0.1:60437" in argv
    assert "51234:127.0.0.1:51234" not in argv


@pytest.mark.asyncio
async def test_resolver_falsy_falls_back_to_listen_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolver that yields 0/None (relay not up yet) falls back to the
    symmetric listen port -- unchanged legacy behavior."""
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    proc = _FakeProcess()

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return proc

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, ready_timeout=0.01, host_port_resolver=lambda: 0,
    )

    await relay.establish()
    await relay.stop()

    assert "51234:127.0.0.1:51234" in list(calls[0][0])


@pytest.mark.asyncio
async def test_reestablishes_on_host_port_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the resolved host relay port changes (a daemon restart rebinds the
    relay), the monitor's restart path re-establishes the -R against the new
    host port while keeping the listen port stable (dotfiles #855)."""
    calls: list[tuple[str, ...]] = []
    live_port = {"v": 51234}

    async def fake_create(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args)
        return _FakeProcess()

    monkeypatch.setattr(
        "ssh_manager.relay_channel.create_ssh_subprocess",
        fake_create,
    )
    relay = SupervisedRelayForward(
        _config(), 51234, ready_timeout=0.01,
        host_port_resolver=lambda: live_port["v"],
    )

    # First establish: host == listen == 51234.
    await relay.establish()
    assert "51234:127.0.0.1:51234" in " ".join(calls[0])
    assert relay._established_host_port == 51234
    # No restart while the resolved host port is unchanged.
    assert await relay._restart_reason() is None

    # The daemon restarts and the host credential relay rebinds a new port.
    live_port["v"] = 60437
    reason = await relay._restart_reason()
    assert reason is not None and "host relay port changed" in reason

    # Re-establish targets the new host port; the listen port stays stable.
    await relay._restart_with_backoff(reason)
    assert "51234:127.0.0.1:60437" in " ".join(calls[-1])
    assert relay._established_host_port == 60437
    # Converged: no further restart is requested.
    assert await relay._restart_reason() is None

    await relay.stop()
