"""Contracts for owned, byte-transparent Windows SSH proxies."""

from __future__ import annotations

from typing import Any, cast

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from agent_procutil import no_window_kwargs, windowless_python

from ssh_manager import SSHConfig
from ssh_manager import proxy, proxy_jump
from ssh_manager.process import (
    _OWNER_JOBS, register_process_cleanup, run_process_cleanup,
)
from ssh_manager.proxy_jump import expand_proxy_tokens


@pytest.fixture(autouse=True)
def isolate_native_profile_resolution(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        proxy_jump, "SSHProfileSource",
        lambda host, **kwargs: SimpleNamespace(
            get_ssh_config=lambda: SSHConfig(host),
            get_ssh_config_async=AsyncMock(return_value=SSHConfig(host)),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.parametrize("prior_state", [None, "original-parent-state"])
async def test_native_probe_cancels_pipe_drain_even_when_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_fails: Any, prior_state: Any,
) -> None:
    fixture = Path(__file__).parent / "fixtures" / "windows_proxy_probe.py"
    spec = importlib.util.spec_from_file_location("native_proxy_probe", fixture)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    monkeypatch.setattr(probe, "console_window", lambda: 0)
    monkeypatch.setattr(probe, "terminal_windows", lambda: {})
    monkeypatch.setattr(probe, "drive_procutil_spawn", AsyncMock(return_value={}))
    if prior_state is None:
        monkeypatch.delenv(probe.DESCRIPTOR_STATE, raising=False)
    else:
        monkeypatch.setenv(probe.DESCRIPTOR_STATE, prior_state)
    monkeypatch.setenv("SSH_MANAGER_TEST_SSH", sys.executable)
    monkeypatch.setenv("SSH_MANAGER_TEST_SSH_KIND", "native")
    drains: list[Any] = []
    processes: list[Any] = []

    async def communicate(marker: Any) -> Any:
        drains.append(asyncio.current_task())
        marker.write_text(json.dumps({
            "console_handles": [0], "inherited_descriptor_state": False,
        }), encoding="utf-8")
        await asyncio.Event().wait()

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        marker = tmp_path / f"proxy-{len(processes)}.json"
        process: Any = SimpleNamespace(returncode=None, communicate=lambda: communicate(marker))
        processes.append(process)
        return process

    async def terminate(process: Any) -> Any:
        process.returncode = 1
        if cleanup_fails:
            raise RuntimeError("owned cleanup failed")

    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    monkeypatch.setattr("ssh_manager.process.terminate_ssh_process_tree", terminate)
    monkeypatch.setattr("ssh_manager.process.run_process_cleanup", AsyncMock())
    try:
        if cleanup_fails:
            with pytest.raises(RuntimeError, match="owned cleanup failed"):
                await asyncio.wait_for(probe.drive(tmp_path), timeout=1)
        else:
            evidence = await asyncio.wait_for(probe.drive(tmp_path), timeout=1)
            assert len(evidence["cycles"]) == 2
        assert len(drains) == (1 if cleanup_fails else 2)
        assert all(task.cancelled() for task in drains)
        restored_state = os.environ.get(probe.DESCRIPTOR_STATE)
        assert restored_state == prior_state
    finally:
        for task in drains:
            task.cancel()
        await asyncio.gather(*drains, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("environment", ["ambient", "ambient-none", "explicit", "empty"])
@pytest.mark.parametrize("has_proxy", [False, True])
@pytest.mark.parametrize("descriptor_present", [False, True])
async def test_ssh_spawn_discards_only_inherited_windows_descriptor_state(
    monkeypatch: pytest.MonkeyPatch, windows: Any, environment: Any, has_proxy: Any, descriptor_present: Any,
) -> None:
    key = "c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE"
    inherited = {
        "OTHER_POSIX_FD_STATE": "keep",
        "GH_TOKEN": "synthetic-account-value",
    }
    if descriptor_present:
        inherited.update({
            key: "synthetic-descriptors",
            key.upper(): "synthetic-case-variant",
        })
    monkeypatch.setattr(proxy, "_is_windows", lambda: windows)
    monkeypatch.setattr(os, "environ", dict(inherited))
    explicit = {} if environment == "empty" else dict(inherited)
    ambient = environment.startswith("ambient")
    before = dict(os.environ if ambient else explicit)
    process: Any = SimpleNamespace(wait=AsyncMock(return_value=0))
    spawn: Any = AsyncMock(return_value=(process, None))
    broker_environments: list[Any] = []
    broker: Any = SimpleNamespace(start=AsyncMock(return_value=34567), close=AsyncMock())

    def make_broker(command: Any, env: Any, **kwargs: Any) -> Any:
        broker_environments.append(env)
        return broker

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    monkeypatch.setattr(proxy, "_ProxyBroker", make_broker)
    monkeypatch.setattr(proxy, "_resolve_shell", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_split_windows_command", lambda command: ["proxy"])
    monkeypatch.setattr(proxy, "_client_command", lambda *args, **kwargs: "client")
    kwargs: dict[str, Any] = {} if environment == "ambient" else {"env": explicit}
    if environment == "ambient-none":
        kwargs = {"env": None}
    try:
        await proxy.create_ssh_subprocess(
            "ssh", "example",
            config=SSHConfig("example", user="probe", proxy_command="proxy" if has_proxy else None),
            **kwargs,
        )
        if windows and descriptor_present and environment != "empty":
            expected = {
                name: value for name, value in before.items()
                if name.casefold() != key.casefold()
            }
            assert spawn.await_args.kwargs["env"] == expected
            if has_proxy:
                assert broker_environments == [expected]
        elif ambient:
            assert spawn.await_args.kwargs.get("env") is None
            if has_proxy and windows:
                assert broker_environments == [None]
        else:
            assert spawn.await_args.kwargs["env"] == before
            if has_proxy and windows:
                assert broker_environments == [before]
        assert dict(os.environ if ambient else explicit) == before
    finally:
        await run_process_cleanup(process)


@pytest.mark.asyncio
async def test_pump_treats_connection_reset_as_clean_eof() -> None:
    """A read-side ConnectionResetError is a peer-gone-away signal, not a bug.

    Regression: on Windows, ProactorEventLoop pipe/socket reads commonly raise
    ConnectionResetError (WinError 64) instead of returning b"" at EOF once
    the peer has closed. Observed live bridging a loopback ProxyCommand
    socket to a `gh cs ssh --stdio` child -- this used to propagate up
    through `_serve` as an unhandled "SSH proxy connection failed" warning.
    """

    class ResetThenNothingReader:
        def __init__(self) -> None:
            self._raised = False

        async def read(self, n: Any) -> Any:
            if not self._raised:
                self._raised = True
                raise ConnectionResetError(64, "The specified network name is no longer available")
            return b""

    writer: Any = SimpleNamespace(write=lambda data: None, drain=AsyncMock())
    # Must return normally (no exception) -- this is the fix under test.
    await proxy._pump(cast(asyncio.StreamReader, ResetThenNothingReader()), writer)
    writer.drain.assert_not_awaited()


@pytest.mark.asyncio
async def test_pump_still_relays_data_before_reset() -> None:
    chunks = [b"hello", ConnectionResetError(64, "reset")]

    class FlakyReader:
        async def read(self, n: Any) -> Any:
            item = chunks.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    written: list[Any] = []
    writer: Any = SimpleNamespace(write=written.append, drain=AsyncMock())
    await proxy._pump(cast(asyncio.StreamReader, FlakyReader()), writer)
    assert written == [b"hello"]


def test_loopback_routing_preserves_remote_identity_and_command() -> None:
    config = SSHConfig(
        host_alias="codespace.example",
        hostname="ssh.example",
        user="test-user",
        port=2222,
        proxy_command="gh cs ssh --stdio",
    )
    command = "printf '%s' '-p 99'"
    args = [
        "ssh", "-F", "example.config", "-p", "2222",
        "-o", "HostName=ssh.example", "-o", "Port=2222",
        "-o", "AddressFamily=inet6",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UserKnownHostsFile=example.known_hosts",
        "-i", r"C:\keys\%h\identity", "-o", "CertificateFile=certs/%h-cert.pub",
        config.ssh_target, command,
    ]
    routed = proxy._broker_args(args, "windowless-client")
    assert routed == ["ssh", "-o", "ProxyCommand=windowless-client", *args[1:]]


def test_loopback_routing_preserves_explicit_host_key_alias() -> None:
    config = SSHConfig(host_alias="example", extra_options={"HostKeyAlias": "stable"})
    args = ["ssh", "-o", "HostKeyAlias=stable", config.ssh_target]
    routed = proxy._broker_args(args, "windowless-client")
    assert [arg for arg in routed if arg.startswith("HostKeyAlias=")] == [
        "HostKeyAlias=stable",
    ]


def test_proxy_tokens_use_remote_not_loopback_identity() -> None:
    config = SSHConfig(
        host_alias="alias", hostname="remote.example", user="tester", port=2222,
    )
    assert expand_proxy_tokens("%h %n %p %r %%", config) == (
        "remote.example alias 2222 tester %"
    )
    with pytest.raises(ValueError, match="Unsupported SSH proxy token"):
        expand_proxy_tokens("%Z", config)


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows argument parser")
def test_windows_proxy_command_preserves_quoted_arguments() -> None:
    args = [r"C:\Program Files\Example\gh.exe", "cs", "ssh", "a b", r"C:\path with spaces\x"]
    assert proxy._split_windows_command(subprocess.list2cmdline(args)) == args


@pytest.mark.asyncio
async def test_no_proxy_preserves_existing_subprocess_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    process = object()
    spawn: Any = AsyncMock(return_value=(process, None))
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    config = SSHConfig(host_alias="example")
    result = await proxy.create_ssh_subprocess(
        "ssh", "example", config=config, stdin=asyncio.subprocess.DEVNULL,
    )
    assert result is process
    assert spawn.await_args.args == ("ssh", "example")
    assert spawn.await_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert "config" not in spawn.await_args.kwargs


@pytest.mark.asyncio
async def test_create_ssh_subprocess_binds_root_to_owner_job(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProcess:
        pid = 12345

        def __init__(self) -> None:
            self.released = asyncio.Event()

        async def wait(self) -> Any:
            await self.released.wait()
            return 0

    class FakeJobHandle:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> Any:
            self.closed += 1

    fake_process: Any = FakeProcess()
    job_handle: Any = FakeJobHandle()
    monkeypatch.setattr(
        proxy, "spawn_in_kill_on_close_job", AsyncMock(return_value=(fake_process, job_handle))
    )

    result = await proxy.create_ssh_subprocess("ssh", "example", config=SSHConfig("example"))

    assert result is fake_process
    assert _OWNER_JOBS[id(fake_process)] is job_handle
    fake_process.released.set()
    for _ in range(10):
        await asyncio.sleep(0)
        if job_handle.closed:
            break
    assert job_handle.closed == 1
    assert id(fake_process) not in _OWNER_JOBS


@pytest.mark.asyncio
async def test_non_windows_proxy_keeps_native_ssh_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "_is_windows", lambda: False)
    spawn: Any = AsyncMock(return_value=(object(), None))
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    config = SSHConfig(host_alias="example", proxy_command="some-proxy")
    await proxy.create_ssh_subprocess("ssh", "example", config=config)
    assert spawn.await_args.args == ("ssh", "example")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("spawn failed"), asyncio.CancelledError()])
async def test_ssh_spawn_failure_closes_broker(monkeypatch: pytest.MonkeyPatch, error: Any) -> None:
    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(proxy, "_resolve_shell", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_split_windows_command", lambda command: ["proxy"])
    monkeypatch.setattr(proxy, "_client_command", lambda port, capability, **kwargs: "client")
    broker: Any = SimpleNamespace(start=AsyncMock(return_value=34567), close=AsyncMock())
    monkeypatch.setattr(proxy, "_ProxyBroker", lambda command, env, **kwargs: broker)
    monkeypatch.setattr(
        proxy, "spawn_in_kill_on_close_job", AsyncMock(side_effect=error),
    )
    with pytest.raises(type(error)):
        await proxy.create_ssh_subprocess(
            "ssh", "example",
            config=SSHConfig(host_alias="example", proxy_command="proxy"),
        )
    broker.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_cleanup_is_shared_between_concurrent_owners() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def close() -> Any:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()

    process: Any = SimpleNamespace()
    register_process_cleanup(process, close)
    first = asyncio.create_task(run_process_cleanup(process))
    await entered.wait()
    second = asyncio.create_task(run_process_cleanup(process))
    await asyncio.sleep(0)
    assert not first.done() and not second.done()
    release.set()
    await asyncio.gather(first, second)
    assert calls == 1


@pytest.mark.asyncio
async def test_registered_cleanup_can_return_its_existing_completion_future() -> None:
    completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    process: Any = SimpleNamespace()
    close = Mock(return_value=completion)
    register_process_cleanup(process, close)
    operation = asyncio.create_task(run_process_cleanup(process))
    await asyncio.sleep(0)
    assert not operation.done()
    completion.set_result(None)
    await operation
    close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError("cleanup refused"), TimeoutError("cleanup deadline")])
