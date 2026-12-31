"""Option parsing follows OpenSSH, so a remote ``-G`` is never a config dump."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import (
    SSHConfig,
    SSHProfileResolutionError,
    client_options,
    resolve_effective_config,
)
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo


@pytest.mark.parametrize(("args", "options"), [
    (["peer"], []),
    (["-p22", "peer", "-NG"], [("p", "22"), ("N", None), ("G", None)]),
    (["peer", "-o", "BatchMode=yes", "cmd", "-G"], [("o", "BatchMode=yes")]),
    (["--", "peer", "-G"], []),
    (["-T", "--", "peer", "-G"], [("T", None)]),
    (["peer", "--", "-G"], []),
    (["peer", "cmd", "-G"], []),
    (["-l", "-G", "peer", "-G"], [("l", "-G"), ("G", None)]),
    (["-o"], [("o", None)]),
    (["-Fcfg", "peer", "-F", "late"], [("F", "cfg"), ("F", "late")]),
    (["-", "peer", "-G"], []),
])
def test_client_options(
    args: list[str], options: list[tuple[str, str | None]],
) -> None:
    assert list(client_options(args)) == options


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)
@pytest.mark.asyncio
async def test_a_remote_command_word_like_an_option_is_not_parsed(tmp_path: Path) -> None:
    """``--`` before the destination keeps OpenSSH from reading the command."""
    config = tmp_path / "ssh_config"
    config.write_text("Host peer\n  HostName 127.0.0.1\n", encoding="utf-8")
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(host_alias="peer", config_file=str(config)),
        socket_path=tmp_path / "master.sock",
        master_process=None,
        platform=platform,
        port_forwards=[],
    )
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, _ = await manager.direct_stdio_command("peer", "-G")
    assert argv[-3:] == ["--", "peer", "-G"]
    effective = dict(resolve_effective_config(argv, env=None, timeout=15))
    assert effective["hostname"] == "127.0.0.1"
    assert effective["controlmaster"] in {"false", "no"}
    without = [word for word in argv if word != "--"]
    with pytest.raises(SSHProfileResolutionError, match="already requests -G"):
        resolve_effective_config(without, env=None, timeout=15)
