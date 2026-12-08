"""A frozen ssh profile is resolved once and is the only view that runs.

Every case runs the real ``ssh -G`` against an isolated configuration file
(nothing dials). ``Match exec`` appends to a marker file, so the tests can
count how often OpenSSH evaluated the user's configuration.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import NoReturn

import pytest

from ssh_manager import (
    SSHConfig,
    SSHProfileForwardingError,
    SSHProfileResolutionError,
    UnsupportedSSHPlatformError,
    UnsupportedSSHRouteError,
    freeze_ssh_config,
    require_frozen_argv,
)
from ssh_manager.config_sources import resolve_effective_config
import ssh_manager.frozen_profile as frozen_profile
from ssh_manager.proxy import create_ssh_subprocess, unbrokered_ssh_launch

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)

_MARK = "frozen-profile-private-value"
#: The store function itself; conftest points ``frozen_dir`` at a test dir.
_REAL_FROZEN_DIR = frozen_profile.frozen_dir


def _config(tmp_path: Path, profile: str = "") -> tuple[SSHConfig, Path]:
    marker = tmp_path / "marker"
    path = tmp_path / "ssh_config"
    path.write_text(
        f"Host peer\n  HostName 127.0.0.1\n  User {_MARK}\n{profile}"
        f'Match exec "echo x >> {marker}"\n  Port 2222\n',
        encoding="utf-8",
    )
    return SSHConfig(host_alias="peer", config_file=str(path)), marker


def _resolve(config: SSHConfig) -> dict[str, str]:
    argv = [shutil.which("ssh") or "ssh", "-F", str(config.config_file), config.ssh_target]
    return dict(resolve_effective_config(argv, env=None, timeout=15))


def test_the_frozen_copy_is_private_and_holds_the_resolved_view(tmp_path: Path) -> None:
    config, _marker = _config(tmp_path)

    frozen = freeze_ssh_config(config, timeout=15)

    path = Path(str(frozen.config_file))
    assert path.parent == frozen_profile.frozen_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert frozen.ssh_target == "peer" and frozen.host_alias == "peer"
    assert dict(frozen.effective_config)["port"] == "2222"
    assert _resolve(frozen)["user"] == _MARK
    assert freeze_ssh_config(config, timeout=15).config_file == frozen.config_file


def test_the_frozen_copy_evaluates_nothing_again(tmp_path: Path) -> None:
    config, marker = _config(tmp_path)
    frozen = freeze_ssh_config(config, timeout=15)
    evaluations = marker.read_text(encoding="utf-8").count("x")
    Path(str(config.config_file)).write_text(
        "Host peer\n  HostName 127.0.0.2\n  RemoteForward 5555 127.0.0.1:6666\n",
        encoding="utf-8",
    )

    view = _resolve(frozen)

    assert marker.read_text(encoding="utf-8").count("x") == evaluations
    assert view["hostname"] == "127.0.0.1" and view["port"] == "2222"
    assert "remoteforward" not in view


@pytest.mark.parametrize("profile", [
    "  ProxyJump jumper\n",
    "  ProxyCommand nc %h %p\n",
    "  Tunnel yes\n",
], ids=["proxy-jump", "proxy-command", "tunnel"])
def test_a_route_through_a_hop_is_refused(tmp_path: Path, profile: str) -> None:
    config, _marker = _config(tmp_path, profile)

    with pytest.raises(UnsupportedSSHRouteError) as caught:
        freeze_ssh_config(config, timeout=15)

    assert _MARK not in str(caught.value) and str(tmp_path) not in str(caught.value)
    store = frozen_profile.frozen_dir()
    assert not store.exists() or list(store.iterdir()) == []


@pytest.mark.parametrize("profile", [
    "  RemoteForward 5555 127.0.0.1:6666\n",
    "  LocalForward 48888 127.0.0.1:80\n",
    "  DynamicForward 7777\n",
], ids=["remote", "local", "dynamic"])
def test_profile_forwarding_is_refused(tmp_path: Path, profile: str) -> None:
    config, _marker = _config(tmp_path, profile)

    with pytest.raises(SSHProfileForwardingError):
        freeze_ssh_config(config, timeout=15)


def test_undecodable_resolver_output_is_refused_value_free(tmp_path: Path) -> None:
    path = tmp_path / "ssh_config"
    path.write_bytes(b"Host peer\n  HostName 127.0.0.1\n  User \xff\xfe" + _MARK.encode() + b"\n")

    with pytest.raises(SSHProfileResolutionError) as caught:
        freeze_ssh_config(SSHConfig(host_alias="peer", config_file=str(path)), timeout=15)

    assert str(caught.value) == "ssh -G returned output that is not text"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_frozen_copy_that_resolves_differently_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _marker = _config(tmp_path)
    views: list[tuple[tuple[str, str], ...]] = []

    def resolve(
        argv: Sequence[str], *, env: Mapping[str, str] | None, timeout: float | None,
    ) -> tuple[tuple[str, str], ...]:
        view = resolve_effective_config(argv, env=env, timeout=timeout)
        views.append(view)
        if len(views) == 2:
            return tuple((key, "2223" if key == "port" else value) for key, value in view)
        return view

    monkeypatch.setattr(frozen_profile, "resolve_effective_config", resolve)

    with pytest.raises(SSHProfileResolutionError) as caught:
        freeze_ssh_config(config, timeout=15)

    assert str(caught.value) == "the frozen ssh profile does not resolve the same way"
    assert len(views) == 2


def _refuses_stored(config: SSHConfig) -> None:
    with pytest.raises(SSHProfileResolutionError) as caught:
        freeze_ssh_config(config, timeout=15)
    assert str(caught.value) == "the frozen ssh profile could not be stored privately"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_symlinked_frozen_copy_is_refused(tmp_path: Path) -> None:
    config, _marker = _config(tmp_path)
    path = Path(str(freeze_ssh_config(config, timeout=15).config_file))
    decoy = tmp_path / "decoy"
    decoy.write_bytes(path.read_bytes())
    decoy.chmod(0o600)
    path.unlink()
    path.symlink_to(decoy)

    _refuses_stored(config)


def test_a_shared_frozen_copy_is_refused(tmp_path: Path) -> None:
    config, _marker = _config(tmp_path)
    path = Path(str(freeze_ssh_config(config, timeout=15).config_file))
    path.chmod(0o644)

    _refuses_stored(config)


def _use_store(monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
    monkeypatch.setattr(frozen_profile, "frozen_dir", lambda: store)


@pytest.mark.parametrize("linked", ["store", "ancestor"])
def test_a_symlinked_store_or_ancestor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str,
) -> None:
    """4837147308: no directory on the store's path may be a link."""
    config, _marker = _config(tmp_path)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    _use_store(monkeypatch, link if linked == "store" else link / "store")

    _refuses_stored(config)
    assert list(real.iterdir()) == []


