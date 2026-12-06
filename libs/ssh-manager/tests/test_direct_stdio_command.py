"""A self-contained stdio SSH command for an externally owned client."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from ssh_manager.config_sources import SSHConfig, SSHProfileResolutionError
from ssh_manager.forward_ownership import (
    STRICT,
    ForwardingPlan,
    check_effective_launch,
    owned_forward_port,
    plan_forwarding,
)
from ssh_manager.manager import ConnectionInfo, ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo
from ssh_manager.self_contained_launch import ProxiedRouteUnsupportedError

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
    for index, word in enumerate(argv[:-1]):
        port = owned_forward_port(f"-R {argv[index + 1]}") if word == "-R" else None
        if port is not None:
            lines.append(("remoteforward", f"{port} [127.0.0.1]:1"))
    return (*lines, *extra)


class _Resolver:
    """Stands in for ``ssh -G``, recording the command line it resolves."""

    def __init__(self) -> None:
        self.extra: tuple[tuple[str, str], ...] = ()
        self.values: dict[str, str] = {}
        self.calls: list[tuple[list[str], Mapping[str, str] | None]] = []
        self.error: Exception | None = None
        self.error_from = 0

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None,
        timeout: float | None, cwd: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        self.calls.append((list(argv), env))
        if self.error is not None and len(self.calls) > self.error_from:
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
    # ``--`` ends the client options, so the remote command is never one.
    assert argv[-3:] == ["--", "peer", "copilot --acp"]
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
            port_forwards=["-R 20417:127.0.0.1:9857", "-R [::1]:20418:[::1]:9858"],
        )
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "-R"] == [
        "20417:127.0.0.1:9857", "[::1]:20418:[::1]:9858",
    ]
    assert argv.index("-R") < argv.index("--")
    assert "9857:127.0.0.1:9857" not in argv


@pytest.mark.parametrize("forward", [
    "-R 9857:127.0.0.1:1",
    "-R 127.0.0.1:9857:127.0.0.1:1",
    "-R [::1]:9857:[::1]:1",
])
@pytest.mark.asyncio
async def test_direct_command_refuses_a_listener_the_master_binds(
    tmp_path: Path, forward: str,
) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="reuses a far-side port reserved"):
        await manager.direct_stdio_command("peer", "true", port_forwards=[forward])


@pytest.mark.parametrize("forwards", [
    ["-R 20417:127.0.0.1:1", "-R 20417:127.0.0.1:2"],
    ["-R 20417:127.0.0.1:1", "-R [::1]:20417:[::1]:2"],
])
@pytest.mark.asyncio
async def test_direct_command_refuses_duplicate_far_side_ports(
    tmp_path: Path, forwards: list[str],
) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="reuses a far-side port reserved"):
        await manager.direct_stdio_command("peer", "true", port_forwards=forwards)


@pytest.mark.parametrize("forward", [
    "-L 8080:127.0.0.1:80",
    "-D 1080",
    "-R 0:127.0.0.1:1",
    "-R *:20417:127.0.0.1:1",
    "-R 0.0.0.0:20417:127.0.0.1:1",
    "-R 20417:10.0.0.1:1",
    "-R /run/far.sock:127.0.0.1:1",
    "-X 1:h:2",
])
@pytest.mark.asyncio
async def test_direct_command_refuses_unsupported_forwards(
    tmp_path: Path, forward: str,
) -> None:
    """Only loopback TCP remote forwards with explicit ports are accepted."""
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="^Unsupported SSH forward specification; "):
        await manager.direct_stdio_command("peer", "true", port_forwards=[forward])


@pytest.mark.asyncio
async def test_direct_command_verifies_its_final_command_line(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    manager = _manager(tmp_path, process_env={"PINNED": "1"})
    with _posix():
        argv, env = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    # The plan comes from a first resolution without forwarding overrides or
    # the requested forwards, so it shows only what the configuration declares.
    (planned, planned_env), final = resolver.calls
    assert "ExitOnForwardFailure=yes" not in planned and planned_env == env
    assert "-R" not in planned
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
@pytest.mark.parametrize(
    "requested", [[], ["-R 20417:127.0.0.1:9857", "-R [::1]:20418:[::1]:1"]],
)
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


@pytest.mark.parametrize("extra", [
    ("remoteforward", "20417 [127.0.0.1]:1111"),
    ("remoteforward", "[localhost]:20417 [127.0.0.1]:1111"),
    ("remoteforward", "[::1]:20417 /run/near.sock"),
])
@pytest.mark.asyncio
async def test_profile_forwards_cannot_contend_for_a_requested_port(
    tmp_path: Path, resolver: _Resolver, extra: tuple[str, str],
) -> None:
    manager = _manager(tmp_path)
    resolver.extra = (extra,)
    with _posix(), pytest.raises(ValueError, match="contends") as caught:
        await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    assert not any(value in str(caught.value) for value in ("20417", "1111", "/run"))


@pytest.mark.parametrize("extra", [
    ("localforward", "20417 [h]:22"),
    ("dynamicforward", "[::1]:20417"),
    ("remoteforward", "/run/20417 /run/near.sock"),
])
@pytest.mark.asyncio
async def test_other_profile_forwards_never_contend_for_a_remote_port(
    tmp_path: Path, resolver: _Resolver, extra: tuple[str, str],
) -> None:
    """Local, dynamic and far-side socket listeners cannot hold a far-side TCP port."""
    manager = _manager(tmp_path)
    resolver.extra = (extra,)
    with _posix():
        argv, _ = await manager.direct_stdio_command(
            "peer", "true", port_forwards=["-R 20417:127.0.0.1:9857"],
        )
    assert "ExitOnForwardFailure=yes" not in argv
    assert argv[argv.index("-R") + 1] == "20417:127.0.0.1:9857"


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
@pytest.mark.parametrize("plan", [
    STRICT, ForwardingPlan((), forwards=(("remoteforward", "7001 [127.0.0.1]:1"),)),
])
def test_effective_check_fails_closed_on_missing_keys(key: str, plan: ForwardingPlan) -> None:
    effective = [line for line in _SELF_CONTAINED if line[0] != key]
    with pytest.raises(ValueError, match="unset"):
        check_effective_launch("peer", effective, [], plan=plan)


def test_effective_check_holds_the_planned_forwarding() -> None:
    declared = ("remoteforward", "7001 [127.0.0.1]:1")
    requested = ("remoteforward", "20417 [127.0.0.1]:1")
    kept = ForwardingPlan((), forwards=(declared,))
    lenient = (("controlmaster", "false"), ("clearallforwardings", "no"),
               ("exitonforwardfailure", "no"))
    asked = ["-R 20417:127.0.0.1:2"]
    check_effective_launch("peer", (*lenient, declared, requested), asked, plan=kept)
    with pytest.raises(ValueError, match="exitonforwardfailure"):
        check_effective_launch("peer", (*lenient, declared, requested), asked)
    with pytest.raises(ValueError, match="missing -R 20417"):
        check_effective_launch("peer", (*lenient, declared), asked, plan=kept)
    with pytest.raises(ValueError, match="inconsistently"):
        check_effective_launch("peer", (*lenient, requested), asked, plan=kept)
    with pytest.raises(ValueError, match="contends"):
        check_effective_launch(
            "peer", (*lenient, declared, requested, requested), asked, plan=kept,
        )
    overlapping = ForwardingPlan((), forwards=(declared, requested))
    with pytest.raises(ValueError, match="contends"):
        check_effective_launch(
            "peer", (*lenient, declared, requested), asked, plan=overlapping,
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


_KEEP = ("-o", "ClearAllForwardings=no")


@pytest.mark.parametrize(("declared", "requested", "expected"), [
    ((), [], STRICT),
    ((), ["-R 20417:127.0.0.1:2"], STRICT),
    ((("remoteforward", "7001 [127.0.0.1]:1"),), [],
     ForwardingPlan(_KEEP, forwards=(("remoteforward", "7001 [127.0.0.1]:1"),))),
    ((("remoteforward", "0 [127.0.0.1]:1"),), ["-R 20417:127.0.0.1:2"],
     ForwardingPlan(_KEEP, forwards=(("remoteforward", "0 [127.0.0.1]:1"),))),
    ((("dynamicforward", "20417"), ("localforward", "20417 [h]:22")),
     ["-R 20417:127.0.0.1:2"],
     ForwardingPlan(_KEEP, forwards=(
         ("dynamicforward", "20417"), ("localforward", "20417 [h]:22"),
     ))),
    ((("clearallforwardings", "yes"),), [],
     ForwardingPlan(("-o", "ExitOnForwardFailure=yes"), clears=True)),
])
def test_forwarding_plan(
    declared: tuple[tuple[str, str], ...], requested: list[str], expected: ForwardingPlan,
) -> None:
    assert plan_forwarding("peer", declared, requested) == expected


@pytest.mark.parametrize("declared", [
    (("remoteforward", "20417 [127.0.0.1]:2"),),
    (("remoteforward", "20417 [127.0.0.1]:2"), ("remoteforward", "7001 [127.0.0.1]:1")),
    (("remoteforward", "[::1]:20417 /run/near.sock"),),
])
def test_forwarding_plan_refuses_declared_forwards_on_requested_ports(
    declared: tuple[tuple[str, str], ...],
) -> None:
    """Identical or not, a declared remote forward on a requested port contends."""
    with pytest.raises(ValueError, match="contends") as caught:
        plan_forwarding("peer", declared, ["-R 20417:127.0.0.1:2"])
    assert not any(value in str(caught.value) for value in ("20417", "7001", "/run"))


def test_effective_check_reports_cleared_forwards() -> None:
    with pytest.raises(ValueError, match="missing -R 20417"):
        check_effective_launch("peer", _SELF_CONTAINED, ["-R 20417:127.0.0.1:9857"])


def test_effective_check_matches_requested_ports_as_a_multiset() -> None:
    requested = ["-R 20417:127.0.0.1:1", "-R [::1]:20418:[::1]:2"]
    bound = (("remoteforward", "20417 [127.0.0.1]:1"), ("remoteforward", "[::1]:20418 [::1]:2"))
    check_effective_launch("peer", (*_SELF_CONTAINED, *bound), requested)
    with pytest.raises(ValueError, match="missing -R 20418"):
        check_effective_launch("peer", (*_SELF_CONTAINED, bound[0]), requested)
    with pytest.raises(ValueError, match="contends"):
        check_effective_launch("peer", (*_SELF_CONTAINED, *bound, bound[0]), requested)
    for listen in ("", "x:y", "[::1]", "65536"):
        with pytest.raises(ValueError, match="Unrecognised"):
            check_effective_launch(
                "peer", (*_SELF_CONTAINED, *bound, ("remoteforward", listen)), requested,
            )


@pytest.mark.parametrize("extra", [
    ("localforward", "8080 /run/x.sock"),
    ("dynamicforward", "1080"),
    ("remoteforward", "/run/far.sock /run/near.sock"),
    ("remoteforward", "0 [127.0.0.1]:1"),
])
def test_strict_plan_refuses_unrequested_forwards(extra: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="binds forwards that were not requested") as caught:
        check_effective_launch("peer", (*_SELF_CONTAINED, extra), [])
    assert not any(value in str(caught.value) for value in ("8080", "1080", "/run"))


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


@pytest.mark.parametrize("stage", [0, 1])
@pytest.mark.parametrize("error", _FAILURES)
@pytest.mark.asyncio
async def test_windows_preparation_failures_raise_value_free_value_errors(
    tmp_path: Path, resolver: _Resolver, stage: int, error: Exception,
) -> None:
    """Planning or verifying may fail on Windows too."""
    manager = _manager(tmp_path)
    resolver.values = {"hostname": "secret-value"}
    resolver.error = error
    resolver.error_from = stage
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        pytest.raises(ValueError, match="for peer$") as caught,
    ):
        await manager.direct_stdio_command("peer", "true")
    assert len(resolver.calls) == stage + 1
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


@pytest.mark.asyncio
async def test_direct_command_requires_connection(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="No connection"):
        await manager.direct_stdio_command("missing", "true")


@pytest.mark.asyncio
async def test_windows_programmatic_proxy_command_is_refused(
    tmp_path: Path, resolver: _Resolver,
) -> None:
    """No broker can serve an externally owned client, so its route is refused."""
    manager = _manager(tmp_path, proxy_command="relay %h %p")
    resolver.values = {"proxycommand": "relay %h %p"}
    with (
        patch("ssh_manager.proxy._is_windows", return_value=True),
        pytest.raises(ProxiedRouteUnsupportedError, match="route to peer") as caught,
    ):
        await manager.direct_stdio_command("peer", "true")
    assert "relay" not in str(caught.value)
    assert isinstance(caught.value, ValueError)


@pytest.mark.asyncio
@pytest.mark.parametrize(("config_file", "identity_file", "expected"), [
    ("conf/ssh_config", "keys/id", ("conf/ssh_config", "keys/id")),
    ("~/ssh_config", "~/.ssh/id", ("~/ssh_config", None)),
    ("none", None, (None, None)),
])
async def test_direct_command_anchors_relative_paths_to_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: _Resolver,
    config_file: str, identity_file: str | None, expected: tuple[str | None, str | None],
) -> None:
    """The verified command line names the same files wherever it later runs."""
    monkeypatch.chdir(tmp_path)
    here = Path.cwd()
    manager = _manager(tmp_path, config_file=config_file, identity_file=identity_file)
    with _posix():
        argv, _env = await manager.direct_stdio_command("peer", "copilot --acp")

    want_f = str(here / expected[0]) if expected[0] else config_file
    assert argv[argv.index("-F") + 1] == want_f
    if identity_file is None:
        assert "-i" not in argv
    else:
        want_i = str(here / expected[1]) if expected[1] else identity_file
        assert argv[argv.index("-i") + 1] == want_i
    # Every ``ssh -G`` check resolved the same files the returned argv names.
    assert all(call[call.index("-F") + 1] == want_f for call, _env in resolver.calls)


@pytest.mark.asyncio
async def test_direct_command_tolerates_non_string_option_keys(tmp_path: Path) -> None:
    manager = _manager(tmp_path, proxy_command="none", extra_options={42: "x"})
    with _posix():
        argv, _env = await manager.direct_stdio_command("peer", "copilot --acp")
    assert "ProxyCommand=none" in argv and "42=x" in argv


def test_forwarding_helpers_fold_option_names() -> None:
    """Raw ``ssh -G`` lines are read whatever the case of their option names."""
    upper = tuple((key.upper(), value) for key, value in _SELF_CONTAINED)
    bound = ("RemoteForward", "20417 [127.0.0.1]:1")
    check_effective_launch("peer", (*upper, bound), ["-R 20417:127.0.0.1:9857"])
    with pytest.raises(ValueError, match="missing -R 20417"):
        check_effective_launch("peer", upper, ["-R 20417:127.0.0.1:9857"])
    declared = ("REMOTEFORWARD", "20417 [127.0.0.1]:1")
    with pytest.raises(ValueError, match="contends"):
        plan_forwarding("peer", (*upper, declared), ["-R 20417:127.0.0.1:9857"])
    kept = plan_forwarding("peer", (*upper, ("LocalForward", "7001 [127.0.0.1]:1")), [])
    assert kept.forwards == (("localforward", "7001 [127.0.0.1]:1"),)
    with pytest.raises(ValueError, match="clears all forwarding"):
        plan_forwarding("peer", (("ClearAllForwardings", "yes"),), ["-R 20417:127.0.0.1:1"])


@pytest.mark.asyncio
async def test_direct_command_anchors_path_valued_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: _Resolver,
) -> None:
    monkeypatch.chdir(tmp_path)
    here = Path.cwd()
    manager = _manager(tmp_path, extra_options={
        "IdentityFile": "keys/id",
        "userknownhostsfile": "kh/one ~/.ssh/known_hosts /etc/kh",
        "CertificateFile": "%d/.ssh/cert",
        "IdentityAgent": "SSH_AUTH_SOCK",
        "PKCS11Provider": "none",
        "ProxyCommand": "relay keys/id",
    })
    with _posix():
        argv, _env = await manager.direct_stdio_command("peer", "copilot --acp")

    assert f"IdentityFile={here / 'keys' / 'id'}" in argv
    assert f"userknownhostsfile={here / 'kh' / 'one'} ~/.ssh/known_hosts /etc/kh" in argv
    for kept in ("CertificateFile=%d/.ssh/cert", "IdentityAgent=SSH_AUTH_SOCK",
                 "PKCS11Provider=none", "ProxyCommand=relay keys/id"):
        assert kept in argv
    assert all(f"IdentityFile={here / 'keys' / 'id'}" in call for call, _env in resolver.calls)


@pytest.mark.asyncio
async def test_direct_command_refuses_quoted_path_options(tmp_path: Path) -> None:
    manager = _manager(tmp_path, extra_options={"IdentityFile": '"private key"'})
    with _posix(), pytest.raises(ValueError, match="quoted") as caught:
        await manager.direct_stdio_command("peer", "copilot --acp")
    assert "private" not in str(caught.value)


@pytest.mark.asyncio
async def test_direct_command_overrides_a_profile_remote_command(tmp_path: Path) -> None:
    manager = _manager(tmp_path, extra_options={"RemoteCommand": "profile-command"})
    with _posix():
        argv, _env = await manager.direct_stdio_command("peer", "copilot --acp")
    # The first value wins in OpenSSH, so the override precedes every profile option.
    assert argv.index("RemoteCommand=none") < argv.index("RemoteCommand=profile-command")
    assert argv[-3:] == ["--", "peer", "copilot --acp"]
