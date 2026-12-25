"""Inspect a command target's program through its ``sudo``/``env`` wrappers.

An SSH agent names an SSH profile (a bare host alias) and runs under a
Session Host on its target machine. A command target that wraps ``ssh``,
``scp``, ``sftp``, ``gh codespace ssh`` or ``agent-codespaces ssh`` --
directly, or behind ``sudo`` or ``env`` -- would instead run that client as a
local child, so it is refused where such a command is registered, elevated or
hosted. An agent behind an explicit elevation wrapper (``sudo``, ``doas``,
``pkexec``, ``run0``, ``su``, ``gsudo`` or ``runas``, possibly behind ``env``)
runs elevated, so it is never hosted under an unelevated Session Host.

A CodeSpace client (``agent-codespaces`` or ``gh codespace``/``gh cs``,
whatever its options or subcommand) always reaches a CodeSpace, so it is
never hosted under a local Session Host either; a recognized CodeSpace agent
runs under its far-side Host instead.

This is a misconfiguration guard, not a sandbox: it does not look inside a
shell's ``-c`` script or a ``cmd /c`` line. A wrapper option it does not know
(any option outside GNU coreutils, BSD/macOS and busybox ``env`` or ``sudo``),
an ambiguous long-option prefix, or ``env``'s split-string form
(``-S``/``--split-string``, which packs the program into one string) makes a
command uninspectable, and such a command is refused rather than guessed at.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PureWindowsPath

_SSH_CLIENTS = frozenset({"ssh", "scp", "sftp"})
_CODESPACE_CLIENTS = frozenset({"agent-codespaces", "agent_codespaces"})
_GH_CODESPACE = frozenset({"codespace", "cs"})
_ELEVATION_WRAPPERS = frozenset({"sudo", "doas", "pkexec", "run0", "su", "gsudo", "runas"})


@dataclass(frozen=True)
class _Options:
    """A looked-through wrapper's options; anything else is uninspectable."""

    short_values: frozenset[str]
    short_flags: frozenset[str]
    long_values: frozenset[str]
    long_flags: frozenset[str]
    # ``--opt[=VALUE]``: an optional value is only ever attached with ``=``.
    long_optional: frozenset[str] = frozenset()


_WRAPPERS: dict[str, _Options] = {
    "sudo": _Options(
        short_values=frozenset("aCcDghpRrTtUu"),
        short_flags=frozenset("AbBEeHiKklNnPSsVv"),
        long_values=frozenset({
            "--auth-type", "--close-from", "--chdir", "--group", "--host", "--login-class",
            "--prompt", "--chroot", "--role", "--command-timeout", "--type", "--other-user",
            "--user",
        }),
        long_flags=frozenset({
            "--askpass", "--bell", "--background", "--edit", "--help", "--set-home", "--login",
            "--remove-timestamp", "--reset-timestamp", "--list", "--no-update",
            "--non-interactive", "--preserve-groups", "--stdin", "--shell", "--version",
            "--validate",
        }),
        long_optional=frozenset({"--preserve-env"}),
    ),
    # GNU coreutils (``-a``, ``-C``, ``-u``), BSD/macOS (``-C``, ``-L``,
    # ``-P``, ``-U``, ``-u``) and busybox (``-u``) take a value; ``-S`` is
    # refused below.
    "env": _Options(
        short_values=frozenset("aCLPUu"),
        short_flags=frozenset("0iv"),
        long_values=frozenset({"--argv0", "--chdir", "--unset"}),
        long_flags=frozenset({
            "--debug", "--help", "--ignore-environment", "--list-signal-handling", "--null",
            "--version",
        }),
        long_optional=frozenset({"--block-signal", "--default-signal", "--ignore-signal"}),
    ),
}
_SPLIT_STRING = "--split-string"


class UninspectableCommandError(ValueError):
    """A command whose program this guard cannot name (see module doc)."""

    def __init__(self, wrapper: str, option: str) -> None:
        if wrapper == "env" and (option == "-S" or option == _SPLIT_STRING):
            why = (
                "runs 'env' in split-string form (-S/--split-string), which packs "
                "its program into one string this guard does not re-parse"
            )
        else:
            why = f"passes {wrapper!r} the option {option!r}, which this guard does not know"
        super().__init__(
            f"The command {why}; refusing a command whose program cannot be inspected"
        )


def _program(token: str) -> str:
    name = PureWindowsPath(token).name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _long_option(name: str, options: _Options, wrapper: str) -> str:
    """The long option ``name`` (an unambiguous prefix, as getopt_long accepts) names."""
    known = options.long_values | options.long_flags | options.long_optional
    if wrapper == "env":
        known = known | {_SPLIT_STRING}
    matches = [name] if name in known else [o for o in known if o.startswith(name)]
    if len(name) <= 2 or len(matches) != 1:
        raise UninspectableCommandError(wrapper, name)
    return matches[0]


