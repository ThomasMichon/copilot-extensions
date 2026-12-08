"""Far-side mesh SSH Session Host transport and destination-pinning tests."""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time
import traceback
from dataclasses import replace
from types import SimpleNamespace
from pathlib import Path
from typing import Any, cast

import pytest
from ssh_manager import (
    ConnectionManager,
    SSHConfig,
    SSHProfileResolutionError,
    build_forward_ssh_args,
)

from agent_bridge.session_host.endpoints import (
    endpoint_from_ssh_config,
    forward_from_endpoint,
    ssh_config_from_endpoint,
)
from agent_bridge.session_host.deferred_cleanup import DeferredCleanup
from agent_bridge.session_host.ssh_destination import (
    CONTROL_OPTIONS,
    NO_FORWARDING_OPTIONS,
    SshDestinationError,
    SshEndpointError,
    SshTransportError,
    SshTransportTimeout,
    changed_fields,
    forced_options,
    machine_id_of,
    pinned_config,
    strict_port,
)
from agent_bridge.session_host.ssh_remote_scripts import (
    DIRECTORY_SAFE,
    DIRECTORY_UNSAFE,
    HOME_END_MARKER,
    IDENTITY_MISMATCH_EXIT,
    IDENTITY_MISMATCH_MARKER,
    VERIFY_UNSAFE,
    home_command,
    identity_guard,
    identity_mismatch,
    parse_home_reply,
    private_directory_check,
    private_directory_script,
    read_and_digest,
    sh_command,
)
from agent_bridge.session_host.ssh_transport import (
    REMOTE_DIR_SUFFIX,
    MeshSshTransport,
    SshRemoteError,
    far_side_ssh_supported,
    plan_ssh_auth_hooks,
    relay_spec_port,
    ssh_connection_key,
    ssh_remote_child_argv,
    ssh_remote_dir,
    ssh_transport_from_endpoint,
)
from agent_bridge.session_host.ssh_endpoint import validate_mesh_endpoint
from agent_bridge.session_host.ssh_spawner import MeshReadyTimeout, build_ssh_spawner
from agent_bridge.spawn_target import SpawnTarget

#: The ``-F`` file conftest's freeze stub names for a frozen route.
FROZEN_PROFILE_STUB = "frozen-ssh-profile.conf"

RELAY = "git-credential-relay"
MACHINE_ID = "0123456789abcdef0123456789abcdef"
#: What only the copy command contains: the helper's ``install`` mode word,
#: right after its quoted code (``'"'"'`` once wrapped in ``sh -c``).
_INSTALL = "' install "
_SIZE, _DIGEST = read_and_digest(__file__)[1:]


def _home(home: str, machine_id: str = MACHINE_ID) -> str:
    """The far side's home/machine-id reply, exactly as it prints it."""
    return f"{home}\n{machine_id}\n{HOME_END_MARKER}\n"


HOME_REPLY = (0, _home("/home/u"))
DESTINATION = {"hostname": "machine-a.example", "port": "22", "user": "u"}
#: The destination a launch records: the profile's view plus the machine id.
RECORDED = {**DESTINATION, "machine_id": MACHINE_ID}


_GUARD_PREFIX = "__agent_bridge_mid="


def _split_guard(command: str) -> tuple[str | None, str]:
    """``(identity guard line or None, the command it guards)``."""
    if command.startswith(_GUARD_PREFIX):
        guard, _newline, body = command.partition("\n")
        return guard, body
    return None, command


class _ScriptedManager:
    """ssh-manager double answering far-side commands by substring.

    The far side answers the home/machine-id read with ``home`` unless
    ``replies`` says otherwise. Every guarded command is checked against
    ``far_side`` (the machine id and home the connection really reaches): a
    guard for any other identity is refused like :func:`identity_guard` would
    refuse it, and the command never runs. ``commands`` records what was sent
    (the guard stripped, recorded in ``guards``); ``refused`` what the guard
    stopped.
    """

    def __init__(
        self, replies: dict[str, tuple[int, str]] | None = None, *,
        connect_error: Exception | None = None, stderr: dict[str, str] | None = None,
        home: tuple[int, str] | None = HOME_REPLY,
    ) -> None:
        self.replies: dict[str, tuple[int, str]] = {} if home is None else {"$HOME": home}
        self.replies.update(replies or {})
        self.stderr = dict(stderr or {})
        self.connect_error = connect_error
        self.connected: list[tuple[str, Any]] = []
        self.sources: list[Any] = []
        self.commands: list[tuple[str, str, bytes | None]] = []
        self.guards: list[str] = []
        self.refused: list[str] = []
        self.far_side: tuple[str, str] = (MACHINE_ID, "/home/u")
        self.policies: list[bool] = []

    async def ensure_connected(
        self, name: str, source: Any, forwards: Any, *, redact_diagnostics: bool = False,
    ) -> None:
        self.policies.append(redact_diagnostics)
        self.connected.append((name, forwards))
        self.sources.append(source)
        if self.connect_error is not None:
            raise self.connect_error

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        self.policies.append(redact_diagnostics)
        guard, command = _split_guard(command)
        self.commands.append((name, command, input_bytes))
        if guard is not None:
            self.guards.append(guard)
            if guard != identity_guard(*self.far_side):
                self.refused.append(command)
                return SimpleNamespace(
                    exit_code=IDENTITY_MISMATCH_EXIT, stdout="",
                    stderr=IDENTITY_MISMATCH_MARKER,
                )
        for marker, reply in self.replies.items():
            if marker in command:
                return SimpleNamespace(
                    exit_code=reply[0], stdout=reply[1], stderr=self.stderr.get(marker, ""),
                )
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


class _LocalShellManager:
    """ssh-manager double that executes far-side commands with a local ``sh``.

    The home/machine-id read is answered with ``home`` (this machine may have
    no machine id) and the identity guard is stripped; the command itself
    runs for real.
    """

    def __init__(self, home: str = "/home/u") -> None:
        self.home = home

    async def ensure_connected(
        self, name: str, source: Any, forwards: Any, *, redact_diagnostics: bool = False,
    ) -> None:
        return None

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        _guard, command = _split_guard(command)
        if HOME_END_MARKER in command:
            return SimpleNamespace(exit_code=0, stdout=_home(self.home), stderr="")
        proc = await asyncio.create_subprocess_exec(
            "sh", "-c", command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(input_bytes)
        return SimpleNamespace(
            exit_code=proc.returncode, stdout=out.decode(), stderr=err.decode(),
        )


@pytest.fixture(autouse=True)
def profile(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The ``ssh -G`` view of every alias; tests edit it to retarget the alias.

    The transport resolves only the profile name. An ``"error"`` entry makes
    resolution fail.
    """
    current = dict(DESTINATION)

    class _Profile:
        def __init__(self, host_alias: str, **_options: Any) -> None:
            self.config = SSHConfig(host_alias=host_alias)

        def get_ssh_config(self) -> SSHConfig:
            if current.get("error"):
                raise SSHProfileResolutionError(current["error"])
            return SSHConfig(
                host_alias=self.config.host_alias, effective_config=tuple(current.items()),
            )

    monkeypatch.setattr("agent_bridge.session_host.ssh_transport.SSHProfileSource", _Profile)
    return current


def _manager(fake: object) -> ConnectionManager:
    return cast(ConnectionManager, fake)


def _transport(manager: object, **kwargs: Any) -> MeshSshTransport:
    return MeshSshTransport("mesh-a", manager=_manager(manager), **kwargs)


def _ssh_target(**overrides: Any) -> SpawnTarget:
    values: dict[str, Any] = {"type": "ssh", "host": "mesh-a", "project": "proj", "cwd": "/w"}
    values.update(overrides)
    return SpawnTarget(**values)


@pytest.mark.asyncio
async def test_transport_uses_private_master_and_login_free_commands() -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)

    assert await transport.home_dir() == "/home/u"
    assert await transport.home_dir() == "/home/u"
    assert await transport.path_exists("/home/u/b.pyz") is False
    await transport.run_script("echo hi")

    # A key distinct from the interactive alias key, never carrying forwards,
    # so the far-side transport cannot tear down the mesh launch's master; it
    # covers the pinned destination, not just the alias.
    assert manager.connected
    identity = pinned_config(SSHConfig(host_alias="mesh-a"), DESTINATION).connection_identity
    key = f"session-host-ssh:mesh-a:{identity}:port=profile"
    assert all(entry == (key, []) for entry in manager.connected)
    # Every connect and command keeps ssh-manager's own diagnostics value-free.
    assert manager.policies and all(manager.policies)
    home_commands = [c for _n, c, _i in manager.commands if "$HOME" in c]
    assert len(home_commands) == 1
    assert manager.commands[-1][1:] == ("sh -s", b"echo hi")
    # Every command after the home read re-checks the verified identity in
    # the same remote invocation.
    assert manager.guards == [identity_guard(MACHINE_ID, "/home/u")] * (
        len(manager.commands) - 1
    )
    assert transport.boundary == "ssh"
    assert transport.reverse_forwards() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "home_reply",
    [
        pytest.param((0, _home("relative")), id="relative-home"),
        pytest.param((0, _home("")), id="empty-home"),
        pytest.param((0, _home("/home//u")), id="home-not-normalized"),
        pytest.param((0, _home("/home/u/../v")), id="home-dotdot"),
        pytest.param((0, _home("/")), id="home-root"),
        pytest.param((0, _home("//")), id="home-double-slash-root"),
        pytest.param((0, _home("///")), id="home-triple-slash-root"),
        pytest.param((1, _home("/home/u")), id="home-command-failed"),
        pytest.param((0, f"/home/u\n{HOME_END_MARKER}\n"), id="reply-without-machine-id-line"),
        pytest.param((0, _home("/home/u", "")), id="machine-id-empty"),
        pytest.param((0, _home("/home/u", "not-a-machine-id")), id="machine-id-invalid"),
        pytest.param((0, _home("/home/u", MACHINE_ID.upper())), id="machine-id-uppercase"),
        pytest.param((0, _home("/home/u", f" {MACHINE_ID}")), id="machine-id-leading-space"),
        pytest.param((0, _home("/home/u", f"{MACHINE_ID} ")), id="machine-id-trailing-space"),
        pytest.param((0, _home(" /home/u")), id="home-leading-space"),
        pytest.param((0, _home("/home/u/ /..")), id="home-dotdot-after-space"),
        pytest.param((0, f"/home/u\n{MACHINE_ID}\n"), id="reply-without-end-marker"),
        pytest.param(
            (0, f"/home/u\n{MACHINE_ID}\nextra\n{HOME_END_MARKER}\n"), id="reply-extra-line",
        ),
        pytest.param((0, f"/home/u\n{MACHINE_ID}\n{HOME_END_MARKER}x\n"), id="reply-bad-marker"),
    ],
)
async def test_a_launch_needs_a_verified_home_and_machine_id(
    home_reply: tuple[int, str],
) -> None:
    transport = _transport(_ScriptedManager({"$HOME": home_reply}))

    # The launch fails before it can record anything: an endpoint without a
    # machine id could not later tell this machine from another.
    with pytest.raises(SshRemoteError, match="remote home|machine id"):
        await transport.home_dir()
    assert transport.destination() == {}
    assert "ssh_destination" not in transport.endpoint_extra()


@pytest.mark.asyncio
async def test_a_trailing_slash_home_is_normalized() -> None:
    transport = _transport(_ScriptedManager({"$HOME": (0, _home("/home/u/"))}))

    assert await transport.home_dir() == "/home/u"
    assert ssh_remote_dir("/home/u") == f"/home/u/{REMOTE_DIR_SUFFIX}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("printed", "home"),
    [
        pytest.param("/home/u ", "/home/u ", id="trailing-space-kept"),
        pytest.param("/home/u /", "/home/u ", id="space-then-slash"),
        pytest.param("/home/a b", "/home/a b", id="inner-space-kept"),
        pytest.param("/home/u\t", "/home/u\t", id="trailing-tab-kept"),
    ],
)
async def test_a_home_is_used_exactly_as_printed(printed: str, home: str) -> None:
    # ssh-manager drops trailing whitespace from stdout; the end marker keeps
    # the home line intact, and only one documented trailing / is dropped.
    transport = _transport(_ScriptedManager({"$HOME": (0, _home(printed))}))

    assert await transport.home_dir() == home
    assert ssh_remote_dir(home) == f"{home}/{REMOTE_DIR_SUFFIX}"


@pytest.mark.parametrize("home", ["/", "//", "", "home/u", "/home/u/"])
def test_a_host_directory_is_never_derived_from_the_root_or_a_bad_home(home: str) -> None:
    # A home of / would put the Host's state at /.cache, outside any user's home.
    with pytest.raises(ValueError):
        ssh_remote_dir(home)


@pytest.mark.asyncio
async def test_every_connection_pins_the_destination_resolved_at_launch(
    profile: dict[str, str],
) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)
    await transport.home_dir()
    profile["hostname"] = "machine-b.example"  # retargeted while the Host runs

    await transport.run("true")
    endpoint = endpoint_from_ssh_config(transport.ssh_config(), 4242, 5555, kind="ssh")

    # The master, later commands and any forward rebuilt from the endpoint
    # all keep reaching the machine the launch resolved.
    assert transport.ssh_config().extra_options == {
        "HostName": "machine-a.example", "Port": "22", "User": "u",
    }
    assert forward_from_endpoint(endpoint)._config.extra_options == {
        "HostName": "machine-a.example", "Port": "22", "User": "u",
    }
    assert transport.endpoint_extra()["ssh_destination"] == {
        **DESTINATION, "machine_id": MACHINE_ID,
    }


@pytest.mark.asyncio
async def test_the_route_is_frozen_from_the_view_its_destination_was_read_from(
    profile: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837668134: one profile resolution feeds both the pins and the frozen
    copy, so a ``Match exec`` that answers differently later cannot split them."""
    from agent_bridge.session_host import ssh_destination

    seen: list[Any] = []

    def freeze(config: SSHConfig, **kwargs: Any) -> SSHConfig:
        seen.append(kwargs.get("resolved"))
        return replace(config, config_file="/frozen/x.conf")

    monkeypatch.setattr(ssh_destination, "freeze_ssh_config", freeze)
    transport = _transport(_ScriptedManager({"$HOME": HOME_REPLY}))
    await transport.home_dir()

    assert seen == [tuple(DESTINATION.items())]
    assert transport.endpoint_extra()["ssh_destination"] == {
        **DESTINATION, "machine_id": MACHINE_ID,
    }


@pytest.mark.asyncio
async def test_a_launch_needs_a_resolvable_destination(profile: dict[str, str]) -> None:
    profile["error"] = "no such host"
    transport = _transport(_ScriptedManager({"$HOME": HOME_REPLY}))

    with pytest.raises(SshDestinationError):
        await transport.home_dir()
    assert transport.endpoint_extra() == {"mesh_host": "mesh-a"}


@pytest.mark.asyncio
async def test_endpoint_pins_the_resolved_login_user() -> None:
    transport = _transport(_ScriptedManager({"$HOME": HOME_REPLY}))
    assert transport.ssh_config().user is None
    await transport.home_dir()

    endpoint = endpoint_from_ssh_config(transport.ssh_config(), 4321, 5555, kind="ssh")
    reap_cfg = ssh_config_from_endpoint(endpoint)

    # A restarted bridge reaches the same account the launch resolved, even
    # if the alias's configured user changes afterwards: the -o User pin wins
    # over the profile, and the target stays the bare alias.
    assert reap_cfg.user is None
    assert reap_cfg.extra_options["User"] == "u"
    assert reap_cfg.ssh_target == "mesh-a"


@pytest.mark.asyncio
async def test_transports_for_different_machines_never_share_a_master(
    profile: dict[str, str],
) -> None:
    manager = _ScriptedManager()
    first = _transport(manager)
    same = _transport(manager)
    other_alias = MeshSshTransport("mesh-b", manager=_manager(manager))
    for transport in (first, same, other_alias):
        await transport.run("true")
    # The same alias, once its profile resolves another port, user or host.
    for field, value in (("port", "2222"), ("user", "v"), ("hostname", "machine-b.example")):
        profile.update(DESTINATION)
        profile[field] = value
        await _transport(manager).run("true")

    # ensure_connected replaces a master whose key is reused with another
    # connection identity, so overlapping transports for different machines
    # must not share a key; identical connections still share one master.
    keys = [name for name, _forwards in manager.connected]
    assert keys[0] == keys[1]
    assert len(set(keys)) == 5


@pytest.mark.asyncio
async def test_unreachable_host_is_an_inconclusive_connection_error() -> None:
    transport = _transport(_ScriptedManager(connect_error=ConnectionError("down")))

    with pytest.raises(SshTransportError) as caught:
        await transport.run("true")
    assert isinstance(caught.value, ConnectionError)
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("sh") is None,
    reason="needs a POSIX shell and POSIX file modes",
)
async def test_push_file_installs_private_file_atomically(tmp_path: Path) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes")
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    await transport.push_file(str(payload), str(dest))
    await transport.push_file(str(payload), str(dest))

    assert dest.read_bytes() == b"bundle-bytes"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700
    assert [p.name for p in dest.parent.iterdir()] == ["bundle.pyz"]
    assert await transport.path_exists(str(dest)) is True


@pytest.mark.asyncio
async def test_push_file_failure_raises() -> None:
    transport = _transport(_ScriptedManager({_INSTALL: (1, "")}))

    with pytest.raises(SshRemoteError, match="bundle copy"):
        await transport.push_file(__file__, "/home/u/x")


_BAD_REMOTE_PATHS = [
    pytest.param("", id="empty"),
    pytest.param("bundle.pyz", id="bare-name"),
    pytest.param("cache/bundle.pyz", id="relative"),
    pytest.param("/", id="root"),
    pytest.param("//cache/bundle.pyz", id="double-slash-prefix"),
    pytest.param("/home/u/../v/bundle.pyz", id="dotdot"),
    pytest.param("/home/u/./bundle.pyz", id="dot"),
    pytest.param("/home/u//bundle.pyz", id="repeated-slash"),
    pytest.param("/home/u/cache/", id="trailing-slash"),
    pytest.param("/home/u/bundle\n.pyz", id="newline"),
    pytest.param("/home/u/bundle\x00.pyz", id="nul"),
    pytest.param(7, id="non-string"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_path", _BAD_REMOTE_PATHS)
async def test_remote_paths_must_be_absolute_and_normalized(remote_path: Any) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)

    with pytest.raises(ValueError):
        await transport.push_file(__file__, remote_path)
    with pytest.raises(ValueError):
        await transport.path_exists(remote_path)
    with pytest.raises(ValueError):
        await transport.verify_file(__file__, remote_path)
    assert manager.commands == []
    assert manager.connected == []


@pytest.mark.asyncio
async def test_push_file_refuses_a_file_directly_below_root() -> None:
    manager = _ScriptedManager()
    transport = _transport(manager)

    # Its parent would be "/", which push_file would otherwise chmod 0700.
    with pytest.raises(ValueError, match="below /"):
        await transport.push_file(__file__, "/bundle.pyz")
    assert manager.commands == []


@pytest.mark.asyncio
async def test_remote_paths_are_shell_quoted() -> None:
    manager = _ScriptedManager()
    transport = _transport(manager)
    path = "/home/u/odd dir/$(touch x)/b;c.pyz"

    await transport.path_exists(path)
    await transport.push_file(__file__, path)
    with pytest.raises(SshRemoteError):
        await transport.verify_file(__file__, path)

    # The first command reads the home and machine id the others re-check.
    assert HOME_END_MARKER in manager.commands[0][1]
    exists = manager.commands[1][1]
    # The copy and check scripts run under ``sh -c`` as one quoted word.
    shell, flag, push = shlex.split(manager.commands[2][1])
    assert (shell, flag) == ("sh", "-c")
    assert "'/home/u/odd dir/$(touch x)/b;c.pyz'" in exists
    # The helper gets the directory and the file name as separate words.
    assert push.endswith(f" install '/home/u/odd dir/$(touch x)' 'b;c.pyz' {_SIZE} {_DIGEST}\n")
    shell, flag, verify = shlex.split(manager.commands[3][1])
    assert (shell, flag) == ("sh", "-c")
    # The directory is made private before the cached bundle is trusted.
    assert verify.endswith(f" verify '/home/u/odd dir/$(touch x)' 'b;c.pyz' {_SIZE} {_DIGEST}\n")
    assert push.count("$(touch x)") == verify.count("$(touch x)") == 1


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"ssh_shell": "bash"}, True),
        ({"ssh_shell": "sh"}, True),
        ({"ssh_shell": "zsh"}, True),
        # A hook needing a credential relay cannot use a far-side Host yet.
        ({"auth_hooks": [{"name": RELAY, "local_port": 4100}]}, False),
        ({"auth_hooks": [{"name": RELAY, "local_port": 0, "env": {"E": "1"}}]}, True),
        ({"ssh_shell": "pwsh"}, False),
        ({"ssh_shell": "powershell"}, False),
        ({"ssh_shell": "cmd"}, False),
        ({"ssh_shell": "fish"}, False),
        ({"elevated": True}, False),
        ({"host": None}, False),
        ({"type": "command"}, False),
        ({"auth_hooks": [{"name": "other", "local_port": 5000}]}, False),
        # Malformed input keeps a bridge-machine Host; it never raises.
        ({"auth_hooks": [{"name": RELAY, "local_port": "4100"}]}, False),
        ({"auth_hooks": [{"name": "env-only", "env": {"Y": "2"}}]}, True),
        ({"auth_hooks": [{"name": RELAY, "local_port": True}]}, False),
        ({"auth_hooks": [{"name": RELAY, "local_port": "abc"}]}, False),
        ({"auth_hooks": [{"name": RELAY, "local_port": 70000}]}, False),
        ({"auth_hooks": ["hook"]}, False),
        ({"auth_hooks": {"name": RELAY}}, False),
        ({"auth_hooks": [{"name": "env-only", "env": ["Y=2"]}]}, False),
        ({"ssh_shell": ["bash"]}, False),
        ({"host": "-oProxyCommand=x"}, False),
        ({"host": "mesh a"}, False),
        ({"host": 7}, False),
    ],
)
def test_far_side_support_predicate(overrides: Any, expected: Any) -> None:
    assert far_side_ssh_supported(_ssh_target(**overrides)) is expected