async def test_failed_process_cleanup_keeps_the_original_callback_for_retry(
    failure: Exception,
) -> None:
    from ssh_manager import process as owner

    process: Any = SimpleNamespace()
    close = AsyncMock(side_effect=[failure, None])
    register_process_cleanup(process, close)
    with pytest.raises(type(failure)):
        await run_process_cleanup(process)
    assert owner._CLEANUPS[id(process)].close is close
    await run_process_cleanup(process)
    assert close.await_count == 2
    assert id(process) not in owner._CLEANUPS


def test_explicit_job_transfer_disables_ambient_close() -> None:
    from ssh_manager import process as owner

    process: Any = SimpleNamespace()
    job = Mock()
    owner._OWNER_JOBS[id(process)] = job
    try:
        assert owner.take_process_job(process) is job
        assert not owner.close_process_job(process)
        job.close.assert_not_called()
        job.close()
    finally:
        owner._OWNER_JOBS.pop(id(process), None)


@pytest.mark.asyncio
async def test_failed_broker_close_retries_the_original_server() -> None:
    broker = proxy._ProxyBroker(["unused"], None)
    server = SimpleNamespace(
        close=Mock(), wait_closed=AsyncMock(side_effect=[OSError("close refused"), None]),
    )
    expected = cast(asyncio.Server, server)
    broker._server = expected
    with pytest.raises(OSError, match="close refused"):
        await broker.close()
    assert broker._server is expected
    await broker.close()
    assert server.wait_closed.await_count == 2


