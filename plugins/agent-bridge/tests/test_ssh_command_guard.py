"""A command target never runs an SSH client as a local child.

SSH agents name a profile and run under a Session Host on their target
machine; CodeSpace agents run under their far-side Host. These pin the guard
that refuses a registered, elevated or hosted command wrapping ``ssh``.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_bridge.ssh_command_guard import (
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
    (["agent-codespaces", "ssh", "cs-1"], "agent-codespaces ssh"),
    (["gh", "codespace", "ssh", "-c", "cs-1"], "gh codespace ssh"),
    (["sudo", "-A", "gh.exe", "cs", "ssh", "-c", "cs-1"], "gh codespace ssh"),
    (["python", "-m", "agent_codespaces", "ssh", "cs-1"], "agent-codespaces ssh"),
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