def test_child_argv_uses_target_login_shell() -> None:
    assert ssh_remote_child_argv("exec x", _ssh_target(ssh_shell="zsh")) == [
        "zsh", "-lc", "exec x",
    ]
    with pytest.raises(ValueError):
        ssh_remote_child_argv("x", _ssh_target(ssh_shell="pwsh"))


def test_auth_plan_maps_relay_to_supervised_specs() -> None:
    hooks: list[dict[str, Any]] = [
        {"name": RELAY, "local_port": 4100, "remote_port": 4100,
         "env": {"LC_GIT_CREDENTIAL_RELAY": "4100"}},
        {"name": "other", "local_port": 5000, "env": {"X": "1"}},
        {"name": RELAY, "local_port": 4200, "remote_port": 4200},
        {"name": "env-only", "env": {"Y": "2"}},
    ]

    plan = plan_ssh_auth_hooks(hooks, port_alive=lambda port: port == 4100)

    assert plan.reverse_forwards == ("4100:127.0.0.1:4100",)
    assert plan.dead_ports == (4200,)
    assert plan.unsupported_hooks == ("other",)
    assert plan.env == {"LC_GIT_CREDENTIAL_RELAY": "4100", "X": "1", "Y": "2"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [(22, 22), ("2222", 2222), (1, 1), (65535, 65535), ("65535", 65535),
     (True, None), (False, None), (1.0, None), ("0123", None), (" 22", None),
     ("22 ", None), ("+22", None), ("-1", None), ("abc", None), ("", None),
     ("\u0662\u0662", None), ("100000", None), (0, None), (65536, None), (-1, None),
     ([22], None), ({"port": 22}, None), (None, None)],
)
def test_strict_port(value: object, expected: int | None) -> None:
    assert strict_port(value) == expected


#: Malformed hooks: each is reported unsupported and its environment dropped.
_MALFORMED_HOOKS: list[Any] = [
    pytest.param({"name": RELAY, "local_port": True, "env": {"E": "1"}}, id="bool-port"),
    pytest.param({"name": RELAY, "local_port": 4100.0, "env": {"E": "1"}}, id="float-port"),
    pytest.param({"name": RELAY, "local_port": "abc", "env": {"E": "1"}}, id="text-port"),
    pytest.param({"name": RELAY, "local_port": "0123", "env": {"E": "1"}}, id="padded-port"),
    pytest.param({"name": RELAY, "local_port": 70000, "env": {"E": "1"}}, id="port-too-big"),
    pytest.param({"name": RELAY, "local_port": -1, "env": {"E": "1"}}, id="negative-port"),
    pytest.param({"name": RELAY, "local_port": [4100], "env": {"E": "1"}}, id="list-port"),
    pytest.param(
        {"name": RELAY, "local_port": 4100, "remote_port": "x", "env": {"E": "1"}},
        id="bad-remote-port",
    ),
    pytest.param(
        {"name": RELAY, "local_port": 4100, "remote_port": False, "env": {"E": "1"}},
        id="bool-remote-port",
    ),
    pytest.param({"name": RELAY, "local_port": 4100, "env": ["E=1"]}, id="env-list"),
    pytest.param({"name": RELAY, "local_port": 4100, "env": {"E-1": "1"}}, id="env-key"),
    pytest.param({"name": RELAY, "local_port": 4100, "env": {7: "1"}}, id="env-key-type"),
    pytest.param({"name": RELAY, "local_port": 4100, "env": {"E": True}}, id="env-bool"),
    pytest.param({"name": RELAY, "local_port": 4100, "env": {"E": ["1"]}}, id="env-list-value"),
    pytest.param({"name": RELAY, "local_port": 4100, "env": {"E": "a\0b"}}, id="env-nul"),
    pytest.param({"name": 7, "local_port": 4100, "env": {"E": "1"}}, id="name-type"),
    pytest.param("hook", id="not-a-mapping"),
    pytest.param(None, id="null-hook"),
]


@pytest.mark.parametrize("hook", _MALFORMED_HOOKS)
def test_malformed_auth_hooks_are_reported_unsupported_and_never_raise(hook: Any) -> None:
    plan = plan_ssh_auth_hooks([hook], port_alive=lambda _port: True)

    assert plan.unsupported_hooks
    assert plan.reverse_forwards == ()
    assert plan.dead_ports == ()
    assert "E" not in (plan.env or {})
    assert far_side_ssh_supported(_ssh_target(auth_hooks=[hook])) is False


@pytest.mark.parametrize(
    ("hook", "spec"),
    [
        pytest.param({"name": RELAY, "local_port": "4100"}, "4100:127.0.0.1:4100", id="text"),
        pytest.param({"name": RELAY, "local_port": 4100, "remote_port": 0},
                     "4100:127.0.0.1:4100", id="remote-zero-is-same"),
        pytest.param({"name": RELAY, "local_port": 4100, "remote_port": None},
                     "4100:127.0.0.1:4100", id="remote-null-is-same"),
        pytest.param({"name": RELAY, "local_port": 4100, "remote_port": "4100"},
                     "4100:127.0.0.1:4100", id="remote-text"),
        pytest.param({"name": RELAY, "local_port": 0, "env": {"E": 7}}, None, id="env-only-zero"),
        pytest.param({"name": RELAY, "local_port": None}, None, id="env-only-null"),
        pytest.param({"env": {"E": "1"}}, None, id="unnamed-env-only"),
    ],
)
def test_well_formed_auth_hooks_are_planned(hook: dict[str, Any], spec: str | None) -> None:
    plan = plan_ssh_auth_hooks([hook], port_alive=lambda _port: True)

    assert plan.unsupported_hooks == ()
    assert plan.reverse_forwards == (() if spec is None else (spec,))
    assert all(isinstance(value, str) for value in (plan.env or {}).values())


@pytest.mark.parametrize(
    ("spec", "expected"),
    [("4100:127.0.0.1:4100", 4100), ("4100:127.0.0.1:4200", None),
     ("4100:localhost:4100", None), ("0:127.0.0.1:0", None), ("x:127.0.0.1:x", None),
     ("4100:127.0.0.1:4100:1", None), (4100, None), (None, None),
     ("04100:127.0.0.1:04100", None)],
)
def test_relay_spec_port(spec: object, expected: int | None) -> None:
    assert relay_spec_port(spec) == expected