@pytest.mark.asyncio
async def test_failed_writer_close_keeps_original_connection_pending_until_retry() -> None:
    failed = asyncio.Event()
    allowed = False

    def close() -> None:
        if not allowed:
            failed.set()
            raise OSError("writer close refused")

    writer: Any = SimpleNamespace(close=Mock(side_effect=close), wait_closed=AsyncMock())
    broker = proxy._ProxyBroker(["unused"], None)
    cleanup = asyncio.create_task(broker._cleanup_connection(None, [], writer, None))
    broker._cleanups.add(cleanup)
    cleanup.add_done_callback(broker._cleanup_done)
    closing = asyncio.create_task(broker.close())
    try:
        await asyncio.wait_for(failed.wait(), 2)
        await asyncio.sleep(0)
        assert not cleanup.done() and not closing.done()
        assert cleanup in broker._cleanups
        allowed = True
        await asyncio.wait_for(closing, 2)
        assert writer.close.call_count >= 2
        writer.wait_closed.assert_awaited_once()
        assert not broker._cleanups
    finally:
        allowed = True
        await asyncio.gather(cleanup, closing, return_exceptions=True)


@pytest.mark.asyncio
async def test_proxy_preserves_binary_stream_and_reaps_on_close(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = asyncio.create_subprocess_exec
    processes: list[Any] = []

    async def record(*args: Any, **kwargs: Any) -> Any:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process, None

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", record)
    script = (
        "import sys\n"
        "while data := sys.stdin.buffer.read1(65536):\n"
        " sys.stdout.buffer.write(data)\n"
        " sys.stdout.buffer.flush()\n"
    )
    broker = proxy._ProxyBroker([sys.executable, "-u", "-c", script], None)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    payload = bytes(range(256)) * 513
    try:
        writer.write(broker.capability.encode("ascii") + payload)
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(len(payload)), timeout=5) == payload
    finally:
        writer.close()
        await writer.wait_closed()
        await broker.close()
    assert len(processes) == 1
    assert processes[0].returncode is not None
    assert not broker._clients


