"""Forward ownership for an SSH client that runs beside a ControlMaster.

A self-contained client (see ``ConnectionManager.direct_stdio_command``) must
own every listener it relies on: a listener the connection already binds would
fail to bind again, and the client would ride the connection's listener only
until the connection is torn down.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from .config_sources import SSHConfig

_FORWARD_FLAGS = frozenset({"-L", "-R", "-D"})
_PROFILE_FORWARD_OPTIONS = frozenset({"localforward", "remoteforward", "dynamicforward"})
_SPEC_FIELDS = re.compile(r"\[[^\]]*\]|[^:]+")


def forward_listener(forward: str) -> tuple[str, str] | None:
    """The ``(flag, listen port or socket)`` an ``-L``/``-R``/``-D`` forward binds.

    ``forward`` is ``"<flag> <spec>"``, for example ``"-R 9857:127.0.0.1:9857"``.
    The bind address is ignored: two forwards on the same flag and port
    contend for one listener on loopback. ``None`` for any other form.
    """
    flag, _, spec = forward.strip().partition(" ")
    spec = spec.strip()
    if flag not in _FORWARD_FLAGS or not spec or " " in spec:
        return None
    fields = _SPEC_FIELDS.findall(spec)
    if flag == "-D" or (
        flag == "-R" and len(fields) <= 2 and not fields[-1].startswith("/")
    ):
        # A dynamic (SOCKS) forward: ``[bind_address:]port``.
        if len(fields) > 2:
            return None
        listen = fields[-1]
    else:
        listen_fields = len(fields) - (1 if fields[-1].startswith("/") else 2)
        if listen_fields not in (1, 2):
            return None
        listen = fields[listen_fields - 1]
    if not (listen.isdigit() or listen.startswith("/")):
        return None
    return flag, listen


def profile_forwards(config: SSHConfig) -> list[str]:
    """Forwarding options the SSH profile itself declares, excluding port 0."""
    declared = [*config.extra_options.items(), *config.effective_config]
    found: list[str] = []
    for key, value in declared:
        if key.casefold() not in _PROFILE_FORWARD_OPTIONS:
            continue
        words = str(value).split()
        listen = words[0] if words else ""
        if _SPEC_FIELDS.findall(listen)[-1:] != ["0"]:
            found.append(f"{key} {value}")
    return found


def owned_forward_args(
    host: str,
    config: SSHConfig,
    connection_forwards: Iterable[str],
    requested: Sequence[str],
) -> list[str]:
    """Argv for ``requested`` forwards that a self-contained client owns alone.

    Raises ``ValueError`` when the profile declares its own forwards (the
    client reads the same profile, so it would request those listeners
    again), when a requested listener is one the connection already binds or
    repeats an earlier request, or when a forward cannot be parsed. Port 0
    asks the far side to allocate a fresh listener, so it never contends.
    """
    declared = profile_forwards(config)
    if declared:
        raise ValueError(
            f"The SSH profile for {host} declares its own forwards "
            f"({'; '.join(declared)}); a self-contained client cannot own them"
        )
    held = {
        listener for listener in map(forward_listener, connection_forwards)
        if listener is not None and listener[1] != "0"
    }
    args: list[str] = []
    for fwd in requested:
        listener = forward_listener(fwd)
        if listener is None:
            raise ValueError(f"Unsupported SSH forward {fwd!r}")
        if listener[1] != "0":
            if listener in held:
                raise ValueError(
                    f"SSH forward {fwd!r} reuses a listener the connection to "
                    f"{host} already binds; a self-contained client needs its own"
                )
            held.add(listener)
        args.extend(fwd.split(None, 1))
    return args