@pytest.mark.parametrize("mode", [0o775, 0o757], ids=["group-writable", "world-writable"])
def test_a_store_below_a_replaceable_ancestor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int,
) -> None:
    """4837147308: a directory others can write could swap the store's path."""
    config, _marker = _config(tmp_path)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    _use_store(monkeypatch, shared / "user" / "store")

    _refuses_stored(config)
    assert list(shared.iterdir()) == []


def test_a_store_below_another_accounts_ancestor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147308: an ancestor must be owned by this account or root."""
    config, _marker = _config(tmp_path)
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o755)
    identity = (foreign.stat().st_dev, foreign.stat().st_ino)
    real_fstat = os.fstat

    def fstat(fd: int) -> os.stat_result:
        status = real_fstat(fd)
        if (status.st_dev, status.st_ino) != identity:
            return status
        fields = list(status[:10])
        if sys.platform == "win32":
            raise AssertionError("POSIX-only")
        fields[4] = os.getuid() + 1  # st_uid: some other, non-root account
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", fstat)
    _use_store(monkeypatch, foreign / "store")

    _refuses_stored(config)
    assert list(foreign.iterdir()) == []


def test_a_store_below_a_sticky_shared_directory_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sticky directory (like ``/tmp``) lets nobody else replace our entry."""
    config, _marker = _config(tmp_path)
    sticky = tmp_path / "sticky"
    sticky.mkdir()
    sticky.chmod(0o1777)
    _use_store(monkeypatch, sticky / "user" / "store")

    frozen = freeze_ssh_config(config, timeout=15)

    assert Path(str(frozen.config_file)).parent == sticky / "user" / "store"
    assert stat.S_IMODE((sticky / "user").stat().st_mode) == 0o700


