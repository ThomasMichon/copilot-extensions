"""``resolve_effective_config`` adds ``-G`` itself and refuses a second one."""

from __future__ import annotations

import shutil
import sys
from types import SimpleNamespace

import pytest
from agent_procutil.owned_process import run_caller_owned

from ssh_manager import config_sources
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


@pytest.mark.skipif(
    not sys.platform.startswith("linux") and sys.platform != "darwin",
    reason="the POSIX caller-owned supervisor is not used on Windows",
)
@pytest.mark.parametrize(("environment", "expected"), [
    ({}, b""),
    ({"FIXTURE_PROBE": "exact"}, b"FIXTURE_PROBE=exact\n"),
])
def test_native_probe_receives_the_exact_supplied_environment(
    environment: dict[str, str], expected: bytes,
) -> None:
    executable = shutil.which("env")
    if executable is None:
        pytest.skip("native env utility is unavailable")
    result = run_caller_owned(
        [executable], timeout=5, max_stdout_bytes=4096, max_stderr_bytes=4096,
        binary=True, env=environment,
    )
    assert result.returncode == 0
    assert result.stdout == expected and result.stderr == b""


@pytest.mark.skipif(
    not sys.platform.startswith("linux") and sys.platform != "darwin",
    reason="the POSIX caller-owned supervisor is not used on Windows",
)
def test_native_probe_inherits_environment_before_guardian_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = shutil.which("printenv")
    if executable is None:
        pytest.skip("native printenv utility is unavailable")
    monkeypatch.setenv("LANG", "C")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_CTYPE", raising=False)
    result = run_caller_owned(
        [executable, "LC_CTYPE"], timeout=5,
        max_stdout_bytes=4096, max_stderr_bytes=4096, binary=True,
    )
    assert result.returncode == 1
    assert result.stdout == result.stderr == b""