@pytest.mark.asyncio
async def test_proxy_cancellation_reaps_hung_child(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = asyncio.create_subprocess_exec
    processes: list[Any] = []

    async def record(*args: Any, **kwargs: Any) -> Any:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process, None

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", record)
    script = (
        "import sys,time; sys.stdout.buffer.write(b'ready\\n'); "
        "sys.stdout.buffer.flush(); time.sleep(60)"
    )
    broker = proxy._ProxyBroker([sys.executable, "-u", "-c", script], None)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), timeout=5) == b"ready\n"
        await asyncio.wait_for(broker.close(), timeout=5)
        assert len(processes) == 1
        assert processes[0].returncode is not None
    finally:
        writer.close()
        await writer.wait_closed()
        await broker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_asyncio_timeout", [False, True])
async def test_proxy_cleanup_aborts_a_writer_that_will_not_close(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, legacy_asyncio_timeout: Any,
) -> None:
    class LegacyAsyncioTimeout(Exception):
        pass

    wait_for = asyncio.wait_for

    async def legacy_wait_for(awaitable: Any, *, timeout: Any) -> Any:
        try:
            return await wait_for(awaitable, timeout=timeout)
        except TimeoutError:
            raise LegacyAsyncioTimeout from None

    if legacy_asyncio_timeout:
        monkeypatch.setattr(asyncio, "TimeoutError", LegacyAsyncioTimeout)
        monkeypatch.setattr(asyncio, "wait_for", legacy_wait_for)

    async def stalled_close() -> Any:
        await asyncio.Event().wait()

    writer: Any = SimpleNamespace(
        close=Mock(), wait_closed=stalled_close, transport=SimpleNamespace(abort=Mock()),
    )
    broker = proxy._ProxyBroker(["unused"], None)
    monkeypatch.setattr(proxy, "_DRAIN_TIMEOUT", 0.01)

    await wait_for(broker._cleanup_connection(None, [], writer, None), timeout=1)

    writer.close.assert_called_once()
    writer.transport.abort.assert_called_once()
    assert "did not close within the drain allowance" in caplog.text


