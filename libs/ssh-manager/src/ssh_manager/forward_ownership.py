"""Forward ownership for an SSH client that runs beside a ControlMaster.

A self-contained client (see ``ConnectionManager.direct_stdio_command``) must
own every listener it relies on. Its forwards are deliberately restricted to
one form -- a loopback TCP remote forward, ``-R [bind:]port:host:port`` with a
loopback ``bind`` (optional) and ``host`` and explicit ports 1..65535 -- the
only form its consumer needs; local, dynamic, socket-path, wildcard or
non-loopback forwards and port 0 are refused. Ports named by the connection's
configured remote forwards are reserved for ssh invocations the manager spawns
(its ControlMaster, or each command in direct mode); a client sharing one would
either fail to bind it or ride a listener that disappears with the manager's
connection. Profiles, ``Include`` and ``Match`` blocks can add forwards or
multiplexing that no partial reading of the configuration reveals, so the
client's final command line is checked against the effective configuration
OpenSSH itself resolves for it (``ssh -G``); see
:mod:`ssh_manager.self_contained_launch`.

Forwards the configuration itself declares keep their usual best-effort
semantics, as with a plain ``ssh <alias>``: the client neither owns nor
guarantees them (see :func:`plan_forwarding`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
import re

_FORWARD_KEYS = frozenset({"localforward", "remoteforward", "dynamicforward"})
_LOOPBACK = r"(?:127\.0\.0\.1|\[::1\])"
_PORT = r"[1-9][0-9]{0,4}"
# ``[bind:]port:host:port`` -- the one forward form a self-contained client owns.
_OWNED_SPEC = re.compile(rf"(?:{_LOOPBACK}:)?({_PORT}):{_LOOPBACK}:({_PORT})")
_RESERVED_PORT = re.compile(r"[0-9]{1,5}")

# ssh keeps the first value it obtains for each option and command-line
# options precede every configuration file, Include and Match block, so these
# win when they come first on the command line.
MULTIPLEX_OFF_OPTIONS = (
    "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
)
_FAIL_LOUD = ("-o", "ExitOnForwardFailure=yes")
_KEEP_FORWARDS = ("-o", "ClearAllForwardings=no")
# Effective values the client must run with. Keys OpenSSH always prints must be
# present; the rest are absent on clients that predate them. A forwarding plan
# may relax the forward-failure and clearing values (see ``ForwardingPlan``).
_REQUIRED = {
    "controlmaster": frozenset({"false", "no"}),
    "exitonforwardfailure": frozenset({"yes"}),
    "clearallforwardings": frozenset({"no"}),
}
_ANY = frozenset({"yes", "no"})
_IF_PRESENT = {
    "controlpath": frozenset({"none"}),
    "tunnel": frozenset({"false", "no"}),
    "sessiontype": frozenset({"default"}),
    "stdinnull": frozenset({"no"}),
    "forkafterauthentication": frozenset({"no"}),
}


def owned_forward_port(forward: str) -> int | None:
    """The far-side TCP port a forward a self-contained client may own binds.

    ``forward`` is ``"-R <spec>"``, for example ``"-R 20417:127.0.0.1:9857"``,
    with ``spec`` in the form ``[bind:]port:host:port``: ``bind`` (optional)
    and ``host`` are ``127.0.0.1`` or ``[::1]`` and both ports are decimal
    1..65535 without leading zeros. ``None`` for anything else.
    """
    words = forward.split()
    if len(words) != 2 or words[0] != "-R":
        return None
    match = _OWNED_SPEC.fullmatch(words[1])
    if match is None or max(int(match[1]), int(match[2])) > 65535:
        return None
    return int(match[1])


def reserved_remote_ports(forwards: Iterable[str]) -> set[int]:
    """Far-side TCP ports the connection's configured forwards may bind.

    Read conservatively for every ``-R`` form OpenSSH accepts: a decimal port
    among the first two colon fields of the spec, after a leading bracketed
    bind address, counts as reserved. Over-reading only refuses a request;
    local (``-L``/``-D``) and far-side socket listeners never contend with a
    far-side TCP port.
    """
    reserved: set[int] = set()
    for forward in forwards:
        text = forward.strip()
        if not text.startswith("-R"):
            continue
        spec = text[2:].strip()
        if spec.startswith("["):
            spec = spec.partition("]")[2]
        for field in spec.split(":")[:2]:
            if _RESERVED_PORT.fullmatch(field) and 0 < int(field) <= 65535:
                reserved.add(int(field))
    return reserved


def owned_forward_args(
    host: str,
    connection_forwards: Iterable[str],
    requested: Sequence[str],
) -> list[str]:
    """Argv for ``requested`` forwards that a self-contained client owns alone.

    Raises ``ValueError`` for a forward outside the one supported form (see
    :func:`owned_forward_port`), or when its far-side port is reserved by the
    connection's configured forwards or repeats an earlier request.
    """
    held = reserved_remote_ports(connection_forwards)
    args: list[str] = []
    for fwd in requested:
        port = owned_forward_port(fwd)
        if port is None:
            raise ValueError(
                "Unsupported SSH forward specification; a self-contained client "
                "owns only loopback TCP remote forwards with explicit ports"
            )
        if port in held:
            raise ValueError(
                f"An SSH -R forward reuses a far-side port reserved by the "
                f"connection to {host} or an earlier request; a self-contained "
                "client needs its own"
            )
        held.add(port)
        args.extend(fwd.split())
    return args


@dataclass(frozen=True)
class ForwardingPlan:
    """How a self-contained client treats forwards; see :func:`plan_forwarding`.

    ``options`` go on the client's command line ahead of every profile option.
    ``profile_forwards`` marks forwards the configuration declares beside the
    requested ones: they stay best-effort and unowned, so forward failures do
    not end the client. ``clears`` marks a configuration that clears all
    forwarding, kept as configured for a client that requests none.
    ``forwards`` is the multiset of forward settings (key and value) the plan
    was made from; the final configuration must resolve exactly these again.
    """

    options: tuple[str, ...]
    profile_forwards: bool = False
    clears: bool = False
    forwards: tuple[tuple[str, str], ...] | None = None


# Requested forwards only: the client owns them all and ends if one fails.
STRICT = ForwardingPlan(_FAIL_LOUD + _KEEP_FORWARDS)


def _forward_settings(effective: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """Every forward setting in ``ssh -G`` output, as a sorted multiset."""
    return tuple(sorted(
        (key, " ".join(value.split()))
        for key, value in effective if key in _FORWARD_KEYS
    ))


def _remote_tcp_port(host: str, value: str) -> int | None:
    """The far-side TCP port an effective ``remoteforward`` binds, if any.

    ``ssh -G`` prints its listener as ``port``, ``[bind]:port`` or a socket
    path; ``None`` for a socket path.
    """
    words = value.split()
    listen = words[0] if words else ""
    if "/" in listen:
        return None
    port = listen.rpartition(":")[2]
    if not _RESERVED_PORT.fullmatch(port) or int(port) > 65535:
        raise ValueError(f"Unrecognised effective SSH remoteforward for {host}")
    return int(port)


@dataclass(frozen=True)
class _Effective:
    values: dict[str, str]
    # Far-side TCP ports bound by effective remote forwards.
    remote_ports: Counter[int]
    # Every other effective forward: local, dynamic or to a far-side socket.
    other_forwards: int


def _read(host: str, effective: Iterable[tuple[str, str]]) -> _Effective:
    """``ssh -G`` output as folded values and bound forwards."""
    values: dict[str, str] = {}
    remote_ports: Counter[int] = Counter()
    other = 0
    for key, value in effective:
        if key not in _FORWARD_KEYS:
            values.setdefault(key, value.strip().casefold())
            continue
        port = _remote_tcp_port(host, value) if key == "remoteforward" else None
        if port is None:
            other += 1
        else:
            remote_ports[port] += 1
    return _Effective(values, remote_ports, other)


def _wanted(requested: Sequence[str]) -> Counter[int]:
    wanted: Counter[int] = Counter()
    for fwd in requested:
        port = owned_forward_port(fwd)
        if port is None:
            raise ValueError("Unsupported SSH forward specification")
        wanted[port] += 1
    return wanted


def _declared(host: str, read: _Effective, wanted: Counter[int]) -> bool:
    """Whether the configuration declares forwards beside ``wanted``.

    Refuses a declared forward on a requested far-side port.
    """
    for port, count in read.remote_ports.items():
        if port in wanted and count > wanted[port]:
            raise ValueError(
                f"A forward the SSH configuration for {host} declares contends for "
                "a requested -R port; a self-contained client must own every "
                "listener it relies on"
            )
    return bool(read.other_forwards or read.remote_ports - wanted)


def plan_forwarding(
    host: str, effective: Iterable[tuple[str, str]], requested: Sequence[str],
) -> ForwardingPlan:
    """Choose how the client treats forwards from its configuration.

    ``effective`` is ``ssh -G`` output for the client's command line *without*
    forwarding overrides, so forwards the profile, an ``Include`` or a
    ``Match`` declares are visible beside the ``requested`` ones:

    - None declared: the client owns exactly the requested forwards, keeps them
      (``ClearAllForwardings=no``) and ends when one cannot be established
      (``ExitOnForwardFailure=yes``).
    - Declared, none requested: the declared forwards run exactly as
      configured, best-effort and unowned, as with a plain ``ssh <alias>``;
      the client does not end when one fails.
    - Declared and requested, with no declared remote forward on a requested
      far-side TCP port (declared local, dynamic and far-side socket forwards
      never contend): both are kept, and ``ExitOnForwardFailure`` is left to
      the configuration, so a requested forward that fails to bind surfaces
      later (for example as a failed credential request), not at launch.
      Requested forwards remain owned and reserved. A declared forward on a
      requested port is refused.
    - ``ClearAllForwardings=yes``: kept as configured when nothing is
      requested; refused otherwise, because the client could not keep the
      forwards it needs.

    Raises ``ValueError`` without echoing configuration values.
    """
    effective = tuple(effective)
    read = _read(host, effective)
    forwards = _forward_settings(effective)
    wanted = _wanted(requested)
    if read.values.get("clearallforwardings") == "yes":
        if wanted:
            raise ValueError(
                f"The SSH configuration for {host} clears all forwarding; a "
                "self-contained client cannot keep the forwards it needs"
            )
        return ForwardingPlan(_FAIL_LOUD, clears=True, forwards=forwards)
    if not _declared(host, read, wanted):
        return replace(STRICT, forwards=forwards)
    return ForwardingPlan(_KEEP_FORWARDS, profile_forwards=True, forwards=forwards)


def check_effective_launch(
    host: str,
    effective: Iterable[tuple[str, str]],
    requested: Sequence[str],
    *,
    plan: ForwardingPlan = STRICT,
) -> None:
    """Refuse an effective configuration that is not a self-contained client.

    ``effective`` is ``ssh -G`` output for the client's final command line.
    The client must not multiplex, must stay a foreground stdio session and
    must bind every ``requested`` far-side port. Under ``plan`` (from
    :func:`plan_forwarding`) it must also keep its forwards and exit when one
    fails, and bind no other forward -- unless the plan keeps the
    configuration's own forwards, which must then still be present and must
    not contend for a requested port, or keeps the configuration's clearing
    of all forwarding. A plan made from a resolution must see exactly the same
    forward settings again. Raises ``ValueError`` without echoing
    configuration values.
    """
    effective = tuple(effective)
    read = _read(host, effective)
    required = dict(_REQUIRED)
    if plan.profile_forwards:
        required["exitonforwardfailure"] = _ANY
    if plan.clears:
        required["clearallforwardings"] = frozenset({"yes"})
    for key, allowed in required.items():
        if key not in read.values:
            raise ValueError(
                f"The effective SSH configuration for {host} leaves {key} unset; "
                f"a self-contained client needs {' or '.join(sorted(allowed))}"
            )
    for key, allowed in (*required.items(), *_IF_PRESENT.items()):
        if key in read.values and read.values[key] not in allowed:
            raise ValueError(
                f"The effective SSH configuration for {host} sets {key} to a value "
                f"a self-contained client cannot use; it needs "
                f"{' or '.join(sorted(allowed))}"
            )
    wanted = _wanted(requested)
    missing = wanted - read.remote_ports
    if missing:
        # Requested ports are the caller's own values, never configuration.
        detail = ", ".join(f"-R {port}" for port in sorted(missing.elements()))
        raise ValueError(
            f"The effective SSH configuration for {host} does not bind every "
            f"requested forward (missing {detail}); a self-contained client must "
            "own every listener it relies on"
        )
    declared = _declared(host, read, wanted)
    if declared != plan.profile_forwards:
        raise ValueError(
            f"The effective SSH configuration for {host} "
            + ("binds forwards that were not requested"
               if declared else "resolved its own forwards inconsistently")
            + "; a self-contained client cannot rely on it"
        )
    if plan.forwards is not None and _forward_settings(effective) != plan.forwards:
        raise ValueError(
            f"The effective SSH configuration for {host} resolved its forwards "
            "inconsistently; a self-contained client cannot rely on it"
        )
