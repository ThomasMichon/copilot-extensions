"""A self-contained client is verified against what OpenSSH would really run.

Uses the local ``ssh -G`` with an isolated configuration file; nothing dials.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import shutil
import sys
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, resolve_effective_config
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)


def _manager(tmp_path: Path, profile: str, **config: Any) -> ConnectionManager:
    path = tmp_path / "ssh_config"
    # A ProxyCommand's ssh reads the default configuration unless told otherwise.
    profile = profile.replace("@CONFIG@", str(path))
    path.write_text(f"Host peer\n  HostName 127.0.0.1\n{profile}", encoding="utf-8")
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(host_alias="peer", config_file=str(path), **config),
        socket_path=tmp_path / "master.sock",
        master_process=None,
        platform=platform,
        port_forwards=["-R 9857:127.0.0.1:9857"],
    )
    return manager


def _effective(argv: Sequence[str]) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for key, value in resolve_effective_config(argv, env=None, timeout=15):
        values.setdefault(key, []).append(value)
    return values


async def _command(manager: ConnectionManager, forwards: Sequence[str] = ()) -> list[str]:
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=forwards,
        )
    return argv


@pytest.mark.parametrize(("profile", "key", "declared"), [
    ("  RemoteForward 7001 127.0.0.1:7001\n", "remoteforward", "7001 [127.0.0.1]:7001"),
    ("  LocalForward 7002 127.0.0.1:22\n", "localforward", "7002 [127.0.0.1]:22"),
    ("  DynamicForward 7003\n", "dynamicforward", "7003"),
    ("Match all\n  RemoteForward 0 127.0.0.1:7004\n", "remoteforward", "0 [127.0.0.1]:7004"),
])
@pytest.mark.parametrize("requested", [[], ["-R 20417:127.0.0.1:9857"]])
@pytest.mark.asyncio
async def test_file_only_profile_forwards_stay_best_effort(
    tmp_path: Path, profile: str, key: str, declared: str, requested: list[str],
) -> None:
    """A forward only the configuration file declares runs as configured, unowned."""
    manager = _manager(tmp_path, profile)
    argv = await _command(manager, requested)
    effective = _effective(argv)
    assert "ExitOnForwardFailure=yes" not in argv
    assert effective["exitonforwardfailure"] == ["no"]
    assert effective["clearallforwardings"] == ["no"]
    assert declared in effective[key]
    if requested:
        assert "20417 [127.0.0.1]:9857" in effective["remoteforward"]


@pytest.mark.parametrize(("profile", "requested"), [
    ("  RemoteForward 20417 127.0.0.1:1111\n", "-R 20417:127.0.0.1:9857"),
    ("  LocalForward 7002 127.0.0.1:22\n", "-D 7002"),
    ("  DynamicForward 7003\n", "-L 0.0.0.0:7003:127.0.0.1:22"),
    ("Match all\n  RemoteForward [::1]:20418 127.0.0.1:1\n", "-R 20418:127.0.0.1:9857"),
])
@pytest.mark.asyncio
async def test_profile_forwards_cannot_contend_for_requested_listeners(
    tmp_path: Path, profile: str, requested: str,
) -> None:
    manager = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match="contends") as caught:
        await _command(manager, [requested])
    assert not any(port in str(caught.value) for port in ("7002", "7003", "20417", "20418"))


@pytest.mark.asyncio
async def test_identical_profile_and_requested_forward_is_owned(tmp_path: Path) -> None:
    """OpenSSH binds a forward it is given twice once; nothing else is declared."""
    manager = _manager(tmp_path, "  RemoteForward 20417 127.0.0.1:9857\n")
    argv = await _command(manager, ["-R 20417:127.0.0.1:9857"])
    assert "ExitOnForwardFailure=yes" in argv
    assert _effective(argv)["remoteforward"] == ["20417 [127.0.0.1]:9857"]


@pytest.mark.asyncio
async def test_profile_that_clears_forwarding_is_kept_only_without_requests(
    tmp_path: Path,
) -> None:
    """Clearing hides any forward the profile declares, so it cannot be overridden blind."""
    manager = _manager(tmp_path, "  ClearAllForwardings yes\n  RemoteForward 7001 h:1\n")
    effective = _effective(await _command(manager))
    assert effective["clearallforwardings"] == ["yes"]
    assert "remoteforward" not in effective
    with pytest.raises(ValueError, match="clears all forwarding"):
        await _command(manager, ["-R 20417:127.0.0.1:9857"])


@pytest.mark.asyncio
async def test_profile_cannot_multiplex_or_skip_forward_failures(tmp_path: Path) -> None:
    manager = _manager(
        tmp_path,
        "  ControlMaster auto\n  ControlPath /run/master.sock\n"
        "  ExitOnForwardFailure no\n",
        extra_options={"ControlMaster": "yes", "ClearAllForwardings": "no"},
    )
    effective = _effective(await _command(manager, ["-R 20417:127.0.0.1:9857"]))
    assert effective["controlmaster"] == ["false"]
    assert "controlpath" not in effective
    assert effective["exitonforwardfailure"] == ["yes"]
    assert effective["clearallforwardings"] == ["no"]


@pytest.mark.asyncio
async def test_socket_forwards_survive_the_effective_check(tmp_path: Path) -> None:
    """``ssh -G`` also lists a local forward to a socket path as dynamic."""
    manager = _manager(tmp_path, "")
    forwards = [
        "-L 7005:/run/local.sock",
        "-L /run/a.sock:/run/b.sock",
        "-R /run/far.sock:127.0.0.1:9857",
        "-R 0:127.0.0.1:9858",
        "-D [::1]:7006",
    ]
    argv = await _command(manager, forwards)
    assert argv[-2:] == ["peer", "copilot --acp"]


@pytest.mark.asyncio
async def test_invalid_configuration_fails_closed(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  NotARealOption yes\n")
    with pytest.raises(ValueError, match="Cannot verify"):
        await _command(manager)


@pytest.mark.asyncio
async def test_windows_resolved_profile_forwards_stay_best_effort(tmp_path: Path) -> None:
    """A Windows client's profile forwards are planned and checked the same way."""
    manager = _manager(tmp_path, "  RemoteForward 7001 127.0.0.1:7001\n")
    with patch("ssh_manager.proxy._is_windows", return_value=True):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
        with pytest.raises(ValueError, match="contends"):
            await manager.direct_stdio_command(
                "peer", "copilot --acp", port_forwards=["-R 7001:127.0.0.1:9857"],
            )
    assert "ExitOnForwardFailure=yes" not in argv
    assert sorted(_effective(argv)["remoteforward"]) == [
        "20417 [127.0.0.1]:9857", "7001 [127.0.0.1]:7001",
    ]