@pytest.mark.asyncio
async def test_proxy_cleanup_overlaps_stalled_writer_with_slow_retirement(monkeypatch: pytest.MonkeyPatch) -> None:
    retiring = asyncio.Event()
    aborted = asyncio.Event()
    release_retirement = asyncio.Event()

    async def slow_retirement(process: Any) -> Any:
        retiring.set()
        await release_retirement.wait()

    async def stalled_close() -> Any:
        await retiring.wait()
        await asyncio.Event().wait()

    monkeypatch.setattr(proxy, "terminate_ssh_process_tree", slow_retirement)
    monkeypatch.setattr(proxy, "_DRAIN_TIMEOUT", 0.01)
    writer: Any = SimpleNamespace(
        close=Mock(), wait_closed=stalled_close,
        transport=SimpleNamespace(abort=Mock(side_effect=aborted.set)),
    )
    broker = proxy._ProxyBroker(["unused"], None)
    cleanup = asyncio.create_task(
        broker._cleanup_connection(
            cast(asyncio.subprocess.Process, SimpleNamespace(wait=AsyncMock(return_value=0))),
            [], writer, None,
        )
    )
    try:
        await asyncio.wait_for(retiring.wait(), timeout=1)
        await asyncio.wait_for(aborted.wait(), timeout=1)
        assert not cleanup.done()
    finally:
        release_retirement.set()
        await asyncio.wait_for(cleanup, timeout=1)
    writer.close.assert_called_once()
    writer.transport.abort.assert_called_once()


