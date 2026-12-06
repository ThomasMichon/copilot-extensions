"""On Windows a self-contained client refuses routes that need a proxy broker.

Uses the local ``ssh -G`` with an isolated configuration file and the Windows
launch path selected; nothing dials.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo
from ssh_manager.self_contained_launch import ProxiedRouteUnsupportedError

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)

_PROXIED = (
    "  ProxyJump jump-secret\n",
    "  ProxyJump user@jump-secret:2222,second-secret\n",
    "  ProxyCommand relay-secret %h %p\n",
    "  ProxyCommand \"ssh\" -o BatchMode=yes -W 127.0.0.1:22 jump-secret\n",
    "Match originalhost peer\n  ProxyJump jump-secret\n",
    "  Include {include}\n",
)


def _manager(
    tmp_path: Path,
    profile: str,
    *,
    proxy: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> ConnectionManager:
    include = tmp_path / "included"
    include.write_text("ProxyCommand relay-secret %h %p\n", encoding="utf-8")
    path = tmp_path / "ssh_config"
    path.write_text(
        f"Host peer\n  HostName 127.0.0.1\n{profile.format(include=include)}",
        encoding="utf-8",
    )
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(
            host_alias="peer", config_file=str(path), proxy_command=proxy,
            extra_options=dict(extra or {}),
        ),
        socket_path=tmp_path / "master.sock",
        master_process=None,
        platform=platform,
        port_forwards=[],
    )
    return manager


async def _launch(
    manager: ConnectionManager, *, windows: bool, forwards: tuple[str, ...] = (),
) -> list[str]:
    with patch("ssh_manager.proxy._is_windows", return_value=windows):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=forwards,
        )
    return argv


@pytest.mark.parametrize("forwards", [(), ("-R 20417:127.0.0.1:9857",)])
@pytest.mark.parametrize("profile", _PROXIED)
@pytest.mark.asyncio
async def test_windows_refuses_a_proxied_route(
    tmp_path: Path, profile: str, forwards: tuple[str, ...],
) -> None:
    manager = _manager(tmp_path, profile)
    with pytest.raises(ProxiedRouteUnsupportedError) as caught:
        await _launch(manager, windows=True, forwards=forwards)
    message = str(caught.value)
    assert isinstance(caught.value, ValueError)
    assert "route to peer" in message
    assert "secret" not in message and str(tmp_path) not in message
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("profile", _PROXIED)
@pytest.mark.asyncio
async def test_posix_keeps_the_same_routes(tmp_path: Path, profile: str) -> None:
    manager = _manager(tmp_path, profile)
    argv = await _launch(manager, windows=False)
    assert argv[-3:] == ["--", "peer", "copilot --acp"]


@pytest.mark.parametrize("profile", _PROXIED)
@pytest.mark.asyncio
async def test_windows_accepts_an_explicitly_disabled_route(
    tmp_path: Path, profile: str,
) -> None:
    manager = _manager(tmp_path, profile, proxy="none")
    argv = await _launch(manager, windows=True)
    assert argv.index("ProxyCommand=none") < argv.index("peer")


@pytest.mark.asyncio
async def test_windows_accepts_an_unproxied_route(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  User agent\n")
    argv = await _launch(manager, windows=True, forwards=("-R 20417:127.0.0.1:9857",))
    assert not any(arg.startswith("ProxyCommand=") for arg in argv)


@pytest.mark.parametrize("option", [
    {"ProxyCommand": "relay-secret %h %p"},
    {"ProxyJump": "jump-secret"},
])
@pytest.mark.asyncio
async def test_windows_refuses_a_route_from_extra_options(
    tmp_path: Path, option: Mapping[str, str],
) -> None:
    manager = _manager(tmp_path, "", proxy="none", extra=option)
    with pytest.raises(ProxiedRouteUnsupportedError) as caught:
        await _launch(manager, windows=True)
    assert "secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_windows_refuses_a_programmatic_proxy_command(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "", proxy="relay-secret %h %p")
    with pytest.raises(ProxiedRouteUnsupportedError):
        await _launch(manager, windows=True)
