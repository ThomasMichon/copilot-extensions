"""A self-contained stdio SSH command for an externally owned client."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig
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
async def test_direct_command_skips_master_and_carries_own_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, extra_options={"ControlPath": "/elsewhere"})
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, env = await manager.direct_stdio_command("peer", "copilot --acp")

    assert argv[0] == "ssh"
    assert argv[-2:] == ["peer", "copilot --acp"]
    # First value wins in ssh, so the isolating options precede profile options.
    assert argv.index("ControlPath=none") < argv.index("ControlPath=/elsewhere")
    assert "ControlMaster=no" in argv
    assert "ExitOnForwardFailure=no" in argv
    assert str(tmp_path / "master.sock") not in " ".join(argv)
    assert argv[argv.index("-R") + 1] == "9857:127.0.0.1:9857"
    assert "-T" in argv and "BatchMode=yes" in argv
    assert env is None
    assert manager._connections["peer"].child_processes == []


@pytest.mark.asyncio
async def test_direct_command_uses_explicit_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, _ = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 1:127.0.0.1:2"],
        )
    assert argv[argv.index("-R") + 1] == "1:127.0.0.1:2"
    assert "9857:127.0.0.1:9857" not in argv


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