@pytest.mark.asyncio
async def test_proxy_binds_spawned_child_to_kill_on_close_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ssh_manager.profile_probe._job_retirement",
                        lambda: lambda job, timeout: job.close())
    class FakeJobHandle:
        def __init__(self, process: Any) -> None:
            self.closed = 0
            self.process = process

        def close(self) -> Any:
            self.closed += 1
            if self.process.returncode is None:
                self.process.kill()

    spawn = asyncio.create_subprocess_exec
    processes: list[Any] = []
    handles: list[Any] = []

    async def record(*args: Any, **kwargs: Any) -> Any:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        handle: Any = FakeJobHandle(process)
        handles.append(handle)
        return process, handle

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", record)
    script = (
        "import sys,time; sys.stdout.buffer.write(b'ready\\n'); "
        "sys.stdout.buffer.flush(); time.sleep(60)"
    )
    broker = proxy._ProxyBroker([sys.executable, "-u", "-c", script], None)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), timeout=5) == b"ready\n"
        await asyncio.wait_for(broker.close(), timeout=5)
        assert len(processes) == 1
        assert handles[0].closed == 1
        assert not broker._child_jobs
    finally:
        writer.close()
        await broker.close()


@pytest.mark.asyncio
async def test_broker_close_waits_for_already_started_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    retire = proxy._ProxyBroker._retire_child

    async def delayed_retire(broker: Any, process: Any, job: Any) -> None:
        entered.set()
        await release.wait()
        await retire(broker, process, job)

    monkeypatch.setattr(proxy._ProxyBroker, "_retire_child", delayed_retire)
    monkeypatch.setattr(proxy, "_DRAIN_TIMEOUT", 0.01)
    script = "import time; print('ready',flush=True); time.sleep(60)"
    broker = proxy._ProxyBroker([sys.executable, "-u", "-c", script], None)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    closing = None
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        await asyncio.wait_for(reader.readline(), timeout=5)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(entered.wait(), timeout=5)
        closing = asyncio.create_task(broker.close())
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await asyncio.wait_for(closing, timeout=5)
        assert not broker._cleanups
    finally:
        release.set()
        writer.close()
        await broker.close()
        if closing is not None:
            await closing


@pytest.mark.asyncio
@pytest.mark.parametrize("backpressured", [False, True])
async def test_proxy_child_retirement_refusal_keeps_connection_cleanup_owned(
    monkeypatch: pytest.MonkeyPatch, backpressured: bool,
) -> None:
    retrying, finish = asyncio.Event(), asyncio.Event()
    retire = proxy._ProxyBroker._retire_child
    attempts: list[Any] = []

    async def retirement(broker: Any, process: Any, job: Any) -> None:
        attempts.append(process)
        if len(attempts) == 1:
            raise OSError("child retirement refused")
        retrying.set()
        await finish.wait()
        await retire(broker, process, job)

    monkeypatch.setattr(proxy._ProxyBroker, "_retire_child", retirement)
    script = "import sys,time;sys.stdout.buffer.write(b'ready\\n');sys.stdout.buffer.flush();"
    if backpressured:
        script += (
            "sys.stdout.buffer.write(b'x'*(8*1024*1024));sys.stdout.buffer.flush();"
            "sys.stderr.buffer.write(b'x'*(8*1024*1024));sys.stderr.buffer.flush();"
        )
    script += "time.sleep(60)"
    broker = proxy._ProxyBroker([windowless_python(), "-u", "-c", script], None)
    spawn = broker._spawn_child
    children: list[asyncio.subprocess.Process] = []

    async def spawn_child() -> tuple[asyncio.subprocess.Process, Any]:
        process, job = await spawn()
        children.append(process)
        return process, job

    monkeypatch.setattr(broker, "_spawn_child", spawn_child)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    closing = None
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), 5) == b"ready\n"
        if backpressured:
            async def paused() -> None:
                while not getattr(children[0].stdout, "_paused", False):
                    await asyncio.sleep(.001)

            await asyncio.wait_for(paused(), 5)
        closing = asyncio.create_task(broker.close())
        await asyncio.wait_for(retrying.wait(), 5)
        assert not closing.done()
        assert len(broker._cleanups) == 1
        assert attempts[0] is attempts[1]
        finish.set()
        await asyncio.wait_for(closing, 5)
        assert attempts[0].returncode is not None
        assert not broker._cleanups and not broker._child_jobs
    finally:
        finish.set()
        writer.close()
        await broker.close()
        if closing is not None:
            await closing


