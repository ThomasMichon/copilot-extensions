"""A self-contained client's jump hosts never use the manager's private sockets.

Proxy routes are kept as configured; each ProxyJump hop is resolved with the
local ``ssh -G`` against an isolated configuration file. Nothing dials.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, resolve_effective_config
from ssh_manager.forward_ownership import (
    STRICT,
    check_effective_launch,
    plan_forwarding,
)
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo
from ssh_manager.self_contained_launch import _config_file, _inside

_POSIX_SSH = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)
_REFUSED = "multiplex over a connection this manager owns"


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


def _manager(tmp_path: Path, profile: str) -> tuple[ConnectionManager, Path]:
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    path = tmp_path / "ssh_config"
    text = f"Host peer\n  HostName 127.0.0.1\n{profile}".replace("@SOCKETS@", str(sockets))
    path.write_text(text, encoding="utf-8")
    platform = PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER, socket_dir=sockets, max_socket_path=108,
    )
    manager = ConnectionManager(platform=platform)
    manager._connections["peer"] = ConnectionInfo(
        host="peer",
        config=SSHConfig(host_alias="peer", config_file=str(path)),
        socket_path=sockets / "master.sock",
        master_process=None,
        platform=platform,
    )
    return manager, sockets


async def _launch(manager: ConnectionManager, recorder: _Recorder | None = None) -> list[str]:
    with (
        patch("ssh_manager.proxy._is_windows", return_value=False),
        patch(
            "ssh_manager.self_contained_launch.resolve_effective_config",
            recorder or resolve_effective_config,
        ),
    ):
        argv, _ = await manager.direct_stdio_command("peer", "true")
    return argv


@_POSIX_SSH
@pytest.mark.parametrize("profile", [
    # The destination's own hop, a later hop and an earlier one of a chain.
    "  ProxyJump hop\nHost hop\n  ControlPath @SOCKETS@/%r@%h:%p\n",
    "  ProxyJump first,hop\nHost hop\n  ControlPath @SOCKETS@/m\n",
    "  ProxyJump hop,last\nHost hop\n  ControlPath @SOCKETS@/m\n",
    # A hop's own configured jump continues the route.
    "  ProxyJump outer\nHost outer\n  ProxyJump hop\nHost hop\n  ControlPath @SOCKETS@/m\n",
    # ProxyJump expands the destination's tokens.
    "  ProxyJump %n-hop\nHost peer-hop\n  ControlPath @SOCKETS@/m\n",
    # A literal % leaves the directory known.
    "  ProxyJump hop\nHost hop\n  ControlPath @SOCKETS@/m%%x\n",
    "  ProxyJump hop\nMatch host hop\n  ControlPath @SOCKETS@/m\n",
])
@pytest.mark.asyncio
async def test_a_hop_using_the_managers_socket_directory_is_refused(
    tmp_path: Path, profile: str,
) -> None:
    manager, sockets = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match=_REFUSED) as caught:
        await _launch(manager)
    assert str(sockets) not in str(caught.value) and "hop" not in str(caught.value)


@_POSIX_SSH
@pytest.mark.asyncio
async def test_a_hop_through_a_symlink_into_the_socket_directory_is_refused(
    tmp_path: Path,
) -> None:
    manager, sockets = _manager(tmp_path, "  ProxyJump hop\nHost hop\n  ControlPath @LINK@/m\n")
    (tmp_path / "link").symlink_to(sockets, target_is_directory=True)
    config = tmp_path / "ssh_config"
    config.write_text(
        config.read_text(encoding="utf-8").replace("@LINK@", str(tmp_path / "link")),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=_REFUSED):
        await _launch(manager)


@_POSIX_SSH
@pytest.mark.parametrize("profile", [
    "  ProxyJump hop\n",
    "  ProxyJump hop\nHost hop\n  ControlMaster auto\n  ControlPath @SOCKETS@-mine/%C\n",
    "  ProxyJump hop\nHost hop\n  ControlPath @SOCKETS@%C\n",
    "  ProxyJump hop\nHost hop\n  ProxyCommand relay %h %p\n",
    # A ProxyCommand body is not parsed (a documented residual).
    "  ProxyCommand ssh -o ControlPath=@SOCKETS@/m -W %h:%p hop\n",
    "  ProxyJump user@hop:2222\nHost hop\n  ControlPath none\n",
])
@pytest.mark.asyncio
async def test_routes_are_kept_as_configured(tmp_path: Path, profile: str) -> None:
    manager, _ = _manager(tmp_path, profile)
    argv = await _launch(manager)
    assert not any(arg.startswith(("ProxyCommand=", "ProxyJump=")) for arg in argv)
    start = argv.index("ControlMaster=no") - 1
    assert argv[start:start + 6] == [
        "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
    ]
    assert start < argv.index("peer")


@_POSIX_SSH
@pytest.mark.asyncio
async def test_each_hop_resolves_as_openssh_would_run_it(tmp_path: Path) -> None:
    """``-l``/``-p`` from the jump, earlier hops as ``-J`` and the client's ``-F``."""
    manager, _ = _manager(tmp_path, "  Port 2200\n  ProxyJump first,admin@hop:2222\n")
    recorder = _Recorder()
    await _launch(manager, recorder)
    config = str(tmp_path / "ssh_config")
    hops = recorder.calls[2:]
    assert [call[1:] for call in hops] == [
        ["-l", "admin", "-p", "2222", "-J", "first", "-F", config,
         "-W", "[127.0.0.1]:2200", "hop"],
        ["-F", config, "-W", "[hop]:2222", "first"],
    ]
    assert all(call[0] == recorder.calls[0][0] for call in hops)