@pytest.mark.asyncio
async def test_windows_resolved_profile_keeps_requested_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  ControlMaster auto\n")
    with patch("ssh_manager.proxy._is_windows", return_value=True):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    effective = _effective(argv)
    assert not any(arg.startswith("ProxyCommand=") for arg in argv)
    assert effective["clearallforwardings"] == ["no"]
    assert effective["exitonforwardfailure"] == ["yes"]
    assert effective["controlmaster"] == ["false"]
    assert effective["remoteforward"] == ["20417 [127.0.0.1]:9857"]


@pytest.mark.asyncio
async def test_windows_resolved_profile_cannot_clear_requested_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  ClearAllForwardings yes\n")
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        pytest.raises(ValueError, match="clears all forwarding"),
    ):
        await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=["-R 20417:127.0.0.1:9857"],
        )


_MASTER = "  ControlMaster auto\n  ControlPath /run/jump-master.sock\n  ControlPersist yes\n"


def _route(argv: Sequence[str]) -> str:
    """The forced ProxyCommand the client carries, which ``ssh -G`` confirms."""
    commands = [arg for arg in argv if arg.startswith("ProxyCommand=")]
    assert len(commands) == 1
    route = commands[0].removeprefix("ProxyCommand=")
    effective = _effective(argv)
    assert effective["proxycommand"] == [route]
    assert effective.get("proxyjump", ["none"]) == ["none"]
    return route


