"""A self-contained stdio SSH command for an externally owned client."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward_ownership import forward_listener
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo


def _manager(tmp_path: Path, **config: Any) -> ConnectionManager:
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(host_alias="peer", **config),
        socket_path=tmp_path / "master.sock",
        master_process=None,
        platform=platform,
        port_forwards=["-R 9857:127.0.0.1:9857"],
    )
    return manager


@pytest.mark.asyncio
async def test_direct_command_skips_master_and_its_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, extra_options={"ControlPath": "/elsewhere"})
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, env = await manager.direct_stdio_command("peer", "copilot --acp")

    assert argv[0] == "ssh"
    assert argv[-2:] == ["peer", "copilot --acp"]
    # First value wins in ssh, so the isolating options precede profile options.
    assert argv.index("ControlPath=none") < argv.index("ControlPath=/elsewhere")
    assert "ControlMaster=no" in argv
    assert argv.index("ExitOnForwardFailure=yes") < argv.index("ControlPath=/elsewhere")
    assert str(tmp_path / "master.sock") not in " ".join(argv)
    # The master's listener stays the master's: the client never inherits it.
    assert "-R" not in argv
    assert "-T" in argv and "BatchMode=yes" in argv
    assert env is None
    assert manager._connections["peer"].child_processes == []


@pytest.mark.asyncio
async def test_direct_command_owns_only_its_explicit_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, _ = await manager.direct_stdio_command(
            "peer", "true",
            port_forwards=["-R 20417:127.0.0.1:9857", "-R 0:127.0.0.1:9858"],
        )
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "-R"] == [
        "20417:127.0.0.1:9857", "0:127.0.0.1:9858",
    ]
    assert "9857:127.0.0.1:9857" not in argv


@pytest.mark.parametrize("forward", [
    "-R 9857:127.0.0.1:1",
    "-R localhost:9857:127.0.0.1:1",
    "-R [::1]:9857:[::1]:1",
])
@pytest.mark.asyncio
async def test_direct_command_refuses_a_listener_the_master_binds(
    tmp_path: Path, forward: str,
) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="already binds"):
        await manager.direct_stdio_command("peer", "true", port_forwards=[forward])


@pytest.mark.asyncio
async def test_direct_command_refuses_duplicate_and_unparsed_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="already binds"):
        await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:1", "-R 20417:127.0.0.1:2"],
        )
    with pytest.raises(ValueError, match="Unsupported"):
        await manager.direct_stdio_command("peer", "true", port_forwards=["-X 1:h:2"])


@pytest.mark.asyncio
async def test_direct_command_refuses_profile_declared_forwards(tmp_path: Path) -> None:
    manager = _manager(
        tmp_path,
        effective_config=(("hostname", "peer"), ("remoteforward", "7001 [127.0.0.1]:7001")),
    )
    with pytest.raises(ValueError, match="profile"):
        await manager.direct_stdio_command("peer", "true")


@pytest.mark.parametrize(("forward", "listener"), [
    ("-R 9857:127.0.0.1:9857", ("-R", "9857")),
    ("-R 127.0.0.1:9857:localhost:22", ("-R", "9857")),
    ("-R [::1]:9857:[::1]:22", ("-R", "9857")),
    ("-R 9857", ("-R", "9857")),
    ("-R /run/remote.sock:/run/local.sock", ("-R", "/run/remote.sock")),
    ("-L 8080:127.0.0.1:80", ("-L", "8080")),
    ("-L /run/local.sock:127.0.0.1:80", ("-L", "/run/local.sock")),
    ("-D 1080", ("-D", "1080")),
    ("-D 127.0.0.1:1080", ("-D", "1080")),
    ("-R", None),
    ("-R host:port:h:1", None),
    ("-X 1:h:2", None),
])
def test_forward_listener(forward: str, listener: tuple[str, str] | None) -> None:
    assert forward_listener(forward) == listener


@pytest.mark.asyncio
async def test_direct_command_requires_connection(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="No connection"):
        await manager.direct_stdio_command("missing", "true")


@pytest.mark.asyncio
async def test_windows_brokered_route_fails_loud(tmp_path: Path) -> None:
    manager = _manager(tmp_path, proxy_command="relay %h %p")

    async def prepared(
        args: Sequence[str], config: SSHConfig, executable: str, **_kwargs: Any,
    ) -> tuple[tuple[str, ...], SSHConfig]:
        return tuple(args), config

    async def no_route(*_args: Any, **_kwargs: Any) -> None:
        return None

    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        patch("ssh_manager.proxy.prepare_windows_launch", prepared),
        patch("ssh_manager.proxy.resolve_jump_route", no_route),
        pytest.raises(RuntimeError, match="proxy broker"),
    ):
        await manager.direct_stdio_command("peer", "true")