@_POSIX_SSH
@pytest.mark.asyncio
async def test_a_hop_jumping_through_itself_is_refused(tmp_path: Path) -> None:
    """OpenSSH itself rejects the hop, so the launch cannot be verified."""
    manager, _ = _manager(tmp_path, "  ProxyJump loop\nHost loop\n  ProxyJump loop\n")
    with pytest.raises(ValueError, match="Cannot verify the effective SSH configuration"):
        await _launch(manager)


@_POSIX_SSH
@pytest.mark.parametrize("profile", [
    "  ProxyJump a\nHost a\n  ProxyJump b\nHost b\n  ProxyJump a\n",
    "  ProxyJump " + ",".join(f"h{index}" for index in range(9)) + "\n",
])
@pytest.mark.asyncio
async def test_long_or_cyclic_routes_are_refused(tmp_path: Path, profile: str) -> None:
    manager, _ = _manager(tmp_path, profile)
    with pytest.raises(ValueError, match="too long or cyclic"):
        await _launch(manager)


@_POSIX_SSH
@pytest.mark.asyncio
async def test_a_route_of_eight_hops_is_followed(tmp_path: Path) -> None:
    hops = ",".join(f"h{index}" for index in range(8))
    manager, _ = _manager(tmp_path, f"  ProxyJump {hops}\n")
    recorder = _Recorder()
    await _launch(manager, recorder)
    assert len(recorder.calls) == 2 + 8


def test_control_path_inside_the_socket_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets = tmp_path / "home" / ".ssh-manager" / "sockets"
    sockets.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    real = str(sockets.resolve())
    assert _inside(str(sockets / "m"), real)
    assert _inside("~/.ssh-manager/sockets/m", real)
    assert _inside("~/.ssh-manager/sockets/%C", real)
    assert _inside(f"{sockets}/%C", real)
    assert _inside(str(sockets), real)
    assert not _inside(f"{sockets}%C", real)
    assert not _inside(f"{sockets}-other/m", real)
    assert not _inside("~/.ssh-manager/m", real)
    assert not _inside("none", real)
    assert not _inside(None, real)
    # A relative ControlPath is read from the directory the client runs in.
    assert _inside("sockets/m", real, str(sockets.parent))
    assert not _inside("sockets/m", real, str(tmp_path))


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("creating a symlink is not permitted here")


