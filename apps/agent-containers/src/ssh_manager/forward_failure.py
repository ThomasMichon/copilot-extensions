"""Read refused remote forwards from an OpenSSH client's stderr.

When the server refuses a remote (``-R``) forward, OpenSSH's client reports
the listener it asked for. With ``ExitOnForwardFailure=yes`` it ends with exit
status 255 after logging, at level FATAL::

    Error: remote port forwarding failed for listen port 20417

Without it, the forward is dropped and the client continues after logging the
same text with ``Warning:`` at level INFO (``listen path ...`` for a socket
listener). Portable OpenSSH and Win32-OpenSSH share this wording. A logged
line may carry a program-name prefix and ends with ``\\r\\n`` when stderr is
not a terminal.

The message cannot tell a far-side port another process already holds from a
server that forbids the forward (``AllowTcpForwarding``, ``PermitListen``);
both read as a failure to bind that listener. Nothing is logged at all when
the effective ``LogLevel`` is ``QUIET``, so a self-contained client that owns
its forwards never runs with it (see
:func:`ssh_manager.forward_ownership.plan_forwarding`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .forward_ownership import owned_forward_port

_REFUSED = re.compile(
    r"(?:\b(error|warning):\s*)?remote port forwarding failed for listen "
    r"(?:port ([0-9]{1,5})\b|path (\S.*?))\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RemoteForwardFailure:
    """One remote forward the server refused, as the client reported it.

    ``listen_port`` is the far-side TCP port requested (``None`` for a socket
    listener, whose path is ``listen_path`` as logged, possibly escaped).
    ``fatal`` is true when the client reported it as an error, which it does
    only under ``ExitOnForwardFailure=yes`` just before ending.
    """

    listen_port: int | None
    listen_path: str | None
    fatal: bool


def remote_forward_failures(stderr: str | bytes) -> tuple[RemoteForwardFailure, ...]:
    """Every refused remote forward ``stderr`` reports, in order.

    Undecodable bytes are replaced; lines that report anything else are
    ignored.
    """
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
    failures: list[RemoteForwardFailure] = []
    for line in text.splitlines():
        match = _REFUSED.search(line)
        if match is None:
            continue
        port = int(match[2]) if match[2] is not None and int(match[2]) <= 65535 else None
        if port is None and match[3] is None:
            continue
        failures.append(RemoteForwardFailure(
            listen_port=port,
            listen_path=match[3],
            fatal=(match[1] or "").casefold() == "error",
        ))
    return tuple(failures)


def failed_requested_forwards(
    stderr: str | bytes, requested: Sequence[str],
) -> tuple[str, ...]:
    """The ``requested`` forwards (each ``"-R <spec>"``) ``stderr`` reports refused.

    Each request is matched by the far-side TCP port it binds (see
    :func:`~ssh_manager.forward_ownership.owned_forward_port`), in request
    order; a request outside that form, or a failure on a socket listener,
    never matches.
    """
    refused = {
        failure.listen_port for failure in remote_forward_failures(stderr)
        if failure.listen_port is not None
    }
    return tuple(fwd for fwd in requested if owned_forward_port(fwd) in refused)
