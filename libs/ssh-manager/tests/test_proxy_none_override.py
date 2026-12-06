"""An explicit ``proxy_command`` -- ``none`` included -- wins over the profile.

Uses the local ``ssh -G`` with an isolated configuration file; nothing dials.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, resolve_effective_config
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)

_PROFILES = (
    "  ProxyJump hop\n",
    "  ProxyCommand relay %h %p\n",
    "Match all\n  ProxyJump hop\n",
)


def _manager(
    tmp_path: Path, profile: str, proxy: str, extra: Mapping[str, str] | None = None,
) -> ConnectionManager:
    path = tmp_path / "ssh_config"
    path.write_text(f"Host peer\n  HostName 127.0.0.1\n{profile}", encoding="utf-8")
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


async def _proxy_settings(manager: ConnectionManager, windows: bool) -> dict[str, str]:
    with patch("ssh_manager.proxy._is_windows", return_value=windows):
        argv, env = await manager.direct_stdio_command("peer", "copilot --acp")
    effective = resolve_effective_config(argv, env=env, timeout=15)
    return {key: value for key, value in effective if key in {"proxycommand", "proxyjump"}}


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("profile", _PROFILES)
@pytest.mark.asyncio
async def test_explicit_none_disables_a_profile_proxy(
    tmp_path: Path, profile: str, windows: bool,
) -> None:
    manager = _manager(tmp_path, profile, "none")
    assert await _proxy_settings(manager, windows) == {}


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("profile", _PROFILES)
@pytest.mark.asyncio
async def test_an_explicit_proxy_command_replaces_the_profile_route(
    tmp_path: Path, profile: str, windows: bool,
) -> None:
    manager = _manager(tmp_path, profile, "tunnel %h %p")
    assert await _proxy_settings(manager, windows) == {"proxycommand": "tunnel %h %p"}


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.asyncio
async def test_explicit_extra_options_keep_precedence(tmp_path: Path, windows: bool) -> None:
    manager = _manager(
        tmp_path, "  ProxyJump hop\n", "none", {"ProxyCommand": "tunnel %h %p"},
    )
    with patch("ssh_manager.proxy._is_windows", return_value=windows):
        argv, _ = await manager.direct_stdio_command("peer", "copilot --acp")
    assert "ProxyCommand=none" not in argv
    assert await _proxy_settings(manager, windows) == {"proxycommand": "tunnel %h %p"}
