"""The brokered launch helper owns a Windows proxy broker for another owner's client.

The helper runs end to end here against a fake ``ssh``; the Windows broker
path runs in-process with the Windows launch selected, as in
``test_proxy.py``. Nothing dials.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import agent_procutil
import pytest

import ssh_manager
from ssh_manager import SSHConfig, brokered_launch, proxy, proxy_jump
from ssh_manager.process import run_process_cleanup

_MODULE = "ssh_manager.brokered_launch"
_ARGV = ("ssh", "-T", "-R", "20417:127.0.0.1:9857", "--", "peer", "copilot --acp")


def _decode(word: str) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(base64.urlsafe_b64decode(word.encode("ascii")))
    return payload


def _encode(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode("ascii")


def _valid() -> dict[str, Any]:
    return {
        "version": 1, "argv": list(_ARGV), "config": {"host_alias": "peer"},
        "redact": False,
    }


def test_command_runs_the_helper_module_without_the_working_directory_on_path() -> None:
    command = brokered_launch.brokered_command(
        _ARGV, SSHConfig("peer"), python="interpreter",
    )
    assert command[:4] == ["interpreter", "-P", "-m", _MODULE]
    assert len(command) == 5


def test_spec_round_trips_routing_fields_and_withholds_environment() -> None:
    config = SSHConfig(
        "peer", hostname="127.0.0.1", user="agent", port=2222,
        identity_file="id_test", proxy_command="relay %h %p", config_file="ssh_config",
        extra_options={"ServerAliveInterval": "15"},
        effective_config=(("proxycommand", "relay-effective"),),
        process_env={"GH_TOKEN": "synthetic-token-value"},
    )
    command = brokered_launch.brokered_command(_ARGV, config, python="py", redact=True)
    spec = brokered_launch.parse_spec(command[-1])
    assert spec.argv == _ARGV
    assert spec.redact is True
    assert spec.config == replace(config, effective_config=())
    assert spec.config.process_env is None
    text = json.dumps(_decode(command[-1]))
    assert "synthetic-token-value" not in text and "GH_TOKEN" not in text
    assert "relay-effective" not in text
    assert "capability" not in text


def test_command_refuses_a_command_line_windows_cannot_start() -> None:
    argv = (*_ARGV[:-1], "x" * 40_000)
    with pytest.raises(ValueError) as caught:
        brokered_launch.brokered_command(argv, SSHConfig("peer"), python="py")
    assert "xxxx" not in str(caught.value)


@pytest.mark.parametrize("argv", [(), ("",), ("ssh", "nul\0byte")])
def test_command_refuses_an_unlaunchable_argv(argv: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        brokered_launch.brokered_command(argv, SSHConfig("peer"), python="py")


def test_command_refuses_a_config_the_helper_would_reject() -> None:
    with pytest.raises(ValueError):
        brokered_launch.brokered_command(_ARGV, SSHConfig("peer", port=0), python="py")


def _mutate(path: str, value: object) -> dict[str, Any]:
    payload = _valid()
    target = payload
    *parents, leaf = path.split(".")
    for name in parents:
        target = target[name]
    if value is KeyError:
        del target[leaf]
    else:
        target[leaf] = value
    return payload


@pytest.mark.parametrize("word", [
    "not base64!",
    base64.urlsafe_b64encode(b"not json").decode(),
    _encode([1, 2]),
    _encode({**_valid(), "extra": 1}),
    _encode(_mutate("version", 2)),
    _encode(_mutate("version", True)),
    _encode(_mutate("version", KeyError)),
    _encode(_mutate("argv", [])),
    _encode(_mutate("argv", ["ssh", 3])),
    _encode(_mutate("argv", "ssh")),
    _encode(_mutate("redact", "yes")),
    _encode(_mutate("config", "peer")),
    _encode(_mutate("config.host_alias", KeyError)),
    _encode(_mutate("config.host_alias", "")),
    _encode(_mutate("config.process_env", {"GH_TOKEN": "x"})),
    _encode(_mutate("config.port", True)),
    _encode(_mutate("config.port", 0)),
    _encode(_mutate("config.port", 65536)),
    _encode(_mutate("config.port", "22")),
    _encode(_mutate("config.user", 7)),
    _encode(_mutate("config.extra_options", {"BatchMode": 1})),
    _encode(_mutate("config.extra_options", ["BatchMode=yes"])),
])
def test_malformed_spec_exits_2_without_writing_stdout(
    word: str, capfd: pytest.CaptureFixture[str],
) -> None:
    assert brokered_launch.main([word]) == 2
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "invalid" in captured.err
    assert "GH_TOKEN" not in captured.err


@pytest.mark.parametrize("words", [[], ["a", "b"]])
def test_helper_needs_exactly_one_spec(
    words: list[str], capfd: pytest.CaptureFixture[str],
) -> None:
    assert brokered_launch.main(words) == 2
    assert capfd.readouterr().out == ""


def _fake_ssh(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-ssh"
    path.write_text(f"#!{sys.executable}\nimport os, sys, time\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _helper_env(**extra: str) -> dict[str, str]:
    source = str(Path(ssh_manager.__file__).resolve().parents[1])
    path = os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")]))
    return {**os.environ, "PYTHONPATH": path, **extra}


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX fake ssh")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only startup")


def test_module_startup_raises_no_warnings() -> None:
    # The package import must not load the helper before runpy executes it.
    result = subprocess.run(
        [sys.executable, "-W", "error", "-P", "-m", _MODULE, "not-a-spec"],
        capture_output=True, timeout=60, env=_helper_env(PYTHONWARNINGS="error"),
    )
    assert b"Warning" not in result.stderr
    assert result.returncode == 2
    assert b"brokered launch refused" in result.stderr


@posix_only
def test_helper_hands_its_stdio_to_the_client_and_returns_its_status(tmp_path: Path) -> None:
    fake = _fake_ssh(tmp_path, (
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(b'echo:' + data)\n"
        "sys.stderr.write('fake-ssh-stderr')\n"
        "sys.exit(7)"
    ))
    command = brokered_launch.brokered_command(
        (fake, *_ARGV[1:]), SSHConfig("peer"), python=sys.executable,
    )
    result = subprocess.run(
        command, input=b"payload\x00\xff", capture_output=True, timeout=30,
        env=_helper_env(), cwd=tmp_path,
    )
    assert result.returncode == 7
    assert result.stdout == b"echo:payload\x00\xff"
    assert b"fake-ssh-stderr" in result.stderr


@posix_only
def test_helper_reports_a_client_killed_by_a_signal(tmp_path: Path) -> None:
    fake = _fake_ssh(tmp_path, "os.kill(os.getpid(), 9)")
    command = brokered_launch.brokered_command(
        (fake,), SSHConfig("peer"), python=sys.executable,
    )
    result = subprocess.run(command, capture_output=True, timeout=30, env=_helper_env())
    assert result.returncode == 128 + 9
    assert result.stdout == b""


@posix_only
def test_launch_failure_is_value_free_and_exits_255(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing-secret-ssh")
    command = brokered_launch.brokered_command(
        (missing, "peer"), SSHConfig("peer"), python=sys.executable,
    )
    result = subprocess.run(command, capture_output=True, timeout=30, env=_helper_env())
    assert result.returncode == 255
    assert result.stdout == b""
    assert b"brokered launch failed: FileNotFoundError" in result.stderr
    assert b"missing-secret-ssh" not in result.stderr


@posix_only
def test_helper_without_stdout_refuses_before_launching(tmp_path: Path) -> None:
    marker = tmp_path / "launched"
    fake = _fake_ssh(tmp_path, f"open({str(marker)!r}, 'w').close()")
    command = brokered_launch.brokered_command(
        (fake,), SSHConfig("peer"), python=sys.executable,
    )
    result = subprocess.run(
        command, capture_output=True, timeout=30, env=_helper_env(),
        preexec_fn=lambda: os.close(1),
    )
    assert result.returncode == 255
    assert b"standard input or output is unavailable" in result.stderr
    assert not marker.exists()


@posix_only
def test_helper_without_stderr_gives_the_client_none(tmp_path: Path) -> None:
    fake = _fake_ssh(tmp_path, (
        "sys.stdout.write(str(os.path.exists('/proc/self/fd/2') and "
        "os.path.realpath('/proc/self/fd/2')))\n"
        "sys.exit(5)"
    ))
    command = brokered_launch.brokered_command(
        (fake,), SSHConfig("peer"), python=sys.executable,
    )
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=30,
        env=_helper_env(), preexec_fn=lambda: os.close(2),
    )
    assert result.returncode == 5
    assert result.stdout in (b"/dev/null", b"False")


def _wait_for(predicate: Callable[[], object], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.05)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


_STOP_SIGNALS: list[int] = []
if sys.platform != "win32":
    _STOP_SIGNALS = [signal.SIGTERM, signal.SIGHUP, signal.SIGINT]


@posix_only
@pytest.mark.parametrize("signum", _STOP_SIGNALS)
def test_stopping_the_helper_stops_the_client_first(tmp_path: Path, signum: int) -> None:
    marker = tmp_path / "client.pid"
    fake = _fake_ssh(tmp_path, (
        "open(os.environ['FAKE_PID_FILE'], 'w').write(str(os.getpid()))\n"
        "time.sleep(60)"
    ))
    command = brokered_launch.brokered_command(
        (fake,), SSHConfig("peer"), python=sys.executable,
    )
    helper = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=_helper_env(FAKE_PID_FILE=str(marker)),
    )
    try:
        _wait_for(lambda: marker.exists() and marker.read_text())
        client = int(marker.read_text())
        helper.send_signal(signum)
        stdout, _ = helper.communicate(timeout=30)
        assert helper.returncode == 128 + signum
        assert stdout == b""
        _wait_for(lambda: not _alive(client))
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait()


@pytest.fixture
def windows_broker(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(proxy, "_is_windows", lambda: True)
    monkeypatch.setattr(
        proxy_jump, "SSHProfileSource",
        lambda host, **kwargs: SimpleNamespace(get_ssh_config=lambda: SSHConfig(host)),
    )
    monkeypatch.setattr(proxy, "_resolve_shell", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy, "_split_windows_command", lambda command: ["relay"])
    monkeypatch.setattr(proxy, "_client_command", lambda *args, **kwargs: "client")
    broker = SimpleNamespace(start=AsyncMock(return_value=34567), close=AsyncMock())
    state = SimpleNamespace(
        broker=broker, broker_options=[], launches=[], processes=[],
        script="import sys; sys.exit(3)",
    )

    def make_broker(command: list[str], env: object, **kwargs: Any) -> SimpleNamespace:
        state.broker_options.append(kwargs)
        return broker

    monkeypatch.setattr(proxy, "_ProxyBroker", make_broker)

    async def spawn(
        *args: Any, **kwargs: Any,
    ) -> tuple[asyncio.subprocess.Process, None]:
        state.launches.append((args, kwargs))
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", state.script, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
        )
        state.processes.append(process)
        return process, None

    monkeypatch.setattr(proxy, "spawn_in_kill_on_close_job", spawn)
    return state


def _brokered_spec() -> brokered_launch.LaunchSpec:
    return brokered_launch.parse_spec(brokered_launch.brokered_command(
        _ARGV, SSHConfig("peer", proxy_command="relay %h %p"), python="py",
    )[-1])


_NULL_STDIO: dict[str, Any] = {
    "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
}


@pytest.mark.asyncio
async def test_helper_owns_the_windows_broker_for_the_client_lifetime(windows_broker: SimpleNamespace) -> None:
    assert await brokered_launch.run(_brokered_spec(), **_NULL_STDIO) == 3
    [(args, kwargs)] = windows_broker.launches
    assert list(args[:3]) == ["ssh", "-o", "ProxyCommand=client"]
    assert list(args[-3:]) == ["--", "peer", "copilot --acp"]
    assert all(kwargs[name] == subprocess.DEVNULL for name in _NULL_STDIO)
    windows_broker.broker.start.assert_awaited_once()
    windows_broker.broker.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_helper_reaps_the_client_and_closes_the_broker(windows_broker: SimpleNamespace) -> None:
    windows_broker.script = "import time; time.sleep(60)"
    task = asyncio.ensure_future(brokered_launch.run(_brokered_spec(), **_NULL_STDIO))
    deadline = time.monotonic() + 15
    while not windows_broker.processes:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [process] = windows_broker.processes
    assert process.returncode is not None
    windows_broker.broker.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_helper_requires_job_containment_for_the_client_and_broker(
    windows_broker: SimpleNamespace,
) -> None:
    assert await brokered_launch.run(_brokered_spec(), **_NULL_STDIO) == 3
    [(_, kwargs)] = windows_broker.launches
    assert kwargs["require_job"] is True
    [options] = windows_broker.broker_options
    assert options["require_job"] is True


@pytest.mark.asyncio
async def test_ordinary_launch_keeps_its_job_policy_optional(
    windows_broker: SimpleNamespace,
) -> None:
    process = await proxy.create_ssh_subprocess(
        *_ARGV, config=SSHConfig("peer", proxy_command="relay %h %p"), **_NULL_STDIO,
    )
    assert await process.wait() == 3
    await run_process_cleanup(process)
    [(_, kwargs)] = windows_broker.launches
    assert "require_job" not in kwargs
    assert "require_job" not in windows_broker.broker_options[0]


@pytest.fixture
def failed_assignment(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Every Job assignment fails; nothing real is spawned."""
    process = Mock(pid=123, returncode=None, wait=AsyncMock(return_value=-9))
    spawn = AsyncMock(return_value=process)
    resume = Mock(return_value=True)
    monkeypatch.setattr(agent_procutil, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_procutil.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        agent_procutil, "_assign_suspended_to_kill_on_close_job", lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(agent_procutil, "_resume_suspended_process", resume)
    return SimpleNamespace(process=process, spawn=spawn, resume=resume)


@pytest.mark.asyncio
async def test_failed_client_assignment_fails_the_helper_unresumed(
    failed_assignment: SimpleNamespace,
) -> None:
    spec = brokered_launch.parse_spec(brokered_launch.brokered_command(
        _ARGV, SSHConfig("peer"), python="py",
    )[-1])
    with pytest.raises(RuntimeError, match="before child resume"):
        await brokered_launch.run(spec, **_NULL_STDIO)
    failed_assignment.spawn.assert_awaited_once()
    failed_assignment.process.kill.assert_called_once_with()
    failed_assignment.process.wait.assert_awaited_once_with()
    failed_assignment.resume.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [True, False])