@pytest.mark.asyncio
async def test_invalid_capability_does_not_spawn_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn: Any = AsyncMock()
    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    broker = proxy._ProxyBroker(["unused"], None)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"invalid".ljust(64, b"x"))
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), timeout=5) == b""
        spawn.assert_not_awaited()
    finally:
        writer.close()
        await writer.wait_closed()
        await broker.close()


@pytest.mark.asyncio
async def test_stdio_client_streams_binary_before_stdin_closes() -> None:
    script = (
        "import sys\n"
        "while data := sys.stdin.buffer.read1(65536):\n"
        " sys.stdout.buffer.write(data)\n"
        " sys.stdout.buffer.flush()\n"
    )
    broker = proxy._ProxyBroker([sys.executable, "-u", "-c", script], None)
    port = await broker.start()
    client = await asyncio.create_subprocess_exec(
        windowless_python(), str(Path(proxy.__file__).with_name("proxy_client.py")),
        str(port), broker.capability,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, **no_window_kwargs(),
    )
    try:
        assert client.stdin is not None and client.stdout is not None
        greeting = b"SSH-2.0-local-test\r\n"
        client.stdin.write(greeting)
        await client.stdin.drain()
        assert await asyncio.wait_for(
            client.stdout.readexactly(len(greeting)), timeout=5,
        ) == greeting
        payload = bytes(range(256)) * 513
        client.stdin.write(payload)
        await client.stdin.drain()
        client.stdin.close()
        output, error = await asyncio.wait_for(client.communicate(), timeout=5)
        assert output == payload
        assert client.returncode == 0, error
    finally:
        if client.returncode is None:
            client.kill()
            await client.wait()
        await broker.close()