@pytest.mark.parametrize(
    "kwargs",
    [{"host_alias": ""}, {"host_alias": "-oProxyCommand=x"}, {"host_alias": "mesh a"},
     {"host_alias": "u@mesh-a"}],
)
def test_transport_rejects_malformed_connection_arguments(kwargs: dict[str, Any]) -> None:
    values: dict[str, Any] = {"host_alias": "mesh-a", **kwargs}
    alias = values.pop("host_alias")

    with pytest.raises(ValueError):
        MeshSshTransport(alias, manager=_manager(_ScriptedManager()), **values)


def test_a_transport_takes_no_credential_relays() -> None:
    # A relay's reverse forward would ride a connection nothing holds to the
    # verified machine, so a mesh transport has no way to carry one.
    with pytest.raises(TypeError):
        MeshSshTransport(  # type: ignore[call-arg]
            "mesh-a", manager=_manager(_ScriptedManager()),
            reverse_forwards=["4100:127.0.0.1:4100"],
        )


@pytest.mark.asyncio
async def test_launch_endpoint_records_destination_and_remote_dir() -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)

    transport.remote_dir = ssh_remote_dir(await transport.home_dir())

    assert transport.remote_dir == f"/home/u/{REMOTE_DIR_SUFFIX}"
    assert transport.endpoint_extra() == {
        "mesh_host": "mesh-a", "remote_dir": f"/home/u/{REMOTE_DIR_SUFFIX}",
        "ssh_destination": {**DESTINATION, "machine_id": MACHINE_ID},
    }
    # The endpoint helper below records exactly what a launch does.
    launched = endpoint_from_ssh_config(
        transport.ssh_config(), 4242, 5555, kind="ssh",
        reverse_forwards=transport.reverse_forwards(), extra=transport.endpoint_extra(),
    )
    assert launched == _endpoint()


def _endpoint(
    *, hostname: str = "machine-a.example", machine_id: str = MACHINE_ID,
) -> dict[str, Any]:
    """The endpoint a launch records (see test_launch_endpoint_records_destination_and_remote_dir)."""
    destination = {**DESTINATION, "hostname": hostname, "machine_id": machine_id}
    config = pinned_config(SSHConfig(host_alias="mesh-a"), destination)
    remote_dir = f"/home/u/{REMOTE_DIR_SUFFIX}"
    return endpoint_from_ssh_config(
        config, 4242, 5555, kind="ssh", reverse_forwards=[],
        extra={"mesh_host": "mesh-a", "remote_dir": remote_dir, "ssh_destination": destination},
    )


def _rebuilt(manager: object, endpoint: dict[str, Any] | None = None) -> MeshSshTransport:
    return ssh_transport_from_endpoint(
        endpoint if endpoint is not None else _endpoint(), manager=_manager(manager),
    )


def test_endpoint_round_trip_rebuilds_transport_and_forward() -> None:
    endpoint = json.loads(json.dumps(_endpoint()))

    rebuilt = _rebuilt(_ScriptedManager(), endpoint)
    forward = forward_from_endpoint(endpoint)

    assert rebuilt.host_alias == "mesh-a"
    assert rebuilt.reverse_forwards() == []
    assert rebuilt.remote_dir == f"/home/u/{REMOTE_DIR_SUFFIX}"
    assert forward._config.host_alias == "mesh-a"
    assert (forward._remote_port, forward.local_port) == (4242, 5555)
    with pytest.raises(ValueError):
        ssh_transport_from_endpoint({**endpoint, "kind": "codespace"})


@pytest.mark.asyncio
async def test_a_supported_profile_round_trips_through_the_endpoint() -> None:
    # Everything the control master connected with reaches the exported
    # config, the endpoint, the rebuilt transport and the rebuilt forward.
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)
    transport.remote_dir = ssh_remote_dir(await transport.home_dir())
    master = manager.sources[0].get_ssh_config()
    exported = transport.ssh_config()
    endpoint = json.loads(json.dumps(endpoint_from_ssh_config(
        exported, 4242, 5555, kind="ssh", extra=transport.endpoint_extra(),
    )))

    rebuilt_manager = _ScriptedManager({"$HOME": HOME_REPLY})
    rebuilt = _rebuilt(rebuilt_manager, endpoint)
    assert await rebuilt.run("echo probe") == (0, "", "")
    from_endpoint = ssh_config_from_endpoint(endpoint)
    forward = forward_from_endpoint(endpoint)

    for config in (exported, rebuilt.ssh_config(), from_endpoint, forward._config):
        assert (config.host_alias, config.user, config.port, config.config_file) == (
            "mesh-a", None, None, None,
        )
        assert config.ssh_target == "mesh-a"
        assert config.extra_options == {
            "HostName": "machine-a.example", "Port": "22", "User": "u",
        }
        assert (config.hostname, config.identity_file, config.proxy_command) == (
            None, None, None,
        )
    # The master differs only by clearing forwardings and running the
    # route's frozen profile.
    assert (master.host_alias, master.user, master.port, master.config_file) == (
        "mesh-a", None, None, FROZEN_PROFILE_STUB,
    )
    assert master.extra_options == {**exported.extra_options, **NO_FORWARDING_OPTIONS}
    assert ssh_connection_key(rebuilt.ssh_config()) == ssh_connection_key(exported)


@pytest.mark.asyncio
async def test_rebuilt_transport_pins_the_recorded_destination(profile: dict[str, str]) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    rebuilt = _rebuilt(manager)

    assert await rebuilt.run("echo probe") == (0, "", "")

    assert rebuilt.ssh_config().extra_options == {
        "HostName": "machine-a.example", "Port": "22", "User": "u",
    }
    assert rebuilt.endpoint_extra()["ssh_destination"] == _endpoint()["ssh_destination"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "home_reply"),
    [
        pytest.param({"hostname": "machine-b.example"}, HOME_REPLY, id="alias-retargeted"),
        pytest.param({"port": "2222"}, HOME_REPLY, id="port-changed"),
        pytest.param({"user": "someone-else"}, HOME_REPLY, id="user-changed"),
        pytest.param({"hostname": "mesh-a"}, HOME_REPLY, id="host-block-removed"),
        pytest.param({"error": "bad config"}, HOME_REPLY, id="profile-unresolvable"),
        pytest.param({}, (0, f"/home/u\n{'f' * 32}\n"), id="machine-id-changed"),
        pytest.param({}, (0, "/home/u\n"), id="machine-id-unreadable"),
        pytest.param({}, (0, "/home/u\nnot-a-machine-id\n"), id="machine-id-invalid"),
        pytest.param({}, (0, _home("/home/v")), id="home-changed"),
        pytest.param({}, (0, _home("/home//u")), id="home-not-normalized"),
        pytest.param({}, (0, _home("/")), id="home-root"),
        pytest.param({}, (0, _home("//")), id="home-double-slash-root"),
        pytest.param({}, (1, ""), id="home-unreadable"),
    ],
)
async def test_a_rebuilt_transport_never_runs_on_another_machine(
    profile: dict[str, str], change: dict[str, str], home_reply: tuple[int, str],
) -> None:
    profile.update(change)  # the alias drifted between launch and restart
    manager = _ScriptedManager({"$HOME": home_reply})

    # The replacement machine would answer the inspection as if the Host were
    # gone; drift is inconclusive instead and the command never runs.
    with pytest.raises(SshDestinationError):
        await _rebuilt(manager).run("echo probe")
    assert not any("echo probe" in command for _n, command, _i in manager.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [
        pytest.param(None, id="missing"),
        pytest.param({"hostname": "machine-a.example", "user": "u"}, id="no-port"),
        pytest.param({**RECORDED, "port": "x"}, id="bad-port"),
        pytest.param({**DESTINATION, "machine_id": "not-an-id"}, id="bad-machine-id"),
        pytest.param(DESTINATION, id="no-machine-id"),
        pytest.param({**DESTINATION, "machine_id": ""}, id="empty-machine-id"),
        pytest.param({**DESTINATION, "machine_id": 7}, id="non-string-machine-id"),
        pytest.param({**DESTINATION, "machine_id": None}, id="null-machine-id"),
        pytest.param({**RECORDED, "hostname": 7}, id="non-string"),
        pytest.param({**RECORDED, "hostname": "machine a"}, id="hostname-space"),
        pytest.param({**RECORDED, "user": "u\n"}, id="user-newline"),
        pytest.param({**RECORDED, "port": "0022"}, id="padded-port"),
        pytest.param({**RECORDED, "port": 22}, id="int-port"),
        pytest.param({**RECORDED, "port": True}, id="bool-port"),
        pytest.param({**RECORDED, "hostkeyalias": ["a"]}, id="hostkeyalias-type"),
        pytest.param(["machine-a.example", "22"], id="wrong-shape"),
    ],
)
async def test_a_rebuilt_transport_without_a_valid_destination_never_connects(
    destination: Any,
) -> None:
    endpoint = _endpoint()
    if destination is None:
        endpoint.pop("ssh_destination")
    else:
        endpoint["ssh_destination"] = destination
    manager = _ScriptedManager({"$HOME": HOME_REPLY})

    with pytest.raises(SshDestinationError):
        await _rebuilt(manager, endpoint).run("echo probe")
    assert manager.connected == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "remote_dir",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param(f"home/u/{REMOTE_DIR_SUFFIX}", id="relative"),
        pytest.param(f"/home/v/{REMOTE_DIR_SUFFIX}", id="other-home"),
    ],
)
async def test_a_rebuilt_transport_needs_the_recorded_host_directory(
    remote_dir: str | None,
) -> None:
    endpoint = _endpoint()
    if remote_dir is None:
        endpoint.pop("remote_dir")
    else:
        endpoint["remote_dir"] = remote_dir
    manager = _ScriptedManager({"$HOME": HOME_REPLY})

    with pytest.raises(SshDestinationError):
        await _rebuilt(manager, endpoint).run("echo probe")
    assert not any("echo probe" in command for _n, command, _i in manager.commands)


@pytest.mark.asyncio
async def test_refresh_returns_the_launch_pinned_config(profile: dict[str, str]) -> None:
    transport = _transport(_ScriptedManager({"$HOME": HOME_REPLY}))
    await transport.home_dir()
    source = transport._source
    pinned = source.get_ssh_config()
    profile["hostname"] = "machine-b.example"  # retargeted after the launch

    # ssh-manager calls refresh() before a reconnect: it keeps the pinned
    # destination rather than following the retargeted alias.
    assert source.refresh() is pinned
    assert source.refresh().extra_options["HostName"] == "machine-a.example"


def test_connection_key_keeps_an_unset_port_apart_from_port_22() -> None:
    unset = SSHConfig(host_alias="mesh-a", user="u")
    explicit = SSHConfig(host_alias="mesh-a", user="u", port=22)

    # connection_identity alone collapses the two, but an unset port lets the
    # profile pick (for example 2222) while an explicit 22 overrides it.
    assert unset.connection_identity == explicit.connection_identity
    assert ssh_connection_key(unset) != ssh_connection_key(explicit)
    assert ssh_connection_key(unset) == ssh_connection_key(SSHConfig(host_alias="mesh-a", user="u"))
    assert ssh_connection_key(SSHConfig(host_alias="mesh-a", user="u", config_file="/cfg/b")) not in {
        ssh_connection_key(unset), ssh_connection_key(explicit),
    }
    # A mesh transport's own config is the bare alias with pins.
    bare = pinned_config(SSHConfig(host_alias="mesh-a"), DESTINATION)
    assert ssh_connection_key(bare) == f"{bare.connection_identity}:port=profile"


def test_connection_key_rejects_an_invalid_port() -> None:
    for port in (True, 0, 65536, -1, cast(Any, "22"), cast(Any, 1.5)):
        with pytest.raises(SshEndpointError):
            ssh_connection_key(SSHConfig(host_alias="mesh-a", user="u", port=port))


def _with(path: str, value: Any) -> dict[str, Any]:
    endpoint = json.loads(json.dumps(_endpoint()))
    *parents, leaf = path.split(".")
    node = endpoint
    for parent in parents:
        node = node[parent]
    if value is _DROP:
        node.pop(leaf, None)
    else:
        node[leaf] = value
    return cast(dict[str, Any], endpoint)


_DROP = object()