def _option_width(token: str, wrapper: str) -> int:
    """How many tokens the option ``token`` of ``wrapper`` spans (1 or 2)."""
    options = _WRAPPERS[wrapper]
    if token.startswith("--"):
        name, has_value = token.split("=", 1)[0], "=" in token
        option = _long_option(name, options, wrapper)
        if option == _SPLIT_STRING or (has_value and option in options.long_flags):
            raise UninspectableCommandError(wrapper, option)
        return 2 if option in options.long_values and not has_value else 1
    # A bundle like ``-Eu`` takes its value from the next token only when the
    # value-taking letter ends it; ``-uroot`` carries it.
    letters = token[1:]
    for k, letter in enumerate(letters):
        if wrapper == "env" and letter == "S":
            raise UninspectableCommandError(wrapper, "-S")
        if letter in options.short_values:
            return 2 if k == len(letters) - 1 else 1
        if letter not in options.short_flags:
            raise UninspectableCommandError(wrapper, f"-{letter}")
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
    :class:`UninspectableCommandError` for an option it cannot model.
    """
    if not argv:
        return None
    tokens = [str(token) for token in argv]
    if _runs_agent_codespaces_ssh(tokens):
        return "agent-codespaces ssh"
    for i, program in _command_chain(tokens):
        if program == "gh":
            return "gh codespace ssh" if _gh_codespace_ssh(tokens[i + 1:]) else None
        if program in _SSH_CLIENTS:
            return program
    return None


def _gh_codespace_ssh(rest: list[str]) -> bool:
    """A ``codespace``/``cs`` command with a later ``ssh``, past any ``gh`` options.

    ``gh --repo owner/repo codespace ssh`` or ``gh -R owner/repo cs ssh`` do not
    hide it behind a leading option.
    """
    for k, token in enumerate(rest):
        if token in _GH_CODESPACE and "ssh" in rest[k + 1:]:
            return True
    return False


def _runs_agent_codespaces_ssh(tokens: list[str]) -> bool:
    """An ``agent-codespaces`` program (or launcher operand) with a later ``ssh``.

    Options before the subcommand (``agent-codespaces --verbose ssh``) and
    launchers (``python -m agent_codespaces``, ``uv run agent-codespaces``)
    do not hide it.
    """
    for i, token in enumerate(tokens[:-1]):
        if _program(token) in _CODESPACE_CLIENTS and "ssh" in tokens[i + 1:]:
            return True
    return False


def codespace_client_in(argv: list[str] | None) -> str | None:
    """Name the CodeSpace client ``argv`` runs, whatever its subcommand.

    ``agent-codespaces`` (directly, through ``sudo``/``env``, or as ``python
    -m agent_codespaces``) and ``gh`` with a ``codespace``/``cs`` command
    always reach a CodeSpace. ``None`` when ``argv`` runs neither. Raises
    :class:`UninspectableCommandError` for an option it cannot model.
    """
    tokens = [str(token) for token in argv or ()]
    if _runs_agent_codespaces_ssh(tokens):
        return "agent-codespaces"
    for i, program in _command_chain(tokens):
        rest = tokens[i + 1:]
        if program in _CODESPACE_CLIENTS:
            return "agent-codespaces"
        if program == "gh" and _GH_CODESPACE.intersection(rest):
            return "gh codespace"
        if program.startswith("python") or program == "py":
            module = rest[rest.index("-m") + 1:][:1] if "-m" in rest else []
            if module and _program(module[0]) in _CODESPACE_CLIENTS:
                return "agent-codespaces"
    return None


def elevation_wrapper_in(argv: list[str] | None) -> str | None:
    """Name the elevation wrapper ``argv`` runs its agent behind (``None``: none).

    ``env`` wrappers are looked through. Raises
    :class:`UninspectableCommandError` for an option it cannot model.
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


def refuse_remote_client_command(argv: list[str] | None, *, what: str) -> None:
    """Raise ``ValueError`` when ``argv`` runs an SSH or a CodeSpace client.

    The one classifier for every route that registers, elevates or hosts a
    command: an SSH client (:func:`ssh_client_in`) or a CodeSpace client
    (:func:`codespace_client_in`, whatever its options or subcommand) reaches
    another machine, so it never runs as a local -- or locally elevated --
    command.
    """
    refuse_ssh_client_command(argv, what=what)
    client = codespace_client_in(argv)
    if client is not None:
        raise ValueError(
            f"{what} runs a CodeSpace client ({client!r}) as a local command. A "
            "CodeSpace agent runs under its far-side Session Host inside the "
            "CodeSpace; refusing this command target"
        )


def refuse_unless_codespace(argv: list[str] | None, codespace: object, *, agent: str) -> None:
    """:func:`refuse_remote_client_command`, exempting a recognized CodeSpace agent.

    A CodeSpace agent (provider metadata naming it, or the ``agent-codespaces
    ssh --stdio`` shape) runs under its far-side Session Host, never as this
    command; any other SSH or CodeSpace client command is refused.
    """
    if isinstance(codespace, dict) and codespace.get("name"):
        return
    from .session_host.codespace_transport import parse_codespace_target

    if argv and parse_codespace_target(list(argv)) is not None:
        return
    refuse_remote_client_command(argv, what=f"Agent {agent!r}")
