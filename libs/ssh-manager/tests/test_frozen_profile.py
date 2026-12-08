"""A frozen ssh profile is resolved once and is the only view that runs.

Every case runs the real ``ssh -G`` against an isolated configuration file
(nothing dials). ``Match exec`` appends to a marker file, so the tests can
count how often OpenSSH evaluated the user's configuration.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import shutil
import stat
import sys

import pytest

from ssh_manager import (
    SSHConfig,
    SSHProfileForwardingError,
    SSHProfileResolutionError,
    UnsupportedSSHRouteError,
    freeze_ssh_config,
)
from ssh_manager.config_sources import resolve_effective_config
from ssh_manager.frozen_profile import frozen_dir

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ssh") is None,
    reason="needs a POSIX OpenSSH client",
)

_MARK = "frozen-profile-private-value"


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
    assert path.parent == frozen_dir()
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
    assert not frozen_dir().exists() or list(frozen_dir().iterdir()) == []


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
    import ssh_manager.frozen_profile as frozen_profile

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


def test_a_symlinked_frozen_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _marker = _config(tmp_path)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("SSH_MANAGER_FROZEN_DIR", str(link))

    _refuses_stored(config)
    assert list(real.iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_the_frozen_directory_is_made_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _marker = _config(tmp_path)
    store = tmp_path / "store"
    store.mkdir(mode=0o755)
    store.chmod(0o755)
    monkeypatch.setenv("SSH_MANAGER_FROZEN_DIR", str(store))

    freeze_ssh_config(config, timeout=15)

    assert stat.S_IMODE(store.stat().st_mode) == 0o700