@pytest.mark.asyncio
async def test_nonzero_proxy_exit_with_open_descendant_stderr_retires_child_without_hanging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Nonzero ProxyCommand exit with a descendant holding stderr open must not hang before child-Job cleanup."""
    import contextlib

    retired = asyncio.Event()
    stderr_read_once = asyncio.Event()

    class _OpenStderr:
        def __init__(self) -> None:
            self._emitted = False

        async def read(self, _n: int = 4096) -> bytes:
            if not self._emitted:
                self._emitted = True
                stderr_read_once.set()
                return b"proxy-fatal-tail\n"
            await retired.wait()
            return b""

    class _ImmediateEOF:
        async def read(self, _n: int = 65536) -> bytes:
            return b""

    class _DummyStdin:
        def write(self, _data: bytes) -> None:
            pass

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeProcess:
        def __init__(self) -> None:
            self.stdin = _DummyStdin()
            self.stdout = _ImmediateEOF()
            self.stderr = _OpenStderr()
            self.returncode: int | None = 2

        async def wait(self) -> int:
            await stderr_read_once.wait()
            return 2

    fake_proc = _FakeProcess()
    fake_job = object()

    async def _fake_spawn(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        return fake_proc, fake_job

    async def _fake_retire(_self: Any, _proc: Any, job: Any) -> None:
        assert job is fake_job
        retired.set()

    broker = proxy._ProxyBroker(["fake-proxy"], None)
    monkeypatch.setattr(broker, "_spawn_child", _fake_spawn)
    monkeypatch.setattr(proxy._ProxyBroker, "_retire_child", _fake_retire)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        with caplog.at_level("WARNING", logger="ssh-manager.proxy"):
            writer.write(broker.capability.encode("ascii"))
            await writer.drain()
            # Connection closes promptly and cleanup completes without waiting for broker.close()!
            assert await asyncio.wait_for(reader.read(), timeout=3.0) == b""
            await asyncio.wait_for(retired.wait(), timeout=3.0)
            if broker._clients:
                await asyncio.wait_for(asyncio.gather(*list(broker._clients)), timeout=3.0)
            if broker._cleanups:
                await asyncio.wait_for(asyncio.gather(*list(broker._cleanups)), timeout=3.0)
        assert not broker._child_jobs
        assert any("exited with code 2: proxy-fatal-tail" in rec.message for rec in caplog.records)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        await broker.close()


@pytest.mark.asyncio
async def test_redacted_bounded_cleanup_timeout_retains_registration_for_unbounded_join() -> None:
    """A redacted bounded cleanup wait that times out must keep the entry so a later unbounded call joins it."""
    from ssh_manager.process import _CLEANUPS, register_process_cleanup, run_process_cleanup

    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    invocations = 0

    async def _slow_close() -> None:
        nonlocal invocations
        invocations += 1
        started.set()
        await release.wait()
        finished.set()

    fake_process: Any = object()
    register_process_cleanup(fake_process, _slow_close, redact=True)
    try:
        # 1. Bounded redacted wait returns after timeout while _slow_close is still running.
        await run_process_cleanup(fake_process, timeout=0.05)
        assert started.is_set()
        assert not finished.is_set()
        assert id(fake_process) in _CLEANUPS

        # 2. A later unbounded call joins the SAME running cleanup task instead of returning early.
        unbounded = asyncio.create_task(run_process_cleanup(fake_process))
        await asyncio.sleep(0.05)
        assert not unbounded.done()
        release.set()
        await asyncio.wait_for(unbounded, timeout=2.0)
        assert finished.is_set()
        assert invocations == 1
        assert id(fake_process) not in _CLEANUPS
    finally:
        release.set()
        _CLEANUPS.pop(id(fake_process), None)


@pytest.mark.asyncio
async def test_proxy_cleanup_settles_on_broken_pipe_reader_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe-read OSError like BrokenPipeError during teardown settles cleanup and lets broker.close() finish."""
    from ssh_manager.process import _CLEANUPS, register_process_cleanup

    stdout_called = False
    stderr_chunks = [b"tail", b""]
    stderr_done = asyncio.Event()
    retired = False
    waited = False
    cleaned = False

    class _ErrorStream:
        async def read(self, _n: int = -1) -> bytes:
            nonlocal stdout_called
            stdout_called = True
            raise BrokenPipeError("broken stdout pipe")

    class _SlowEOFStream:
        async def read(self, _n: int = -1) -> bytes:
            await asyncio.sleep(0)
            chunk = stderr_chunks.pop(0) if stderr_chunks else b""
            if not chunk:
                stderr_done.set()
            return chunk

    class _FakeWriter:
        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    async def _wait() -> int:
        nonlocal waited
        waited = True
        return 0

    child: Any = SimpleNamespace(
        stdout=_ErrorStream(), stderr=_SlowEOFStream(), wait=_wait, returncode=0,
    )

    async def _cleanup_cb() -> None:
        nonlocal cleaned
        cleaned = True

    register_process_cleanup(child, _cleanup_cb)

    async def _fake_retire(self: Any, proc: Any, job: Any) -> None:
        nonlocal retired
        assert proc is child
        retired = True

    broker = proxy._ProxyBroker(["fake-proxy"], None)
    monkeypatch.setattr(proxy._ProxyBroker, "_retire_child", _fake_retire)
    task = asyncio.create_task(
        broker._cleanup_connection(child, [], cast(asyncio.StreamWriter, _FakeWriter()), None),
    )
    broker._cleanups.add(task)
    task.add_done_callback(broker._cleanup_done)
    await asyncio.wait_for(broker.close(), timeout=3.0)
    assert stdout_called
    assert stderr_done.is_set()
    assert retired and waited and cleaned
    assert id(child) not in _CLEANUPS
