"""A command target never runs an SSH client as a local child.

SSH agents name a profile and run under a Session Host on their target
machine; CodeSpace agents run under their far-side Host. These pin the guard
that refuses a registered, elevated or hosted command wrapping ``ssh``, and
the elevation-wrapper check that keeps an elevated agent off an unelevated
Session Host.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_bridge.ssh_command_guard import (
    UninspectableCommandError,
    codespace_client_in,
    elevation_wrapper_in,
    refuse_remote_client_command,
    refuse_ssh_client_command,
    refuse_unless_codespace,
    ssh_client_in,
)

_CODESPACE = [
    "python", "-m", "agent_codespaces", "ssh", "--stdio", "cs-1",
    "--repo", "owner/repo", "--remote-cmd", "cd /workspaces/repo && copilot --acp",
]


@pytest.mark.parametrize(("argv", "client"), [
    (["ssh", "borealis", "copilot", "--acp"], "ssh"),
    ([r"C:\Windows\System32\OpenSSH\ssh.exe", "borealis"], "ssh"),
    (["/usr/bin/scp", "a", "b"], "scp"),
    (["SFTP.EXE", "host"], "sftp"),
    (["sudo", "-u", "root", "ssh", "host"], "ssh"),
    (["sudo", "-Eu", "root", "ssh", "host"], "ssh"),
    (["sudo", "-uroot", "ssh", "host"], "ssh"),
    (["sudo", "--user", "root", "--", "ssh", "host"], "ssh"),
    (["env", "X=1", "ssh", "host"], "ssh"),
    (["env", "-i", "-u", "HOME", "sudo", "-A", "ssh", "host"], "ssh"),
    (["env", "--", "FOO=1", "ssh", "host"], "ssh"),
    (["sudo", "--", "FOO=1", "ssh", "host"], "ssh"),
    (["env", "--un", "HOME", "ssh", "host"], "ssh"),
    (["env", "-uS", "ssh", "host"], "ssh"),
    (["env", "-P", "/usr/bin", "ssh", "host"], "ssh"),
    (["env", "-0iP/usr/bin", "ssh", "host"], "ssh"),
    (["env", "-L", "user/class", "-C", "/w", "ssh", "host"], "ssh"),
    (["env", "--argv0", "agent", "--block-signal", "ssh", "host"], "ssh"),
    (["env", "--ignore-signal=INT", "--chdir=/w", "ssh", "host"], "ssh"),
    (["sudo", "-a", "type", "-c", "class", "-BHNn", "ssh", "host"], "ssh"),
    (["sudo", "--preserve-env", "--login-class", "class", "ssh", "host"], "ssh"),
    (["agent-codespaces", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["gh", "codespace", "ssh", "-c", "cs-1"], "gh codespace ssh"),
    (["sudo", "-A", "gh.exe", "cs", "ssh", "-c", "cs-1"], "gh codespace ssh"),
    (["gh", "--repo", "owner/repo", "codespace", "ssh", "-c", "cs-1"], "gh codespace ssh"),
    (["gh", "-R", "owner/repo", "cs", "ssh"], "gh codespace ssh"),
    (["env", "X=1", "gh", "--repo=owner/repo", "cs", "-c", "cs-1", "ssh"], "gh codespace ssh"),
    (["python", "-m", "agent_codespaces", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["agent-codespaces", "--verbose", "ssh", "--stdio", "cs-1"], "agent-codespaces ssh"),
    (["agent-codespaces", "-v", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["agent-codespaces", "--config=x", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["env", "X=1", "agent-codespaces", "--verbose", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["uv", "run", "agent-codespaces", "-v", "ssh", "cs-1"], "agent-codespaces ssh"),
])
def test_an_ssh_client_is_found_through_its_wrappers(argv: list[str], client: str) -> None:
    assert ssh_client_in(argv) == client
    with pytest.raises(ValueError, match="SSH client"):
        refuse_ssh_client_command(argv, what="The command")


@pytest.mark.parametrize("argv", [
    None,
    [],
    ["provider", "--stdio"],
    ["sudo", "-A", "provider", "--acp"],
    ["env", "X=1", "copilot", "--acp", "--stdio"],
    ["agent-containers", "exec", "--stdio", "pool-1"],
    ["sshd-helper", "--stdio"],
    ["provider", "ssh", "host"],
    ["gh", "codespace", "list"],
])
def test_commands_that_run_no_ssh_client_pass(argv: list[str] | None) -> None:
    assert ssh_client_in(argv) is None
    refuse_ssh_client_command(argv, what="The command")


@pytest.mark.parametrize(("argv", "codespace"), [
    (["agent-codespaces", "ssh", "--stdio", "cs-1"], {"name": "cs-1"}),
    (_CODESPACE, None),
])
def test_a_recognized_codespace_agent_is_exempt(argv: list[str], codespace: Any) -> None:
    refuse_unless_codespace(argv, codespace, agent="cs")


@pytest.mark.parametrize(("argv", "codespace"), [
    (["agent-codespaces", "ssh", "--stdio", "cs-1"], None),
    (["agent-codespaces", "ssh", "--stdio", "cs-1"], {"name": ""}),
    (["ssh", "borealis"], {"repo": "owner/repo"}),
])
def test_an_unrecognized_codespace_or_ssh_command_is_refused(
    argv: list[str], codespace: Any,
) -> None:
    with pytest.raises(ValueError, match="Agent 'cs' runs an SSH client"):
        refuse_unless_codespace(argv, codespace, agent="cs")


@pytest.mark.parametrize("argv", [
    ["env", "-S", "ssh host"],
    ["env", "-Sssh host"],
    ["env", "-iS", "ssh host"],
    ["env", "--split-string", "ssh host"],
    ["env", "--split-string=ssh host"],
    ["env", "--sp=ssh host"],
    ["sudo", "-A", "env", "-S", "provider --acp"],
])
def test_envs_split_string_form_is_refused_as_uninspectable(argv: list[str]) -> None:
    with pytest.raises(UninspectableCommandError, match="split-string"):
        ssh_client_in(argv)
    with pytest.raises(ValueError, match="cannot be inspected"):
        refuse_unless_codespace(argv, None, agent="a")


@pytest.mark.parametrize(("argv", "elevation"), [
    (["env", "-Z", "ssh", "host"], None),
    (["env", "-iZ", "provider"], None),
    (["env", "--frobnicate", "ssh", "host"], None),
    (["env", "--null=1", "provider"], None),
    (["env", "-P", "/usr/bin", "sudo", "-X", "provider"], "sudo"),
    (["sudo", "-X", "provider"], "sudo"),
    (["sudo", "--frobnicate=1", "provider"], "sudo"),
    (["sudo", "--h", "ssh", "host"], "sudo"),
])
def test_an_unknown_or_ambiguous_wrapper_option_fails_closed(
    argv: list[str], elevation: str | None,
) -> None:
    """The next option this guard does not model cannot hide an SSH client."""
    with pytest.raises(UninspectableCommandError, match="does not know"):
        ssh_client_in(argv)
    with pytest.raises(ValueError, match="cannot be inspected"):
        refuse_unless_codespace(argv, None, agent="a")
    # An elevation wrapper reached before the unknown option is still named.
    if elevation is None:
        with pytest.raises(UninspectableCommandError):
            elevation_wrapper_in(argv)
    else:
        assert elevation_wrapper_in(argv) == elevation


@pytest.mark.parametrize(("argv", "wrapper"), [
    (["sudo", "-A", "provider"], "sudo"),
    (["env", "-P", "/usr/bin", "sudo", "-A", "provider"], "sudo"),
    (["env", "X=1", "sudo", "provider"], "sudo"),
    (["env", "--", "pkexec", "provider"], "pkexec"),
    (["doas", "provider"], "doas"),
    (["run0", "provider"], "run0"),
    (["su", "-c", "provider"], "su"),
    ([r"C:\Tools\gsudo.exe", "provider"], "gsudo"),
    (["RUNAS.EXE", "/user:Administrator", "provider"], "runas"),
])
def test_an_elevation_wrapper_is_found_through_env(argv: list[str], wrapper: str) -> None:
    assert elevation_wrapper_in(argv) == wrapper


@pytest.mark.parametrize("argv", [
    None, ["provider", "--stdio"], ["env", "X=1", "provider"], ["provider", "sudo"],
])
def test_commands_without_an_elevation_wrapper_pass(argv: list[str] | None) -> None:
    assert elevation_wrapper_in(argv) is None


@pytest.mark.parametrize(("argv", "client"), [
    (["agent-codespaces", "--verbose", "ssh", "cs-1"], "agent-codespaces"),
    (["agent-codespaces", "list"], "agent-codespaces"),
    (["/opt/bin/agent-codespaces.exe", "--config=x", "exec", "cs-1"], "agent-codespaces"),
    (["env", "X=1", "sudo", "-A", "agent_codespaces", "-v", "exec"], "agent-codespaces"),
    (["python3", "-m", "agent_codespaces", "-v", "exec", "cs-1"], "agent-codespaces"),
    (["gh", "codespace", "list"], "gh codespace"),
    (["gh", "--repo", "owner/repo", "cs", "ssh", "-c", "cs-1"], "gh codespace"),
    (["sudo", "-A", "gh.exe", "codespace", "ports"], "gh codespace"),
])
def test_a_codespace_client_is_named_whatever_its_options(argv: list[str], client: str) -> None:
    """Options or a subcommand cannot hide a CodeSpace client from the hosting check."""
    assert codespace_client_in(argv) == client


@pytest.mark.parametrize("argv", [
    None,
    ["provider", "--stdio"],
    ["copilot", "--acp", "--add-dir", "/src/agent-codespaces"],
    ["gh", "pr", "list"],
    ["python", "-m", "provider"],
])
def test_commands_without_a_codespace_client_pass(argv: list[str] | None) -> None:
    assert codespace_client_in(argv) is None


@pytest.mark.parametrize(("argv", "client"), [
    (["ssh", "host"], "SSH"),
    (["gh", "-R", "owner/repo", "cs", "ssh"], "SSH"),
    (["gh", "--repo", "owner/repo", "codespace", "ports"], "CodeSpace"),
    (["sudo", "-A", "agent-codespaces", "exec", "cs-1"], "CodeSpace"),
])
def test_one_classifier_refuses_ssh_and_codespace_clients(argv: list[str], client: str) -> None:
    """Registration, elevation and hosting share one remote-client refusal."""
    with pytest.raises(ValueError, match=f"runs an? {client} client"):
        refuse_remote_client_command(argv, what="The command")
    with pytest.raises(ValueError, match=f"Agent 'a' runs an? {client} client"):
        refuse_unless_codespace(argv, None, agent="a")
    refuse_remote_client_command(["provider", "--stdio"], what="The command")