@pytest.mark.parametrize("hops", [
    "  ProxyJump jump\nHost jump\n  HostName 127.0.0.2\n" + _MASTER,
    # Multi-hop: each hop is forced, the last reached through the first.
    "  ProxyJump jump,user@second:2202\nHost jump\n  HostName 127.0.0.2\n" + _MASTER
    + "Host second\n  HostName 127.0.0.3\n" + _MASTER,
    # Nested: a hop with a ProxyJump of its own.
    "  ProxyJump jump\nHost jump\n  HostName 127.0.0.2\n  ProxyJump outer\n" + _MASTER
    + "Host outer\n  HostName 127.0.0.4\n" + _MASTER,
    # A hop reached through a plain ssh ProxyCommand.
    "  ProxyJump jump\nHost jump\n  HostName 127.0.0.2\n"
    "  ProxyCommand ssh -F @CONFIG@ -W [%h]:%p outer\n" + _MASTER
    + "Host outer\n  HostName 127.0.0.4\n",
])
@pytest.mark.asyncio
async def test_jump_routes_are_forced_off_every_master(tmp_path: Path, hops: str) -> None:
    manager = _manager(tmp_path, hops)
    route = _route(await _command(manager, ["-R 20417:127.0.0.1:9857"]))
    # Every hop's ssh disables multiplexing; no hop keeps a ProxyJump.
    assert route.count("ControlPath=none") == route.count("ControlMaster=no") >= 1
    assert route.count("ControlPersist=no") == route.count("ControlPath=none")
    assert "ProxyJump" not in route and "-J" not in route.split()


_FORCED = "-o ControlMaster=no -o ControlPath=none -o ControlPersist=no"
_JUMP = "Host jump\n  HostName 127.0.0.2\n" + _MASTER


@pytest.mark.parametrize("command", [
    "ssh -F @CONFIG@ -W %h:%p jump",
    '"ssh" -F @CONFIG@ -l %r -W [%h]:%p jump',
    "/usr/bin/ssh -W %h:%p -o ServerAliveInterval=5 -F '@CONFIG@' jump",
    # A quoted program with options ahead of a fixed -W target.
    '"ssh" -F @CONFIG@ -o BatchMode=yes -o ForwardAgent=no -W 127.0.0.1:22622 jump',
    "exec ssh -F @CONFIG@ -W %h:%p jump",
    "sh -c 'ssh -F @CONFIG@ -W %h:%p jump'",
    "ssh -F @CONFIG@ -W %h:%p jump 2>/dev/null",
])
@pytest.mark.asyncio
async def test_plain_ssh_proxy_commands_are_forced(tmp_path: Path, command: str) -> None:
    manager = _manager(tmp_path, f"  User someone\n  ProxyCommand {command}\n" + _JUMP)
    route = _route(await _command(manager))
    assert _FORCED in route


@pytest.mark.asyncio
async def test_ssh_proxy_command_hop_routes_are_forced_in_turn(tmp_path: Path) -> None:
    manager = _manager(
        tmp_path,
        "  ProxyCommand ssh -F @CONFIG@ -J ignored -W %h:%p jump\n"
        "Host jump\n  HostName 127.0.0.2\n  ProxyJump outer\n" + _MASTER
        + "Host outer\n  HostName 127.0.0.4\n" + _MASTER,
    )
    route = _route(await _command(manager))
    assert route.startswith(f"ssh {_FORCED} -o 'ProxyCommand=ssh {_FORCED} ")
    assert "ProxyUseFdpass=no" in route and "-J" not in route.split()


@pytest.mark.parametrize("command", [
    # A provider's exec bridge, and other programs, cannot select a control socket.
    '"/opt/bin/agent-containers" ssh-stdio "sandbox-1"',
    "cloudflared access ssh --hostname %h",
    "nc %h %p",
    "sh -c 'nc %h %p'",
])
@pytest.mark.asyncio
async def test_other_proxy_programs_are_kept_verbatim(tmp_path: Path, command: str) -> None:
    manager = _manager(tmp_path, f"  ProxyCommand {command}\n")
    argv = await _command(manager, ["-R 20417:127.0.0.1:9857"])
    assert not any(arg.startswith("ProxyCommand=") for arg in argv)
    assert _effective(argv)["proxycommand"] == [command]


