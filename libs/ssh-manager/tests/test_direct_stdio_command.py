"""A self-contained stdio SSH command for an externally owned client."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
import random
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, SSHProfileResolutionError
from ssh_manager.forward_ownership import (
    check_effective_launch,
    forward_listener,
    owned_forward_args,
)
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo

_EFFECTIVE_KEYS = {"-L": "localforward", "-R": "remoteforward", "-D": "dynamicforward"}
_SELF_CONTAINED = (
    ("controlmaster", "false"), ("clearallforwardings", "no"),
    ("exitonforwardfailure", "yes"),
)


def _effective(
    argv: Sequence[str], *extra: tuple[str, str], **values: str,
) -> tuple[tuple[str, str], ...]:
    """What ``ssh -G`` prints for ``argv``'s forwards, plus profile lines."""
    lines = [(key, values.pop(key, value)) for key, value in _SELF_CONTAINED]
    lines.extend(values.items())
    for flag, spec in zip(argv, argv[1:]):
        listener = forward_listener(f"{flag} {spec}") if flag in _EFFECTIVE_KEYS else None
        if listener is not None:
            lines.append((_EFFECTIVE_KEYS[flag], f"{listener[1]} [127.0.0.1]:1"))
    return (*lines, *extra)


class _Resolver:
    """Stands in for ``ssh -G``, recording the command line it resolves."""

    def __init__(self) -> None:
        self.extra: tuple[tuple[str, str], ...] = ()
        self.values: dict[str, str] = {}
        self.calls: list[tuple[list[str], Mapping[str, str] | None]] = []
        self.error: Exception | None = None

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None,
        timeout: float | None, cwd: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        self.calls.append((list(argv), env))
        if self.error is not None:
            raise self.error
        return _effective(argv, *self.extra, **dict(self.values))


def _posix() -> Any:
    return patch("ssh_manager.proxy._is_windows", return_value=False)


@pytest.fixture(autouse=True)
def resolver() -> Iterator[_Resolver]:
    fake = _Resolver()
    with patch("ssh_manager.forward_ownership.resolve_effective_config", fake):
        yield fake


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
    with pytest.raises(ValueError, match="reuses a listener reserved"):
        await manager.direct_stdio_command("peer", "true", port_forwards=[forward])


@pytest.mark.asyncio
async def test_direct_command_refuses_duplicate_and_unparsed_forwards(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="reuses a listener reserved"):
        await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:1", "-R 20417:127.0.0.1:2"],
        )
    with pytest.raises(ValueError, match="Unsupported"):
        await manager.direct_stdio_command("peer", "true", port_forwards=["-X 1:h:2"])


@pytest.mark.asyncio
async def test_direct_command_verifies_its_final_command_line(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path, process_env={"PINNED": "1"})
    with _posix():
        argv, env = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    assert resolver.calls == [(argv, env)]
    assert env == {"PINNED": "1"}
    assert argv.index("ClearAllForwardings=no") < argv.index("-R")


@pytest.mark.parametrize("extra", [
    ("remoteforward", "7001 [127.0.0.1]:7001"),
    ("remoteforward", "0 [127.0.0.1]:7001"),
    ("localforward", "[localhost]:7002 [h]:22"),
    ("dynamicforward", "1080"),
    ("remoteforward", "/run/far.sock /run/near.sock"),
])
@pytest.mark.asyncio
async def test_direct_command_refuses_unrequested_effective_forwards(
    tmp_path: Path, resolver: _Resolver, extra: tuple[str, str],
) -> None:
    """A profile file, Include or Match can add forwards no SSHConfig field shows."""
    manager = _manager(tmp_path, config_file=str(tmp_path / "profile"))
    resolver.extra = (extra,)
    with _posix(), pytest.raises(ValueError, match="unrequested"):
        await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )


@pytest.mark.parametrize(("key", "value"), [
    ("clearallforwardings", "yes"),
    ("controlmaster", "auto"),
    ("controlmaster", "true"),
    ("controlpath", "/run/master.sock"),
    ("exitonforwardfailure", "no"),
    ("tunnel", "point-to-point"),
    ("sessiontype", "none"),
    ("stdinnull", "yes"),
    ("forkafterauthentication", "yes"),
])
@pytest.mark.asyncio
async def test_direct_command_refuses_effective_options_that_break_ownership(
    tmp_path: Path, resolver: _Resolver, key: str, value: str,
) -> None:
    manager = _manager(tmp_path)
    resolver.values = {key: value}
    with _posix(), pytest.raises(ValueError, match=key):
        await manager.direct_stdio_command("peer", "true")


