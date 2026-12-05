"""Prepare and verify an SSH client that survives its manager's teardown.

A self-contained client must not depend on anything the manager owns. Its own
command line disables multiplexing, but OpenSSH applies those options to the
destination only: each ``ProxyJump`` hop, and the ``ssh`` a ``ProxyCommand``
runs, reads its own configuration and could ride a ControlMaster socket that
:meth:`ConnectionManager.disconnect_all` closes. On POSIX the route is therefore
rebuilt as an explicit, nested ``ProxyCommand`` -- the same conversion OpenSSH
performs for ``ProxyJump`` -- whose every hop forces ``ControlMaster=no``,
``ControlPath=none`` and ``ControlPersist=no`` and is checked with ``ssh -G``.
Windows launches refuse every proxy route before reaching here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import os
import re
import shlex
import subprocess

from . import proxy as _proxy
from .config_sources import SSHConfig, SSHProfileResolutionError, resolve_effective_config
from .forward_ownership import check_effective_launch
from .proxy_jump import _MAX_JUMPS, _parse_jump, expand_proxy_tokens

_RESOLVE_TIMEOUT_SECONDS = 15.0
_HOP_OPTIONS = ("-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no")
# A ProxyCommand is run by a shell. Only a plain ``ssh`` command line can be
# forced and verified, so anything the shell would treat as code is refused.
_SHELL_CODE = frozenset("$`;|&<>()\\\n\r")
_TOKEN_VALUE = re.compile(r"[A-Za-z0-9._:@+-]*")


async def self_contained_launch(
    host: str,
    args: Sequence[str],
    config: SSHConfig,
    environment: Mapping[str, str] | None,
    requested: Sequence[str],
) -> tuple[list[str], dict[str, str] | None]:
    """Final argv and env for a self-contained client, verified by ``ssh -G``.

    Raises ``ValueError`` -- without echoing configuration values -- when the
    launch cannot be prepared, its route cannot be made independent, or the
    effective configuration is not self-contained. A Windows route that needs
    the in-process proxy broker still raises ``RuntimeError``.
    """
    try:
        argv, env = await _proxy.unbrokered_ssh_launch(args, config, environment)
        effective = await _resolve(argv, env)
        route = None
        if not _proxy._is_windows():
            router = _Router(argv[0], env, config.config_file)
            route = await router.route(effective, config.host_alias)
            if route is not None:
                argv[1:1] = ["-o", "ProxyCommand=" + route, "-o", "ProxyUseFdpass=no"]
                effective = await _resolve(argv, env)
    except SSHProfileResolutionError:
        raise ValueError(
            f"Cannot verify the effective SSH configuration for {host}"
        ) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            f"Cannot prepare or verify the SSH launch for {host}"
        ) from None
    check_effective_launch(host, effective, requested, proxy=route)
    return argv, env


async def _resolve(
    argv: Sequence[str], env: Mapping[str, str] | None,
) -> tuple[tuple[str, str], ...]:
    return await asyncio.to_thread(
        resolve_effective_config, argv, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
    )


def _resolve_shell(command: str, env: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    """``ssh -G`` output for a ProxyCommand run the way ssh runs it."""
    shell = (os.environ if env is None else env).get("SHELL") or "/bin/sh"
    proc = subprocess.run(
        [shell, "-c", "exec " + command],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, check=False, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise SSHProfileResolutionError("ssh -G could not resolve a proxy hop")
    resolved = []
    for line in proc.stdout.splitlines():
        key, separator, value = line.partition(" ")
        if separator and key.casefold() != "host":
            resolved.append((key.casefold(), value.strip()))
    if not resolved:
        raise SSHProfileResolutionError("ssh -G returned no effective configuration")
    return tuple(resolved)


def _first(effective: Sequence[tuple[str, str]]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in effective:
        values.setdefault(key, value)
    return values


def _set(values: Mapping[str, str], key: str) -> str | None:
    value = values.get(key)
    return None if value is None or value.casefold() == "none" else value


def _escape(word: str) -> str:
    # ssh expands %-tokens before handing the command to the shell.
    return shlex.quote(word).replace("%", "%%")


def _tokens(values: Mapping[str, str], alias: str) -> SSHConfig:
    port = values.get("port", "22")
    fields = (alias, values.get("hostname", alias), values.get("user", ""), port)
    if not port.isascii() or not port.isdigit() or any(
        _TOKEN_VALUE.fullmatch(field) is None for field in fields
    ):
        raise ValueError("Unsupported SSH endpoint for an independent proxy route")
    return SSHConfig(
        host_alias=alias, hostname=fields[1], user=fields[2] or None, port=int(port),
    )


def _require_independent(values: Mapping[str, str], route: str | None) -> None:
    if values.get("controlmaster", "").casefold() not in {"false", "no"} or _set(
        values, "controlpath",
    ) is not None:
        raise ValueError("An SSH proxy hop would multiplex over a ControlMaster")
    if _set(values, "proxyjump") is not None or _set(values, "proxycommand") != route:
        raise ValueError("An SSH proxy hop does not use its independent route")


class _Router:
    """Rebuilds a route hop by hop, within OpenSSH's jump budget."""

    def __init__(
        self, executable: str, env: Mapping[str, str] | None, config_file: str | None,
    ) -> None:
        self._executable = executable
        self._env = env
        self._config_file = config_file
        self._budget = _MAX_JUMPS

    def _spend(self) -> None:
        self._budget -= 1
        if self._budget < 0:
            # Also ends a cycle of hop configurations that route to each other.
            raise ValueError("Over-budget SSH proxy route")

    async def route(self, effective: Sequence[tuple[str, str]], alias: str) -> str | None:
        """The forced ProxyCommand for a resolved configuration, or ``None``."""
        values = _first(effective)
        jump = _set(values, "proxyjump")
        if jump is not None:
            tokens = _tokens(values, alias)
            hops = []
            for spec in jump.split(","):
                host, user, port = _parse_jump(expand_proxy_tokens(spec, tokens))
                hops.append((host, user, port))
            if not hops or len(hops) > _MAX_JUMPS:
                raise ValueError("Invalid or over-budget SSH jump chain")
            return await self._jump(hops)
        command = _set(values, "proxycommand")
        if command is not None:
            return await self._command(command, values, alias)
        return None

    async def _jump(self, hops: Sequence[tuple[str, str | None, int | None]]) -> str:
        """``ssh -W`` through the last hop; earlier hops form its own route."""
        self._spend()
        *earlier, (host, user, port) = hops
        words = [self._executable, *_HOP_OPTIONS]
        if self._config_file:
            words.extend(["-F", self._config_file])
        if user is not None:
            words.extend(["-l", user])
        if port is not None:
            words.extend(["-p", str(port)])
        inner: str | None
        if earlier:
            inner = await self._jump(earlier)
        else:
            inner = await self.route(await _resolve([*words, host], self._env), host)
        if inner is not None:
            words.extend(["-o", "ProxyCommand=" + inner, "-o", "ProxyUseFdpass=no"])
        _require_independent(_first(await _resolve([*words, host], self._env)), inner)
        return " ".join(map(_escape, words)) + " -W '[%h]:%p' " + _escape(host)

    async def _command(self, command: str, values: Mapping[str, str], alias: str) -> str:
        """Force a plain ``ssh`` ProxyCommand's own hop off any ControlMaster."""
        self._spend()
        if any(char in _SHELL_CODE or ord(char) < 32 and char != "\t" for char in command):
            raise ValueError("Unsupported SSH ProxyCommand for an independent route")
        program, end = _first_word(command)
        if os.path.basename(program) != "ssh":
            raise ValueError("Unsupported SSH ProxyCommand for an independent route")
        forced = " ".join(_HOP_OPTIONS)
        probe = expand_proxy_tokens(
            f"{command[:end]} -G {forced}{command[end:]}", _tokens(values, alias),
        )
        resolved = await asyncio.to_thread(_resolve_shell, probe, self._env)
        # A hop with a route of its own would need forcing in turn; refuse it.
        _require_independent(_first(resolved), None)
        return f"{command[:end]} {forced}{command[end:]}"


def _first_word(command: str) -> tuple[str, int]:
    """The shell-unquoted first word of ``command`` and where it ends."""
    index = len(command) - len(command.lstrip(" \t"))
    word: list[str] = []
    quote = ""
    for position in range(index, len(command)):
        char = command[position]
        if quote:
            if char == quote:
                quote = ""
            else:
                word.append(char)
        elif char in "'\"":
            quote = char
        elif char in " \t":
            return "".join(word), position
        else:
            word.append(char)
    if quote:
        raise ValueError("Unsupported SSH ProxyCommand for an independent route")
    return "".join(word), len(command)
