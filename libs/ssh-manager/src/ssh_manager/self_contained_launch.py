"""Prepare and verify an SSH client that survives its manager's teardown.

A self-contained client must not depend on anything the manager owns. Its own
command line disables multiplexing (``ControlMaster=no``, ``ControlPath=none``,
``ControlPersist=no``), but OpenSSH applies those options to the destination
only: each ``ProxyJump`` hop reads its own configuration and could ride one of
this manager's ControlMaster sockets, which
:meth:`ConnectionManager.disconnect_all` closes.

Proxy routes are kept exactly as configured, on POSIX and Windows. The manager
creates its sockets only in its private socket directory, so a hop can depend
on one only if its own effective ``ControlPath`` points there. Each hop of the
destination's ``ProxyJump`` chain, nested jumps included, is resolved with
``ssh -G`` exactly as OpenSSH's implicit ``ssh -W`` hop command would run it,
and the launch is refused when any hop's ``ControlPath`` lies inside that
directory.

A ``ProxyCommand`` body is not parsed: an ``ssh`` that a ProxyCommand runs
with a ``ControlPath`` inside the manager's socket directory is not detected,
which needs a configuration that deliberately points into that private
directory. The owner must launch the client without a console window (the
Session Host does); OpenSSH starts any proxy program inside it.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Mapping, Sequence

from . import proxy as _proxy
from .config_sources import (
    _SSH_VALUE_OPTIONS,
    SSHConfig,
    SSHProfileResolutionError,
    resolve_effective_config,
)
from .forward_ownership import check_effective_launch, plan_forwarding
from .proxy_jump import _MAX_JUMPS, _parse_jump, expand_proxy_tokens

_RESOLVE_TIMEOUT_SECONDS = 15.0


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

    A first resolution of the launch shows the forwards its configuration
    declares; the forwarding plan
    (:func:`~ssh_manager.forward_ownership.plan_forwarding`) is then put on the
    command line, which is resolved again and checked, together with every
    ``ProxyJump`` hop, against ``socket_dir`` (the manager's private socket
    directory). Raises ``ValueError`` -- without echoing configuration values
    -- when the launch cannot be prepared or verified, a jump hop would
    multiplex over a socket in ``socket_dir``, or the effective configuration
    is not self-contained.
    """
    try:
        argv, env = await _proxy.unbrokered_ssh_launch(args, config, environment)
        plan = plan_forwarding(host, await _resolve(argv, env), requested)
        argv[1:1] = plan.options
        effective = await _resolve(argv, env)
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


def _config_file(argv: Sequence[str]) -> str | None:
    """The ``-F`` file an ``ssh`` command line selects (the last one wins).

    OpenSSH passes it on to each implicit ``ProxyJump`` hop command.
    """
    selected = None
    words = iter(argv[1:])
    for word in words:
        if word == "--" or not word.startswith("-") or word == "-":
            break
        for index, flag in enumerate(word[1:], start=1):
            if flag in _SSH_VALUE_OPTIONS:
                value = word[index + 1:] or next(words, None)
                if flag == "F" and value is not None:
                    selected = value
                break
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

    ``ssh -G`` prints the path with its tokens expanded; should one remain,
    only the directory before it is known, and that directory is checked.
    """
    if control_path is None or control_path.casefold() == "none":
        return False
    path = os.path.expanduser(control_path)
    head, token, _ = path.partition("%")
    if token:
        path = head if head.endswith(("/", os.sep)) else os.path.dirname(head)
        if not path:
            return False
    candidate = _real(path)
    try:
        return os.path.commonpath([candidate, socket_dir]) == socket_dir
    except ValueError:
        return False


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
