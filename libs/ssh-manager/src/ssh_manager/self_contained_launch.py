"""Prepare and verify an SSH client that survives its manager's teardown.

A self-contained client must not depend on anything the manager owns. Its own
command line disables multiplexing (``ControlMaster=no``, ``ControlPath=none``,
``ControlPersist=no``), but OpenSSH applies those options to the destination
only: each ``ProxyJump`` hop reads its own configuration and could ride one of
this manager's ControlMaster sockets, which
:meth:`ConnectionManager.disconnect_all` closes.

On POSIX, proxy routes are kept exactly as configured. The manager creates
its sockets only in its private socket directory, so a hop can depend on one
only if its own effective ``ControlPath`` points there. Each hop of the
destination's ``ProxyJump`` chain, nested jumps included, is resolved with
``ssh -G`` exactly as OpenSSH's implicit ``ssh -W`` hop command would run it,
and the launch is refused when any hop's ``ControlPath`` lies inside that
directory.

A ``ProxyCommand`` body is not parsed: an ``ssh`` that a ProxyCommand runs
with a ``ControlPath`` inside the manager's socket directory is not detected,
which needs a configuration that deliberately points into that private
directory.

On Windows a proxy route needs a loopback broker owned by the process that
launches the SSH client, so that OpenSSH never starts the proxy program itself
(see :func:`ssh_manager.proxy.create_ssh_subprocess`). A self-contained client
is launched by another owner that hosts no such broker, so a Windows route
whose effective configuration selects a ``ProxyCommand`` or ``ProxyJump`` is
refused with :class:`ProxiedRouteUnsupportedError`; an explicit
``proxy_command="none"`` disables the profile's route and is accepted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
from collections.abc import Mapping, Sequence

from . import proxy as _proxy
from .config_sources import (
    SSHConfig,
    SSHProfileResolutionError,
    client_options,
    resolve_effective_config,
)
from .forward_ownership import check_effective_launch, plan_forwarding
from .proxy_jump import _MAX_JUMPS, _parse_jump, expand_proxy_tokens

_RESOLVE_TIMEOUT_SECONDS = 15.0


# Options whose values OpenSSH reads as file paths relative to the working
# directory; the known-hosts options take several, separated by blanks.
_PATH_OPTIONS = frozenset({
    "certificatefile", "globalknownhostsfile", "identityagent", "identityfile",
    "pkcs11provider", "revokedhostkeys", "securitykeyprovider",
    "userknownhostsfile", "xauthlocation",
})
_MULTI_PATH_OPTIONS = frozenset({"globalknownhostsfile", "userknownhostsfile"})


def _anchor(path: str, *, tilde: bool = True) -> str:
    """``path`` made absolute, unless OpenSSH reads it without the directory.

    Kept: ``none``, absolute paths, and -- where OpenSSH expands them --
    a leading ``~``, ``%`` token, ``$`` variable or ``SSH_AUTH_SOCK``.
    """
    if path.casefold() == "none" or os.path.isabs(path):
        return path
    if tilde and (path.startswith(("~", "%", "$")) or path == "SSH_AUTH_SOCK"):
        return path
    return os.path.abspath(path)


def cwd_independent(config: SSHConfig) -> SSHConfig:
    """``config`` with relative file paths made absolute.

    A self-contained command line is run later by another process, possibly
    from another directory, so a relative path would name a different file
    there than the one ``ssh -G`` verified. This covers the ``-F`` config file,
    the ``-i`` identity file and path-valued ``extra_options`` (identity,
    certificate, known-hosts, agent and provider files). OpenSSH reads a
    ``-F`` path literally, so a leading ``~`` there is relative. Raises
    ``ValueError`` -- without echoing the value -- for a quoted path-valued
    option, which cannot be rewritten safely.
    """
    options: dict[str, str] = {}
    for key, value in config.extra_options.items():
        name = str(key).strip().casefold()
        text = str(value)
        if name in _PATH_OPTIONS:
            if '"' in text or "'" in text:
                raise ValueError(
                    f"A path-valued SSH option for {config.host_alias} is quoted; "
                    "a self-contained command cannot make it independent of the "
                    "working directory"
                )
            if name in _MULTI_PATH_OPTIONS:
                text = " ".join(_anchor(word) for word in text.split())
            else:
                text = _anchor(text.strip())
        options[key] = text
    config_file = config.config_file
    identity_file = config.identity_file
    return dataclasses.replace(
        config,
        config_file=None if config_file is None else _anchor(
            os.fspath(config_file), tilde=False,
        ),
        identity_file=None if identity_file is None else _anchor(os.fspath(identity_file)),
        extra_options=options,
    )


class ProxiedRouteUnsupportedError(ValueError):
    """A Windows route needs a proxy broker that a self-contained client lacks."""


async def self_contained_launch(
    host: str,
    args: Sequence[str],
    config: SSHConfig,
    environment: Mapping[str, str] | None,
    requested: Sequence[str],
    *,
    socket_dir: str | os.PathLike[str],
) -> tuple[list[str], dict[str, str] | None]:
    """Final argv and env for a self-contained client, verified by ``ssh -G``.

    ``args`` is the client command line without the ``requested`` forwards
    (each ``"-R <spec>"``). A first resolution of it shows the forwards its
    configuration declares on their own -- ``ssh -G`` would fold a declared
    forward identical to a requested one into a single entry -- and yields the
    forwarding plan (:func:`~ssh_manager.forward_ownership.plan_forwarding`).
    The plan's options and the requested forwards are then put on the command
    line, which is resolved again and checked, together with every
    ``ProxyJump`` hop, against ``socket_dir`` (the manager's private socket
    directory). Raises ``ValueError`` -- without echoing configuration values
    -- when the launch cannot be prepared or verified, a declared forward
    contends for a requested port, a jump hop would multiplex over a socket in
    ``socket_dir``, or the effective configuration is not self-contained; on
    Windows, a route through a ``ProxyCommand`` or ``ProxyJump`` raises
    :class:`ProxiedRouteUnsupportedError`.
    """
    try:
        argv, env = await _proxy.unbrokered_ssh_launch(args, config, environment)
        plan = plan_forwarding(host, await _resolve(argv, env), requested)
        argv[1:1] = [*plan.options, *(word for fwd in requested for word in fwd.split())]
        effective = await _resolve(argv, env)
        _check_windows_route(host, effective)
        await _check_jump_hosts(host, effective, argv, env, config.host_alias, socket_dir)
    except SSHProfileResolutionError:
        raise ValueError(
            f"Cannot verify the effective SSH configuration for {host}"
        ) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            f"Cannot prepare or verify the SSH launch for {host}"
        ) from None
    check_effective_launch(host, effective, requested, plan=plan)
    return argv, env


async def _resolve(
    argv: Sequence[str], env: Mapping[str, str] | None,
) -> tuple[tuple[str, str], ...]:
    return await asyncio.to_thread(
        resolve_effective_config, argv, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
    )


def _first(effective: Sequence[tuple[str, str]]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in effective:
        values.setdefault(key, value)
    return values


def _set(values: Mapping[str, str], key: str) -> str | None:
    value = values.get(key)
    return None if value is None or value.casefold() == "none" else value


def _check_windows_route(host: str, effective: Sequence[tuple[str, str]]) -> None:
    values = _first(effective)
    if _proxy._is_windows() and (
        _set(values, "proxycommand") is not None or _set(values, "proxyjump") is not None
    ):
        raise ProxiedRouteUnsupportedError(
            f"The SSH route to {host} goes through a ProxyCommand or ProxyJump; "
            "on Windows a self-contained client cannot own the proxy broker "
            "that route needs"
        )


def _config_file(argv: Sequence[str]) -> str | None:
    """The ``-F`` file an ``ssh`` command line selects (the last one wins).

    OpenSSH passes it on to each implicit ``ProxyJump`` hop command.
    """
    selected = None
    for flag, value in client_options(argv[1:]):
        if flag == "F" and value is not None:
            selected = value
    return selected


def _tokens(values: Mapping[str, str], alias: str) -> SSHConfig:
    port = values.get("port", "22")
    return SSHConfig(
        host_alias=alias,
        hostname=values.get("hostname") or alias,
        user=values.get("user") or None,
        port=int(port) if port.isascii() and port.isdigit() else None,
    )


def _real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _inside(control_path: str | None, socket_dir: str) -> bool:
    """Whether ``control_path`` names a socket in ``socket_dir``.

    ``ssh -G`` prints the path with its tokens expanded. The complete path is
    resolved first, so a literal ``%`` or a symlinked directory cannot hide
    it, then each parent directory. An unexpanded token can only sit below one
    of those parents, so its directory is covered too.
    """
    if control_path is None or control_path.casefold() == "none":
        return False
    path = os.path.expanduser(control_path)
    while True:
        try:
            if os.path.commonpath([_real(path), socket_dir]) == socket_dir:
                return True
        except ValueError:
            pass
        parent = os.path.dirname(path)
        if not parent or parent == path:
            return False
        path = parent


async def _check_jump_hosts(
    host: str,
    effective: Sequence[tuple[str, str]],
    argv: Sequence[str],
    env: Mapping[str, str] | None,
    alias: str,
    socket_dir: str | os.PathLike[str],
) -> None:
    """Refuse a ``ProxyJump`` hop whose ControlPath lies in ``socket_dir``.

    Each hop is resolved as OpenSSH's implicit hop command runs it -- the
    client's own executable with ``-l``/``-p`` from the jump specification,
    the earlier hops as ``-J``, the client's ``-F`` and ``-W`` to the current
    target -- so the last hop of a chain carries the rest, and a hop's own
    configured ``ProxyJump`` continues it. A ``ProxyCommand`` ends the walk
    unparsed. At most eight hops are followed; a longer or cyclic route is
    refused.
    """
    sockets = _real(os.fspath(socket_dir))
    config_file = _config_file(argv)
    values = _first(effective)
    for depth in range(_MAX_JUMPS + 1):
        jump = _set(values, "proxyjump")
        if jump is None:
            return
        if depth == _MAX_JUMPS:
            break
        jump = expand_proxy_tokens(jump, _tokens(values, alias))
        earlier, _, last = jump.rpartition(",")
        jump_host, user, port = _parse_jump(last)
        words = [argv[0]]
        if user is not None:
            words.extend(["-l", user])
        if port is not None:
            words.extend(["-p", str(port)])
        if earlier:
            words.extend(["-J", earlier])
        if config_file is not None:
            words.extend(["-F", config_file])
        target = values.get("hostname") or alias
        words.extend(["-W", f"[{target}]:{values.get('port', '22')}", jump_host])
        values = _first(await _resolve(words, env))
        if _inside(values.get("controlpath"), sockets):
            raise ValueError(
                f"An SSH jump host for {host} would multiplex over a connection "
                "this manager owns; a self-contained client cannot use it"
            )
        alias = jump_host
    raise ValueError(f"The SSH jump route for {host} is too long or cyclic")
