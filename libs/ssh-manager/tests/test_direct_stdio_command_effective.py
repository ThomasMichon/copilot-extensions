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


@pytest.mark.parametrize("profile", [
    "  RemoteForward 7001 127.0.0.1:7001\n",
    "  LocalForward 7002 127.0.0.1:22\n",
    "  DynamicForward 7003\n",
    "Match all\n  RemoteForward 0 127.0.0.1:7004\n",
])
@pytest.mark.asyncio
async def test_file_only_profile_forwards_are_refused(tmp_path: Path, profile: str) -> None:
    """A forward only the configuration file declares is not visible in SSHConfig."""
    manager = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match="unrequested"):
        await _command(manager, ["-R 20417:127.0.0.1:9857"])


@pytest.mark.asyncio
async def test_profile_cannot_clear_the_requested_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  ClearAllForwardings yes\n")
    argv = await _command(manager, ["-R 20417:127.0.0.1:9857"])
    effective = _effective(argv)
    assert effective["clearallforwardings"] == ["no"]
    assert effective["remoteforward"] == ["20417 [127.0.0.1]:9857"]


@pytest.mark.asyncio
async def test_profile_cannot_multiplex_or_skip_forward_failures(tmp_path: Path) -> None:
    manager = _manager(
        tmp_path,
        "  ControlMaster auto\n  ControlPath /run/master.sock\n"
        "  ExitOnForwardFailure no\n",
        extra_options={"ControlMaster": "yes", "ClearAllForwardings": "yes"},
    )
    effective = _effective(await _command(manager))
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
async def test_windows_resolved_profile_forwards_are_refused(tmp_path: Path) -> None:
    """Windows preparation resolves the profile itself; its forwards are still caught."""
    manager = _manager(tmp_path, "  RemoteForward 7001 127.0.0.1:7001\n")
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        pytest.raises(ValueError, match="unrequested -R 7001"),
    ):
        await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=["-R 20417:127.0.0.1:9857"],
        )


@pytest.mark.asyncio
async def test_windows_resolved_profile_keeps_requested_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "  ClearAllForwardings yes\n  ControlMaster auto\n")
    with patch("ssh_manager.proxy._is_windows", return_value=True):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    effective = _effective(argv)
    assert "ProxyCommand=none" in argv
    assert effective["clearallforwardings"] == ["no"]
    assert effective["controlmaster"] == ["false"]
    assert effective["remoteforward"] == ["20417 [127.0.0.1]:9857"]
