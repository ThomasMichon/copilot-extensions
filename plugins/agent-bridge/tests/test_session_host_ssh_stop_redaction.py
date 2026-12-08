"""A mesh Session Host stop runs ssh-manager's real manager value-free.

``_remote_reap_far_side`` asks a recorded mesh Host to stop through its own
:class:`ssh_manager.ConnectionManager`. Here that manager is the real one:
only the transport effects are faked -- the ``ssh`` launch
(``spawn_in_kill_on_close_job``), the ControlMaster socket, process-tree
termination and backoff sleeps. The recorded alias, login user, hostname
and state file all carry secret-bearing values, and no log record from any
logger at any level, formatted tracebacks included, nor the dial log may name
one, whether the stop is confirmed, its connect, command or teardown fails, or
it ends unconfirmed. Every ``ssh`` it starts targets the bare profile alias,
also for a record that still carries a login user and port. A transport's own
commands on the same real manager keep a timed-out ``ssh`` launch classified
as a timeout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ssh_manager.manager as manager_mod
import ssh_manager.proxy as proxy_mod
from ssh_manager import ConnectionManager, SSHConfig
from ssh_manager.platform import MultiplexMode, PlatformInfo

from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host.ssh_destination import SshTransportError, pinned_config
from agent_bridge.session_host.ssh_transport import REMOTE_DIR_SUFFIX, MeshSshTransport

SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
ALIAS = f"mesh-{SECRET}"
USER = f"u-{SECRET}"
DESTINATION = {
    "hostname": HOST, "port": "22", "user": USER,
    "machine_id": "0123456789abcdef0123456789abcdef",
}
GONE = STOP_MARKER + json.dumps({"state": "gone", "reason": "host exited", "authority": "kept"})


def _record(*, legacy: bool = False) -> SimpleNamespace:
    config = pinned_config(SSHConfig(host_alias=ALIAS), DESTINATION)
    endpoint = json.loads(json.dumps(endpoint_from_ssh_config(
        config, 4242, 0, kind="ssh", reverse_forwards=["4100:127.0.0.1:4100"], extra={
            "mesh_host": ALIAS, "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
            "ssh_destination": dict(DESTINATION),
        },
    )))
    if legacy:
        # Written before the login user was pinned: ssh.user/ssh.port beside
        # pins without User.
        endpoint["ssh"].update(user=USER, port=22)
        endpoint["ssh"]["extra_options"] = {"HostName": HOST, "Port": "22"}
    return SimpleNamespace(
        session_id="s1", boundary="ssh", endpoint=endpoint,
        port=4242, host_pid=111, child_pid=222, nonce="nonce",
        state_file=f"/home/u/{SECRET}/state.json",
    )


class _Proc:
    def __init__(self, returncode: int | None, stdout: str = "", stderr: str = "") -> None:
        self.pid = 4242
        self.returncode = returncode
        self._out = (stdout.encode(), stderr.encode())
        self.stderr: asyncio.StreamReader | None = None
        if stderr:
            reader = asyncio.StreamReader()
            reader.feed_data(stderr.encode())
            reader.feed_eof()
            self.stderr = reader

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        return self._out

    async def wait(self) -> int:
        return self.returncode or 0


class _Ssh:
    """Fake ``ssh`` launches whose output names the recorded values."""

    def __init__(self) -> None:
        self.argv: list[tuple[str, ...]] = []
        self.fail: dict[str, BaseException] = {}
        self.stop = SimpleNamespace(rc=0, stdout=f"{SECRET} {HOST}\n{GONE}")

    async def spawn(self, *args: str, **_kwargs: Any) -> tuple[_Proc, None]:
        self.argv.append(args)
        role = "exit" if "-O" in args else "master" if "ControlMaster=yes" in args else "exec"
        if role in self.fail:
            raise self.fail[role]
        noise = f"ssh: {USER}@{HOST} via {ALIAS}: {SECRET}"
        if role == "master":
            socket = next(a.split("=", 1)[1] for a in args if a.startswith("ControlPath="))
            Path(socket).touch()
            return _Proc(None, stderr=noise), None
        if role == "exit":
            return _Proc(0), None
        return _Proc(self.stop.rc, self.stop.stdout, noise if self.stop.rc else ""), None


@pytest.fixture
def ssh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> _Ssh:
    fake = _Ssh()
    real_sleep = asyncio.sleep

    async def no_terminate(_proc: Any, **_kwargs: Any) -> None:
        return None

    async def fast_sleep(_delay: float, *args: Any, **kwargs: Any) -> Any:
        return await real_sleep(0, *args, **kwargs)

    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path / "sockets", max_socket_path=108,
    )
    monkeypatch.setenv("SSH_MANAGER_DIAL_LOG_DIR", str(tmp_path / "dial-log"))
    monkeypatch.setattr(manager_mod, "detect_platform", lambda: platform)
    monkeypatch.setattr(proxy_mod, "spawn_in_kill_on_close_job", fake.spawn)
    monkeypatch.setattr(proxy_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(manager_mod, "_terminate_process_tree", no_terminate)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    caplog.set_level(logging.DEBUG)
    for name in ("ssh-manager", "agent-procutil", "agent_bridge", "asyncio"):
        caplog.set_level(logging.DEBUG, logger=name)
    return fake


def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(_self: ConnectionManager, socket: Path) -> None:
        raise TimeoutError(f"Socket {socket} did not appear")

    monkeypatch.setattr(ConnectionManager, "_wait_for_socket", never)


def _assert_value_free(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> str:
    parts: list[str] = []
    for record in caplog.records:
        parts.append(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            parts.append("".join(traceback.format_exception(record.exc_info[1])))
    dial_log = tmp_path / "dial-log"
    if dial_log.exists():
        parts.extend(p.read_text() for p in dial_log.rglob("*") if p.is_file())
    rendered = "\n".join(parts)
    for value in (SECRET, HOST):
        assert value not in rendered
    return rendered


def _assert_bare_alias(argv: list[tuple[str, ...]]) -> None:
    """Every launch is ``ssh ... <alias>``: no user@, -l, -p or -F override."""
    assert argv
    for args in argv:
        assert ALIAS in args
        assert not any(arg.endswith(f"@{ALIAS}") for arg in args)
        assert not {"-l", "-p", "-F"} & set(args)
        assert f"User={USER}" in args and f"HostName={HOST}" in args


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy-user-port"])
@pytest.mark.parametrize(
    ("case", "confirmed", "expected"),
    [
        ("stopped", True, "Remote Session Host stopped for session s1 (host exited)"),
        ("master_timeout", False, "Remote Session Host stop failed for session s1"),
        ("exec_launch", False, "Remote Session Host stop failed for session s1"),
        ("exec_status", False, "is unconfirmed for session s1 (stop command failed)"),
        ("exit_launch", True, "Remote Session Host stopped for session s1 (host exited)"),
    ],
)
async def test_a_mesh_stop_keeps_the_real_manager_value_free(
    session_manager: Any, ssh: _Ssh, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    case: str, confirmed: bool, expected: str, legacy: bool,
) -> None:
    """4827239388: the stop's own ``ConnectionManager`` opts in to the policy.

    Its connect, ControlMaster argv, command, retries, failures and teardown
    would otherwise log the recorded alias, user, hostname and state file.
    4832114975: each of its launches targets only the profile alias.
    """
    if case == "master_timeout":
        _no_socket(monkeypatch)
    elif case == "exec_launch":
        ssh.fail["exec"] = OSError(f"spawn failed for {USER}@{HOST}: {SECRET}")
    elif case == "exec_status":
        ssh.stop.rc = 255
    elif case == "exit_launch":
        ssh.fail["exit"] = OSError(f"exit failed for {ALIAS}: {SECRET}")

    record = _record(legacy=legacy)
    assert await session_manager._remote_reap_far_side(record, record.endpoint) is confirmed

    # The real manager launched ssh with the recorded values...
    master = [args for args in ssh.argv if "ControlMaster=yes" in args]
    assert master and any(SECRET in " ".join(args) for args in master)
    # 4835659031: the stop's control master opens no forwarding its profile adds.
    assert all("ClearAllForwardings=yes" in args for args in master)
    if case != "master_timeout":
        assert any("ControlMaster=no" in args and SECRET in " ".join(args) for args in ssh.argv)
    _assert_bare_alias(ssh.argv)
    # ...and none of them reached a log record or the dial log.
    rendered = _assert_value_free(caplog, tmp_path)
    assert expected in rendered


class _Profile:
    """The alias's resolved profile, as ``ssh -G`` would report it."""

    def get_ssh_config(self) -> SSHConfig:
        resolved = {key: DESTINATION[key] for key in ("hostname", "port", "user")}
        return SSHConfig(host_alias=ALIAS, effective_config=tuple(resolved.items()))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["master", "exec"])
async def test_a_timed_out_ssh_launch_is_a_transport_timeout(
    ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path, stage: str,
) -> None:
    """4828767970: the manager keeps a launch timeout a ``TimeoutError``.

    Under the policy the launch failure is withheld; it must still leave the
    real manager as a ``TimeoutError`` (not a ``ConnectionError``), so the
    transport reports a timeout, not a connection failure.
    """
    ssh.fail[stage] = TimeoutError(f"ssh to {USER}@{HOST} timed out: {SECRET}")
    transport = MeshSshTransport(ALIAS, manager=ConnectionManager(), source=_Profile())

    with pytest.raises(SshTransportError) as caught:
        await transport.run("true", timeout=30)

    assert str(caught.value) == "the mesh SSH Session Host command timed out"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert sum("ControlMaster=yes" in args for args in ssh.argv) == 1
    _assert_bare_alias(ssh.argv)
    _assert_value_free(caplog, tmp_path)