async def test_broker_proxy_child_follows_the_job_policy(
    failed_assignment: SimpleNamespace, required: bool,
) -> None:
    broker = proxy._ProxyBroker(["relay"], None, require_job=required)
    if required:
        with pytest.raises(RuntimeError, match="before child resume"):
            await broker._spawn_child()
        failed_assignment.process.kill.assert_called_once_with()
        failed_assignment.resume.assert_not_called()
    else:
        assert (await broker._spawn_child())[0] is failed_assignment.process
        failed_assignment.resume.assert_called_once()


@pytest.mark.asyncio
async def test_broker_jump_hop_inherits_the_job_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    route = proxy_jump.JumpRoute(("selected-ssh", "jump"), SSHConfig("jump"), None)
    process = Mock()
    prepared = AsyncMock(return_value=process)
    monkeypatch.setattr(proxy, "_create_prepared_ssh", prepared)
    broker = proxy._ProxyBroker(list(route.argv), None, ssh_route=route, require_job=True)
    assert await broker._spawn_child() == (process, None)
    assert prepared.await_args is not None
    assert prepared.await_args.kwargs["require_job"] is True


@windows_only
@pytest.mark.asyncio
async def test_windows_failed_assignment_never_runs_the_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    marker = tmp_path / "must-not-run"
    processes: list[asyncio.subprocess.Process] = []
    original = agent_procutil.asyncio.create_subprocess_exec

    async def record(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(agent_procutil.asyncio, "create_subprocess_exec", record)
    monkeypatch.setattr(
        agent_procutil, "_assign_suspended_to_kill_on_close_job", lambda *_a, **_kw: None,
    )
    resume = Mock(return_value=True)
    monkeypatch.setattr(agent_procutil, "_resume_suspended_process", resume)
    monkeypatch.setattr(
        proxy, "prepare_windows_launch",
        AsyncMock(side_effect=lambda args, config, *_a, **_kw: (args, config)),
    )
    monkeypatch.setattr(proxy, "resolve_jump_route", AsyncMock(return_value=None))
    touch = "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()"
    spec = brokered_launch.parse_spec(brokered_launch.brokered_command(
        (sys.executable, "-c", touch, str(marker)), SSHConfig("peer"), python="py",
    )[-1])
    with pytest.raises(RuntimeError, match="before child resume"):
        await brokered_launch.run(spec, **_NULL_STDIO)
    [process] = processes
    assert process.returncode is not None
    assert not marker.exists()
    resume.assert_not_called()


_PYTHONW_SERVE = """
import asyncio, subprocess, sys
from ssh_manager import SSHConfig, brokered_launch

async def client(*argv, config, stdin, stdout, stderr, **kwargs):
    return await asyncio.create_subprocess_exec(
        sys.argv[1], "-c", sys.argv[2], stdin=stdin, stdout=stdout, stderr=stderr,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

brokered_launch._proxy.create_ssh_subprocess = client
word = brokered_launch.brokered_command(("ssh", "peer"), SSHConfig("peer"), python="py")[-1]
sys.exit(brokered_launch.main([word]))
"""


def _pythonw() -> tuple[str, dict[str, str]]:
    return (
        agent_procutil.windowless_python(require_windowless=True),
        _helper_env(**agent_procutil.windowless_python_env()),
    )


@windows_only
def test_pythonw_helper_hands_its_piped_stdio_to_the_client() -> None:
    pythonw, env = _pythonw()
    echo = (
        "import sys; data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(b'echo:' + data); "
        "sys.stderr.write('client-stderr'); sys.exit(7)"
    )
    result = subprocess.run(
        [pythonw, "-P", "-c", _PYTHONW_SERVE, sys.executable, echo],
        input=b"payload\x00\xff", capture_output=True, timeout=60, env=env,
    )
    assert result.stdout == b"echo:payload\x00\xff"
    assert b"client-stderr" in result.stderr
    assert result.returncode == 7


@windows_only
def test_pythonw_helper_reports_a_refusal_on_its_piped_stderr() -> None:
    pythonw, env = _pythonw()
    result = subprocess.run(
        [pythonw, "-P", "-m", _MODULE, "not-a-spec"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env,
    )
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"brokered launch refused" in result.stderr
