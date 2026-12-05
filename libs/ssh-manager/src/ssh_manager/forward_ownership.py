"""Forward ownership for an SSH client that runs beside a ControlMaster.

A self-contained client (see ``ConnectionManager.direct_stdio_command``) must
own every listener it relies on. Listeners named by the connection's configured
forwards are reserved for ssh invocations the manager spawns (its ControlMaster,
or each command in direct mode); a client sharing one would either fail to bind
it or ride a listener that disappears with the manager's connection. Profiles, ``Include`` and ``Match`` blocks
can add forwards or multiplexing that no partial reading of the configuration
reveals, so the client's final command line is checked against the effective
configuration OpenSSH itself resolves for it (``ssh -G``).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
import re
import subprocess

from .config_sources import SSHProfileResolutionError, resolve_effective_config

_FORWARD_FLAGS = frozenset({"-L", "-R", "-D"})
_SPEC_FIELDS = re.compile(r"\[[^\]]*\]|[^:]+")
_EFFECTIVE_FORWARDS = {"localforward": "-L", "remoteforward": "-R", "dynamicforward": "-D"}

# ssh keeps the first value it obtains for each option and command-line
# options precede every configuration file, Include and Match block, so these
# win when they come first on the command line.
SELF_CONTAINED_OPTIONS = (
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ClearAllForwardings=no",
)
# Effective values the client must run with. Keys OpenSSH always prints must be
# present; the rest are absent on clients that predate them.
_REQUIRED = {
    "controlmaster": frozenset({"false", "no"}),
    "exitonforwardfailure": frozenset({"yes"}),
    "clearallforwardings": frozenset({"no"}),
}
_IF_PRESENT = {
    "controlpath": frozenset({"none"}),
    "tunnel": frozenset({"false", "no"}),
    "sessiontype": frozenset({"default"}),
    "stdinnull": frozenset({"no"}),
    "forkafterauthentication": frozenset({"no"}),
}
_RESOLVE_TIMEOUT_SECONDS = 15.0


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
    if not fields:
        return None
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


def owned_forward_args(
    host: str,
    connection_forwards: Iterable[str],
    requested: Sequence[str],
) -> list[str]:
    """Argv for ``requested`` forwards that a self-contained client owns alone.

    Raises ``ValueError`` when a requested listener is reserved by the
    connection's configured forwards or repeats an earlier request, or when a forward cannot be
    parsed. Port 0 asks the far side to allocate a fresh listener, so it
    never contends.
    """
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
                    f"SSH forward {fwd!r} reuses a listener reserved by the "
                    f"connection to {host} or an earlier request; a self-contained "
                    "client needs its own"
                )
            held.add(listener)
        args.extend(fwd.split(None, 1))
    return args


def _effective_listen(value: str) -> str | None:
    listen = value.split(None, 1)[0] if value.strip() else ""
    if listen.startswith("/"):
        return listen
    fields = _SPEC_FIELDS.findall(listen)
    return fields[-1] if fields and fields[-1].isdigit() else None


def check_effective_launch(
    host: str,
    effective: Iterable[tuple[str, str]],
    requested: Sequence[str],
) -> None:
    """Refuse an effective configuration that is not a self-contained client.

    ``effective`` is ``ssh -G`` output for the client's final command line.
    The client must not multiplex, must exit when a forward fails, must keep
    its forwards, must stay a foreground stdio session, and must bind exactly
    the ``requested`` listeners -- no more, no fewer. Raises ``ValueError``.
    """
    values: dict[str, str] = {}
    listeners: Counter[tuple[str, str]] = Counter()
    duplicated: Counter[str] = Counter()
    for key, value in effective:
        flag = _EFFECTIVE_FORWARDS.get(key)
        if flag is None:
            values.setdefault(key, value.strip().casefold())
            continue
        listen = _effective_listen(value)
        if listen is None:
            raise ValueError(
                f"Unrecognised effective SSH forward for {host}: {key} {value}"
            )
        listeners[(flag, listen)] += 1
        words = value.split()
        if flag == "-L" and len(words) > 1 and words[1].startswith("/"):
            # ``ssh -G`` also prints a local forward to a socket path as a
            # dynamic forward on the same listener.
            duplicated[listen] += 1
    for listen, count in duplicated.items():
        listeners[("-D", listen)] -= count
    listeners = +listeners
    for key, allowed in _REQUIRED.items():
        if values.get(key) not in allowed:
            raise ValueError(
                f"The effective SSH configuration for {host} has {key} "
                f"{values.get(key, 'unset')!r}; a self-contained client needs "
                f"{' or '.join(sorted(allowed))}"
            )
    for key, allowed in _IF_PRESENT.items():
        if key in values and values[key] not in allowed:
            raise ValueError(
                f"The effective SSH configuration for {host} has {key} "
                f"{values[key]!r}; a self-contained client needs "
                f"{' or '.join(sorted(allowed))}"
            )
    wanted: Counter[tuple[str, str]] = Counter()
    for fwd in requested:
        listener = forward_listener(fwd)
        if listener is None:
            raise ValueError(f"Unsupported SSH forward {fwd!r}")
        wanted[listener] += 1
    extra, missing = listeners - wanted, wanted - listeners
    if extra or missing:
        detail = "; ".join(
            f"{label} {flag} {listen}"
            for label, found in (("unrequested", extra), ("missing", missing))
            for flag, listen in sorted(found.elements())
        )
        raise ValueError(
            f"The effective SSH configuration for {host} does not bind exactly "
            f"the requested forwards ({detail}); a self-contained client must "
            "own every listener it binds"
        )


async def verify_self_contained_launch(
    host: str,
    argv: Sequence[str],
    env: Mapping[str, str] | None,
    requested: Sequence[str],
) -> None:
    """Check the client's final ``argv`` against OpenSSH's effective configuration.

    Fails closed: a configuration OpenSSH cannot resolve raises ``ValueError``
    like any other refusal.
    """
    try:
        effective = await asyncio.to_thread(
            resolve_effective_config, argv, env=env, timeout=_RESOLVE_TIMEOUT_SECONDS,
        )
    except (SSHProfileResolutionError, OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(
            f"Cannot verify the effective SSH configuration for {host}: {exc}"
        ) from exc
    check_effective_launch(host, effective, requested)
