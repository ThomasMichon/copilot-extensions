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
import subprocess
import traceback
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import ssh_manager.manager as manager_mod
import ssh_manager.proxy as proxy_mod
from ssh_manager import (
    ConnectionManager,
    SSHConfig,
    UnsupportedSSHPlatformError,
    UnsupportedSSHRouteError,
)
from ssh_manager.platform import MultiplexMode, PlatformInfo

from agent_bridge.session_host import ssh_destination
from agent_bridge.session_host.endpoints import endpoint_from_ssh_config
from agent_bridge.session_host.remote_stop import STOP_MARKER
from agent_bridge.session_host.ssh_destination import (
    SshDestinationError,
    SshTransportError,
    SshTransportTimeout,
    pinned_config,
)
from agent_bridge.session_host.ssh_remote_scripts import HOME_END_MARKER, VERIFY_MATCH
from agent_bridge.session_host.ssh_transport import (
    REMOTE_DIR_SUFFIX,
    MeshSshTransport,
    SshRemoteError,
)

SECRET = "sk-SECRETtoken0123456789"
HOST = "secret-mesh-host.example"
ALIAS = f"mesh-{SECRET}"
USER = f"u-{SECRET}"
DESTINATION = {
    "hostname": HOST, "port": "22", "user": USER,
    "machine_id": "0123456789abcdef0123456789abcdef",
}
#: The ``-F`` file conftest's freeze stub names for a frozen route.
FROZEN_PROFILE_STUB = "frozen-ssh-profile.conf"
GONE = STOP_MARKER + json.dumps({"state": "gone", "reason": "host exited", "authority": "kept"})


