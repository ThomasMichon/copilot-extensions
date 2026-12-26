"""``resolve_effective_config`` adds ``-G`` itself and refuses a second one."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import ssh_manager.config_sources as config_sources
from ssh_manager.config_sources import SSHProfileResolutionError, resolve_effective_config


@pytest.mark.parametrize("argv", [
    ["ssh", "-G", "host"],
    ["ssh", "-NG", "host"],
    ["ssh", "-o", "BatchMode=yes", "-G", "host"],
    ["ssh", "-lalice", "-G", "host"],
    # OpenSSH reads options after the destination too, until the first
    # remote-command word, unless ``--`` preceded the destination.
    ["ssh", "host", "-G"],
    ["ssh", "-p22", "host", "-NG"],
    ["ssh", "-oBatchMode=yes", "host", "-p", "22", "-G", "cmd"],
])
def test_refuses_a_config_dump_option(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def spawn(*_args: object, **_kwargs: object) -> SimpleNamespace:
        raise AssertionError("ssh must not run")

    monkeypatch.setattr(config_sources, "run_caller_owned", spawn)
    with pytest.raises(SSHProfileResolutionError, match="already requests -G"):
        resolve_effective_config(argv, env=None, timeout=1)


@pytest.mark.parametrize("argv", [
    ["ssh", "host", "grep", "-G", "x"],
    ["ssh", "-o", "-G", "host"],
    ["ssh", "-l", "-G", "host"],
    ["ssh", "--", "-G"],
    ["ssh", "--", "host", "-G"],
    ["ssh", "host", "--", "-G"],
    ["ssh", "host", "-p", "-G", "cmd"],
])
def test_ignores_option_values_and_the_remote_command(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    seen: list[list[str]] = []

    def spawn(command: list[str], **_kwargs: object) -> SimpleNamespace:
        seen.append(command)
        return SimpleNamespace(returncode=0, stdout=b"hostname h\n", stderr=b"")

    monkeypatch.setattr(config_sources, "run_caller_owned", spawn)
    assert resolve_effective_config(argv, env=None, timeout=1)
    assert seen == [[argv[0], "-G", *argv[1:]]]