@pytest.mark.parametrize(
    ("path", "value", "field"),
    [
        ("ssh", _DROP, "ssh"), ("ssh", None, "ssh"), ("ssh", ["mesh-a"], "ssh"),
        ("ssh.host_alias", _DROP, "ssh.host_alias"), ("ssh.host_alias", "", "ssh.host_alias"),
        ("ssh.host_alias", 7, "ssh.host_alias"), ("ssh.host_alias", "-oX", "ssh.host_alias"),
        ("ssh.host_alias", "mesh a", "ssh.host_alias"),
        ("ssh.host_alias", "u@mesh-a", "ssh.host_alias"),
        ("ssh.host_alias", "mesh-a:22", "ssh.host_alias"),
        ("ssh.user", "", "ssh.user"), ("ssh.user", 7, "ssh.user"),
        ("ssh.user", ["u"], "ssh.user"), ("ssh.user", "u\nv", "ssh.user"),
        ("ssh.port", "invalid", "ssh.port"), ("ssh.port", True, "ssh.port"),
        ("ssh.port", 22.0, "ssh.port"), ("ssh.port", 0, "ssh.port"),
        ("ssh.port", 65536, "ssh.port"), ("ssh.port", "0022", "ssh.port"),
        ("ssh.port", [22], "ssh.port"), ("ssh.port", {"p": 22}, "ssh.port"),
        ("ssh.config_file", 7, "ssh.config_file"), ("ssh.config_file", "", "ssh.config_file"),
        ("ssh.config_file", "/c\nfg", "ssh.config_file"),
        ("ssh.config_file", "/cfg/mesh", "ssh.config_file"),
        # Only the supported profile surface is ever recorded (D narrowing).
        ("ssh.hostname", "machine-b.example", "ssh.hostname"),
        ("ssh.identity_file", "/home/u/.ssh/other", "ssh.identity_file"),
        ("ssh.proxy_command", "nc machine-b.example 22", "ssh.proxy_command"),
        ("ssh.extra_options", {"Compression": "yes"}, "ssh.extra_options"),
        ("ssh.extra_options", {"IdentityFile": "/home/u/.ssh/other"}, "ssh.extra_options"),
        ("ssh.extra_options", {"Host Name": "machine-b.example"}, "ssh.extra_options"),
        ("ssh.extra_options", ["HostName"], "ssh.extra_options"),
        ("ssh.extra_options", "HostName=machine-b.example", "ssh.extra_options"),
        # The serialized pins must be exactly those the recorded destination
        # derives: a second machine, a missing, malformed, duplicated or
        # non-string pin is refused rather than followed.
        ("ssh.extra_options.HostName", "machine-b.example", "ssh.extra_options"),
        ("ssh.extra_options.HostName", "MACHINE-A.example", "ssh.extra_options"),
        ("ssh.extra_options.Port", _DROP, "ssh.extra_options"),
        ("ssh.extra_options.HostName", _DROP, "ssh.extra_options"),
        ("ssh.extra_options.Port", "x", "ssh.extra_options"),
        ("ssh.extra_options.Port", "2222", "ssh.extra_options"),
        ("ssh.extra_options.Port", 22, "ssh.extra_options"),
        ("ssh.extra_options.hostname", "machine-a.example", "ssh.extra_options"),
        ("ssh.extra_options.hostname", "machine-b.example", "ssh.extra_options"),
        ("ssh.extra_options.HostKeyAlias", "machine-b.example", "ssh.extra_options"),
        ("ssh.extra_options.User", "v", "ssh.extra_options"),
        ("ssh.extra_options.user", "u", "ssh.extra_options"),
        ("ssh.extra_options.HostName", "machine-a.example\nPort 2222", "ssh.extra_options"),
        ("ssh.extra_options", {}, "ssh.extra_options"),
        ("ssh.extra_options", _DROP, "ssh.extra_options"),
        ("ssh.extra_options", None, "ssh.extra_options"),
        # A legacy login user or port is accepted only when it equals the
        # recorded destination; the record itself is mandatory.
        ("ssh.user", "v", "ssh.user"), ("ssh.port", 2222, "ssh.port"),
        ("ssh.port", "2222", "ssh.port"),
        ("ssh_destination", _DROP, "ssh_destination"),
        ("ssh_destination", None, "ssh_destination"),
        ("ssh_destination.machine_id", _DROP, "ssh_destination"),
        ("ssh_destination.port", "0022", "ssh_destination"),
        ("ssh_destination", ["machine-b.example", "22"], "ssh_destination"),
        ("reverse_forwards", "4100:127.0.0.1:4100", "reverse_forwards"),
        ("reverse_forwards", {"a": 1}, "reverse_forwards"),
        # A mesh launch never records a relay, so even a well-formed one is
        # refused rather than rebuilt.
        ("reverse_forwards", ["4100:127.0.0.1:4100"], "credential relays"),
        ("reverse_forwards", [4100], "credential relays"),
        ("reverse_forwards", ["4100:0.0.0.0:4100"], "credential relays"),
        ("remote_dir", 7, "remote_dir"), ("remote_dir", ["/home/u"], "remote_dir"),
        ("remote_dir", False, "remote_dir"), ("remote_dir", "/home/u/../v", "remote_dir"),
        ("kind", "codespace", "endpoint"), ("kind", _DROP, "endpoint"),
    ],
)
def test_malformed_endpoint_fields_are_inconclusive_and_value_free(
    path: str, value: Any, field: str,
) -> None:
    with pytest.raises(SshEndpointError) as caught:
        _rebuilt(_ScriptedManager(), _with(path, value))

    error = caught.value
    assert isinstance(error, ValueError) and isinstance(error, ConnectionError)
    assert isinstance(error, SshDestinationError)
    assert field in str(error)
    assert value is _DROP or value is None or repr(value) not in str(error)
    _assert_value_free(error)


@pytest.mark.parametrize("endpoint", [None, [], "ssh", 7])
def test_a_non_object_endpoint_is_inconclusive(endpoint: Any) -> None:
    with pytest.raises(SshEndpointError):
        ssh_transport_from_endpoint(endpoint, manager=_manager(_ScriptedManager()))


@pytest.mark.parametrize(
    ("path", "value"),
    [("ssh.port", 22), ("ssh.port", "22"), ("ssh.port", None), ("ssh.user", "u"),
     ("ssh.user", None), ("ssh.user", _DROP), ("ssh.extra_options.User", _DROP),
     ("reverse_forwards", None), ("reverse_forwards", _DROP)],
)
@pytest.mark.asyncio
async def test_well_formed_endpoint_fields_are_accepted(path: str, value: Any) -> None:
    endpoint = _with(path, value)
    rebuilt = _rebuilt(_ScriptedManager({"$HOME": HOME_REPLY}), endpoint)
    assert await rebuilt.run("echo probe") == (0, "", "")

    # A legacy login user or port never builds the target: the profile name
    # alone does, with the pins derived from the recorded destination.
    checked = validate_mesh_endpoint(endpoint)
    for config in (rebuilt.ssh_config(), forward_from_endpoint(checked)._config):
        assert (config.user, config.port, config.ssh_target) == (None, None, "mesh-a")
        assert config.extra_options == {
            "HostName": "machine-a.example", "Port": "22", "User": "u",
        }


#: Recorded and observed far-side values that must never reach an error
#: message: destinations, machine ids, homes and raw remote output.
_SECRET_STDOUT = "STDOUT-SENTINEL"
_SECRET_STDERR = "STDERR-SENTINEL"
_SECRET_FAILURE = "FAILURE-SENTINEL u@machine-a.example"
_NEVER_ECHOED = (
    "machine-a.example", "machine-b.example", "2222", MACHINE_ID, "f" * 32,
    "/home/u", "/home/v", "/srv", "mesh-a", _SECRET_STDOUT, _SECRET_STDERR,
    "FAILURE-SENTINEL",
)
_LEAKY_HOME = f"/home/u\n{MACHINE_ID}\n{_SECRET_STDOUT}\n"


def _assert_value_free(exc: BaseException) -> None:
    """No recorded or observed value in the error, its chain or traceback."""
    assert exc.__cause__ is None
    assert exc.__context__ is None
    # The traceback without frames: frame lines quote this file's own source.
    rendered = "".join(traceback.format_exception(type(exc), exc, None))
    for text in (str(exc), repr(exc), rendered):
        leaked = [value for value in _NEVER_ECHOED if value in text]
        assert not leaked, f"{text!r} echoes {leaked}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "home_reply", "remote_dir"),
    [
        pytest.param({"hostname": "machine-b.example"}, HOME_REPLY, None, id="alias-retargeted"),
        pytest.param({"port": "2222"}, HOME_REPLY, None, id="port-changed"),
        pytest.param({}, (0, f"/home/u\n{'f' * 32}\n"), None, id="machine-id-changed"),
        pytest.param({}, (0, _home("/home/v")), None, id="home-changed"),
        pytest.param({}, (0, f"/home/u\n{_SECRET_STDOUT}\n"), None, id="machine-id-invalid"),
        pytest.param({}, (0, _home("/home//u")), None, id="home-not-normalized"),
        pytest.param({}, (1, _LEAKY_HOME), None, id="home-unreadable"),
        pytest.param({}, HOME_REPLY, f"/srv/{REMOTE_DIR_SUFFIX}", id="host-directory-moved"),
    ],
)
async def test_drift_and_verification_errors_never_echo_recorded_or_observed_values(
    profile: dict[str, str], change: dict[str, str], home_reply: tuple[int, str],
    remote_dir: str | None,
) -> None:
    profile.update(change)
    endpoint = _endpoint()
    if remote_dir is not None:
        endpoint["remote_dir"] = remote_dir
    manager = _ScriptedManager({"$HOME": home_reply}, stderr={"$HOME": _SECRET_STDERR})

    with pytest.raises(SshDestinationError) as caught:
        await _rebuilt(manager, endpoint).run("echo probe")
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "home_reply",
    [
        pytest.param((1, _LEAKY_HOME), id="home-command-failed"),
        pytest.param((0, f"/\n{MACHINE_ID}\n{_SECRET_STDOUT}\n"), id="home-root"),
        pytest.param((0, f"/home/u\n{_SECRET_STDOUT}\n"), id="machine-id-invalid"),
    ],
)
async def test_launch_errors_never_echo_remote_output(home_reply: tuple[int, str]) -> None:
    manager = _ScriptedManager({"$HOME": home_reply}, stderr={"$HOME": _SECRET_STDERR})

    with pytest.raises(SshRemoteError) as caught:
        await _transport(manager).home_dir()
    _assert_value_free(caught.value)
    assert "stderr present" in str(caught.value) or home_reply[0] == 0


@pytest.mark.asyncio
async def test_bundle_copy_errors_never_echo_remote_output() -> None:
    manager = _ScriptedManager(
        {_INSTALL: (1, _LEAKY_HOME)}, stderr={_INSTALL: _SECRET_STDERR},
    )

    with pytest.raises(SshRemoteError, match=r"rc=1, stderr present") as caught:
        await _transport(manager).push_file(__file__, "/home/u/x")
    _assert_value_free(caught.value)


class _FailingManager(_ScriptedManager):
    """ssh-manager double whose connect or exec raises ``error`` (or stalls)."""

    def __init__(
        self, *, connect: BaseException | None = None, exec_: BaseException | None = None,
        stall: str = "", timed_out: bool = False,
    ) -> None:
        super().__init__({"$HOME": HOME_REPLY})
        self.connect = connect
        self.exec_ = exec_
        self.stall = stall
        self.timed_out = timed_out
        self.exec_timeouts: list[float] = []

    async def ensure_connected(
        self, name: str, source: Any, forwards: Any, *, redact_diagnostics: bool = False,
    ) -> None:
        await asyncio.to_thread(source.get_ssh_config)
        if self.stall == "connect":
            await asyncio.sleep(3600)
        if self.connect is not None:
            raise self.connect

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        self.exec_timeouts.append(timeout)
        if self.stall == "exec":
            await asyncio.sleep(3600)
        if self.exec_ is not None:
            raise self.exec_
        if self.timed_out:
            return SimpleNamespace(exit_code=-1, stdout=_SECRET_STDOUT, stderr=_SECRET_STDERR,
                                   timed_out=True)
        return await super().exec_command(
            name, command, timeout=timeout, input_bytes=input_bytes,
        )


def _secret_failures() -> list[Any]:
    return [
        pytest.param(ConnectionError(_SECRET_FAILURE), id="manager-connection-error"),
        pytest.param(RuntimeError(f"No connection to {_SECRET_FAILURE}"), id="no-master"),
        pytest.param(OSError(f"ssh: {_SECRET_FAILURE}"), id="os-error"),
        pytest.param(FileNotFoundError(f"ssh {_SECRET_FAILURE}"), id="ssh-missing"),
        pytest.param(TimeoutError(_SECRET_FAILURE), id="timeout-error"),
        pytest.param(asyncio.TimeoutError(_SECRET_FAILURE), id="asyncio-timeout"),
        pytest.param(ValueError(_SECRET_FAILURE), id="value-error"),
    ]


#: Index of the home check in :func:`_operations`.
_HOME_OPERATION = 3


async def _operations(
    transport: MeshSshTransport, tmp_path: Path, timeout: float = 5.0,
) -> list[Any]:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle")
    return [
        lambda: transport.run("true", timeout=timeout),
        lambda: transport.run_script("true", timeout=timeout),
        lambda: transport.path_exists("/home/u/b.pyz", timeout=timeout),
        lambda: transport.home_dir(timeout=timeout),
        lambda: transport.push_file(str(payload), "/home/u/b.pyz", timeout=timeout),
        lambda: transport.verify_file(str(payload), "/home/u/b.pyz", timeout=timeout),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["connect", "exec"])
@pytest.mark.parametrize("error", _secret_failures())
async def test_every_transport_failure_is_inconclusive_and_value_free(
    tmp_path: Path, where: str, error: BaseException,
) -> None:
    manager = (
        _FailingManager(connect=error) if where == "connect" else _FailingManager(exec_=error)
    )
    transport = _transport(manager)

    for operation in await _operations(transport, tmp_path):
        with pytest.raises(SshTransportError) as caught:
            await operation()
        assert isinstance(caught.value, ConnectionError)
        _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", _secret_failures())
async def test_a_rebuilt_transport_normalizes_failures_too(error: BaseException) -> None:
    with pytest.raises(SshTransportError) as caught:
        await _rebuilt(_FailingManager(connect=error)).run("true", timeout=5)
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(SSHProfileResolutionError(_SECRET_FAILURE), id="profile-error"),
        pytest.param(OSError(_SECRET_FAILURE), id="ssh-g-missing"),
        pytest.param(RuntimeError(_SECRET_FAILURE), id="unexpected"),
    ],
)
async def test_profile_resolution_failures_are_value_free(
    monkeypatch: pytest.MonkeyPatch, error: BaseException,
) -> None:
    class _Broken:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def get_ssh_config(self) -> SSHConfig:
            raise error

    monkeypatch.setattr("agent_bridge.session_host.ssh_transport.SSHProfileSource", _Broken)

    with pytest.raises(SshDestinationError) as caught:
        await _transport(_ScriptedManager({"$HOME": HOME_REPLY})).home_dir()
    _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_a_timed_out_command_is_inconclusive_and_value_free(tmp_path: Path) -> None:
    transport = _transport(_FailingManager(timed_out=True))

    for operation in await _operations(transport, tmp_path):
        with pytest.raises(SshTransportError, match="timed out") as caught:
            await operation()
        assert type(caught.value) is SshTransportTimeout
        _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_a_timed_out_home_check_builds_no_spawner() -> None:
    transport = _transport(_FailingManager(timed_out=True))

    with pytest.raises(TimeoutError, match="timed out") as caught:
        await build_ssh_spawner(_ssh_target(), transport=transport)
    assert type(caught.value) is TimeoutError
    _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_a_timed_out_state_read_keeps_waiting_for_the_ready_deadline() -> None:
    manager = _FailingManager()
    spawner = await build_ssh_spawner(_ssh_target(), transport=_transport(manager),
                                      ready_timeout=0.6)
    manager.timed_out = True
    reads_before = len(manager.exec_timeouts)

    with pytest.raises(MeshReadyTimeout):
        await spawner._poll_state(
            "/home/u/.cache/agent-bridge/session-host/s.json",
            "/home/u/.cache/agent-bridge/session-host/s.log",
            session_id="s1", nonce="n" * 32,
        )
    reads = len(manager.exec_timeouts) - reads_before
    # Retried, but at the poll interval rather than in a tight loop.
    assert 2 <= reads <= 10