def test_the_store_is_fixed_under_the_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147308: no override; the store follows the real home directory."""
    home = tmp_path / "home"
    home.mkdir()
    alias = tmp_path / "home-link"
    alias.symlink_to(home)
    monkeypatch.setenv("HOME", str(alias))
    monkeypatch.setenv("SSH_MANAGER_FROZEN_DIR", str(tmp_path / "elsewhere"))

    assert _REAL_FROZEN_DIR() == Path(os.path.realpath(home)) / ".ssh-manager" / "frozen"


def test_the_store_is_made_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _marker = _config(tmp_path)
    store = tmp_path / "store"
    store.mkdir(mode=0o755)
    store.chmod(0o755)
    _use_store(monkeypatch, store)

    freeze_ssh_config(config, timeout=15)

    assert stat.S_IMODE(store.stat().st_mode) == 0o700


def test_a_fifo_in_place_of_the_frozen_copy_is_refused_without_blocking(
    tmp_path: Path,
) -> None:
    """4837147443: a FIFO at the copy's name is refused, never waited on."""
    if sys.platform == "win32":
        pytest.skip("POSIX-only")
    config, _marker = _config(tmp_path)
    path = Path(str(freeze_ssh_config(config, timeout=15).config_file))
    path.unlink()
    os.mkfifo(path, 0o600)
    outcome: list[BaseException | None] = []

    def freeze() -> None:
        try:
            freeze_ssh_config(config, timeout=15)
            outcome.append(None)
        except BaseException as error:  # noqa: BLE001 - reported below
            outcome.append(error)

    worker = threading.Thread(target=freeze, daemon=True)
    worker.start()
    worker.join(timeout=30)

    assert not worker.is_alive(), "the freeze blocked opening a FIFO"
    assert isinstance(outcome[0], SSHProfileResolutionError)
    assert str(outcome[0]) == "the frozen ssh profile could not be stored privately"


def test_a_path_holding_whitespace_is_written_quoted_and_round_trips(
    tmp_path: Path,
) -> None:
    """4837147389: ``ssh -G`` prints such a path unquoted; it is written back
    quoted, as one argument, and resolves to the same view."""
    config, _marker = _config(tmp_path, '  IdentityFile "/keys dir/id key"\n')

    frozen = freeze_ssh_config(config, timeout=15)

    text = Path(str(frozen.config_file)).read_text(encoding="utf-8")
    assert 'identityfile "/keys dir/id key"\n' in text
    assert _resolve(frozen)["identityfile"] == "/keys dir/id key"


def test_list_values_stay_unquoted_and_unwritable_paths_are_refused() -> None:
    assert frozen_profile._line("userknownhostsfile", "/a /b") == "userknownhostsfile /a /b\n"
    with pytest.raises(SSHProfileResolutionError):
        frozen_profile._line("identityfile", '/keys dir/"id"')


def test_the_platform_is_refused_on_windows_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147344: POSIX modes do not make the store private on Windows."""
    config, _marker = _config(tmp_path)
    monkeypatch.setattr(frozen_profile, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(frozen_profile, "resolve_effective_config", _never)

    with pytest.raises(UnsupportedSSHPlatformError) as caught:
        freeze_ssh_config(config, timeout=15)

    assert isinstance(caught.value, UnsupportedSSHRouteError)
    assert not frozen_profile.frozen_dir().exists()


def test_an_active_proxy_command_is_refused_before_freezing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147265: the config's own proxy command is never frozen."""
    config, _marker = _config(tmp_path)
    monkeypatch.setattr(frozen_profile, "resolve_effective_config", _never)

    with pytest.raises(UnsupportedSSHRouteError) as caught:
        freeze_ssh_config(replace(config, proxy_command=f"nc {_MARK} %p"), timeout=15)

    assert _MARK not in str(caught.value)


def test_a_none_proxy_command_still_freezes(tmp_path: Path) -> None:
    config, _marker = _config(tmp_path)

    assert freeze_ssh_config(replace(config, proxy_command="none"), timeout=15).config_file


