"""``redact_diagnostics`` reaches the launch, the Windows proxy broker and its watchers.

A forward or relay that opts in must stay value-free through
``create_ssh_subprocess`` too: a profile, route, spawn or broker failure, the
broker's per-connection proxy stderr and exceptions (nested ProxyJump hops
included) and the process watchers never put proxy output, the profile,
destination or a traceback into a log record or a raised error. The default
policy keeps every existing diagnostic unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import traceback
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from ssh_manager import proxy, proxy_jump
from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward import LocalForward
from ssh_manager.process import run_process_cleanup
from ssh_manager.proxy import RedactedSSHLaunchError
from ssh_manager.relay_channel import SupervisedRelayForward

SECRET = "sk-SECRETproxy0123456789"
HOST = "secret-proxy-host.example"


def _config(*, proxy_command: str | None = None) -> SSHConfig:
    return SSHConfig(host_alias=HOST, user=f"user-{SECRET}", proxy_command=proxy_command)


def _rendered(caplog: pytest.LogCaptureFixture) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    return "\n".join(parts)


def _exception_text(exc: BaseException) -> str:
    return "\n".join([
        str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__),
        "".join(traceback.format_exception(exc)),
    ])


def _assert_value_free(text: str) -> None:
    assert SECRET not in text
    assert HOST not in text


@pytest.fixture(autouse=True)
def isolate_native_profile_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        proxy_jump, "SSHProfileSource",
        lambda host, **_kwargs: SimpleNamespace(get_ssh_config=lambda: SSHConfig(host)),
    )


class _Broker:
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.closed = False

    async def start(self) -> int:
        raise self._error

    async def close(self) -> None:
        self.closed = True


def _patch_launch_failure(
    monkeypatch: pytest.MonkeyPatch, stage: str, brokers: list[dict[str, Any]],
) -> type[BaseException]:
    """Make the Windows launch fail at ``stage`` with a secret-bearing error."""
    errors: dict[str, BaseException] = {
        "profile": RuntimeError(f"ssh -G {HOST} failed: {SECRET}"),
        "route": ValueError(f"Unsupported SSH proxy token in {SECRET}"),
        "spawn": OSError(2, f"cannot start {SECRET}", HOST),
        "broker": OSError(98, f"proxy listener for {HOST} failed: {SECRET}"),
    }
    error = errors[stage]

    async def prepare(
        args: Any, config: SSHConfig, *_rest: Any, **_kwargs: Any,
    ) -> tuple[list[str], SSHConfig]:
        if stage == "profile":
            raise error
        return list(args), config

    async def route(*_args: Any, **_kwargs: Any) -> None:
        if stage == "route":
            raise error
        return None

    async def spawn(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    def make_broker(_command: list[str], _env: Any, **kwargs: Any) -> _Broker:
        brokers.append(kwargs)
        return _Broker(error)

    async def no_shell(_executable: str) -> None:
        return None

    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy, "prepare_windows_launch", prepare)
    monkeypatch.setattr(proxy, "resolve_jump_route", route)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    monkeypatch.setattr(proxy, "_ProxyBroker", make_broker)
    monkeypatch.setattr(proxy, "_resolve_shell", no_shell)
    monkeypatch.setattr(proxy, "_split_windows_command", lambda _command: ["proxy"])
    return type(error)


def _channel(kind: str, *, redact: bool, proxied: bool) -> Callable[[], Any]:
    config = _config(proxy_command="owned-proxy" if proxied else None)
    if kind == "relay":
        relay = SupervisedRelayForward(config, 41000, redact_diagnostics=redact)
        return relay.establish
    forward = LocalForward(
        config, 4100, local_port=45123, remote_host="127.0.0.1",
        redact_diagnostics=redact,
    )
    return forward.establish


@pytest.mark.parametrize("kind", ["relay", "forward"])
@pytest.mark.parametrize("stage", ["profile", "route", "spawn", "broker"])
async def test_redacted_launch_failure_is_value_free_and_unchained(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    kind: str, stage: str,
) -> None:
    brokers: list[dict[str, Any]] = []
    error_type = _patch_launch_failure(monkeypatch, stage, brokers)
    establish = _channel(kind, redact=True, proxied=stage == "broker")
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RedactedSSHLaunchError) as raised:
        await establish()

    assert isinstance(raised.value, ConnectionError)
    assert raised.value.error_type == error_type.__name__
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    _assert_value_free(_exception_text(raised.value))
    _assert_value_free(_rendered(caplog))
    if stage == "broker":
        assert [options.get("redact_diagnostics") for options in brokers] == [True]


@pytest.mark.parametrize("kind", ["relay", "forward"])
@pytest.mark.parametrize("stage", ["profile", "route", "spawn", "broker"])
async def test_default_launch_failure_keeps_its_original_error(
    monkeypatch: pytest.MonkeyPatch, kind: str, stage: str,
) -> None:
    brokers: list[dict[str, Any]] = []
    error_type = _patch_launch_failure(monkeypatch, stage, brokers)
    establish = _channel(kind, redact=False, proxied=stage == "broker")

    with pytest.raises(error_type) as raised:
        await establish()

    assert not isinstance(raised.value, RedactedSSHLaunchError)
    assert SECRET in str(raised.value)
    if stage == "broker":
        assert ["redact_diagnostics" in options for options in brokers] == [False]


def _patch_child_spawn(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    processes: list[Any] = []

    async def record(*args: Any, **kwargs: Any) -> tuple[Any, None]:
        process = await asyncio.create_subprocess_exec(*args, **kwargs)
        processes.append(process)
        return process, None

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", record)
    return processes


async def _drained(broker: Any) -> None:
    while broker._clients:
        await asyncio.sleep(0.01)


async def _connect_once(broker: Any) -> None:
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        await asyncio.wait_for(reader.read(), timeout=10)
        await asyncio.wait_for(_drained(broker), timeout=10)
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()
        await broker.close()


@pytest.mark.parametrize("redact", [True, False])
async def test_broker_proxy_stderr_obeys_the_policy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redact: bool,
) -> None:
    processes = _patch_child_spawn(monkeypatch)
    script = (
        "import sys\n"
        f"sys.stderr.write({f'connect to {HOST} refused: {SECRET}'!r})\n"
        "sys.stderr.flush()\n"
        "sys.exit(3)\n"
    )
    broker = proxy._ProxyBroker(
        [sys.executable, "-u", "-c", script], None, redact_diagnostics=redact,
    )
    caplog.set_level(logging.DEBUG)

    await _connect_once(broker)

    assert len(processes) == 1 and processes[0].returncode == 3
    rendered = _rendered(caplog)
    assert "SSH proxy exited with code 3" in rendered
    if redact:
        _assert_value_free(rendered)
    else:
        assert SECRET in rendered


def _jump_route() -> proxy_jump.JumpRoute:
    return proxy_jump.JumpRoute(("selected-ssh", HOST), _config(), None)


@pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
async def test_redacted_nested_jump_threads_the_policy_and_logs_type_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error_type: type[Exception],
) -> None:
    seen: list[dict[str, Any]] = []

    async def prepared(*_args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        raise error_type(f"jump via {HOST} failed: {SECRET}")

    monkeypatch.setattr(proxy, "_create_prepared_ssh", prepared)
    route = _jump_route()
    broker = proxy._ProxyBroker(
        list(route.argv), None, ssh_route=route, redact_diagnostics=True,
    )
    caplog.set_level(logging.DEBUG)

    await _connect_once(broker)

    assert seen == [{"redact": True}]
    rendered = _rendered(caplog)
    _assert_value_free(rendered)
    assert f"SSH proxy connection failed ({error_type.__name__})" in rendered


async def test_default_nested_jump_keeps_its_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[dict[str, Any]] = []

    async def prepared(*_args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        raise RuntimeError(f"jump via {HOST} failed: {SECRET}")

    monkeypatch.setattr(proxy, "_create_prepared_ssh", prepared)
    route = _jump_route()
    broker = proxy._ProxyBroker(list(route.argv), None, ssh_route=route)
    caplog.set_level(logging.DEBUG)

    await _connect_once(broker)

    assert seen == [{}]
    assert SECRET in _rendered(caplog)


async def _failed_task() -> asyncio.Task[None]:
    async def fail() -> None:
        raise RuntimeError(f"cleanup for {HOST} failed: {SECRET}")

    task = asyncio.create_task(fail())
    with contextlib.suppress(RuntimeError):
        await task
    return task


@pytest.mark.parametrize("watcher", ["process", "owner-job"])
@pytest.mark.parametrize("redact", [True, False])
async def test_watcher_failures_obey_the_policy(
    caplog: pytest.LogCaptureFixture, watcher: str, redact: bool,
) -> None:
    task = await _failed_task()
    caplog.set_level(logging.DEBUG)

    if watcher == "process":
        proxy._watcher_done(task, redact=redact)
    else:
        proxy._job_watcher_done(task, redact=redact)

    rendered = _rendered(caplog)
    assert "RuntimeError" in rendered
    if redact:
        _assert_value_free(rendered)
    else:
        assert SECRET in rendered


@pytest.mark.parametrize("redact", [True, False])
async def test_successful_launch_threads_the_policy_to_broker_and_watchers(
    monkeypatch: pytest.MonkeyPatch, redact: bool,
) -> None:
    brokers: list[dict[str, Any]] = []
    tracked: list[bool] = []

    async def wait() -> int:
        return 0

    process: Any = SimpleNamespace(wait=wait)

    async def prepare(
        args: Any, config: SSHConfig, *_rest: Any, **_kwargs: Any,
    ) -> tuple[list[str], SSHConfig]:
        return list(args), config

    async def route(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def spawn(*_args: Any, **_kwargs: Any) -> tuple[Any, object]:
        return process, object()

    async def started() -> int:
        return 34567

    async def closed() -> None:
        return None

    def make_broker(_command: list[str], _env: Any, **kwargs: Any) -> Any:
        brokers.append(kwargs)
        return SimpleNamespace(start=started, close=closed)

    def track(_process: Any, _job: Any, *, redact: bool = False) -> None:
        tracked.append(redact)

    async def no_shell(_executable: str) -> None:
        return None

    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy, "prepare_windows_launch", prepare)
    monkeypatch.setattr(proxy, "resolve_jump_route", route)
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    monkeypatch.setattr(proxy, "_ProxyBroker", make_broker)
    monkeypatch.setattr(proxy, "_track_owner_job", track)
    monkeypatch.setattr(proxy, "_resolve_shell", no_shell)
    monkeypatch.setattr(proxy, "_split_windows_command", lambda _command: ["proxy"])
    monkeypatch.setattr(proxy, "_client_command", lambda *_args, **_kwargs: "client")
    kwargs = proxy.redaction_kwargs(redact)
    assert kwargs == ({"redact_diagnostics": True} if redact else {})

    try:
        launched = await proxy.create_ssh_subprocess(
            "ssh", HOST, config=_config(proxy_command="owned-proxy"), **kwargs,
        )
        assert launched is process
    finally:
        await run_process_cleanup(process)

    assert [options.get("redact_diagnostics", False) for options in brokers] == [redact]
    assert tracked == [redact]
