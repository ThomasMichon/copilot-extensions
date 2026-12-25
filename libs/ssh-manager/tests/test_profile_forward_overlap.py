"""Declared forwards are read without the requested ones, so overlaps show.

``ssh -G`` folds a declared forward identical to a requested one into a single
entry. Read together, an identical declaration beside an unrelated one looked
like a non-overlapping mixed plan: the client kept going after its own bind
failed and rode a listener it does not own. Uses the local ``ssh -G`` with an
isolated configuration file; nothing dials.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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

_REQUESTED = "-R 20417:127.0.0.1:9857"


class _Recorder:
    """The real ``ssh -G``, recording every command line it resolves."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None,
        timeout: float | None, cwd: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        self.calls.append(list(argv))
        return resolve_effective_config(argv, env=env, timeout=timeout, cwd=cwd)


def _manager(tmp_path: Path, profile: str) -> ConnectionManager:
    path = tmp_path / "ssh_config"
    path.write_text(f"Host peer\n  HostName 127.0.0.1\n{profile}", encoding="utf-8")
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(host_alias="peer", config_file=str(path)),
        socket_path=tmp_path / "master.sock",
        master_process=None,
        platform=platform,
        port_forwards=["-R 9857:127.0.0.1:9857"],
    )
    return manager


async def _command(
    manager: ConnectionManager, forwards: Sequence[str], *, windows: bool = False,
) -> list[str]:
    with patch("ssh_manager.proxy._is_windows", return_value=windows):
        argv, _ = await manager.direct_stdio_command(
            "peer", "copilot --acp", port_forwards=forwards,
        )
    return argv


def _forwards(argv: Sequence[str]) -> list[str]:
    return sorted(
        value for key, value in resolve_effective_config(argv, env=None, timeout=15)
        if key == "remoteforward"
    )


@pytest.mark.parametrize(("profile", "requested"), [
    # The reported case: an identical declaration beside an unrelated one.
    ("  RemoteForward 20417 127.0.0.1:9857\n  RemoteForward 7001 127.0.0.1:7001\n",
     _REQUESTED),
    # An identical declaration alone.
    ("  RemoteForward 20417 127.0.0.1:9857\n", _REQUESTED),
    # The same port spelled with leading zeros.
    ("  RemoteForward 020417 127.0.0.1:9857\n  RemoteForward 7001 127.0.0.1:7001\n",
     _REQUESTED),
    # The same port spelled as a TCP service name.
    ("  RemoteForward ssh 127.0.0.1:9857\n  RemoteForward 7001 127.0.0.1:7001\n",
     "-R 22:127.0.0.1:9857"),
    # The same port behind another loopback bind address.
    ("  RemoteForward [::1]:20417 [::1]:9857\n  RemoteForward 7001 127.0.0.1:7001\n",
     _REQUESTED),
    # Declared only through a Match block.
    ("Match all\n  RemoteForward 20417 127.0.0.1:9857\n  RemoteForward 7001 h:1\n",
     _REQUESTED),
])
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.asyncio
async def test_a_declared_forward_on_a_requested_port_is_refused(
    tmp_path: Path, profile: str, requested: str, windows: bool,
) -> None:
    manager = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match="contends") as caught:
        await _command(manager, [requested], windows=windows)
    message = str(caught.value)
    assert not any(value in message for value in ("20417", "7001", "9857", " 22"))
    assert caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_the_declared_forwards_are_resolved_without_the_requested_ones(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path, "  RemoteForward 7001 127.0.0.1:7001\n")
    recorder = _Recorder()
    with patch("ssh_manager.self_contained_launch.resolve_effective_config", recorder):
        argv = await _command(manager, [_REQUESTED])
    planned, final = recorder.calls
    assert "-R" not in planned
    assert final == argv
    assert argv[argv.index("-R") + 1] == "20417:127.0.0.1:9857"


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.asyncio
async def test_a_mixed_plan_on_distinct_ports_is_kept(tmp_path: Path, windows: bool) -> None:
    manager = _manager(
        tmp_path,
        "  RemoteForward 7001 127.0.0.1:7001\n  RemoteForward 7002 127.0.0.1:9857\n",
    )
    argv = await _command(manager, [_REQUESTED], windows=windows)
    assert "ExitOnForwardFailure=yes" not in argv
    assert argv.count("-R") == 1
    assert _forwards(argv) == [
        "20417 [127.0.0.1]:9857", "7001 [127.0.0.1]:7001", "7002 [127.0.0.1]:9857",
    ]


@pytest.mark.asyncio
async def test_a_requested_port_without_declared_forwards_stays_strict(
    tmp_path: Path,
) -> None:
    argv = await _command(_manager(tmp_path, ""), [_REQUESTED])
    assert "ExitOnForwardFailure=yes" in argv
    assert _forwards(argv) == ["20417 [127.0.0.1]:9857"]