def _never(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("ssh -G ran")


def _clock(monkeypatch: pytest.MonkeyPatch, *readings: float) -> None:
    ticks = iter(readings)
    monkeypatch.setattr(frozen_profile, "time", SimpleNamespace(monotonic=lambda: next(ticks)))


def _counted_resolver(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    timeouts: list[float | None] = []

    def resolve(
        argv: Sequence[str], *, env: Mapping[str, str] | None, timeout: float | None,
    ) -> tuple[tuple[str, str], ...]:
        timeouts.append(timeout)
        return resolve_effective_config(argv, env=env, timeout=timeout)

    monkeypatch.setattr(frozen_profile, "resolve_effective_config", resolve)
    return timeouts


def test_one_deadline_bounds_the_whole_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147443: the round trip gets only what the first run left."""
    config, _marker = _config(tmp_path)
    _clock(monkeypatch, 100.0, 104.0)
    timeouts = _counted_resolver(monkeypatch)

    freeze_ssh_config(config, timeout=15)

    assert timeouts == [15, 11.0]


def test_a_supplied_view_is_stored_with_only_the_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837668134: the caller's own resolution is the view that is stored and
    checked; the freeze runs ``ssh -G`` once more, on the stored copy only."""
    config, _marker = _config(tmp_path)
    view = tuple(_resolve(config).items())
    timeouts = _counted_resolver(monkeypatch)

    frozen = freeze_ssh_config(config, timeout=15, resolved=view)

    assert len(timeouts) == 1
    assert frozen.effective_config == view


def test_a_spent_deadline_stops_the_freeze_before_the_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _marker = _config(tmp_path)
    _clock(monkeypatch, 100.0, 116.0)
    timeouts = _counted_resolver(monkeypatch)

    with pytest.raises(subprocess.TimeoutExpired):
        freeze_ssh_config(config, timeout=15)

    assert timeouts == [15]


def _frozen(tmp_path: Path) -> SSHConfig:
    return freeze_ssh_config(_config(tmp_path)[0], timeout=15)


def _argv(frozen: SSHConfig, *before: str, after: Sequence[str] = ()) -> list[str]:
    return ["ssh", "-F", str(frozen.config_file), *before, "peer", *after]


@pytest.mark.parametrize(("before", "after"), [
    (("-o", "ProxyCommand=nc %h %p"), ()),
    (("-oProxyJump jumper",), ()),
    (("-J", "jumper"), ()),
    (("-Jjumper",), ()),
    (("-o", "Match all"), ()),
    (("-o", "Include=/etc/ssh/other"), ()),
    (("-o", "Tunnel=yes"), ()),
    (("-w", "0:0"), ()),
    (("-F", "/etc/ssh/ssh_config"), ()),
    ((), ("-o", "ProxyJump=jumper", "true")),
    ((), ("-F", "/etc/ssh/ssh_config")),
    (("-o", '"ProxyCommand" nc %h %p'), ()),
    (("-o", 'Proxy"Command" nc %h %p'), ()),
    (("-o", "ProxyJump"), ()),
    ((), ("-o",)),
    (("-f",), ()),
    (("-fN",), ()),
    (("-o", "ForkAfterAuthentication=yes"), ()),
], ids=[
    "proxy-command", "proxy-jump-attached", "jump-flag", "jump-attached", "match",
    "include", "tunnel-option", "tunnel-device", "second-config", "option-after-destination",
    "config-after-destination", "quoted-keyword", "split-quoted-keyword", "bare-keyword",
    "dangling-option", "background-flag", "background-flag-combined", "fork-option",
])
def test_the_final_command_line_cannot_leave_the_frozen_view(
    tmp_path: Path, before: tuple[str, ...], after: tuple[str, ...],
) -> None:
    """4837147209, 4837147265: whatever adds a proxy, configuration or tunnel
    device on the final command line is refused, read as OpenSSH reads it."""
    frozen = _frozen(tmp_path)

    with pytest.raises(UnsupportedSSHRouteError) as caught:
        require_frozen_argv(_argv(frozen, *before, after=after), frozen)

    assert "jumper" not in str(caught.value) and "/etc/ssh" not in str(caught.value)


@pytest.mark.parametrize(("before", "after"), [
    (("-o", "ProxyJump=none"), ()),
    (("-oProxyJump none",), ()),
    (("-J", "none"), ()),
    (("-o", "ControlPath=/run/control dir/%C", "-o", "Tunnel=no"), ()),
    (("-o", "ForkAfterAuthentication=no"), ()),
    (("-N", "-L", "127.0.0.1:4000:127.0.0.1:5000"), ()),
    (("--",), ("-o", "ProxyJump=jumper")),
    ((), ("true", "-o", "ProxyJump=jumper")),
], ids=[
    "proxy-jump-none", "proxy-jump-none-attached", "jump-none", "plain-options", "no-fork",
    "local-forward", "after-double-dash", "remote-command-words",
])
def test_the_final_command_line_may_keep_the_frozen_view(
    tmp_path: Path, before: tuple[str, ...], after: tuple[str, ...],
) -> None:
    frozen = _frozen(tmp_path)

    require_frozen_argv(_argv(frozen, *before, after=after), frozen)


def test_a_frozen_config_must_stay_in_the_store_it_was_frozen_into_and_unproxied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837667992: the check compares the store recorded at freeze time and
    resolves nothing again, so a moved or unavailable store does not matter."""
    frozen = _frozen(tmp_path)
    moved = tmp_path / "moved"
    moved.mkdir()

    def unavailable() -> NoReturn:
        raise AssertionError("the store was resolved again")

    monkeypatch.setattr(frozen_profile, "frozen_dir", unavailable)
    require_frozen_argv(_argv(frozen), frozen)
    elsewhere = replace(frozen, config_file=str(moved / Path(str(frozen.config_file)).name))
    restamped = replace(frozen, frozen_store=str(moved))
    proxied = replace(frozen, proxy_command="nc %h %p")

    for config, argv in [
        (elsewhere, _argv(elsewhere)), (restamped, _argv(frozen)),
        (frozen, ["ssh", "peer"]), (proxied, _argv(proxied)),
    ]:
        with pytest.raises(UnsupportedSSHRouteError):
            require_frozen_argv(argv, config)
    assert frozen_profile.is_frozen_config(frozen)


@pytest.mark.asyncio
async def test_an_unmarked_config_named_like_a_stored_copy_is_not_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837667731: only freeze_ssh_config's marker makes a config frozen; an
    ordinary profile whose file merely has a stored copy's name launches as
    an ordinary profile, even inside the store."""
    frozen = _frozen(tmp_path)
    named = tmp_path / ("a" * 64 + ".conf")
    named.write_text("Host peer\n", encoding="utf-8")
    started: list[tuple[str, ...]] = []

    async def spawn(*args: str, **_kwargs: object) -> NoReturn:
        started.append(args)
        raise _Started

    monkeypatch.setattr("ssh_manager.proxy.spawn_in_kill_on_close_job", spawn)
    for ordinary in (
        replace(frozen, frozen_store=None),
        SSHConfig(host_alias="peer", config_file=str(named)),
    ):
        assert not frozen_profile.is_frozen_config(ordinary)
        with pytest.raises(UnsupportedSSHRouteError):
            require_frozen_argv(_argv(ordinary), ordinary)
        with pytest.raises(_Started):
            await create_ssh_subprocess(
                "ssh", "-F", str(ordinary.config_file), "-o", "ProxyJump=jumper", "peer",
                config=ordinary,
            )
    assert len(started) == 2


class _Started(Exception):
    pass


@pytest.mark.asyncio
async def test_every_launch_checks_its_final_command_line_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4837147209: launches refuse a command line that leaves the frozen view
    before anything starts, and still start one that keeps it."""
    frozen = _frozen(tmp_path)
    started: list[tuple[str, ...]] = []

    async def spawn(*args: str, **_kwargs: object) -> NoReturn:
        started.append(args)
        raise _Started

    monkeypatch.setattr("ssh_manager.proxy.spawn_in_kill_on_close_job", spawn)
    leaving = _argv(frozen, "-o", "ProxyJump=jumper")

    with pytest.raises(UnsupportedSSHRouteError):
        await create_ssh_subprocess(*leaving, config=frozen)
    with pytest.raises(UnsupportedSSHRouteError):
        await unbrokered_ssh_launch(leaving, frozen)
    assert started == []

    with pytest.raises(_Started):
        await create_ssh_subprocess(*_argv(frozen, "-o", "BatchMode=yes"), config=frozen)
    assert len(started) == 1
    assert (await unbrokered_ssh_launch(_argv(frozen), frozen))[0] == _argv(frozen)
