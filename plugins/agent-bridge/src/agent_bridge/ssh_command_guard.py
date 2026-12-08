"""Inspect a command target's program through its ``sudo``/``env`` wrappers.

An SSH agent names an SSH profile (a bare host alias) and runs under a
Session Host on its target machine. A command target that wraps ``ssh``,
``scp``, ``sftp``, ``gh codespace ssh`` or ``agent-codespaces ssh`` --
directly, or behind ``sudo`` or ``env`` -- would instead run that client as a
local child, so it is refused where such a command is registered, elevated or
hosted. An agent behind an explicit elevation wrapper (``sudo``, ``doas``,
``pkexec``, ``run0``, ``su``, ``gsudo`` or ``runas``, possibly behind ``env``)
runs elevated, so it is never hosted under an unelevated Session Host.

This is a misconfiguration guard, not a sandbox: it does not look inside a
shell's ``-c`` script or a ``cmd /c`` line. ``env``'s split-string form
(``-S``/``--split-string``) packs the program into one string, so a command
using it is refused as uninspectable instead of re-parsed.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PureWindowsPath

_SSH_CLIENTS = frozenset({"ssh", "scp", "sftp"})
_ELEVATION_WRAPPERS = frozenset({"sudo", "doas", "pkexec", "run0", "su", "gsudo", "runas"})
# Each looked-through wrapper's value-taking short letters and long options.
_WRAPPERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "sudo": (frozenset("CDghpRrTtUu"), frozenset({
        "--close-from", "--chdir", "--group", "--host", "--prompt", "--chroot", "--role",
        "--command-timeout", "--type", "--other-user", "--user",
    })),
    "env": (frozenset("uC"), frozenset({"--unset", "--chdir"})),
}
_SPLIT_STRING = "--split-string"


class UninspectableCommandError(ValueError):
    """A command whose program this guard cannot name (``env -S``)."""

    def __init__(self) -> None:
        super().__init__(
            "The command runs 'env' in split-string form (-S/--split-string), "
            "which packs its program into one string this guard does not "
            "re-parse; refusing a command whose program cannot be inspected"
        )


def _program(token: str) -> str:
    name = PureWindowsPath(token).name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _option_width(token: str, wrapper: str) -> int:
    """How many tokens the option ``token`` of ``wrapper`` spans (1 or 2)."""
    short, long = _WRAPPERS[wrapper]
    if token.startswith("--"):
        # getopt_long accepts any unambiguous prefix of a long option.
        name, has_value = token.split("=", 1)[0], "=" in token
        if wrapper == "env" and len(name) > 2 and _SPLIT_STRING.startswith(name):
            raise UninspectableCommandError()
        return 2 if not has_value and len(name) > 2 and any(o.startswith(name) for o in long) else 1
    # A bundle like ``-Eu`` takes its value from the next token only when the
    # value-taking letter ends it; ``-uroot`` carries it.
    letters = token[1:]
    for k, letter in enumerate(letters):
        if wrapper == "env" and letter == "S":
            raise UninspectableCommandError()
        if letter in short:
            return 2 if k == len(letters) - 1 else 1
    return 1


def _skip_options(argv: list[str], start: int, wrapper: str) -> int:
    """Index of the first operand after a wrapper's options and assignments.

    ``NAME=VALUE`` assignments after ``--`` are still the wrapper's, not its
    command.
    """
    i = start
    options = True
    while i < len(argv):
        token = argv[i]
        if options and token == "--":
            options = False
            i += 1
        elif options and wrapper == "env" and token == "-":
            i += 1  # ``env -`` is ``env -i``
        elif options and token.startswith("-") and len(token) > 1:
            i += _option_width(token, wrapper)
        elif "=" in token and not token.startswith("="):
            i += 1  # NAME=VALUE
        else:
            return i
    return i


def _command_chain(tokens: list[str]) -> Iterator[tuple[int, str]]:
    """Each program ``tokens`` runs, with its index: wrappers, then their command."""
    i = 0
    while i < len(tokens):
        program = _program(tokens[i])
        yield i, program
        if program not in _WRAPPERS:
            return
        i = _skip_options(tokens, i + 1, program)


def ssh_client_in(argv: list[str] | None) -> str | None:
    """Name the SSH client ``argv`` runs (``None`` when it runs none).

    ``sudo`` and ``env`` wrappers (with their options and ``NAME=VALUE``
    assignments) are looked through to the command they run. Raises
    :class:`UninspectableCommandError` for ``env``'s split-string form.
    """
    if not argv:
        return None
    tokens = [str(token) for token in argv]
    for i, token in enumerate(tokens[:-1]):
        if ("agent-codespaces" in token or "agent_codespaces" in token) and tokens[i + 1] == "ssh":
            return "agent-codespaces ssh"
    for i, program in _command_chain(tokens):
        if program == "gh":
            rest = tokens[i + 1:i + 3]
            return "gh codespace ssh" if rest in (["codespace", "ssh"], ["cs", "ssh"]) else None
        if program in _SSH_CLIENTS:
            return program
    return None


def elevation_wrapper_in(argv: list[str] | None) -> str | None:
    """Name the elevation wrapper ``argv`` runs its agent behind (``None``: none).

    ``env`` wrappers are looked through. Raises
    :class:`UninspectableCommandError` for ``env``'s split-string form.
    """
    tokens = [str(token) for token in argv or ()]
    for _i, program in _command_chain(tokens):
        if program in _ELEVATION_WRAPPERS:
            return program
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
