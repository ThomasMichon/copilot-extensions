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
from unittest.mock import AsyncMock

import pytest

import ssh_manager
from ssh_manager import SSHConfig, brokered_launch, proxy, proxy_jump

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
    word: str, capsys: pytest.CaptureFixture[str],
) -> None:
    assert brokered_launch.main([word]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid" in captured.err
    assert "GH_TOKEN" not in captured.err


@pytest.mark.parametrize("words", [[], ["a", "b"]])
def test_helper_needs_exactly_one_spec(
    words: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    assert brokered_launch.main(words) == 2
    assert capsys.readouterr().out == ""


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
    monkeypatch.setattr(proxy, "_ProxyBroker", lambda command, env, **kwargs: broker)
    state = SimpleNamespace(
        broker=broker, launches=[], processes=[], script="import sys; sys.exit(3)",
    )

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


_NULL_STDIO = {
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