class _SlowProfile:
    """An ``ssh -G`` that stalls (a thread ``to_thread`` cannot cancel)."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def get_ssh_config(self) -> SSHConfig:
        time.sleep(0.6)
        raise SSHProfileResolutionError(_SECRET_FAILURE)


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", ["resolve", "connect", "exec"])
async def test_one_deadline_bounds_the_whole_operation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stall: str,
) -> None:
    if stall == "resolve":
        monkeypatch.setattr(
            "agent_bridge.session_host.ssh_transport.SSHProfileSource", _SlowProfile,
        )
    manager = _FailingManager(stall="" if stall == "resolve" else stall)
    transport = _transport(manager)
    loop = asyncio.get_running_loop()

    for operation in await _operations(transport, tmp_path, timeout=0.2):
        started = loop.time()
        with pytest.raises(SshTransportError, match="timed out") as caught:
            await asyncio.wait_for(operation(), 10)
        assert loop.time() - started < 0.5
        assert type(caught.value) is SshTransportTimeout
        _assert_value_free(caught.value)
    # Each command gets only what is left of its operation's budget.
    assert bool(manager.exec_timeouts) is (stall == "exec")
    assert all(0 <= timeout <= 0.2 for timeout in manager.exec_timeouts)


@pytest.mark.asyncio
async def test_a_rebuilt_transport_verifies_the_machine_within_the_same_deadline() -> None:
    manager = _FailingManager(stall="exec")
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(SshTransportError, match="timed out"):
        await _rebuilt(manager).run("true", timeout=0.2)
    assert loop.time() - started < 0.5
    # Only the verification command ran: the deadline covers both.
    assert len(manager.exec_timeouts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["connect", "exec"])
async def test_cancellation_always_propagates(where: str) -> None:
    manager = _FailingManager(stall=where)
    task = asyncio.create_task(_transport(manager).run("true", timeout=30))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("reply", "parsed"),
    [
        pytest.param(f"/h\n{MACHINE_ID}\n{HOME_END_MARKER}\n", ("/h", MACHINE_ID), id="full"),
        pytest.param(f"/h\n{MACHINE_ID}\n{HOME_END_MARKER}", ("/h", MACHINE_ID), id="rstripped"),
        pytest.param(f"/h\n\n{HOME_END_MARKER}\n", ("/h", ""), id="empty-id"),
        pytest.param(f"/h\n\n{HOME_END_MARKER}", ("/h", ""), id="empty-id-rstripped"),
        pytest.param(f"/h\n{HOME_END_MARKER}\n", None, id="missing-id-line"),
        pytest.param(f"/h \n {MACHINE_ID}\n{HOME_END_MARKER}", ("/h ", f" {MACHINE_ID}"),
                     id="whitespace-kept"),
        pytest.param(f"/h\n{MACHINE_ID}{HOME_END_MARKER}\n", None, id="id-without-newline"),
        pytest.param(f"/h\n{MACHINE_ID}\n", None, id="no-marker"),
        pytest.param(f"/h\na\nb\n{HOME_END_MARKER}\n", None, id="extra-line"),
        pytest.param(f"{HOME_END_MARKER}\n", None, id="marker-only"),
        pytest.param("", None, id="empty"),
        pytest.param(None, None, id="none"),
        pytest.param(["/h"], None, id="list"),
    ],
)
def test_parse_home_reply_is_exact(reply: object, parsed: tuple[str, str] | None) -> None:
    assert parse_home_reply(reply) == parsed


_SH = shutil.which("sh")


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32" or _SH is None, reason="runs the POSIX command")
@pytest.mark.parametrize(
    ("files", "machine_id"),
    [
        pytest.param([f"{MACHINE_ID}\n"], MACHINE_ID, id="trailing-newline"),
        pytest.param([MACHINE_ID], MACHINE_ID, id="no-trailing-newline"),
        pytest.param([f"{MACHINE_ID}\n\n"], MACHINE_ID, id="extra-trailing-newlines"),
        pytest.param([None, MACHINE_ID], MACHINE_ID, id="fallback-file-without-newline"),
        pytest.param([""], "", id="empty-file"),
        pytest.param([None, None], "", id="no-readable-file"),
        pytest.param([f"{MACHINE_ID} \n"], f"{MACHINE_ID} ", id="trailing-space-kept"),
    ],
)
async def test_the_home_command_always_replies_exactly_three_lines(
    tmp_path: Path, files: list[str | None], machine_id: str,
) -> None:
    paths: list[str] = []
    for index, content in enumerate([*files, None][:2]):
        path = tmp_path / f"machine-id-{index}"
        if content is not None:
            path.write_bytes(content.encode())
        paths.append(str(path))
    assert _SH is not None
    result = subprocess.run(
        [_SH, "-c", home_command(paths)],
        env={"HOME": "/home/u", "PATH": os.environ.get("PATH", "")},
        capture_output=True, text=True, timeout=10, check=True,
    )

    assert result.stdout == f"/home/u\n{machine_id}\n{HOME_END_MARKER}\n"
    # ssh-manager drops trailing whitespace; the marker keeps the reply exact.
    for out in (result.stdout, result.stdout.rstrip()):
        assert parse_home_reply(out) == ("/home/u", machine_id)
    transport = _transport(_ScriptedManager({"$HOME": (0, result.stdout.rstrip())}))
    if machine_id == MACHINE_ID:
        assert await transport.home_dir() == "/home/u"
    else:
        with pytest.raises(SshRemoteError, match="machine id"):
            await transport.home_dir()


@pytest.mark.skipif(sys.platform == "win32" or _SH is None, reason="runs the POSIX command")
def test_a_multi_line_machine_id_file_is_a_malformed_reply(tmp_path: Path) -> None:
    path = tmp_path / "machine-id"
    path.write_bytes(f"{MACHINE_ID}\nextra\n".encode())
    assert _SH is not None
    result = subprocess.run(
        [_SH, "-c", home_command([str(path)])],
        env={"HOME": "/home/u", "PATH": os.environ.get("PATH", "")},
        capture_output=True, text=True, timeout=10, check=True,
    )

    assert parse_home_reply(result.stdout) is None


@pytest.mark.parametrize(
    "text",
    [
        f" {MACHINE_ID}", f"{MACHINE_ID} ", f"{MACHINE_ID}\n", MACHINE_ID.upper(),
        MACHINE_ID[:-1], f"{MACHINE_ID}0", "", None, 7, [MACHINE_ID], {MACHINE_ID: 1},
    ],
)
def test_machine_id_of_rejects_anything_but_the_exact_id(text: object) -> None:
    assert machine_id_of(text) == ""


def test_machine_id_of_accepts_the_exact_id() -> None:
    assert machine_id_of(MACHINE_ID) == MACHINE_ID


@pytest.mark.parametrize(
    ("current", "changed"),
    [
        pytest.param(DESTINATION, [], id="same"),
        pytest.param({**DESTINATION, "hostname": "MACHINE-A.example"}, [], id="dns-case"),
        pytest.param({**DESTINATION, "hostname": "machine-a.example "}, ["hostname"],
                     id="hostname-space"),
        pytest.param({**DESTINATION, "user": "U"}, ["user"], id="user-case"),
        pytest.param({**DESTINATION, "user": " u"}, ["user"], id="user-space"),
        pytest.param({**DESTINATION, "port": "022"}, ["port"], id="port-text"),
    ],
)
def test_changed_fields_compares_values_as_resolved(
    current: dict[str, str], changed: list[str],
) -> None:
    assert changed_fields(DESTINATION, current) == changed


def _ssh_options(argv: list[str]) -> dict[str, str]:
    """The ``-o key=value`` options of an ``ssh`` argv, first value winning."""
    options: dict[str, str] = {}
    for flag, value in zip(argv, argv[1:]):
        if flag == "-o":
            key, _sep, val = value.partition("=")
            options.setdefault(key.casefold(), val)
    return options


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuilt", [False, True], ids=["launch", "rebuilt"])
async def test_only_the_control_master_clears_profile_forwardings(rebuilt: bool) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    if rebuilt:
        transport = _rebuilt(manager)
    else:
        transport = _transport(manager)
        transport.remote_dir = ssh_remote_dir(await transport.home_dir())
    await transport.run("true")

    # The private master (and every command multiplexed over it) clears any
    # LocalForward/RemoteForward/DynamicForward its SSH profile would add.
    assert {id(source) for source in manager.sources} == {id(manager.sources[0])}
    master = manager.sources[0].get_ssh_config()
    assert _ssh_options(ConnectionManager()._base_ssh_args(master))["clearallforwardings"] == "yes"
    # The exported config, the endpoint and the forward built from it keep
    # their -L forward: ClearAllForwardings would drop it.
    exported = transport.ssh_config()
    endpoint = endpoint_from_ssh_config(
        exported, 4242, 5555, kind="ssh",
        reverse_forwards=transport.reverse_forwards(), extra=transport.endpoint_extra(),
    )
    supervisor = build_forward_ssh_args(ssh_config_from_endpoint(endpoint), 5555, 4242)
    assert "-L" in supervisor and "-R" not in supervisor
    for argv in (ConnectionManager()._base_ssh_args(exported), supervisor):
        assert "clearallforwardings" not in _ssh_options(argv)
    assert all(key not in json.dumps(endpoint) for key in NO_FORWARDING_OPTIONS)


def _lost_connections() -> list[Any]:
    """ssh failures ssh-manager returns as a result instead of raising."""
    return [
        pytest.param(255, "", id="exit-255"),
        pytest.param(1, "Connection reset by peer", id="reset"),
        pytest.param(1, "client_loop: send disconnect: Broken pipe", id="broken-pipe"),
        pytest.param(1, "Connection timed out during banner exchange", id="banner-timeout"),
        pytest.param(None, "", id="no-exit-code"),
        pytest.param("0", "", id="string-exit-code"),
        pytest.param(True, "", id="bool-exit-code"),
    ]


class _LostConnectionManager(_ScriptedManager):
    """ssh-manager double whose every command returns an ``ssh`` failure."""

    def __init__(self, exit_code: object, stderr: str) -> None:
        super().__init__()
        self.exit_code = exit_code
        self.failure = f"{stderr} {_SECRET_STDERR}"

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        self.commands.append((name, command, input_bytes))
        return SimpleNamespace(
            exit_code=self.exit_code, stdout=_SECRET_STDOUT, stderr=self.failure,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("exit_code", "stderr"), _lost_connections())
async def test_a_returned_ssh_failure_is_a_lost_connection_never_an_answer(
    tmp_path: Path, exit_code: object, stderr: str,
) -> None:
    manager = _LostConnectionManager(exit_code, stderr)
    transport = _transport(manager)
    operations = [
        *(await _operations(transport, tmp_path)),
        lambda: _rebuilt(manager).run("true", timeout=5),
    ]

    for operation in operations:
        before = len(manager.commands)
        # Never "no such file", "remote error" or a failed home check: the
        # command's own answer is unknown, so the result is inconclusive.
        with pytest.raises(SshTransportError, match="lost its SSH connection") as caught:
            await operation()
        assert isinstance(caught.value, ConnectionError)
        _assert_value_free(caught.value)
        # The command ran once and was not replayed.
        assert len(manager.commands) == before + 1


@pytest.mark.asyncio
async def test_a_remote_command_failure_is_still_the_commands_answer() -> None:
    manager = _ScriptedManager({"false": (1, "")}, stderr={"false": "permission denied"})

    assert await _transport(manager).run("false") == (1, "", "permission denied")


@pytest.mark.asyncio
async def test_an_unencodable_script_fails_inside_the_bounded_operation() -> None:
    manager = _ScriptedManager()

    with pytest.raises(SshTransportError, match="command failed") as caught:
        await _transport(manager).run_script(f"echo {_SECRET_FAILURE} \udc80")
    _assert_value_free(caught.value)
    assert manager.connected == [] and manager.commands == []


class _SlowCleanupManager(_ScriptedManager):
    """ssh-manager double that, like ``_terminate_process_tree``, shields the
    reaping of a cancelled ``ssh`` and re-raises only once it is done."""

    CLEANUP = 0.5

    def __init__(self, *, answer_home: bool = False) -> None:
        super().__init__({"$HOME": HOME_REPLY})
        self.reaped = 0
        #: Answer the unguarded home/machine-id read instead of hanging.
        self.answer_home = answer_home
        self.home_reads_in_flight = 0
        self.max_home_reads_in_flight = 0

    async def _reap(self) -> None:
        await asyncio.sleep(self.CLEANUP)
        self.reaped += 1

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        home_read = HOME_END_MARKER in command and _split_guard(command)[0] is None
        if home_read and self.answer_home:
            return await super().exec_command(
                name, command, timeout=timeout, input_bytes=input_bytes,
            )
        self.commands.append((name, command, input_bytes))
        if home_read:
            self.home_reads_in_flight += 1
            self.max_home_reads_in_flight = max(
                self.max_home_reads_in_flight, self.home_reads_in_flight,
            )
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cleanup = asyncio.ensure_future(self._reap())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    pass
            raise
        finally:
            if home_read:
                self.home_reads_in_flight -= 1
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_the_deadline_holds_while_a_cancelled_ssh_is_reaped(tmp_path: Path) -> None:
    manager = _SlowCleanupManager(answer_home=True)
    transport = _transport(manager)
    loop = asyncio.get_running_loop()
    assert await transport.home_dir() == "/home/u"
    # Every operation of the verified transport runs its own far-side command
    # (the home check alone answers from the verified identity).
    operations = [
        operation for index, operation in enumerate(await _operations(transport, tmp_path, 0.2))
        if index != _HOME_OPERATION
    ]

    for operation in operations:
        started = loop.time()
        with pytest.raises(SshTransportError, match="timed out") as caught:
            await operation()
        # Back at the deadline, not after the 0.5 s reap.
        assert loop.time() - started < 0.2 + 0.15
        _assert_value_free(caught.value)
    # At least the last reap is still running in the background.
    assert len(manager.commands) == 1 + len(operations)
    assert manager.reaped < len(operations)
    assert transport._cleanup.pending >= 1

    # The transport owns the unfinished cleanup and finishes it on close.
    await transport.aclose(timeout=5)
    assert manager.reaped == len(operations)
    assert transport._cleanup.pending == 0


@pytest.mark.asyncio
async def test_first_use_deadlines_hold_while_a_cancelled_verification_is_reaped(
    tmp_path: Path,
) -> None:
    # The far side never answers the first-use read: each operation gives up
    # at its own deadline, whether it was verifying or waiting for the
    # verification still being reaped, and two never read concurrently.
    manager = _SlowCleanupManager()
    transport = _transport(manager)
    loop = asyncio.get_running_loop()

    for operation in await _operations(transport, tmp_path, timeout=0.2):
        started = loop.time()
        with pytest.raises(SshTransportError, match="timed out") as caught:
            await operation()
        assert loop.time() - started < 0.2 + 0.15
        _assert_value_free(caught.value)
    assert manager.commands and manager.max_home_reads_in_flight == 1
    assert transport.destination() == {}

    await transport.aclose(timeout=5)
    assert manager.reaped == len(manager.commands)
    assert transport._cleanup.pending == 0


@pytest.mark.asyncio
async def test_cancellation_propagates_while_a_cancelled_ssh_is_reaped() -> None:
    manager = _SlowCleanupManager()
    transport = _transport(manager)
    task = asyncio.create_task(transport.run("true", timeout=30))
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert loop.time() - started < 0.15
    assert transport._cleanup.pending == 1
    await transport.aclose(timeout=5)
    assert manager.reaped == 1


@pytest.mark.asyncio
async def test_cleanup_outliving_its_close_bound_is_kept_until_it_settles() -> None:
    cleanup = DeferredCleanup()
    finished = asyncio.Event()

    async def slow() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            reap = asyncio.ensure_future(asyncio.sleep(0.3))
            while not reap.done():
                try:
                    await asyncio.shield(reap)
                except asyncio.CancelledError:
                    pass
            finished.set()
            raise

    with pytest.raises(TimeoutError):
        await cleanup.within(slow(), 0.05)
    await cleanup.aclose(timeout=0.05)
    assert not finished.is_set()
    # Still referenced (and still running) after the bounded close.
    await asyncio.wait_for(finished.wait(), 2)
    await asyncio.sleep(0)
    assert cleanup.pending == 0


@pytest.mark.asyncio
async def test_within_returns_results_and_raises_errors_unchanged() -> None:
    cleanup = DeferredCleanup()

    async def answer() -> int:
        return 42

    async def fail() -> None:
        raise LookupError("boom")

    assert await cleanup.within(answer(), 1) == 42
    with pytest.raises(LookupError):
        await cleanup.within(fail(), 1)
    assert cleanup.pending == 0


class _OptionsSource:
    """A resolved mesh profile whose config carries caller ``extra_options``."""

    def __init__(self, extra: dict[str, Any], **config: Any) -> None:
        self.extra = extra
        self.config = config

    def get_ssh_config(self) -> SSHConfig:
        values: dict[str, Any] = {
            "host_alias": "mesh-a", "effective_config": tuple(DESTINATION.items()),
        }
        values.update(self.config)
        return SSHConfig(extra_options=cast(dict[str, str], dict(self.extra)), **values)


#: Earlier spellings of every option the transport forces or decides; OpenSSH
#: matches keywords case-insensitively and keeps the first value it obtains.
_SPOOFED_OPTIONS = {
    "hostname": "machine-b.example",
    "PORT": "2222",
    "hostkeyalias": "machine-b.example",
    "user": "intruder",
    "clearallforwardings": "no",
    "forwardagent": "yes",
    "FORWARDX11": "yes",
    "forwardx11trusted": "yes",
    "permitlocalcommand": "yes",
    "controlpath": "/home/u/shared-master",
    "ControlMaster": "auto",
    "CONTROLPERSIST": "yes",
    "batchmode": "no",
}
#: 4837667807: the master's connection opens no agent or X11 channel and runs
#: no local command either, whatever the profile set.
_NO_CHANNEL = {
    "forwardagent": "no", "forwardx11": "no", "forwardx11trusted": "no",
    "permitlocalcommand": "no",
}
_FORCED = {
    "hostname": "machine-a.example", "port": "22", "user": "u", "clearallforwardings": "yes",
    **_NO_CHANNEL,
}


def _option_values(argv: list[str]) -> dict[str, list[str]]:
    """Every ``-o`` value of an ``ssh`` argv, per case-folded keyword, in order."""
    values: dict[str, list[str]] = {}
    for flag, value in zip(argv, argv[1:]):
        if flag == "-o":
            key, _sep, val = value.partition("=")
            values.setdefault(key.casefold(), []).append(val)
    return values


def _profile_configs(extra: dict[str, Any]) -> tuple[SSHConfig, SSHConfig]:
    """``(exported, master)`` configs for an alias-level config with ``extra``.

    Built exactly as :class:`PinnedProfileSource` and :func:`pinned_config`
    build them, so supplied options can be checked against the forcing rules
    even though a supported profile source never supplies any.
    """
    exported = pinned_config(
        SSHConfig(host_alias="mesh-a", extra_options=extra), DESTINATION,
    )
    master = replace(
        exported,
        extra_options=forced_options(
            exported.extra_options, NO_FORWARDING_OPTIONS, decided=CONTROL_OPTIONS,
        ),
    )
    return exported, master


@pytest.mark.parametrize("spelling", sorted(_SPOOFED_OPTIONS))
def test_a_forced_option_drops_every_earlier_spelling(spelling: str) -> None:
    exported, master = _profile_configs({spelling: _SPOOFED_OPTIONS[spelling]})

    keyword = spelling.casefold()
    for config in (master, exported):
        forced = (
            _FORCED if config is master
            else {
                k: v for k, v in _FORCED.items()
                if k != "clearallforwardings" and k not in _NO_CHANNEL
            }
        )
        names = [key.casefold() for key in config.extra_options]
        assert len(names) == len(set(names))
        argv = ConnectionManager()._base_ssh_args(config)
        values = _option_values(argv)
        # Each forced option appears once, with the forced value, and nothing
        # the caller supplied for it survives.
        for name, value in forced.items():
            assert values[name] == [value]
        # Options ssh-manager or the pin decide are never taken from a profile.
        assert _SPOOFED_OPTIONS[spelling] not in values.get(keyword, [])
        assert all(key.casefold() != keyword for key in config.extra_options) or (
            keyword in forced
        )
    assert "intruder" not in " ".join(ConnectionManager()._base_ssh_args(master))


def test_only_the_first_spelling_of_a_single_valued_option_is_kept() -> None:
    exported, master = _profile_configs({"Compression": "yes", "compression": "no"})

    # OpenSSH would ignore the later spelling; it is not passed on at all.
    for config in (exported, master):
        assert {
            k: v for k, v in config.extra_options.items() if k.casefold() == "compression"
        } == {"Compression": "yes"}


def test_every_spelling_of_an_accumulating_option_is_kept_in_order() -> None:
    base = {
        "IdentityFile": "/k/one", "HOSTNAME": "machine-b.example",
        "identityfile": "/k/two", "SendEnv": "LANG", "Compression": "yes",
        "CertificateFile": "/k/cert", "sendenv": "LC_ALL", "compression": "no",
        "LocalForward": "1 h:1", "localforward": "2 h:2",
    }

    result = forced_options(base, {"HostName": "machine-a.example"})

    # IdentityFile, CertificateFile, SendEnv and forwardings accumulate in
    # OpenSSH, so every spelling stays, in order; the forced HostName and the
    # later single-valued spelling are still dropped.
    assert list(result.items()) == [
        ("HostName", "machine-a.example"), ("IdentityFile", "/k/one"),
        ("identityfile", "/k/two"), ("SendEnv", "LANG"), ("Compression", "yes"),
        ("CertificateFile", "/k/cert"), ("sendenv", "LC_ALL"),
        ("LocalForward", "1 h:1"), ("localforward", "2 h:2"),
    ]
    values = _option_values(
        ConnectionManager()._base_ssh_args(SSHConfig(host_alias="mesh-a", extra_options=result)),
    )
    assert values["identityfile"] == ["/k/one", "/k/two"]
    assert values["sendenv"] == ["LANG", "LC_ALL"]
    assert values["hostname"] == ["machine-a.example"]


def test_a_forced_or_decided_accumulating_option_is_still_removed() -> None:
    base = {"LocalForward": "1 h:1", "localforward": "2 h:2", "IdentityFile": "/k/one"}

    assert forced_options(base, {}, decided=("LOCALFORWARD",)) == {"IdentityFile": "/k/one"}
    assert forced_options(base, {"identityfile": "/k/forced"}) == {
        "identityfile": "/k/forced", "LocalForward": "1 h:1", "localforward": "2 h:2",
    }


_MALFORMED_OPTIONS = [
    pytest.param({"HostName=machine-b.example": "x"}, id="key-with-equals"),
    pytest.param({"Host Name": "machine-b.example"}, id="key-with-space"),
    pytest.param({"": "x"}, id="empty-key"),
    pytest.param({"1Port": "x"}, id="leading-digit"),
    pytest.param({"Compression": 1}, id="non-string-value"),
    pytest.param({"Compression": True}, id="bool-value"),
    pytest.param({"Compression": "yes\nHostName machine-b.example"}, id="newline-value"),
    pytest.param({"Compression": "yes\rx"}, id="carriage-return-value"),
    pytest.param({"Compression": "yes\0"}, id="nul-value"),
]


@pytest.mark.parametrize("extra", _MALFORMED_OPTIONS)
def test_a_malformed_option_fails_value_free(extra: dict[str, Any]) -> None:
    with pytest.raises(SshDestinationError) as caught:
        forced_options(extra, {"HostName": "machine-a.example"})
    _assert_value_free(caught.value)
    assert "machine-b.example" not in str(caught.value)


#: Profile sources returning anything beyond the supported surface (alias,
#: user, port, config file and the ``ssh -G`` view) are refused.
_UNSUPPORTED_SOURCES = [
    *(
        pytest.param({spelling: value}, {}, id=f"option-{spelling}")
        for spelling, value in sorted(_SPOOFED_OPTIONS.items())
    ),
    pytest.param({"Compression": "yes"}, {}, id="unforced-option"),
    pytest.param({"IdentityFile": "/home/u/.ssh/other"}, {}, id="identity-option"),
    *(
        pytest.param(
            dict(cast(dict[str, Any], param.values[0])), {}, id=f"malformed-{param.id}",
        )
        for param in _MALFORMED_OPTIONS
    ),
    pytest.param({}, {"hostname": "machine-b.example"}, id="hostname"),
    pytest.param({}, {"identity_file": "/home/u/.ssh/other"}, id="identity-file"),
    pytest.param({}, {"proxy_command": "nc machine-b.example 22"}, id="proxy-command"),
    pytest.param({}, {"process_env": {"SSH_AUTH_SOCK": "/home/u/agent"}}, id="process-env"),
    pytest.param({}, {"user": "intruder"}, id="other-user"),
    pytest.param({}, {"user": "u"}, id="matching-user"),
    pytest.param({}, {"port": 2222}, id="other-port"),
    pytest.param({}, {"port": 22}, id="matching-port"),
    pytest.param({}, {"config_file": "/home/u/.ssh/other_config"}, id="other-config-file"),
    pytest.param({}, {"host_alias": "machine-b"}, id="other-alias"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "config"), _UNSUPPORTED_SOURCES)
async def test_a_profile_source_beyond_the_supported_surface_is_refused(
    extra: dict[str, Any], config: dict[str, Any],
) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager, source=_OptionsSource(extra, **config))

    with pytest.raises(SshDestinationError) as caught:
        await transport.run("true")
    assert isinstance(caught.value, ConnectionError)
    _assert_value_free(caught.value)
    for secret in ("machine-b", "intruder", "other", "2222", "nc "):
        assert secret not in str(caught.value)
    # Refused before any connection: nothing reaches the far side.
    assert manager.commands == []
    assert manager.connected == []


def test_pinned_config_replaces_every_spelling_of_the_pins() -> None:
    config = SSHConfig(
        host_alias="mesh-a", extra_options={"HOSTNAME": "machine-b.example", "port": "2222"},
    )

    pinned = pinned_config(config, DESTINATION)

    assert pinned.extra_options == {
        "HostName": "machine-a.example", "Port": "22", "User": "u",
    }
    assert (pinned.user, pinned.port, pinned.ssh_target) == (None, None, "mesh-a")


class _ShortReadManager(_LocalShellManager):
    """Delivers a damaged copy of the payload, as a cut-short stream would."""

    def __init__(self, damage: str) -> None:
        super().__init__()
        self.damage = damage

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        if input_bytes is not None:
            if self.damage == "truncated":
                input_bytes = input_bytes[: len(input_bytes) // 2]
            elif self.damage == "empty":
                input_bytes = b""
            else:
                input_bytes = bytes([input_bytes[0] ^ 1]) + input_bytes[1:]
        return await super().exec_command(
            name, command, timeout=timeout, input_bytes=input_bytes,
        )


_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("sh") is None,
    reason="needs a POSIX shell and POSIX file modes",
)


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize("damage", ["truncated", "empty", "corrupted"])
@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "over-cached"])
async def test_a_damaged_copy_is_never_installed(
    tmp_path: Path, damage: str, existing: bool,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    if existing:
        await _transport(_LocalShellManager()).push_file(str(payload), str(dest))
    manager = _ShortReadManager(damage)
    transport = _transport(manager)

    with pytest.raises(SshRemoteError, match="did not arrive intact") as caught:
        await transport.push_file(str(payload), str(dest))

    _assert_value_free(caught.value)
    # No temporary file survives, and an earlier intact copy is untouched.
    assert [p.name for p in dest.parent.iterdir()] == (["bundle.pyz"] if existing else [])
    if existing:
        assert dest.read_bytes() == payload.read_bytes()


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_verify_file_compares_size_and_digest(tmp_path: Path) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    assert await transport.verify_file(str(payload), str(dest)) is False
    await transport.push_file(str(payload), str(dest))
    assert await transport.verify_file(str(payload), str(dest)) is True

    original = dest.read_bytes()
    dest.write_bytes(original[:-1])
    assert await transport.verify_file(str(payload), str(dest)) is False
    dest.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    assert await transport.verify_file(str(payload), str(dest)) is False
    dest.unlink()
    dest.mkdir()
    assert await transport.verify_file(str(payload), str(dest)) is False


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_cached_bundle_is_trusted_only_in_a_private_directory(tmp_path: Path) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    parent = tmp_path / "remote" / "session-host"
    dest = parent / "bundle.pyz"
    transport = _transport(_LocalShellManager())
    await transport.push_file(str(payload), str(dest))

    # A directory widened since the copy is made private again before reuse.
    parent.chmod(0o755)
    assert await transport.verify_file(str(payload), str(dest)) is True
    assert stat.S_IMODE(parent.stat().st_mode) == 0o700

    # A symlinked bundle is never followed, even to an identical file.
    elsewhere = tmp_path / "elsewhere.pyz"
    elsewhere.write_bytes(payload.read_bytes())
    dest.unlink()
    dest.symlink_to(elsewhere)
    assert await transport.verify_file(str(payload), str(dest)) is False


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_symlinked_bundle_directory_is_refused(tmp_path: Path) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    transport = _transport(_LocalShellManager())

    with pytest.raises(SshRemoteError, match="not private to this account") as caught:
        await transport.verify_file(str(payload), str(linked / "bundle.pyz"))
    _assert_value_free(caught.value)
    with pytest.raises(SshRemoteError, match="not private to this account"):
        await transport.push_file(str(payload), str(linked / "bundle.pyz"))
    assert list(real.iterdir()) == []
    assert stat.S_IMODE(real.stat().st_mode) == 0o755


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root owns every directory",
)
async def test_a_bundle_directory_owned_by_another_account_is_refused() -> None:
    # The directory holding ``sh`` exists and normally belongs to root; the
    # check only reads it.
    sh = shutil.which("sh")
    assert sh is not None
    directory = os.path.dirname(os.path.realpath(sh))
    if os.stat(directory).st_uid != 0:
        pytest.skip("the system binary directory is not root-owned here")
    transport = _transport(_LocalShellManager())

    with pytest.raises(SshRemoteError, match="not private to this account"):
        await transport.verify_file(__file__, f"{directory}/agent-bridge-never-created.pyz")
    with pytest.raises(SshRemoteError, match="not private to this account"):
        await transport.push_file(__file__, f"{directory}/agent-bridge-never-created.pyz")
    assert not os.path.exists(f"{directory}/agent-bridge-never-created.pyz")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/b.pyz", "/x/../b.pyz", "relative/b.pyz"])
async def test_verify_file_refuses_an_unsafe_path_before_any_command(path: str) -> None:
    manager = _ScriptedManager()
    transport = _transport(manager)

    with pytest.raises(ValueError):
        await transport.verify_file(__file__, path)
    assert manager.commands == []


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize(("mode", "accepted"), [
    (0o777, False), (0o775, False), (0o757, False), (0o1777, True), (0o755, True),
])
async def test_a_bundle_directory_another_account_could_replace_is_refused(
    tmp_path: Path, mode: int, accepted: bool,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    dest = shared / "cache" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    try:
        if accepted:
            await transport.push_file(str(payload), str(dest))
            assert await transport.verify_file(str(payload), str(dest)) is True
            assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700
        else:
            with pytest.raises(SshRemoteError, match="not private to this account"):
                await transport.verify_file(str(payload), str(dest))
            with pytest.raises(SshRemoteError, match="not private to this account"):
                await transport.push_file(str(payload), str(dest))
            # Nothing is created below a directory another account controls.
            assert list(shared.iterdir()) == []
    finally:
        shared.chmod(0o700)


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize("into_shared", [False, True], ids=["safe", "shared"])
async def test_a_symlinked_ancestor_is_judged_by_where_it_leads(
    tmp_path: Path, into_shared: bool,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    if into_shared:
        real.chmod(0o777)
    (tmp_path / "home").symlink_to(real, target_is_directory=True)
    dest = tmp_path / "home" / "cache" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    try:
        if into_shared:
            with pytest.raises(SshRemoteError, match="not private to this account"):
                await transport.push_file(str(payload), str(dest))
            assert list(real.iterdir()) == []
        else:
            await transport.push_file(str(payload), str(dest))
            assert await transport.verify_file(str(payload), str(dest)) is True
    finally:
        real.chmod(0o700)


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_link_another_account_could_replace_is_refused_wherever_it_leads(
    tmp_path: Path,
) -> None:
    # home -> open/lnk -> safe: the second link leads somewhere private, but it
    # sits in a directory any account could rewrite, so it could be swapped
    # between the check and the copy. Resolving the path in one step never
    # sees that link; the walk judges every link on the way.
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    (open_dir / "lnk").symlink_to(safe, target_is_directory=True)
    open_dir.chmod(0o777)
    (tmp_path / "home").symlink_to(open_dir / "lnk", target_is_directory=True)
    dest = tmp_path / "home" / "cache" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    try:
        with pytest.raises(SshRemoteError, match="not private to this account"):
            await transport.verify_file(str(payload), str(dest))
        with pytest.raises(SshRemoteError, match="not private to this account"):
            await transport.push_file(str(payload), str(dest))
        assert list(safe.iterdir()) == []
    finally:
        open_dir.chmod(0o700)


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_the_state_directory_is_checked_and_created_only_where_private(
    tmp_path: Path,
) -> None:
    transport = _transport(_LocalShellManager())

    async def reply(script: str) -> str:
        code, out, _err = await transport.run(sh_command(script))
        assert code == 0
        return out.strip()

    fresh = tmp_path / "home" / "sessions" / "host-s1.json"
    assert await reply(private_directory_check(str(fresh))) == DIRECTORY_SAFE
    assert not (tmp_path / "home").exists(), "the check creates nothing"
    assert await reply(private_directory_script(str(fresh))) == DIRECTORY_SAFE
    assert stat.S_IMODE(fresh.parent.stat().st_mode) == 0o700

    # The authority file's directory reached through a link another account
    # could swap: neither checked as private nor created.
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    (open_dir / "lnk").symlink_to(safe, target_is_directory=True)
    open_dir.chmod(0o777)
    linked = open_dir / "lnk" / "sessions" / "host-s1.json"
    try:
        assert await reply(private_directory_check(str(linked))) == DIRECTORY_UNSAFE
        assert await reply(private_directory_script(str(linked))) == DIRECTORY_UNSAFE
        assert list(safe.iterdir()) == []
    finally:
        open_dir.chmod(0o700)

    # A state directory that is itself a link is refused, not followed.
    (tmp_path / "home" / "linked").symlink_to(safe, target_is_directory=True)
    target = tmp_path / "home" / "linked" / "host-s1.json"
    assert await reply(private_directory_check(str(target))) == DIRECTORY_UNSAFE
    assert await reply(private_directory_script(str(target))) == DIRECTORY_UNSAFE
    assert stat.S_IMODE(safe.stat().st_mode) == 0o700


async def _directory_reply(transport: MeshSshTransport, script: str) -> str:
    code, out, _err = await transport.run(sh_command(script))
    assert code == 0
    return out.strip()


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_dangling_link_on_the_way_is_refused_and_never_created_through(
    tmp_path: Path,
) -> None:
    # home -> missing: the kernel's own ``mkdir -p`` would create ``missing``
    # wherever the link points; the walk refuses the link instead.
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    (tmp_path / "home").symlink_to(tmp_path / "missing", target_is_directory=True)
    state = tmp_path / "home" / "sessions" / "host-s1.json"
    transport = _transport(_LocalShellManager())

    assert await _directory_reply(transport, private_directory_check(str(state))) == (
        DIRECTORY_UNSAFE
    )
    assert await _directory_reply(transport, private_directory_script(str(state))) == (
        DIRECTORY_UNSAFE
    )
    with pytest.raises(SshRemoteError, match="not private to this account"):
        await transport.push_file(str(payload), str(tmp_path / "home" / "c" / "b.pyz"))
    assert not (tmp_path / "missing").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(
    not hasattr(os, "O_PATH") or shutil.which("sh") is None,
    reason="walking a search-only directory needs O_PATH",
)
async def test_the_walk_needs_only_search_permission_on_the_way(tmp_path: Path) -> None:
    # A search-only (0711) directory on the way, like many home directories,
    # can be walked through exactly as the kernel's own lookup can.
    passage = tmp_path / "passage"
    passage.mkdir(mode=0o700)
    state = passage / "home" / "sessions" / "host-s1.json"
    transport = _transport(_LocalShellManager())
    passage.chmod(0o711)
    try:
        assert await _directory_reply(transport, private_directory_script(str(state))) == (
            DIRECTORY_SAFE
        )
        assert await _directory_reply(transport, private_directory_check(str(state))) == (
            DIRECTORY_SAFE
        )
    finally:
        passage.chmod(0o700)
    assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_private_directory_below_a_sticky_shared_one_is_safe(tmp_path: Path) -> None:
    # A /tmp-style (sticky, world-writable) directory on the way is fine: no
    # other account can replace an entry this account owns in it.
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    try:
        (shared / "mine").mkdir(mode=0o700)
        state = shared / "mine" / "sessions" / "host-s1.json"
        transport = _transport(_LocalShellManager())

        assert await _directory_reply(transport, private_directory_script(str(state))) == (
            DIRECTORY_SAFE
        )
        assert stat.S_IMODE(state.parent.stat().st_mode) == 0o700
    finally:
        shared.chmod(0o700)


def _helper_program(script: str) -> tuple[str, list[str]]:
    """The Python program and arguments a far-side helper script runs."""
    words = shlex.split(script[script.index("\nexec python3 ") + 1:])
    assert words[1:5] == ["python3", "-I", "-S", "-c"]
    return words[5], words[6:]


@_POSIX_ONLY
@pytest.mark.parametrize("interloper", ["shared-directory", "file", "link"])
@pytest.mark.parametrize("final", [False, True], ids=["on-the-way", "the-directory"])
def test_a_component_that_appears_before_its_creation_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    interloper: str, final: bool,
) -> None:
    # Another writer creates the missing component between the walk's lookup
    # and its mkdir: the walk re-checks what is there now and refuses
    # anything it would not have accepted, never creating through it.
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o777)
    elsewhere.chmod(0o777)
    raced = "sessions" if final else "cache"
    state = home / "cache" / "sessions" / "host-s1.json" if not final else (
        home / "sessions" / "host-s1.json"
    )
    program, argv = _helper_program(private_directory_script(str(state)))
    real_mkdir = os.mkdir
    appeared: list[str] = []

    def racing_mkdir(name: Any, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        if name == raced and not appeared:
            appeared.append(name)
            spot = state.parent if final else home / "cache"
            if interloper == "shared-directory":
                real_mkdir(spot)
                spot.chmod(0o777)
            elif interloper == "file":
                spot.write_text("")
            else:
                spot.symlink_to(elsewhere, target_is_directory=True)
            raise FileExistsError(name)
        real_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    monkeypatch.setattr(sys, "argv", ["-c", *argv])
    try:
        with pytest.raises(SystemExit) as exited:
            exec(compile(program, "<far-side helper>", "exec"), {"__name__": "__main__"})
    finally:
        monkeypatch.undo()
        elsewhere.chmod(0o700)

    assert appeared == [raced]
    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == DIRECTORY_UNSAFE
    assert list(elsewhere.iterdir()) == []
    spot = state.parent if final else home / "cache"
    if interloper == "shared-directory":
        assert stat.S_IMODE(spot.lstat().st_mode) == 0o777, "never repaired"
    elif interloper == "file":
        assert spot.is_file()
    else:
        assert spot.is_symlink()


@pytest.mark.asyncio
@_POSIX_ONLY
# A sticky world-writable cache passes the path walk, which trusts /tmp-style
# directories; only the cache's own privacy check refuses it.
@pytest.mark.parametrize("mode", [0o775, 0o1777], ids=["group-writable", "sticky-shared"])
async def test_a_cache_others_can_write_is_refused_not_repaired(
    tmp_path: Path, mode: int,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())
    await transport.push_file(str(payload), str(dest))
    dest.parent.chmod(mode)
    try:
        with pytest.raises(SshRemoteError, match="not private to this account"):
            await transport.verify_file(str(payload), str(dest))
        with pytest.raises(SshRemoteError, match="not private to this account"):
            await transport.push_file(str(payload), str(dest))
        assert stat.S_IMODE(dest.parent.stat().st_mode) == mode
    finally:
        dest.parent.chmod(0o700)


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize("damage", ["group-writable", "world-writable", "hard-linked"])
async def test_a_cached_bundle_others_could_change_is_replaced(
    tmp_path: Path, damage: str,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())
    await transport.push_file(str(payload), str(dest))
    if damage == "hard-linked":
        os.link(dest, tmp_path / "other-name.pyz")
    else:
        dest.chmod(0o620 if damage == "group-writable" else 0o602)

    # Identical bytes, but another account (or another name) could change them.
    assert await transport.verify_file(str(payload), str(dest)) is False
    await transport.push_file(str(payload), str(dest))
    assert await transport.verify_file(str(payload), str(dest)) is True
    assert dest.stat().st_nlink == 1
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_an_unsafe_bundle_directory_reply_is_an_error() -> None:
    transport = _transport(
        _ScriptedManager({"__AGENT_BRIDGE_FILE_": (0, f"{VERIFY_UNSAFE}\n")}),
    )

    with pytest.raises(SshRemoteError, match="not private to this account") as caught:
        await transport.verify_file(__file__, "/home/u/b.pyz")
    _assert_value_free(caught.value)


def _path_with_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *tools: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in tools:
        found = shutil.which(name)
        assert found is not None
        (bin_dir / name).symlink_to(found)
    monkeypatch.setenv("PATH", str(bin_dir))


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_the_copy_and_check_need_only_sh_and_python3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No coreutils: the helper does the walk, the copy and the hash itself.
    _path_with_only(tmp_path, monkeypatch, "sh", "python3")
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    await transport.push_file(str(payload), str(dest))
    assert dest.read_bytes() == payload.read_bytes()
    assert await transport.verify_file(str(payload), str(dest)) is True


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_a_far_side_without_python3_creates_installs_and_trusts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _path_with_only(tmp_path, monkeypatch, "sh")
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes")
    dest = tmp_path / "remote" / "session-host" / "bundle.pyz"
    transport = _transport(_LocalShellManager())

    with pytest.raises(SshRemoteError, match="could not be verified"):
        await transport.push_file(str(payload), str(dest))
    assert not (tmp_path / "remote").exists()
    dest.parent.mkdir(parents=True, mode=0o700)
    dest.write_bytes(b"bundle-bytes")
    dest.chmod(0o600)  # A private bundle, so only the missing python3 is in question.
    with pytest.raises(SshRemoteError, match="no python3"):
        await transport.verify_file(str(payload), str(dest))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("", id="empty"),
        pytest.param(f"{_SECRET_STDOUT}\n", id="unexpected"),
        pytest.param(f"__AGENT_BRIDGE_FILE_MATCH__\n{_SECRET_STDOUT}", id="extra-line"),
        pytest.param(" __AGENT_BRIDGE_FILE_MATCH__", id="leading-space"),
        pytest.param("__AGENT_BRIDGE_FILE_MATCH__\n\n", id="two-newlines"),
    ],
)
async def test_a_malformed_bundle_check_reply_is_never_a_match(reply: str) -> None:
    transport = _transport(_ScriptedManager({"__AGENT_BRIDGE_FILE_": (0, reply)}))

    # Detached even when the caller is handling an exception of its own.
    try:
        raise RuntimeError(_SECRET_FAILURE)
    except RuntimeError:
        with pytest.raises(SshRemoteError, match="malformed") as caught:
            await transport.verify_file(__file__, "/home/u/b.pyz")
    _assert_value_free(caught.value)


@pytest.mark.asyncio
async def test_a_failed_bundle_check_is_an_error_not_a_mismatch() -> None:
    manager = _ScriptedManager(
        {"__AGENT_BRIDGE_FILE_": (2, _SECRET_STDOUT)},
        stderr={"__AGENT_BRIDGE_FILE_": _SECRET_STDERR},
    )

    with pytest.raises(SshRemoteError, match="bundle check failed") as caught:
        await _transport(manager).verify_file(__file__, "/home/u/b.pyz")
    _assert_value_free(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rc", "match"),
    [(97, "did not arrive intact"), (98, "could not be verified"),
     (99, "directory or symlink"), (3, "bundle copy failed")],
)
async def test_a_failed_copy_names_the_cause_without_values(rc: int, match: str) -> None:
    manager = _ScriptedManager(
        {_INSTALL: (rc, _SECRET_STDOUT)}, stderr={_INSTALL: _SECRET_STDERR},
    )

    try:
        raise RuntimeError(_SECRET_FAILURE)
    except RuntimeError:
        with pytest.raises(SshRemoteError, match=match) as caught:
            await _transport(manager).push_file(__file__, "/home/u/b.pyz")
    _assert_value_free(caught.value)
    # The home/machine-id read, then exactly one copy attempt (never replayed).
    assert HOME_END_MARKER in manager.commands[0][1]
    assert _INSTALL in manager.commands[1][1]
    assert len(manager.commands) == 2


@pytest.mark.asyncio
@_POSIX_ONLY
@pytest.mark.parametrize("kind", ["directory", "symlink-to-directory", "symlink-to-file"])
async def test_a_copy_never_lands_inside_a_directory_or_through_a_symlink(
    tmp_path: Path, kind: str,
) -> None:
    payload = tmp_path / "bundle.pyz"
    payload.write_bytes(b"bundle-bytes" * 64)
    parent = tmp_path / "remote" / "session-host"
    parent.mkdir(parents=True)
    dest = parent / "bundle.pyz"
    elsewhere = tmp_path / "elsewhere"
    if kind == "directory":
        dest.mkdir()
        (dest / "kept").write_bytes(b"kept")
    elif kind == "symlink-to-directory":
        elsewhere.mkdir()
        dest.symlink_to(elsewhere, target_is_directory=True)
    else:
        elsewhere.write_bytes(b"kept")
        dest.symlink_to(elsewhere)
    transport = _transport(_LocalShellManager())

    with pytest.raises(SshRemoteError, match="directory or symlink") as caught:
        await transport.push_file(str(payload), str(dest))

    _assert_value_free(caught.value)
    # No temporary file survives and nothing behind the destination changed.
    assert sorted(p.name for p in parent.iterdir()) == ["bundle.pyz"]
    if kind == "directory":
        assert [p.name for p in dest.iterdir()] == ["kept"]
    elif kind == "symlink-to-directory":
        assert list(elsewhere.iterdir()) == []
    else:
        assert dest.is_symlink() and elsewhere.read_bytes() == b"kept"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "far_side",
    [pytest.param(("f" * 32, "/home/u"), id="other-machine"),
     pytest.param((MACHINE_ID, "/home/v"), id="other-home")],
)
async def test_a_verified_transport_never_runs_on_a_replacement_machine(
    far_side: tuple[str, str],
) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)
    assert await transport.run("echo first") == (0, "", "")
    # The master dies and its replacement (or, without multiplexing, the next
    # fresh connection) reaches another machine behind the same routing.
    manager.far_side = far_side

    for attempt in (
        lambda: transport.run("touch x"),
        lambda: transport.run_script("touch y"),
        lambda: transport.path_exists("/home/u/b.pyz"),
        lambda: transport.push_file(__file__, "/home/u/b.pyz"),
        lambda: transport.verify_file(__file__, "/home/u/b.pyz"),
    ):
        with pytest.raises(SshDestinationError, match="different machine or home") as caught:
            await attempt()
        _assert_value_free(caught.value)
    # Every command was stopped by the guard in its own remote invocation and
    # the cached home was never re-trusted without one.
    assert len(manager.refused) == 5 and manager.refused[:2] == ["touch x", "sh -s"]
    assert all(guard == identity_guard(MACHINE_ID, "/home/u") for guard in manager.guards)
    assert [c for _n, c, _i in manager.commands].count("echo first") == 1


#: The ``(machine id, home)`` the calling flow's connection reaches. A context
#: variable, not the task name: bounded operations run in inner tasks, which
#: inherit their creator's context.
_REACHES: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar("_REACHES")


async def _reaching(machine: tuple[str, str], operation: Any) -> Any:
    _REACHES.set(machine)
    return await operation()


class _TwoMachineManager(_ScriptedManager):
    """Each caller's connection reaches its own machine behind the same routing.

    The machine comes from :data:`_REACHES`; the far-side home/machine-id read
    blocks until ``release`` is set, so concurrent first uses overlap.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.home_reads: list[str] = []

    async def exec_command(
        self, name: str, command: str, *, timeout: float = 60.0,
        input_bytes: bytes | None = None, redact_diagnostics: bool = False,
        raw_stdout: bool = False,
    ) -> SimpleNamespace:
        machine_id, home = _REACHES.get()
        if HOME_END_MARKER in command and _split_guard(command)[0] is None:
            self.home_reads.append(machine_id)
            await self.release.wait()
            self.commands.append((name, command, input_bytes))
            return SimpleNamespace(exit_code=0, stdout=_home(home, machine_id), stderr="")
        self.far_side = (machine_id, home)
        return await super().exec_command(
            name, command, timeout=timeout, input_bytes=input_bytes,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other",
    [pytest.param(("f" * 32, "/home/u"), id="other-machine"),
     pytest.param((MACHINE_ID, "/home/v"), id="other-home")],
)
async def test_concurrent_first_uses_store_exactly_one_identity(
    other: tuple[str, str],
) -> None:
    manager = _TwoMachineManager()
    transport = _transport(manager)

    first = asyncio.create_task(
        _reaching((MACHINE_ID, "/home/u"), lambda: transport.run("touch a")),
    )
    second = asyncio.create_task(_reaching(other, lambda: transport.run("touch b")))
    for _ in range(5):
        await asyncio.sleep(0)
    manager.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)

    # One verification served both callers: the identity stored first is the
    # only one, and the call whose connection reached another machine was
    # stopped by the guard before its command ran.
    assert manager.home_reads == [MACHINE_ID]
    assert results[0] == (0, "", "")
    assert isinstance(results[1], SshDestinationError)
    assert "different machine or home" in str(results[1])
    _assert_value_free(results[1])
    assert manager.refused == ["touch b"]
    assert all(guard == identity_guard(MACHINE_ID, "/home/u") for guard in manager.guards)
    assert transport.destination()["machine_id"] == MACHINE_ID
    assert await transport.home_dir() == "/home/u"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [pytest.param(_home("/home/u", "f" * 32), id="other-machine"),
     pytest.param(_home("/home/v"), id="other-home")],
)
async def test_a_stored_identity_is_never_replaced(reply: str) -> None:
    manager = _ScriptedManager({"$HOME": HOME_REPLY})
    transport = _transport(manager)
    assert await transport.home_dir() == "/home/u"
    manager.replies["$HOME"] = (0, reply)
    deadline = asyncio.get_running_loop().time() + 5

    # A second far-side read (only _establish reads, once) cannot overwrite it.
    with pytest.raises(SshDestinationError, match="verified first") as caught:
        await transport._read_home(deadline)

    _assert_value_free(caught.value)
    assert await transport.home_dir() == "/home/u"
    assert transport.destination()["machine_id"] == MACHINE_ID


