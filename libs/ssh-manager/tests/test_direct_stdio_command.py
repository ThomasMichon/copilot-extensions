"""A self-contained stdio SSH command for an externally owned client."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
import random
import shlex
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, SSHProfileResolutionError
from ssh_manager.forward_ownership import (
    STRICT,
    ForwardingPlan,
    check_effective_launch,
    forward_listener,
    owned_forward_args,
    plan_forwarding,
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
    with patch("ssh_manager.self_contained_launch.resolve_effective_config", fake):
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


@pytest.mark.parametrize("forwards", [
    ["-R 20417:127.0.0.1:1", "-R 20417:127.0.0.1:2"],
    ["-R 20417:127.0.0.1:1", "-R *:20417:127.0.0.1:2"],
    # -L and -D bind listeners in the same local namespace.
    ["-L 7000:127.0.0.1:1", "-D 7000"],
    ["-D localhost:7000", "-L [::1]:7000:127.0.0.1:1"],
    ["-L /run/a.sock:127.0.0.1:1", "-D /run/a.sock"],
])
@pytest.mark.asyncio
async def test_direct_command_refuses_duplicate_listeners(
    tmp_path: Path, forwards: list[str],
) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="reuses a listener reserved"):
        await manager.direct_stdio_command("peer", "true", port_forwards=forwards)


@pytest.mark.parametrize("forward", ["-X 1:h:2", "-D 1:", "-L 8080:h:", "-R \\:1:h:2"])
@pytest.mark.asyncio
async def test_direct_command_refuses_unparsed_forwards(tmp_path: Path, forward: str) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="^Unsupported SSH forward specification$"):
        await manager.direct_stdio_command("peer", "true", port_forwards=[forward])


def test_local_and_dynamic_forwards_share_reserved_listeners() -> None:
    with pytest.raises(ValueError, match="-L/-D forward reuses a listener reserved"):
        owned_forward_args("peer", ["-D 7000"], ["-L 7000:127.0.0.1:1"])
    with pytest.raises(ValueError, match="-L/-D forward reuses a listener reserved"):
        owned_forward_args("peer", ["-L 0.0.0.0:7000:127.0.0.1:1"], ["-D [::1]:7000"])
    # A far-side listener does not contend with a local one on the same port.
    assert owned_forward_args("peer", ["-R 7000:127.0.0.1:1"], ["-L 7000:127.0.0.1:1"]) == [
        "-L", "7000:127.0.0.1:1",
    ]
    assert owned_forward_args("peer", ["-D 0"], ["-L 0:127.0.0.1:1", "-D 0"]) == [
        "-L", "0:127.0.0.1:1", "-D", "0",
    ]


@pytest.mark.asyncio
async def test_direct_command_verifies_its_final_command_line(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path, process_env={"PINNED": "1"})
    with _posix():
        argv, env = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    # The plan comes from a first resolution without forwarding overrides.
    (planned, planned_env), final = resolver.calls
    assert "ExitOnForwardFailure=yes" not in planned and planned_env == env
    assert final == (argv, env)
    assert env == {"PINNED": "1"}
    assert argv.index("ClearAllForwardings=no") < argv.index("-R")
    assert argv.index("ExitOnForwardFailure=yes") < argv.index("-R")


@pytest.mark.parametrize("extra", [
    ("remoteforward", "7001 [127.0.0.1]:7001"),
    ("remoteforward", "0 [127.0.0.1]:7001"),
    ("localforward", "[localhost]:7002 [h]:22"),
    ("dynamicforward", "1080"),
    ("remoteforward", "/run/far.sock /run/near.sock"),
])
@pytest.mark.parametrize("requested", [[], ["-R 20417:127.0.0.1:9857", "-R 0:127.0.0.1:1"]])
@pytest.mark.asyncio
async def test_profile_forwards_stay_best_effort_beside_requested_ones(
    tmp_path: Path, resolver: _Resolver, extra: tuple[str, str], requested: list[str],
) -> None:
    """A profile file, Include or Match can add forwards no SSHConfig field shows.

    They run as configured, unowned; the client does not end when one fails.
    """
    manager = _manager(tmp_path, config_file=str(tmp_path / "profile"))
    resolver.extra = (extra,)
    with _posix():
        argv, _ = await manager.direct_stdio_command("peer", "true", port_forwards=requested)
    assert "ExitOnForwardFailure=yes" not in argv
    assert argv.index("ClearAllForwardings=no") < argv.index("peer")
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "-R"] == [
        spec.split()[1] for spec in requested
    ]


@pytest.mark.parametrize(("extra", "requested"), [
    (("remoteforward", "20417 [127.0.0.1]:1111"), "-R 20417:127.0.0.1:9857"),
    (("remoteforward", "[localhost]:20417 [127.0.0.1]:1111"), "-R 20417:127.0.0.1:9857"),
    (("localforward", "7002 [h]:22"), "-D 7002"),
    (("dynamicforward", "[::1]:7003"), "-L 7003:h:22"),
    (("localforward", "/run/a.sock /run/b.sock"), "-L /run/a.sock:/run/c.sock"),
])
@pytest.mark.asyncio
async def test_profile_forwards_cannot_contend_for_a_requested_listener(
    tmp_path: Path, resolver: _Resolver, extra: tuple[str, str], requested: str,
) -> None:
    manager = _manager(tmp_path)
    resolver.extra = (extra,)
    with _posix(), pytest.raises(ValueError, match="contends") as caught:
        await manager.direct_stdio_command("peer", "true", port_forwards=[requested])
    assert not any(value in str(caught.value) for value in ("7002", "7003", "20417", "/run"))


@pytest.mark.asyncio
async def test_configuration_that_clears_forwarding_is_kept_only_without_requests(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path)
    resolver.values = {"clearallforwardings": "yes"}
    with _posix():
        argv, _ = await manager.direct_stdio_command("peer", "true")
        assert "ClearAllForwardings=no" not in argv
        assert "ExitOnForwardFailure=yes" in argv
        with pytest.raises(ValueError, match="clears all forwarding"):
            await manager.direct_stdio_command(
                "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
            )


@pytest.mark.parametrize(("key", "value"), [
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
@pytest.mark.parametrize("plan", [STRICT, ForwardingPlan((), profile_forwards=True)])
def test_effective_check_fails_closed_on_missing_keys(key: str, plan: ForwardingPlan) -> None:
    effective = [line for line in _SELF_CONTAINED if line[0] != key]
    with pytest.raises(ValueError, match="unset"):
        check_effective_launch("peer", effective, [], plan=plan)


def test_effective_check_holds_the_planned_forwarding() -> None:
    declared = ("remoteforward", "7001 [127.0.0.1]:1")
    requested = ("remoteforward", "20417 [127.0.0.1]:1")
    kept = ForwardingPlan((), profile_forwards=True)
    lenient = (("controlmaster", "false"), ("clearallforwardings", "no"),
               ("exitonforwardfailure", "no"))
    check_effective_launch("peer", (*lenient, declared, requested), ["-R 20417:h:2"], plan=kept)
    with pytest.raises(ValueError, match="exitonforwardfailure"):
        check_effective_launch("peer", (*lenient, declared, requested), ["-R 20417:h:2"])
    with pytest.raises(ValueError, match="missing -R 20417"):
        check_effective_launch("peer", (*lenient, declared), ["-R 20417:h:2"], plan=kept)
    with pytest.raises(ValueError, match="inconsistently"):
        check_effective_launch("peer", (*lenient, requested), ["-R 20417:h:2"], plan=kept)
    with pytest.raises(ValueError, match="contends"):
        check_effective_launch(
            "peer", (*lenient, requested, requested), ["-R 20417:h:2"], plan=kept,
        )
    with pytest.raises(ValueError, match="clearallforwardings"):
        check_effective_launch(
            "peer", (*lenient[:1], ("clearallforwardings", "yes"), lenient[2], declared), [],
            plan=kept,
        )
    clears = ForwardingPlan((), clears=True)
    check_effective_launch("peer", (*_SELF_CONTAINED[:1], ("clearallforwardings", "yes"),
                                    _SELF_CONTAINED[2]), [], plan=clears)
    with pytest.raises(ValueError, match="clearallforwardings"):
        check_effective_launch("peer", _SELF_CONTAINED, [], plan=clears)


@pytest.mark.parametrize(("effective", "requested", "expected"), [
    ((), [], STRICT),
    ((("remoteforward", "20417 [127.0.0.1]:1"),), ["-R 20417:h:2"], STRICT),
    ((("remoteforward", "7001 [127.0.0.1]:1"),), [], ForwardingPlan(
        ("-o", "ClearAllForwardings=no"), profile_forwards=True,
    )),
    ((("remoteforward", "0 [127.0.0.1]:1"), ("remoteforward", "0 [127.0.0.1]:2")),
     ["-R 0:h:2"], ForwardingPlan(("-o", "ClearAllForwardings=no"), profile_forwards=True)),
    ((("clearallforwardings", "yes"),), [], ForwardingPlan(
        ("-o", "ExitOnForwardFailure=yes"), clears=True,
    )),
])
def test_forwarding_plan(
    effective: tuple[tuple[str, str], ...], requested: list[str], expected: ForwardingPlan,
) -> None:
    assert plan_forwarding("peer", effective, requested) == expected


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


def test_socket_echo_discount_never_hides_a_forward() -> None:
    to_socket = ("localforward", "8080 /run/x.sock")
    # Without the dynamic echo the local forward still counts exactly once.
    check_effective_launch("peer", (*_SELF_CONTAINED, to_socket), ["-L 8080:/run/x.sock"])
    with pytest.raises(ValueError, match="unrequested"):
        check_effective_launch("peer", (*_SELF_CONTAINED, to_socket), [])
    # A genuine dynamic forward beside the echo is still reported.
    doubled = (*_SELF_CONTAINED, ("dynamicforward", "8080"), ("dynamicforward", "8080"), to_socket)
    with pytest.raises(ValueError, match="unrequested"):
        check_effective_launch("peer", doubled, ["-L 8080:/run/x.sock"])


@pytest.mark.asyncio
async def test_unresolvable_configuration_fails_closed(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path)
    resolver.error = SSHProfileResolutionError("Bad configuration option: nope")
    with _posix(), pytest.raises(ValueError, match="Cannot verify") as caught:
        await manager.direct_stdio_command("peer", "true")
    assert "nope" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


_FAILURES = [
    SSHProfileResolutionError("profile secret-value rejected"),
    OSError("secret-value"),
    subprocess.TimeoutExpired(["ssh", "secret-value"], 5),
]


@pytest.mark.parametrize(("stage", "error"), [
    *(("resolve", error) for error in _FAILURES),
    ("client", RuntimeError("Could not identify SSH client: secret-value")),
    *(("client", error) for error in _FAILURES[1:]),
    *(("probe", error) for error in _FAILURES),
])
@pytest.mark.asyncio
async def test_windows_preparation_failures_raise_value_free_value_errors(
    tmp_path: Path, resolver: _Resolver, stage: str, error: Exception,
) -> None:
    """Resolving the profile, identifying the client or probing a hop may fail."""
    manager = _manager(tmp_path)
    resolver.values = {"proxycommand": "ssh -W %h:%p secret-value"}
    if stage == "resolve":
        resolver.error = error

    async def client_shell(_executable: str) -> str | None:
        if stage == "client":
            raise error
        return "/bin/sh"

    def probe(*_args: Any) -> tuple[tuple[str, str], ...]:
        raise error

    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        patch("ssh_manager.proxy._resolve_shell", client_shell),
        patch("ssh_manager.self_contained_launch._run_probe", probe),
        pytest.raises(ValueError, match="for peer$") as caught,
    ):
        await manager.direct_stdio_command("peer", "true")
    assert "secret-value" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize("error", [OSError("secret-value"), subprocess.TimeoutExpired("x", 1)])
@pytest.mark.asyncio
async def test_posix_verification_failures_raise_value_free_value_errors(
    tmp_path: Path, resolver: _Resolver, error: Exception,
) -> None:
    manager = _manager(tmp_path)
    resolver.error = error
    with _posix(), pytest.raises(ValueError, match="for peer$") as caught:
        await manager.direct_stdio_command("peer", "true")
    assert "secret-value" not in str(caught.value)


@pytest.mark.asyncio
async def test_effective_route_must_be_the_forced_one(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    """A route the client did not force is never accepted on trust."""
    manager = _manager(tmp_path)
    resolver.values = {"proxyjump": "none", "proxycommand": "none"}
    with _posix():
        argv, _ = await manager.direct_stdio_command("peer", "true")
    assert not any(arg.startswith("ProxyCommand=") for arg in argv)
    with pytest.raises(ValueError, match="ProxyJump"):
        check_effective_launch("peer", (*_SELF_CONTAINED, ("proxyjump", "hop")), [])
    with pytest.raises(ValueError, match="independent proxy route"):
        check_effective_launch("peer", (*_SELF_CONTAINED, ("proxycommand", "nc h 22")), [])
    forced = "ssh -o ControlMaster=no -W '[%h]:%p' hop"
    check_effective_launch(
        "peer", (*_SELF_CONTAINED, ("proxycommand", forced), ("proxyusefdpass", "no")), [],
        proxy=forced,
    )
    with pytest.raises(ValueError, match="independent proxy route"):
        check_effective_launch(
            "peer", (*_SELF_CONTAINED, ("proxycommand", forced), ("proxyusefdpass", "yes")),
            [], proxy=forced,
        )
    # A non-ssh ProxyCommand is kept verbatim, but must still be the one planned.
    opaque = "relay %h %p"
    check_effective_launch(
        "peer", (*_SELF_CONTAINED, ("proxycommand", opaque), ("proxyusefdpass", "yes")), [],
        proxy=opaque, proxy_rewritten=False,
    )
    with pytest.raises(ValueError, match="independent proxy route"):
        check_effective_launch(
            "peer", (*_SELF_CONTAINED, ("proxycommand", "relay %h 22")), [],
            proxy=opaque, proxy_rewritten=False,
        )


@pytest.mark.asyncio
async def test_windows_profile_forwards_are_checked(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    """A Windows client is planned and verified against the profile file it will read."""
    profile = str(tmp_path / "selected-profile")
    manager = _manager(tmp_path, config_file=profile)
    resolver.extra = (("remoteforward", "7001 [127.0.0.1]:7001"),)
    with patch("ssh_manager.proxy._is_windows", return_value=True):
        argv, _ = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
        assert "ExitOnForwardFailure=yes" not in argv
        with pytest.raises(ValueError, match="contends"):
            await manager.direct_stdio_command(
                "peer", "true", port_forwards=["-R 7001:127.0.0.1:9857"],
            )
    assert all(call[0][call[0].index("-F") + 1] == profile for call in resolver.calls)


@pytest.mark.parametrize(("forward", "listener"), [
    ("-R 9857:127.0.0.1:9857", ("remote", "9857")),
    ("-R 127.0.0.1:9857:localhost:22", ("remote", "9857")),
    ("-R [::1]:9857:[::1]:22", ("remote", "9857")),
    ("-R *:09857:h:22", ("remote", "9857")),
    ("-R 9857", ("remote", "9857")),
    ("-R :9857", ("remote", "9857")),
    ("-R /run/remote.sock:/run/local.sock", ("remote", "/run/remote.sock")),
    ("-R [::1]:9857:/run/local.sock", ("remote", "9857")),
    ("-L 8080:127.0.0.1:80", ("local", "8080")),
    ("-L :8080:127.0.0.1:80", ("local", "8080")),
    ("-L 8080:/run/far.sock", ("local", "8080")),
    ("-L /run/local.sock:127.0.0.1:80", ("local", "/run/local.sock")),
    ("-L 8080:[fe80::1]:80", ("local", "8080")),
    ("-D 1080", ("local", "1080")),
    ("-D 127.0.0.1:1080", ("local", "1080")),
    ("-D :1080", ("local", "1080")),
    ("-D [::]:1080", ("local", "1080")),
    ("-R", None),
    ("-R :", None),
    ("-L :", None),
    ("-D :", None),
    ("-D 1:", None),
    ("-D 1:2:3", None),
    ("-R ::", None),
    ("-L :::", None),
    ("-R host:port:h:1", None),
    ("-R 1:2:3:4:5", None),
    ("-L 8080:h:", None),
    ("-L 8080::80", None),
    ("-L 8080:h:80:", None),
    ("-L 65536:h:80", None),
    ("-L h:/run/a.sock:/run/b.sock", None),
    ("-L /run/a.sock:8080:h:80", None),
    ("-L [::1]", None),
    ("-L [::1:8080:h:80", None),
    ("-L [::1]x:8080:h:80", None),
    ("-L a]:8080:h:80", None),
    ("-L 80\\80:h:80", None),
    ("-L 8080:h:80 extra", None),
    ("-X 1:h:2", None),
])
def test_forward_listener(forward: str, listener: tuple[str, str] | None) -> None:
    assert forward_listener(forward) == listener


def test_forward_parsing_never_raises_unexpectedly() -> None:
    """Arbitrary specs parse to a listener or are refused with ``ValueError``."""
    rng = random.Random(20261205)
    alphabet = ":[]/0123456789a *\\"
    specs = ["", ":", "::", "[", "]", "[]", "[:]", "/", ":/", "/:", "1:", ":1", "[]:1", "[1]"]
    specs += ["".join(rng.choice(alphabet) for _ in range(rng.randrange(14))) for _ in range(4000)]
    namespaces = {"-L": "local", "-D": "local", "-R": "remote"}
    for flag in ("-L", "-R", "-D", "-X", ""):
        for spec in specs:
            forward = f"{flag} {spec}"
            listener = forward_listener(forward)
            if listener is not None:
                assert listener[0] == namespaces[flag]
                assert listener[1].isdigit() or "/" in listener[1]
            try:
                args = owned_forward_args("peer", [], [forward])
            except ValueError:
                assert listener is None
            else:
                assert listener is not None and args[0] == flag
            with pytest.raises(ValueError):
                # Requested but never bound: missing, or refused as unsupported.
                check_effective_launch("peer", _SELF_CONTAINED, [forward])
    for key in ("remoteforward", "localforward", "dynamicforward"):
        for spec in specs:
            # Every effective forward is unrequested here, parsed or not.
            with pytest.raises(ValueError):
                check_effective_launch("peer", (*_SELF_CONTAINED, (key, spec)), [])


@pytest.mark.asyncio
async def test_direct_command_requires_connection(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="No connection"):
        await manager.direct_stdio_command("missing", "true")


@pytest.mark.asyncio
async def test_windows_programmatic_proxy_command_is_passed_to_openssh(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    """No in-process broker: OpenSSH runs the ProxyCommand the caller configured."""
    manager = _manager(tmp_path, proxy_command="relay %h %p")
    resolver.values = {"proxycommand": "relay %h %p"}
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        _client_shells({}),
    ):
        argv, _ = await manager.direct_stdio_command("peer", "true")
    proxy = argv.index("ProxyCommand=relay %h %p")
    assert argv[proxy - 1] == "-o" and proxy < argv.index("peer")
    assert argv.count("ProxyCommand=relay %h %p") == 1


def _client_shells(shells: Mapping[str, str | None], calls: list[str] | None = None) -> Any:
    async def client_shell(executable: str) -> str | None:
        if calls is not None:
            calls.append(executable)
        return shells.get(executable)

    return patch("ssh_manager.proxy._resolve_shell", client_shell)


class _Hops:
    """``ssh -G`` per destination: the peer, or the proxy hop a probe names.

    A ``ProxyCommand`` on the command line replaces the profile's route, as
    OpenSSH's first-obtained-value rule does for every forced option.
    """

    def __init__(self, **profiles: Mapping[str, str]) -> None:
        self.profiles = profiles

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None,
        timeout: float | None, cwd: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        host = argv[-2] if argv[-1] == "true" else argv[-1]
        values = dict(self.profiles.get(host, {}))
        for flag, option in zip(argv, argv[1:]):
            if flag == "-o" and option.startswith("ProxyCommand="):
                values = {"proxycommand": option.removeprefix("ProxyCommand="), **{
                    key: value for key, value in values.items()
                    if key not in {"proxycommand", "proxyjump"}
                }}
                break
        values.setdefault("proxyusefdpass", "no")
        return _effective(argv, **values)

    def probe(
        self, argv: Sequence[str], env: Mapping[str, str] | None,
    ) -> tuple[tuple[str, str], ...]:
        assert argv[1] == "-c"
        return self(shlex.split(argv[2]), env=env, timeout=None)


def _routing(hops: _Hops) -> Any:
    return (
        patch("ssh_manager.self_contained_launch.resolve_effective_config", hops),
        patch("ssh_manager.self_contained_launch._run_probe", hops.probe),
    )


@pytest.mark.parametrize(("profiles", "message"), [
    ({"peer": {"proxyjump": "hop"}, "hop": {"controlpath": "/run/m.sock"}}, "multiplex"),
    ({"peer": {"proxyjump": "hop"}, "hop": {"controlmaster": "auto"}}, "multiplex"),
    (
        {"peer": {"proxycommand": "ssh -W %h:%p hop"}, "hop": {"controlpath": "/run/m"}},
        "multiplex",
    ),
    ({"peer": {"proxyjump": "loop"}, "loop": {"proxyjump": "loop"}}, "Over-budget"),
])
@pytest.mark.asyncio
async def test_router_refuses_a_hop_that_is_not_independent(
    tmp_path: Path, profiles: dict[str, dict[str, str]], message: str,
) -> None:
    manager = _manager(tmp_path)
    resolve, probe = _routing(_Hops(**profiles))
    with _posix(), resolve, probe, pytest.raises(ValueError, match=message) as caught:
        await manager.direct_stdio_command("peer", "true")
    assert "/run/m" not in str(caught.value)


@pytest.mark.asyncio
async def test_router_identifies_each_windows_client_once(tmp_path: Path) -> None:
    """A native client renders for CreateProcess; its hop's own route nests."""
    manager = _manager(tmp_path)
    hops = _Hops(
        peer={"proxycommand": "ssh.exe -W %h:%p hop"},
        hop={"proxyjump": "outer"},
    )
    calls: list[str] = []
    resolve, probe = _routing(hops)
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        _client_shells({}, calls), resolve, probe,
    ):
        argv, _ = await manager.direct_stdio_command("peer", "true")
    assert calls == ["ssh", "ssh.exe"]
    route = argv[argv.index("ProxyUseFdpass=no") - 2].removeprefix("ProxyCommand=")
    forced = "-o ControlMaster=no -o ControlPath=none -o ControlPersist=no"
    assert route.startswith(f'ssh.exe {forced} -o "ProxyCommand=ssh.exe {forced} -W [%%h]:%%p')
    assert route.endswith(" -W %h:%p hop")


