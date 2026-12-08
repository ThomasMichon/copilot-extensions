"""An exact local forward refuses any forwarding its ssh configuration adds.

OpenSSH merges a profile's ``LocalForward``/``RemoteForward``/``DynamicForward``
into a ``ssh -N -L`` process, so a profile ``RemoteForward`` would open on
whatever server that process reaches. With ``exact_forwards`` the forward
resolves its own argv with the real ``ssh -G`` (an isolated configuration
file; nothing dials) and never spawns unless its ``-L`` is the only forward.
It runs a frozen copy of that configuration, so nothing is evaluated again
when the process starts, and refuses a route through a proxy hop.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ssh_manager import LocalForward
from ssh_manager.config_sources import SSHConfig
from ssh_manager.forward import forwards_only_one_local
import ssh_manager.frozen_profile as frozen_profile
from ssh_manager.redaction import RedactedSSHConnectionError

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)

_MARK = "exact-forward-private-value"


class _Spawns:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(args)
        return _Proc(), None


class _Proc:
    returncode = None
    stderr = None

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return 0


async def _accepts(_port: int) -> bool:
    return True


def _forward(
    tmp_path: Path, profile: str, monkeypatch: pytest.MonkeyPatch, **kwargs: Any,
) -> tuple[LocalForward, _Spawns]:
    path = tmp_path / "ssh_config"
    path.write_text(
        f"Host peer\n  HostName 127.0.0.1\n  User {_MARK}\n{profile}", encoding="utf-8",
    )
    spawns = _Spawns()
    monkeypatch.setattr("ssh_manager.proxy.spawn_in_kill_on_close_job", spawns)
    monkeypatch.setattr(LocalForward, "_port_accepts", staticmethod(_accepts))
    config = SSHConfig(host_alias="peer", config_file=str(path))
    return LocalForward(config, 51000, local_port=49999, exact_forwards=True, **kwargs), spawns


@pytest.mark.asyncio
async def test_a_plain_profile_spawns_the_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forward, spawns = _forward(tmp_path, "  ForwardAgent yes\n", monkeypatch)

    assert await forward.establish() == 49999
    assert len(spawns.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [
    "  RemoteForward 5555 127.0.0.1:6666\n",
    "  DynamicForward 7777\n",
    "  LocalForward 127.0.0.1:48888 127.0.0.1:80\n",
    "  ClearAllForwardings yes\n",
], ids=["remote", "dynamic", "extra-local", "clear-all"])
@pytest.mark.parametrize("redact", [False, True], ids=["plain", "redacted"])
async def test_profile_forwarding_is_refused_before_any_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str, redact: bool,
) -> None:
    forward, spawns = _forward(
        tmp_path, profile, monkeypatch, redact_diagnostics=redact,
    )

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert "beyond the requested local forward" in str(caught.value)
    assert _MARK not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert isinstance(caught.value, RedactedSSHConnectionError) is redact
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_an_unresolvable_configuration_is_refused_value_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forward, spawns = _forward(tmp_path, f"  NoSuchKeyword {_MARK}\n", monkeypatch)

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert str(caught.value) == "could not resolve the local forward's ssh configuration"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_every_attempt_runs_one_frozen_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "marker"
    forward, spawns = _forward(
        tmp_path, f'Match exec "echo x >> {marker}"\n  Port 2222\n', monkeypatch,
    )

    assert await forward.establish() == 49999
    evaluations = marker.read_text(encoding="utf-8").count("x")
    (tmp_path / "ssh_config").write_text(
        "Host peer\n  RemoteForward 5555 127.0.0.1:6666\n", encoding="utf-8",
    )
    assert await forward.refresh() == 49999

    assert len(spawns.calls) == 2 and spawns.calls[0] == spawns.calls[1]
    argv = [str(arg) for arg in spawns.calls[0]]
    frozen = argv[argv.index("-F") + 1]
    assert argv.count("-F") == 1 and frozen != str(tmp_path / "ssh_config")
    assert Path(frozen).parent == frozen_profile.frozen_dir()
    assert marker.read_text(encoding="utf-8").count("x") == evaluations


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [
    "  ProxyJump jumper\n",
    "  ProxyCommand nc %h %p\n",
    "  Tunnel yes\n",
], ids=["proxy-jump", "proxy-command", "tunnel"])
@pytest.mark.parametrize("redact", [False, True], ids=["plain", "redacted"])
async def test_a_route_through_a_hop_is_refused_before_any_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str, redact: bool,
) -> None:
    forward, spawns = _forward(
        tmp_path, profile, monkeypatch, redact_diagnostics=redact,
    )

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert "routes through a proxy or tunnel" in str(caught.value)
    assert _MARK not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert isinstance(caught.value, RedactedSSHConnectionError) is redact
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("option", [
    {"ProxyJump": f"jump-{_MARK}"},
    {"ProxyCommand": f"nc {_MARK} %p"},
    {"Include": f"/{_MARK}"},
], ids=["proxy-jump", "proxy-command", "include"])
async def test_extra_options_cannot_leave_the_frozen_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: dict[str, str],
) -> None:
    """4837147209: the forward's own ``extra_options`` are part of the final
    command line the frozen-profile check reads."""
    forward, spawns = _forward(tmp_path, "", monkeypatch, extra_options=option)

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert "beyond its frozen profile" in str(caught.value)
    assert _MARK not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_an_exact_forward_is_refused_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147344: no frozen profile, so no exact forward, on a Windows bridge."""
    forward, spawns = _forward(tmp_path, "", monkeypatch)
    monkeypatch.setattr(frozen_profile, "sys", SimpleNamespace(platform="win32"))

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert str(caught.value) == (
        "exact local forwards are unsupported on Windows until the frozen "
        "ssh profile store is ACL-checked"
    )


@pytest.mark.asyncio
async def test_undecodable_resolver_output_is_refused_value_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forward, spawns = _forward(tmp_path, "", monkeypatch)
    (tmp_path / "ssh_config").write_bytes(
        b"Host peer\n  HostName 127.0.0.1\n  User \xff" + _MARK.encode() + b"\n",
    )

    with pytest.raises(ConnectionError) as caught:
        await forward.establish()

    assert spawns.calls == []
    assert str(caught.value) == "could not resolve the local forward's ssh configuration"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_an_exact_forward_takes_no_reverse_forwards() -> None:
    with pytest.raises(ValueError):
        LocalForward(
            SSHConfig(host_alias="peer"), 51000, exact_forwards=True,
            reverse_forwards=["4100:127.0.0.1:4100"],
        )


@pytest.mark.parametrize(("resolved", "exact"), [
    ((("localforward", "[127.0.0.1]:1 [127.0.0.1]:2"),), True),
    ((("localforward", "a"), ("tunnel", "false"), ("clearallforwardings", "no")), True),
    ((), False),
    ((("localforward", "a"), ("localforward", "b")), False),
    ((("localforward", "a"), ("remoteforward", "b")), False),
    ((("localforward", "a"), ("dynamicforward", "b")), False),
    ((("localforward", "a"), ("tunnel", "ethernet")), False),
    ((("localforward", "a"), ("clearallforwardings", "yes")), False),
])
def test_forwards_only_one_local(resolved: tuple[tuple[str, str], ...], exact: bool) -> None:
    assert forwards_only_one_local(resolved) is exact