@pytest.mark.asyncio
async def test_a_failed_first_verification_stores_nothing() -> None:
    manager = _ScriptedManager({"$HOME": (1, "")})
    transport = _transport(manager)
    with pytest.raises(SshRemoteError):
        await transport.run("touch x")
    assert transport.destination() == {}

    manager.replies["$HOME"] = HOME_REPLY
    assert await transport.run("touch x") == (0, "", "")
    assert transport.destination()["machine_id"] == MACHINE_ID
    assert [c for _n, c, _i in manager.commands].count("touch x") == 1


@pytest.mark.asyncio
async def test_a_command_exiting_96_on_its_own_is_not_an_identity_mismatch() -> None:
    manager = _ScriptedManager(
        {"exit 96": (IDENTITY_MISMATCH_EXIT, "")}, stderr={"exit 96": "plain failure"},
    )

    assert await _transport(manager).run("exit 96") == (
        IDENTITY_MISMATCH_EXIT, "", "plain failure",
    )


@pytest.mark.parametrize(
    ("rc", "err", "expected"),
    [
        (IDENTITY_MISMATCH_EXIT, f"{IDENTITY_MISMATCH_MARKER}\n", True),
        (IDENTITY_MISMATCH_EXIT, f"noise\n{IDENTITY_MISMATCH_MARKER}", True),
        (IDENTITY_MISMATCH_EXIT, "", False),
        (IDENTITY_MISMATCH_EXIT, f"x{IDENTITY_MISMATCH_MARKER}", False),
        (0, IDENTITY_MISMATCH_MARKER, False),
        (1, IDENTITY_MISMATCH_MARKER, False),
    ],
)
def test_identity_mismatch_needs_the_exit_status_and_the_marker_line(
    rc: int, err: str, expected: bool,
) -> None:
    assert identity_mismatch(rc, err) is expected