@pytest.mark.asyncio
async def test_router_refuses_a_nested_route_in_another_syntax(tmp_path: Path) -> None:
    """A native hop cannot carry a route rendered for Git for Windows' sh."""
    manager = _manager(tmp_path)
    git = "C:/Git/usr/bin/ssh.exe"
    hops = _Hops(peer={"proxycommand": f"{git} -W %h:%p hop"}, hop={"proxyjump": "outer"})
    resolve, probe = _routing(hops)
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        _client_shells({git: "C:/Git/usr/bin/sh.exe"}), resolve, probe,
        pytest.raises(ValueError, match="wrapper"),
    ):
        await manager.direct_stdio_command("peer", "true")


@pytest.mark.asyncio
async def test_router_keeps_an_opaque_hop_route_verbatim(tmp_path: Path) -> None:
    """A hop reached through another program needs no forcing of its own."""
    manager = _manager(tmp_path)
    hops = _Hops(peer={"proxyjump": "hop"}, hop={"proxycommand": "relay %h %p"})
    resolve, probe = _routing(hops)
    with _posix(), resolve, probe:
        argv, _ = await manager.direct_stdio_command("peer", "true")
    route = argv[argv.index("ProxyUseFdpass=no") - 2].removeprefix("ProxyCommand=")
    assert route.startswith("ssh -o ControlMaster=no ") and route.endswith(" hop")
    assert "relay" not in route
