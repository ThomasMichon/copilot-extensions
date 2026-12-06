"""Prepare and verify an SSH client that survives its manager's teardown.

A self-contained client must not depend on anything the manager owns. Its own
command line disables multiplexing, but OpenSSH applies those options to the
destination only: each ``ProxyJump`` hop, and an ``ssh`` that a
``ProxyCommand`` runs, reads its own configuration and could ride a
ControlMaster socket that :meth:`ConnectionManager.disconnect_all` closes.

The route is therefore rebuilt so no hop can multiplex: a ``ProxyJump`` chain
becomes an explicit, nested ``ProxyCommand`` -- the conversion OpenSSH itself
performs -- and an ``ssh ... -W`` ProxyCommand keeps its shape with
``ControlMaster=no``, ``ControlPath=none`` and ``ControlPersist=no`` inserted
right after its program, where the first obtained value wins. Every forced hop
is checked with ``ssh -G``. A ProxyCommand that runs another program is kept
verbatim (see :mod:`ssh_manager.proxy_route`). The same policy applies on
Windows, rendered in the command-line syntax that the client runs its
ProxyCommand with: Win32-OpenSSH starts it directly, while Git for Windows'
``ssh`` uses ``sh``. The owner must launch the client without a console window
(the Session Host does); OpenSSH starts any proxy program inside it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
import re
import subprocess

from agent_procutil import no_window_kwargs

from . import proxy as _proxy
from .config_sources import SSHConfig, SSHProfileResolutionError, resolve_effective_config
from .forward_ownership import check_effective_launch, plan_forwarding
from .proxy_jump import _MAX_JUMPS, _parse_jump, expand_proxy_tokens
from .proxy_route import POSIX, WINDOWS, Opaque, SshHop, classify, lex_windows, quote

_RESOLVE_TIMEOUT_SECONDS = 15.0
_HOP_OPTIONS = ("-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no")
_TOKEN_VALUE = re.compile(r"[A-Za-z0-9._:@+-]*")


@dataclass(frozen=True)
class Route:
    """A ProxyCommand for the client; ``rewritten`` when the planner built it."""

    command: str
    rewritten: bool


@dataclass(frozen=True)
class _Mode:
    """How an ``ssh`` executable runs its ProxyCommand."""

    executable: str
    syntax: str
    shell: str | None


async def self_contained_launch(
    host: str,
    args: Sequence[str],
    config: SSHConfig,
    environment: Mapping[str, str] | None,
    requested: Sequence[str],
) -> tuple[list[str], dict[str, str] | None]:
    """Final argv and env for a self-contained client, verified by ``ssh -G``.

    A first resolution of the launch shows the forwards and route its
    configuration declares; the forwarding plan
    (:func:`~ssh_manager.forward_ownership.plan_forwarding`) and the
    independent route are then put on the command line, which is resolved
    again and checked. Raises ``ValueError`` -- without echoing configuration
    values -- when the launch cannot be prepared, its route cannot be made
    independent, or the effective configuration is not self-contained.
    """
    try:
        argv, env = await _proxy.unbrokered_ssh_launch(args, config, environment)
        effective = await _resolve(argv, env)
        plan = plan_forwarding(host, effective, requested)
        router = _Router(env, config.config_file)
        route = await router.route(effective, config.host_alias, argv[0])
        options = list(plan.options)
        if route is not None and route.rewritten:
            options.extend(["-o", "ProxyCommand=" + route.command, "-o", "ProxyUseFdpass=no"])
        argv[1:1] = options
        effective = await _resolve(argv, env)
    except SSHProfileResolutionError:
        raise ValueError(
            f"Cannot verify the effective SSH configuration for {host}"
        ) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            f"Cannot prepare or verify the SSH launch for {host}"
        ) from None
    check_effective_launch(
        host, effective, requested,
        proxy=route.command if route else None,
        proxy_rewritten=route.rewritten if route else True,
        plan=plan,
    )
    return argv, env


async def _resolve(
    argv: Sequence[str], env: Mapping[str, str] | None,
) -> tuple[tuple[str, str], ...]:
    return await asyncio.to_thread(
        resolve_effective_config, argv, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
    )


def _run_probe(argv: Sequence[str], env: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    """``ssh -G`` output of a hop that a shell runs, as ssh would run it."""
    proc = subprocess.run(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, check=False, env=env,
        timeout=_RESOLVE_TIMEOUT_SECONDS, **no_window_kwargs(),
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


def _alias(destination: str) -> str:
    if destination.startswith("ssh://"):
        return _parse_jump(destination)[0]
    return destination.rpartition("@")[2]


class _Router:
    """Rebuilds a route hop by hop, within OpenSSH's jump budget."""

    def __init__(self, env: Mapping[str, str] | None, config_file: str | None) -> None:
        self._env = env
        self._config_file = config_file
        self._budget = _MAX_JUMPS
        self._modes: dict[str, _Mode] = {}

    def _spend(self) -> None:
        self._budget -= 1
        if self._budget < 0:
            # Also ends a cycle of hop configurations that route to each other.
            raise ValueError("Over-budget SSH proxy route")

    async def mode(self, executable: str) -> _Mode:
        """The syntax ``executable`` runs a ProxyCommand with."""
        mode = self._modes.get(executable)
        if mode is None:
            mode = self._modes[executable] = await self._identify(executable)
        return mode

    async def _identify(self, executable: str) -> _Mode:
        if not _proxy._is_windows():
            env = os.environ if self._env is None else self._env
            return _Mode(executable, POSIX, env.get("SHELL") or "/bin/sh")
        try:
            shell = await _proxy._resolve_shell(executable)
        except RuntimeError:
            raise OSError("Cannot identify the SSH client") from None
        return _Mode(executable, POSIX, shell) if shell else _Mode(executable, WINDOWS, None)

    async def route(
        self, effective: Sequence[tuple[str, str]], alias: str, executable: str,
    ) -> Route | None:
        """The ProxyCommand ``executable``'s resolved configuration should use."""
        values = _first(effective)
        jump = _set(values, "proxyjump")
        if jump is not None:
            tokens = _tokens(values, alias)
            hops = [_parse_jump(expand_proxy_tokens(spec, tokens)) for spec in jump.split(",")]
            if not hops or len(hops) > _MAX_JUMPS:
                raise ValueError("Invalid or over-budget SSH jump chain")
            return Route(await self._jump(hops, await self.mode(executable)), True)
        command = _set(values, "proxycommand")
        if command is None:
            return None
        mode = await self.mode(executable)
        hop = classify(command, mode.syntax)
        if isinstance(hop, Opaque):
            return Route(command, False)
        return Route(await self._command(hop, values, alias, mode), True)

    async def _jump(
        self, hops: Sequence[tuple[str, str | None, int | None]], mode: _Mode,
    ) -> str:
        """``ssh -W`` through the last hop; earlier hops form its own route."""
        self._spend()
        *earlier, (host, user, port) = hops
        words = [mode.executable, *_HOP_OPTIONS]
        if self._config_file:
            words.extend(["-F", self._config_file])
        if user is not None:
            words.extend(["-l", user])
        if port is not None:
            words.extend(["-p", str(port)])
        inner: Route | None
        if earlier:
            inner = Route(await self._jump(earlier, mode), True)
        else:
            inner = await self.route(
                await _resolve([*words, host], self._env), host, mode.executable,
            )
        if inner is not None and inner.rewritten:
            words.extend(["-o", "ProxyCommand=" + inner.command, "-o", "ProxyUseFdpass=no"])
        _require_independent(
            _first(await _resolve([*words, host], self._env)),
            inner.command if inner else None,
        )
        target = "'[%h]:%p'" if mode.syntax == POSIX else "[%h]:%p"
        rendered = " ".join(quote(word, mode.syntax) for word in words)
        return f"{rendered} -W {target} {quote(host, mode.syntax)}"

    async def _command(
        self, hop: SshHop, values: Mapping[str, str], alias: str, mode: _Mode,
    ) -> str:
        """Force an ``ssh -W`` ProxyCommand's own hop off any ControlMaster."""
        self._spend()
        tokens = _tokens(values, alias)
        options = list(_HOP_OPTIONS)
        resolved = await self._probe(hop, options, tokens, mode)
        inner = await self.route(
            resolved, _alias(expand_proxy_tokens(hop.destination, tokens)), hop.program,
        )
        nested = False
        if inner is not None and inner.rewritten:
            if not hop.nested_ok or hop.syntax != (await self.mode(hop.program)).syntax:
                raise ValueError(
                    "An SSH proxy hop's own route cannot be forced through its wrapper"
                )
            nested = True
            options.extend(["-o", "ProxyCommand=" + inner.command, "-o", "ProxyUseFdpass=no"])
            resolved = await self._probe(hop, options, tokens, mode, drop_jumps=True)
        _require_independent(_first(resolved), inner.command if inner else None)
        return hop.wrap(hop.rewrite(options, drop_jumps=nested))

    async def _probe(
        self, hop: SshHop, options: Sequence[str], tokens: SSHConfig, mode: _Mode,
        *, drop_jumps: bool = False,
    ) -> tuple[tuple[str, str], ...]:
        """``ssh -G`` for the hop exactly as the forced ProxyCommand runs it."""
        if hop.syntax == WINDOWS:
            script = expand_proxy_tokens(hop.rewrite(options, drop_jumps=drop_jumps), tokens)
            return await _resolve([word.value for word in lex_windows(script).words], self._env)
        script = expand_proxy_tokens(
            hop.rewrite(["-G", *options], drop_jumps=drop_jumps), tokens,
        )
        shell = hop.shell or mode.shell or "/bin/sh"
        return await asyncio.to_thread(_run_probe, [shell, "-c", script], self._env)