@pytest.mark.parametrize(
    ("machine_id", "home"),
    [
        ("not-an-id", "/home/u"), ("", "/home/u"), (MACHINE_ID.upper(), "/home/u"),
        (MACHINE_ID, "home/u"), (MACHINE_ID, "/"), (MACHINE_ID, "/home/../u"),
        (MACHINE_ID, "/home/u/"), (MACHINE_ID, "/home/u\nx"), (MACHINE_ID, ""),
    ],
)
def test_an_identity_guard_needs_a_verified_identity(machine_id: str, home: str) -> None:
    with pytest.raises(ValueError):
        identity_guard(machine_id, home)


_GUARD_HOMES = ["/home/u", "/home/odd dir/it's [*] $(x)"]


def _guarded(
    tmp_path: Path, *, machine_id: str, home: str, env_home: str, file_id: str | None,
) -> tuple[subprocess.CompletedProcess[bytes], Path]:
    """Run a guarded ``cat > sentinel`` with a real ``sh``, as the far side would."""
    missing = tmp_path / "no-machine-id"
    id_file = tmp_path / "machine-id"
    if file_id is not None:
        id_file.write_text(file_id)
    sentinel = tmp_path / "sentinel"
    sh = shutil.which("sh")
    assert sh is not None
    guard = identity_guard(machine_id, home, machine_id_paths=(str(missing), str(id_file)))
    result = subprocess.run(
        [sh, "-c", f"{guard}\ncat > {shlex.quote(str(sentinel))}"],
        env={"HOME": env_home, "PATH": os.environ.get("PATH", "")},
        input=b"stdin-bytes", capture_output=True, check=False, timeout=30,
    )
    return result, sentinel


