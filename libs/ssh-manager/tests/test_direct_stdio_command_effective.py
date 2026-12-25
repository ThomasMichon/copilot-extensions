"""A self-contained client is verified against what OpenSSH would really run.

Uses the local ``ssh -G`` with an isolated configuration file; nothing dials.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest
from agent_procutil import no_window_kwargs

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
        config=SSHConfig(host_alias="peer", **{"config_file": str(path), **config}),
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
    ("  RemoteForward localhost:20417 127.0.0.1:1111\n", "-R 127.0.0.1:20417:127.0.0.1:9857"),
    ("Match all\n  RemoteForward [::1]:20418 127.0.0.1:1\n", "-R 20418:127.0.0.1:9857"),
])
@pytest.mark.asyncio
async def test_profile_forwards_cannot_contend_for_requested_ports(
    tmp_path: Path, profile: str, requested: str,
) -> None:
    manager = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match="contends") as caught:
        await _command(manager, [requested])
    assert not any(port in str(caught.value) for port in ("1111", "20417", "20418"))


@pytest.mark.parametrize("profile", [
    "  LocalForward 20417 127.0.0.1:22\n",
    "  DynamicForward 20417\n",
    "  RemoteForward /run/20417.sock 127.0.0.1:22\n",
])
@pytest.mark.asyncio
async def test_other_profile_forwards_never_contend_for_a_requested_port(
    tmp_path: Path, profile: str,
) -> None:
    """Local, dynamic and far-side socket listeners cannot hold a far-side TCP port."""
    manager = _manager(tmp_path, profile)
    argv = await _command(manager, ["-R 20417:127.0.0.1:9857"])
    assert "ExitOnForwardFailure=yes" not in argv
    assert "20417 [127.0.0.1]:9857" in _effective(argv)["remoteforward"]


@pytest.mark.asyncio
async def test_identical_profile_and_requested_forward_is_refused(tmp_path: Path) -> None:
    """``ssh -G`` folds the two into one entry, so the profile is read on its own."""
    manager = _manager(tmp_path, "  RemoteForward 20417 127.0.0.1:9857\n")
    with pytest.raises(ValueError, match="contends") as caught:
        await _command(manager, ["-R 20417:127.0.0.1:9857"])
    assert "20417" not in str(caught.value)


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
async def test_every_accepted_forward_form_resolves_as_owned(tmp_path: Path) -> None:
    manager = _manager(tmp_path, "")
    forwards = [
        "-R 20417:127.0.0.1:9857",
        "-R 127.0.0.1:20418:127.0.0.1:9858",
        "-R [::1]:20419:[::1]:9859",
    ]
    argv = await _command(manager, forwards)
    assert argv[-3:] == ["--", "peer", "copilot --acp"]
    effective = _effective(argv)
    assert effective["exitonforwardfailure"] == ["yes"]
    assert sorted(effective["remoteforward"]) == [
        "20417 [127.0.0.1]:9857", "[127.0.0.1]:20418 [127.0.0.1]:9858",
        "[::1]:20419 [::1]:9859",
    ]


@pytest.mark.parametrize("forward", [
    "-L 7005:/run/local.sock",
    "-R /run/far.sock:127.0.0.1:9857",
    "-R 0:127.0.0.1:9858",
    "-D [::1]:7006",
])
@pytest.mark.asyncio
async def test_unsupported_forwards_are_refused_before_resolving(
    tmp_path: Path, forward: str,
) -> None:
    manager = _manager(tmp_path, "")
    with (
        patch("ssh_manager.self_contained_launch.resolve_effective_config") as resolve,
        pytest.raises(ValueError, match="^Unsupported SSH forward specification"),
    ):
        await _command(manager, [forward])
    resolve.assert_not_called()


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


@pytest.mark.asyncio
async def test_profile_remote_command_never_replaces_the_session_command(
    tmp_path: Path,
) -> None:
    """OpenSSH accepts the returned command although the profile sets RemoteCommand."""
    manager = _manager(tmp_path, "  Port 1\n  RemoteCommand echo profile\n")
    argv = await _command(manager)
    # A proxy that exits at once ends the attempt without touching the network.
    probe = [argv[0], "-o", "ProxyCommand=false", *argv[1:]]
    result = subprocess.run(
        probe, capture_output=True, text=True, timeout=30, check=False,
        **no_window_kwargs(),
    )
    assert "Cannot execute command-line and remote command" not in result.stderr
    index = probe.index("RemoteCommand=none")
    unprotected = probe[: index - 1] + probe[index + 1:]
    refused = subprocess.run(
        unprotected, capture_output=True, text=True, timeout=30, check=False,
        **no_window_kwargs(),
    )
    assert "Cannot execute command-line and remote command" in refused.stderr


@pytest.mark.asyncio
async def test_relative_paths_resolve_in_the_spawn_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative ``-F`` file, used by every jump-hop check too, is read in ``cwd``."""
    profile = "  ProxyJump hop\nHost hop\n  HostName 127.0.0.1\n"
    manager = _manager(tmp_path, profile, config_file="ssh_config")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with patch("ssh_manager.proxy._is_windows", return_value=False):
        argv, _ = await manager.direct_stdio_command("peer", "true", cwd=tmp_path)
        assert argv[argv.index("-F") + 1] == "ssh_config"
        with pytest.raises(ValueError, match="Cannot verify"):
            await manager.direct_stdio_command("peer", "true")