def _record(*, legacy: bool = False) -> SimpleNamespace:
    config = pinned_config(SSHConfig(host_alias=ALIAS), DESTINATION)
    endpoint = json.loads(json.dumps(endpoint_from_ssh_config(
        config, 4242, 0, kind="ssh", reverse_forwards=[], extra={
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
        #: Replies to a transport's own commands, by command line.
        self.respond: Callable[[str], tuple[int, str]] | None = None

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
        if self.respond is not None:
            rc, out = self.respond(" ".join(args))
            return _Proc(rc, out), None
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
    """Every launch is ``ssh ... <alias>``: no user@, -l or -p override.

    Its one ``-F`` names the route's frozen profile (conftest's stub here),
    never a caller-supplied config file.
    """
    assert argv
    for args in argv:
        assert ALIAS in args
        assert not any(arg.endswith(f"@{ALIAS}") for arg in args)
        assert not {"-l", "-p"} & set(args)
        assert args.count("-F") == 1
        assert args[args.index("-F") + 1] == FROZEN_PROFILE_STUB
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
    # 4835659031, 4837667807: the stop's control master opens no forwarding,
    # agent or X11 channel or local command its profile adds.
    for option in ("ClearAllForwardings=yes", "ForwardAgent=no", "ForwardX11=no",
                   "ForwardX11Trusted=no", "PermitLocalCommand=no"):
        assert all(option in args for args in master)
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("tail", "confirmed"), [
    ("\n", True), ("\n\n", False), ("\n\t\n", False),
], ids=["one-newline", "blank-line", "whitespace-line"])
async def test_a_stop_verdict_must_be_the_exact_final_line(
    session_manager: Any, ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    tail: str, confirmed: bool,
) -> None:
    """4836253102: the stop reads the real manager's stdout untrimmed.

    ssh-manager trims trailing whitespace by default, which would turn a
    verdict followed by a blank line into a final line.
    """
    ssh.stop.stdout = GONE + tail
    record = _record()

    assert await session_manager._remote_reap_far_side(record, record.endpoint) is confirmed
    _assert_value_free(caplog, tmp_path)


def _transport_replies(verify_reply: str) -> Callable[[str], tuple[int, str]]:
    def respond(command: str) -> tuple[int, str]:
        if "__AGENT_BRIDGE_FILE_" in command:
            return 0, verify_reply
        if HOME_END_MARKER in command:
            return 0, f"/home/u\n{DESTINATION['machine_id']}\n{HOME_END_MARKER}\n"
        return 1, ""

    return respond


@pytest.mark.asyncio
@pytest.mark.parametrize(("tail", "matches"), [
    ("\n", True), ("\n\n", None), ("\n \n", None),
], ids=["one-newline", "blank-line", "whitespace-line"])
async def test_a_bundle_check_reply_must_be_exact_through_the_real_manager(
    ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    tail: str, matches: bool | None,
) -> None:
    """4836253102 sibling: the bundle check's reply is read untrimmed too."""
    ssh.respond = _transport_replies(VERIFY_MATCH + tail)
    transport = MeshSshTransport(ALIAS, manager=ConnectionManager(), source=_Profile())
    remote = f"/home/u/{REMOTE_DIR_SUFFIX}/bundle.pyz"

    if matches is None:
        with pytest.raises(SshRemoteError, match="reply is malformed"):
            await transport.verify_file(__file__, remote)
    else:
        assert await transport.verify_file(__file__, remote) is matches
    _assert_bare_alias(ssh.argv)
    _assert_value_free(caplog, tmp_path)


_FreezeRefusal = tuple[Callable[[], BaseException], type[BaseException], str]
_FREEZE_REFUSALS: dict[str, _FreezeRefusal] = {
    "proxy": (
        lambda: UnsupportedSSHRouteError(f"ProxyJump jump-{SECRET} for {USER}@{HOST}"),
        SshDestinationError,
        "the mesh SSH profile routes through a proxy or tunnel, which far-side "
        "Session Hosts do not support yet",
    ),
    # 4837147344: a Windows bridge cannot keep the frozen store private yet.
    "windows": (
        lambda: UnsupportedSSHPlatformError(f"store for {USER}@{HOST}"),
        SshDestinationError,
        "far-side Session Hosts over mesh SSH are unsupported on a Windows "
        "bridge until the frozen profile store is ACL-checked",
    ),
    # 4837147511: a freeze that outlives its deadline is a transport timeout.
    "timeout": (
        lambda: subprocess.TimeoutExpired(["ssh", "-G", f"{USER}@{HOST}", SECRET], 15),
        SshTransportTimeout,
        "freezing the mesh SSH profile timed out",
    ),
}


def _refuse_freeze(monkeypatch: pytest.MonkeyPatch, kind: str) -> tuple[type, str]:
    build, error_type, message = _FREEZE_REFUSALS[kind]

    def refuse(_config: SSHConfig, **_kwargs: Any) -> SSHConfig:
        raise build()

    monkeypatch.setattr(ssh_destination, "freeze_ssh_config", refuse)
    return error_type, message


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_FREEZE_REFUSALS))
async def test_an_unfreezable_route_is_refused_before_any_command_ssh(
    ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """4836253038, 4837147344, 4837147511: a profile whose route runs other
    ssh clients (ProxyJump or ProxyCommand), a Windows bridge and a freeze
    that times out are each refused before the transport starts any ``ssh``,
    the timeout as a transport timeout; the refusal is value-free and
    detached even inside a caller's handler (a plain ``raise`` would attach
    the exception the caller is handling)."""
    error_type, message = _refuse_freeze(monkeypatch, kind)
    transport = MeshSshTransport(ALIAS, manager=ConnectionManager(), source=_Profile())

    try:
        raise RuntimeError(f"caller failure naming {HOST}")
    except RuntimeError:
        with pytest.raises(SshDestinationError) as caught:
            await transport.run("true", timeout=30)

    assert type(caught.value) is error_type
    assert str(caught.value) == message
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert ssh.argv == []
    _assert_value_free(caplog, tmp_path)


class _SlowProfile:
    """A profile whose ``ssh -G`` outlives the resolver's timeout."""

    def get_ssh_config(self) -> SSHConfig:
        raise subprocess.TimeoutExpired(["ssh", "-G", f"{USER}@{HOST}", SECRET], 15)


@pytest.mark.asyncio
async def test_a_timed_out_profile_resolution_is_a_transport_timeout(
    ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> None:
    """4837147511 sibling: the profile's own ``ssh -G`` timing out is a
    transport timeout too, not an unresolvable profile; value-free, detached
    inside a caller's handler, and before any ``ssh`` connection."""
    transport = MeshSshTransport(ALIAS, manager=ConnectionManager(), source=_SlowProfile())

    try:
        raise RuntimeError(f"caller failure naming {HOST}")
    except RuntimeError:
        with pytest.raises(SshDestinationError) as caught:
            await transport.run("true", timeout=30)

    assert type(caught.value) is SshTransportTimeout
    assert str(caught.value) == "resolving the mesh SSH profile timed out"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert ssh.argv == []
    _assert_value_free(caplog, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_FREEZE_REFUSALS))
async def test_an_unfreezable_route_leaves_a_stop_unconfirmed_without_ssh(
    session_manager: Any, ssh: _Ssh, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """4836253038 sibling: the remote stop refuses the route the same way, and
    a Windows bridge or a timed-out freeze leaves it unconfirmed, never dead."""
    _refuse_freeze(monkeypatch, kind)
    record = _record()

    assert await session_manager._remote_reap_far_side(record, record.endpoint) is False
    assert ssh.argv == []
    rendered = _assert_value_free(caplog, tmp_path)
    assert "(the mesh SSH route cannot be frozen)" in rendered