def test_containment_resolves_the_complete_path_first(tmp_path: Path) -> None:
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    (sockets / "m").touch()
    real = str(sockets.resolve())
    # A literal ``%`` names a real directory; its resolved path decides.
    literal = tmp_path / "route%C"
    _symlink(literal, sockets)
    assert _inside(f"{literal}/m", real)
    assert _inside(str(literal), real)
    outside = tmp_path / "outside%h"
    outside.mkdir()
    assert not _inside(f"{outside}/m", real)
    # A symlinked parent and a symlinked socket name are both followed.
    linked_parent = tmp_path / "linked"
    _symlink(linked_parent, tmp_path)
    assert _inside(f"{linked_parent}/sockets/m", real)
    _symlink(tmp_path / "alias", sockets / "m")
    assert _inside(str(tmp_path / "alias"), real)
    assert not _inside(str(tmp_path / "missing" / "m"), real)
    # An unexpanded token can only sit below a directory that is checked.
    assert _inside(f"{linked_parent}/sockets/%C/m", real)
    assert not _inside(f"{outside}/%C", real)


@pytest.mark.parametrize(("argv", "expected"), [
    (["ssh", "-F", "a", "peer"], "a"),
    (["ssh", "-Fa", "-F", "b", "peer"], "b"),
    (["ssh", "-TF", "a", "peer"], "a"),
    (["ssh", "-o", "-F x", "peer", "-F", "late"], "late"),
    (["ssh", "-l", "-F", "peer"], None),
    (["ssh", "-F", "a", "--", "peer", "-F", "late"], "a"),
    (["ssh", "-F", "a", "peer", "cmd", "-F", "late"], "a"),
    (["ssh", "peer"], None),
])
def test_config_file_selection(argv: list[str], expected: str | None) -> None:
    assert _config_file(argv) == expected


_CLIENT = (("controlmaster", "false"), ("clearallforwardings", "no"))


@pytest.mark.parametrize(("planned", "final"), [
    # A profile forward that moves between the two resolutions.
    ((("remoteforward", "7001 [127.0.0.1]:1"),), (("remoteforward", "7002 [127.0.0.1]:1"),)),
    ((("remoteforward", "7001 [127.0.0.1]:1"),), (("remoteforward", "7001 [127.0.0.1]:2"),)),
    # One of two identical declarations disappears.
    ((("localforward", "7001 [h]:1"), ("localforward", "7001 [h]:1")),
     (("localforward", "7001 [h]:1"), ("localforward", "7003 [h]:1"))),
])
def test_profile_forwards_must_resolve_identically_twice(
    planned: tuple[tuple[str, str], ...], final: tuple[tuple[str, str], ...],
) -> None:
    lenient = (*_CLIENT, ("exitonforwardfailure", "no"))
    plan = plan_forwarding("peer", (*lenient, *planned), [])
    assert plan.profile_forwards
    with pytest.raises(ValueError, match="inconsistently") as caught:
        check_effective_launch("peer", (*lenient, *final), [], plan=plan)
    assert "700" not in str(caught.value)


@pytest.mark.parametrize(("final", "error"), [
    # A declared forward that only the final resolution shows.
    ((("remoteforward", "7001 [127.0.0.1]:1"),), "binds forwards that were not requested"),
    ((("remoteforward", "[::1]:20417 [::1]:1"),), "contends"),
])
def test_requested_forwards_are_all_the_final_resolution_adds(
    final: tuple[tuple[str, str], ...], error: str,
) -> None:
    strict = (*_CLIENT, ("exitonforwardfailure", "yes"))
    requested = ("remoteforward", "20417 [127.0.0.1]:9857")
    plan = plan_forwarding("peer", strict, ["-R 20417:127.0.0.1:9857"])
    assert plan == STRICT
    check_effective_launch("peer", (*strict, requested), ["-R 20417:127.0.0.1:9857"], plan=plan)
    with pytest.raises(ValueError, match=error) as caught:
        check_effective_launch(
            "peer", (*strict, requested, *final), ["-R 20417:127.0.0.1:9857"], plan=plan,
        )
    assert "7001" not in str(caught.value)


def test_the_same_forward_multiset_in_another_order_is_accepted() -> None:
    lenient = (*_CLIENT, ("exitonforwardfailure", "no"))
    forwards = (("remoteforward", "7001 [127.0.0.1]:1"), ("dynamicforward", "7002"))
    plan = plan_forwarding("peer", (*lenient, *forwards), [])
    check_effective_launch("peer", (*lenient, *reversed(forwards)), [], plan=plan)
    spaced = (("remoteforward", "7001  [127.0.0.1]:1"), ("dynamicforward", "7002"))
    check_effective_launch("peer", (*lenient, *spaced), [], plan=plan)