@pytest.mark.parametrize("key", ["controlmaster", "clearallforwardings", "exitonforwardfailure"])
def test_effective_check_fails_closed_on_missing_keys(key: str) -> None:
    effective = [line for line in _SELF_CONTAINED if line[0] != key]
    with pytest.raises(ValueError, match="unset"):
        check_effective_launch("peer", effective, [])


def test_effective_check_reports_cleared_forwards() -> None:
    with pytest.raises(ValueError, match="missing -R 20417"):
        check_effective_launch("peer", _SELF_CONTAINED, ["-R 20417:127.0.0.1:9857"])


def test_effective_check_matches_listeners_as_a_multiset() -> None:
    requested = ["-R 0:127.0.0.1:1", "-R 0:127.0.0.1:2", "-L /run/a.sock:/run/b.sock"]
    effective = (
        *_SELF_CONTAINED,
        ("remoteforward", "0 [127.0.0.1]:1"),
        ("remoteforward", "0 [127.0.0.1]:2"),
        # ssh -G also prints a local forward to a socket path as dynamic.
        ("dynamicforward", "/run/a.sock"),
        ("localforward", "/run/a.sock /run/b.sock"),
    )
    check_effective_launch("peer", effective, requested)
    with pytest.raises(ValueError, match="missing -R 0"):
        check_effective_launch("peer", effective[:-3] + effective[-2:], requested)
    with pytest.raises(ValueError, match="Unrecognised"):
        check_effective_launch("peer", (*effective, ("remoteforward", "")), requested)


@pytest.mark.asyncio
async def test_unresolvable_configuration_fails_closed(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path)
    resolver.error = SSHProfileResolutionError("Bad configuration option: nope")
    with _posix(), pytest.raises(ValueError, match="Cannot verify.*nope"):
        await manager.direct_stdio_command("peer", "true")


@pytest.mark.asyncio
async def test_windows_resolved_profile_is_checked_after_preparation(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    """Windows preparation can select a profile file whose forwards it then carries."""
    manager = _manager(tmp_path)
    profile = str(tmp_path / "selected-profile")

    async def prepared(
        args: Sequence[str], config: SSHConfig, executable: str, **_kwargs: Any,
    ) -> tuple[tuple[str, ...], SSHConfig]:
        return (args[0], "-F", profile, *args[1:]), config

    async def no_route(*_args: Any, **_kwargs: Any) -> None:
        return None

    resolver.extra = (("remoteforward", "7001 [127.0.0.1]:7001"),)
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        patch("ssh_manager.proxy.prepare_windows_launch", prepared),
        patch("ssh_manager.proxy.resolve_jump_route", no_route),
        pytest.raises(ValueError, match="unrequested -R 7001"),
    ):
        await manager.direct_stdio_command("peer", "true")
    assert resolver.calls[-1][0][1:3] == ["-F", profile]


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
    ("-R :", None),
    ("-L :", None),
    ("-D :", None),
    ("-R ::", None),
    ("-L :::", None),
    ("-R host:port:h:1", None),
    ("-R 1:2:3:4:5", None),
    ("-L [::1]", None),
    ("-R [::1]:9857:/run/local.sock", ("-R", "9857")),
    ("-X 1:h:2", None),
])
def test_forward_listener(forward: str, listener: tuple[str, str] | None) -> None:
    assert forward_listener(forward) == listener


def test_forward_parsing_never_raises_unexpectedly() -> None:
    """Arbitrary specs parse to a listener or are refused with ``ValueError``."""
    rng = random.Random(20261205)
    alphabet = ":[]/0123456789a "
    specs = ["", ":", "::", "[", "]", "[]", "[:]", "/", ":/", "/:", "1:", ":1"]
    specs += ["".join(rng.choice(alphabet) for _ in range(rng.randrange(12))) for _ in range(3000)]
    for flag in ("-L", "-R", "-D", "-X", ""):
        for spec in specs:
            forward = f"{flag} {spec}"
            listener = forward_listener(forward)
            if listener is not None:
                assert listener[0] == flag
                assert listener[1].isdigit() or listener[1].startswith("/")
            try:
                args = owned_forward_args("peer", [], [forward])
            except ValueError:
                assert listener is None
            else:
                assert listener is not None and args[0] == flag
    for spec in specs:
        # Every effective forward is unrequested here, parsed or not.
        with pytest.raises(ValueError):
            check_effective_launch("peer", (*_SELF_CONTAINED, ("remoteforward", spec)), [])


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