@pytest.mark.parametrize("profile", [
    "  ProxyCommand ssh -W %h:%p gateway; true\n",
    "  ProxyCommand ssh -W %h:%p $GATEWAY\n",
    "  ProxyCommand sh -c 'ssh -W %h:%p gateway && true'\n",
    "  ProxyCommand ssh gateway nc %h %p\n",
    # A route that cycles back on itself exhausts the jump budget.
    "  ProxyJump loop\nHost loop\n  ProxyJump loop\n",
    "  ProxyCommand ssh -F @CONFIG@ -W %h:%p loop\n"
    "Host loop\n  ProxyCommand ssh -F @CONFIG@ -W %h:%p loop\n",
    "  ProxyJump " + ",".join(f"hop{index}" for index in range(9)) + "\n",
])
@pytest.mark.asyncio
async def test_routes_that_cannot_be_forced_are_refused(tmp_path: Path, profile: str) -> None:
    manager = _manager(tmp_path, profile)
    with pytest.raises(ValueError) as caught:
        await _command(manager)
    for value in ("nc", "gateway", "GATEWAY", "loop", "hop0"):
        assert value not in str(caught.value).split()


def _windows(shell: str | None, calls: list[str]) -> Any:
    async def resolve_shell(executable: str) -> str | None:
        calls.append(executable)
        return shell

    return patch("ssh_manager.proxy._resolve_shell", resolve_shell)


@pytest.mark.parametrize(("shell", "hops", "forced"), [
    # Win32-OpenSSH starts a ProxyCommand itself, so it is rendered for CreateProcess.
    (None, "  ProxyJump jump\n" + _JUMP, f'ssh {_FORCED} -F @CONFIG@ -W [%h]:%p jump'),
    (
        None, "  ProxyCommand ssh -F @CONFIG@ -W %h:%p jump\n" + _JUMP,
        f"ssh {_FORCED} -F @CONFIG@ -W %h:%p jump",
    ),
    (
        None, '  ProxyCommand cmd /c "ssh -F @CONFIG@ -W %h:%p jump"\n' + _JUMP,
        f'cmd /c "ssh {_FORCED} -F @CONFIG@ -W %h:%p jump"',
    ),
    # Git for Windows' ssh runs it through sh.
    ("/bin/sh", "  ProxyJump jump\n" + _JUMP, f"ssh {_FORCED} -F @CONFIG@ -W '[%h]:%p' jump"),
])
@pytest.mark.asyncio
async def test_windows_routes_are_forced_in_the_clients_syntax(
    tmp_path: Path, shell: str | None, hops: str, forced: str,
) -> None:
    manager = _manager(tmp_path, hops)
    calls: list[str] = []
    with patch("ssh_manager.proxy._is_windows", return_value=True), _windows(shell, calls):
        argv, _ = await manager.direct_stdio_command("peer", "copilot --acp")
    assert _route(argv) == forced.replace("@CONFIG@", str(tmp_path / "ssh_config"))
    assert calls == ["ssh"]


@pytest.mark.asyncio
async def test_windows_wrapped_hop_cannot_carry_a_route_of_its_own(tmp_path: Path) -> None:
    manager = _manager(
        tmp_path,
        "  ProxyCommand cmd /c ssh -F @CONFIG@ -W %h:%p jump\n"
        "Host jump\n  ProxyJump outer\n",
    )
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        _windows(None, []),
        pytest.raises(ValueError, match="wrapper"),
    ):
        await manager.direct_stdio_command("peer", "copilot --acp")


@pytest.mark.asyncio
async def test_windows_keeps_other_proxy_programs_verbatim(tmp_path: Path) -> None:
    command = '"C:\\Tools\\agent-containers.exe" ssh-stdio "sandbox-1"'
    manager = _manager(tmp_path, f"  ProxyCommand {command}\n")
    with patch("ssh_manager.proxy._is_windows", return_value=True), _windows(None, []):
        argv, _ = await manager.direct_stdio_command("peer", "copilot --acp")
    assert not any(arg.startswith("ProxyCommand=") for arg in argv)
    assert _effective(argv)["proxycommand"] == [command]
