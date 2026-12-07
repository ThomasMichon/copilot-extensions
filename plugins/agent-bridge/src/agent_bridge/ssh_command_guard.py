"""Refuse command targets whose transport is an SSH client.

An SSH agent names an SSH profile (a bare host alias) and runs under a
Session Host on its target machine. A command target that wraps ``ssh``,
``scp``, ``sftp``, ``gh codespace ssh`` or ``agent-codespaces ssh`` --
directly, or behind ``sudo`` or ``env`` -- would instead run that client as a
local child, so it is refused where such a command is registered, elevated or
hosted.

This is a misconfiguration guard, not a sandbox: it does not look inside a
shell's ``-c`` script or a ``cmd /c`` line.
"""

from __future__ import annotations

from pathlib import PureWindowsPath

_SSH_CLIENTS = frozenset({"ssh", "scp", "sftp"})
_SUDO_VALUE_SHORT = frozenset("CDghpRrTtUu")
_SUDO_VALUE_LONG = frozenset({
    "--close-from", "--chdir", "--group", "--host", "--prompt", "--chroot", "--role",
    "--command-timeout", "--type", "--other-user", "--user",
})
_ENV_VALUE_SHORT = frozenset("uCS")
_ENV_VALUE_LONG = frozenset({"--unset", "--chdir", "--split-string"})


def _program(token: str) -> str:
    name = PureWindowsPath(token).name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _skip_options(argv: list[str], start: int, short: frozenset[str], long: frozenset[str]) -> int:
    """Index of the first operand after a wrapper's options and assignments."""
    i = start
    while i < len(argv):
        token = argv[i]
        if token == "--":
            return i + 1
        if token.startswith("--"):
            i += 2 if token in long else 1
        elif token.startswith("-") and len(token) > 1:
            # A bundle like ``-Eu`` takes its value from the next token only
            # when the value-taking letter ends it; ``-uroot`` carries it.
            letters = token[1:]
            hit = next((k for k, letter in enumerate(letters) if letter in short), None)
            i += 2 if hit is not None and hit == len(letters) - 1 else 1
        elif "=" in token and not token.startswith("="):
            i += 1  # NAME=VALUE
        else:
            return i
    return i


def ssh_client_in(argv: list[str] | None) -> str | None:
    """Name the SSH client ``argv`` runs (``None`` when it runs none).

    ``sudo`` and ``env`` wrappers (with their options and ``NAME=VALUE``
    assignments) are looked through to the command they run.
    """
    if not argv:
        return None
    tokens = [str(token) for token in argv]
    for i, token in enumerate(tokens[:-1]):
        if ("agent-codespaces" in token or "agent_codespaces" in token) and tokens[i + 1] == "ssh":
            return "agent-codespaces ssh"
    i = 0
    while i < len(tokens):
        program = _program(tokens[i])
        if program == "sudo":
            i = _skip_options(tokens, i + 1, _SUDO_VALUE_SHORT, _SUDO_VALUE_LONG)
        elif program == "env":
            i = _skip_options(tokens, i + 1, _ENV_VALUE_SHORT, _ENV_VALUE_LONG)
        elif program == "gh":
            rest = tokens[i + 1:i + 3]
            return "gh codespace ssh" if rest in (["codespace", "ssh"], ["cs", "ssh"]) else None
        else:
            return program if program in _SSH_CLIENTS else None
    return None


def refuse_ssh_client_command(argv: list[str] | None, *, what: str) -> None:
    """Raise ``ValueError`` when ``argv`` runs an SSH client (see module doc)."""
    client = ssh_client_in(argv)
    if client is not None:
        raise ValueError(
            f"{what} runs an SSH client ({client!r}) as a local command. An SSH "
            "agent must name an SSH profile (host alias) and run under a Session "
            "Host on its target machine; refusing this command target"
        )


def refuse_unless_codespace(argv: list[str] | None, codespace: object, *, agent: str) -> None:
    """:func:`refuse_ssh_client_command`, exempting a recognized CodeSpace agent.

    A CodeSpace agent (provider metadata naming it, or the ``agent-codespaces
    ssh --stdio`` shape) runs under its far-side Session Host, never as this
    command; a malformed CodeSpace command is refused like any SSH client.
    """
    if isinstance(codespace, dict) and codespace.get("name"):
        return
    from .session_host.codespace_transport import parse_codespace_target

    if argv and parse_codespace_target(list(argv)) is not None:
        return
    refuse_ssh_client_command(argv, what=f"Agent {agent!r}")
