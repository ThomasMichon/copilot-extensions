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
is launched by another owner that hosts no such broker. Given a
``broker_python`` interpreter, such a route launches the brokered helper
(:mod:`ssh_manager.brokered_launch`), which owns the broker for the client's
lifetime; without one, a Windows route whose effective configuration selects a
``ProxyCommand`` or ``ProxyJump`` is refused with
:class:`ProxiedRouteUnsupportedError`. An explicit ``proxy_command="none"``
disables the profile's route and is accepted either way.
"""

from __future__ import annotations

import asyncio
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


class ProxiedRouteUnsupportedError(ValueError):
    """A Windows route needs a proxy broker and no brokered launch was requested."""


async def self_contained_launch(
    host: str,
    args: Sequence[str],
    config: SSHConfig,
    environment: Mapping[str, str] | None,
    requested: Sequence[str],
    *,
    socket_dir: str | os.PathLike[str],
    cwd: str | os.PathLike[str] | None = None,
    broker_python: str | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Final argv and env for a self-contained client, verified by ``ssh -G``.

    Every resolution runs in ``cwd`` (default: the current directory), so
    relative paths in the command line or the configuration (``-F``,
    ``IdentityFile``, ``ControlPath``, ...) are read where the client will be
    spawned; the caller must spawn it there.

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
    ``socket_dir``, or the effective configuration is not self-contained.

    On Windows, a route through a ``ProxyCommand`` or ``ProxyJump`` raises
    :class:`ProxiedRouteUnsupportedError` unless ``broker_python`` names the
    interpreter for the brokered helper; the returned command line then runs
    that helper (:func:`~ssh_manager.brokered_launch.brokered_command`), which
    launches the verified client behind a broker it owns. The returned
    environment is still the one to spawn it with.
    """
    where = os.fspath(cwd) if cwd is not None else os.getcwd()
    try:
        argv, env = await _proxy.unbrokered_ssh_launch(args, config, environment)
        plan = plan_forwarding(host, await _resolve(argv, env, where), requested)
        argv[1:1] = [*plan.options, *(word for fwd in requested for word in fwd.split())]
        effective = await _resolve(argv, env, where)
        brokered = _needs_broker(host, effective, broker_python)
        await _check_jump_hosts(
            host, effective, argv, env, config.host_alias, socket_dir, cwd=where,
        )
    except SSHProfileResolutionError:
        raise ValueError(
            f"Cannot verify the effective SSH configuration for {host}"
        ) from None
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            f"Cannot prepare or verify the SSH launch for {host}"
        ) from None
    check_effective_launch(host, effective, requested, plan=plan)
    if brokered and broker_python is not None:
        # Imported here so the helper's own ``-m`` startup never finds its
        # module already loaded by ``ssh_manager``'s package import.
        from .brokered_launch import brokered_command

        return brokered_command(argv, config, python=broker_python), env
    return argv, env


async def _resolve(
    argv: Sequence[str], env: Mapping[str, str] | None, cwd: str,
) -> tuple[tuple[str, str], ...]:
    return await asyncio.to_thread(
        resolve_effective_config, argv, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
        cwd=cwd,
    )


def _first(effective: Sequence[tuple[str, str]]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key, value in effective:
        values.setdefault(key, value)
    return values


def _set(values: Mapping[str, str], key: str) -> str | None:
    value = values.get(key)
    return None if value is None or value.casefold() == "none" else value


def _needs_broker(
    host: str, effective: Sequence[tuple[str, str]], broker_python: str | None,
) -> bool:
    """Whether a Windows route needs the brokered helper; refuse without one."""
    values = _first(effective)
    if not _proxy._is_windows() or (
        _set(values, "proxycommand") is None and _set(values, "proxyjump") is None
    ):
        return False
    if broker_python is None:
        raise ProxiedRouteUnsupportedError(
            f"The SSH route to {host} goes through a ProxyCommand or ProxyJump; "
            "on Windows a self-contained client needs a brokered launch to own "
            "the proxy broker that route needs"
        )
    return True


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


def _inside(control_path: str | None, socket_dir: str, cwd: str | None = None) -> bool:
    """Whether ``control_path`` names a socket in ``socket_dir``.

    A relative ``control_path`` is read from ``cwd`` (default: the current
    directory), where the client runs.

    ``ssh -G`` prints the path with its tokens expanded. The complete path is
    resolved first, so a literal ``%`` or a symlinked directory cannot hide
    it, then each parent directory. An unexpanded token can only sit below one
    of those parents, so its directory is covered too.
    """
    if control_path is None or control_path.casefold() == "none":
        return False
    path = os.path.expanduser(control_path)
    if cwd is not None:
        path = os.path.join(cwd, path)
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
    *,
    cwd: str,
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
        values = _first(await _resolve(words, env, cwd))
        if _inside(values.get("controlpath"), sockets, cwd):
            raise ValueError(
                f"An SSH jump host for {host} would multiplex over a connection "
                "this manager owns; a self-contained client cannot use it"
            )
        alias = jump_host
    raise ValueError(f"The SSH jump route for {host} is too long or cyclic")