@_POSIX_ONLY
@pytest.mark.parametrize("home", _GUARD_HOMES)
@pytest.mark.parametrize("trailing", ["", "/"], ids=["exact", "trailing-slash"])
@pytest.mark.parametrize("newline", ["", "\n"], ids=["bare-id", "id-newline"])
def test_the_identity_guard_runs_the_command_on_the_verified_machine(
    tmp_path: Path, home: str, trailing: str, newline: str,
) -> None:
    result, sentinel = _guarded(
        tmp_path, machine_id=MACHINE_ID, home=home, env_home=home + trailing,
        file_id=MACHINE_ID + newline,
    )

    assert result.returncode == 0, result.stderr
    # The guard reads only files, so the command still gets its stdin.
    assert sentinel.read_bytes() == b"stdin-bytes"


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("env_home", "file_id"),
    [
        pytest.param("/home/u", "f" * 32, id="other-machine-id"),
        pytest.param("/home/u", "", id="empty-machine-id"),
        pytest.param("/home/u", None, id="no-machine-id"),
        pytest.param("/home/u", f"{MACHINE_ID} ", id="machine-id-trailing-space"),
        pytest.param("/home/v", MACHINE_ID, id="other-home"),
        pytest.param("/home/u2", MACHINE_ID, id="home-prefix"),
        pytest.param("/home/u//", MACHINE_ID, id="home-two-slashes"),
        pytest.param("/home/*", MACHINE_ID, id="home-glob"),
        pytest.param("", MACHINE_ID, id="home-empty"),
    ],
)
def test_the_identity_guard_refuses_any_other_machine_or_home(
    tmp_path: Path, env_home: str, file_id: str | None,
) -> None:
    result, sentinel = _guarded(
        tmp_path, machine_id=MACHINE_ID, home="/home/u", env_home=env_home, file_id=file_id,
    )

    assert result.returncode == IDENTITY_MISMATCH_EXIT
    assert identity_mismatch(result.returncode, result.stderr.decode())
    assert not sentinel.exists()


@_POSIX_ONLY
def test_a_glob_like_verified_home_is_matched_literally(tmp_path: Path) -> None:
    result, sentinel = _guarded(
        tmp_path, machine_id=MACHINE_ID, home="/home/*", env_home="/home/u",
        file_id=MACHINE_ID,
    )

    assert result.returncode == IDENTITY_MISMATCH_EXIT
    assert not sentinel.exists()
