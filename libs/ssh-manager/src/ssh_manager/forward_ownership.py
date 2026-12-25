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
connection. Those ports are read as OpenSSH reads them (leading zeros and TCP
service names included); a configured forward whose listener cannot be read
blocks every requested forward rather than being skipped. Profiles, ``Include`` and ``Match`` blocks can add forwards or
multiplexing that no partial reading of the configuration reveals, so the
client's final command line is checked against the effective configuration
OpenSSH itself resolves for it (``ssh -G``); see
:mod:`ssh_manager.self_contained_launch`.

Forwards the configuration itself declares keep their usual best-effort
semantics, as with a plain ``ssh <alias>``: the client neither owns nor
guarantees them (see :func:`plan_forwarding`). They are read from a resolution
without the requested forwards, because ``ssh -G`` folds a declared forward
identical to a requested one into a single entry; a declared remote forward on
a requested far-side port, whatever its bind address or spelling, is refused.
"""

from __future__ import annotations

from collections import Counter
import contextlib
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
import re
import socket

_FORWARD_KEYS = frozenset({"localforward", "remoteforward", "dynamicforward"})
_LOOPBACK = r"(?:127\.0\.0\.1|\[::1\])"
_PORT = r"[1-9][0-9]{0,4}"
# ``[bind:]port:host:port`` -- the one forward form a self-contained client owns.
_OWNED_SPEC = re.compile(rf"(?:{_LOOPBACK}:)?({_PORT}):{_LOOPBACK}:({_PORT})")
_RESERVED_PORT = re.compile(r"[0-9]{1,5}")
# ``strtoll`` base-10 syntax, as OpenSSH's ``a2port`` accepts a decimal port.
_DECIMAL = re.compile(r"[ \t\n\v\f\r]*[+-]?[0-9]+")

# ssh keeps the first value it obtains for each option and command-line
# options precede every configuration file, Include and Match block, so these
# win when they come first on the command line.
MULTIPLEX_OFF_OPTIONS = (
    "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no",
)
_FAIL_LOUD = ("-o", "ExitOnForwardFailure=yes")
_KEEP_FORWARDS = ("-o", "ClearAllForwardings=no")
# ``LogLevel QUIET`` (printed as ``SILENT``) drops even the fatal message that
# names a forward the client could not establish, so a client that ends on a
# failed forward runs at least at ``FATAL``; see :mod:`ssh_manager.forward_failure`.
_AUDIBLE = ("-o", "LogLevel=FATAL")
_SILENT = frozenset({"quiet", "silent"})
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


def _a2port(text: str) -> int:
    """A port field read as OpenSSH's ``a2port`` reads it; -1 when invalid.

    A decimal number (``strtoll`` syntax: leading blanks, a sign and leading
    zeros allowed) in 0..65535, else a TCP service name.
    """
    if _DECIMAL.fullmatch(text):
        with contextlib.suppress(ValueError):
            value = int(text)
            if 0 <= value <= 65535:
                return value
    try:
        return socket.getservbyname(text, "tcp")
    except (OSError, ValueError):
        return -1


def _forward_fields(spec: str) -> list[tuple[str, bool]] | None:
    """``spec`` split into fields as OpenSSH's ``parse_fwd_field`` splits it.

    Each field is ``(text, is_path)``. ``None`` when OpenSSH would reject the
    split: an unmatched or misplaced ``[...]`` field, a trailing backslash, or
    more than four fields.
    """
    fields: list[tuple[str, bool]] = []
    pos = 0
    while pos < len(spec):
        if len(fields) == 4:
            return None
        if spec[pos] == "[":
            end = spec.find("]", pos + 1)
            if end < 0 or spec[end + 1:end + 2] not in ("", ":"):
                return None
            text = spec[pos + 1:end]
            fields.append((text, "/" in text))
            pos = end + 2
            continue
        chars: list[str] = []
        is_path = False
        while pos < len(spec) and spec[pos] != ":":
            char = spec[pos]
            if char == "\\":
                pos += 1
                if pos == len(spec):
                    return None
                char = spec[pos]
            elif char == "/":
                is_path = True
            chars.append(char)
            pos += 1
        fields.append(("".join(chars), is_path))
        pos += 1
    return fields


class _UnreadableListener(ValueError):
    """An ``-R`` specification whose far-side listener cannot be read."""


def _remote_listener(spec: str) -> int | None:
    """The far-side TCP port an ``-R`` spec binds, as OpenSSH reads it.

    ``None`` for a far-side socket path and 0 for a port OpenSSH allocates.
    Raises :class:`_UnreadableListener` when the listener cannot be read.
    """
    fields = None if "${" in spec else _forward_fields(spec)
    if not fields:
        raise _UnreadableListener
    paths = [is_path for _, is_path in fields]
    if len(fields) == 1:
        listen = None if paths[0] else 0
    elif len(fields) == 2:
        listen = None if all(paths) else 0 if paths[1] else 1
    elif len(fields) == 3:
        listen = None if paths[0] else 1 if paths[2] else 0
    else:
        listen = 1
    if listen is None:
        return None
    port = _a2port(fields[listen][0])
    if port < 0:
        raise _UnreadableListener
    return port


def _reserved(forwards: Iterable[str]) -> tuple[set[int], bool]:
    """Far-side TCP ports ``forwards`` bind, and whether any could not be read."""
    reserved: set[int] = set()
    unread = False
    for forward in forwards:
        text = forward.lstrip()
        flag, spec = text[:2], text[2:].strip()
        if flag not in ("-R", "-L", "-D") or any(char.isspace() for char in spec):
            # Direct mode splits an entry at its first blank, so a blank inside
            # the specification could start another option.
            unread = True
        elif flag == "-R":
            try:
                port = _remote_listener(spec)
            except _UnreadableListener:
                unread = True
            else:
                if port:
                    reserved.add(port)
    return reserved, unread


def reserved_remote_ports(forwards: Iterable[str]) -> set[int]:
    """Far-side TCP ports the connection's configured forwards bind.

    Each ``-R`` specification is read as OpenSSH reads it: its listener
    field is chosen by field count and socket paths, and a port is decimal
    (leading zeros allowed) or a TCP service name, so ``-R 000009857:...`` and
    ``-R ssh:...`` reserve 9857 and 22. Port 0 (allocated by the server) and
    far-side socket listeners reserve nothing; local (``-L``/``-D``)
    listeners never contend with a far-side TCP port. An entry whose listener
    cannot be read is left out here; :func:`owned_forward_args` refuses any
    request beside one.
    """
    return _reserved(forwards)[0]


def owned_forward_args(
    host: str,
    connection_forwards: Iterable[str],
    requested: Sequence[str],
) -> list[str]:
    """Argv for ``requested`` forwards that a self-contained client owns alone.

    Raises ``ValueError`` for a forward outside the one supported form (see
    :func:`owned_forward_port`), when its far-side port is reserved by the
    connection's configured forwards (see :func:`reserved_remote_ports`) or
    repeats an earlier request, or when any forward is requested beside a
    configured forward whose listener cannot be read (an unknown service
    name, an out-of-range port, a ``${VAR}`` expansion or an unrecognised
    entry), which could hold any port.
    """
    held, unread = _reserved(connection_forwards)
    if unread and requested:
        raise ValueError(
            f"A forward configured for the connection to {host} cannot be read, "
            "so the far-side ports it reserves are unknown; a self-contained "
            "client cannot request forwards beside it"
        )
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
    ``forwards`` is the multiset of forward settings (key and value) the
    configuration declares on its own, resolved without the requested
    forwards; the final configuration must resolve exactly these plus the
    requested ones. Declared forwards stay best-effort and unowned, so forward
    failures do not end the client. ``clears`` marks a configuration that
    clears all forwarding, kept as configured for a client that requests none.
    """

    options: tuple[str, ...]
    forwards: tuple[tuple[str, str], ...] = ()
    clears: bool = False

    @property
    def profile_forwards(self) -> bool:
        """Whether the configuration declares forwards of its own."""
        return bool(self.forwards)


# No declared forwards: the client owns them all and ends if one fails (and
# logs at ``FATAL`` or above when a quiet configuration would hide why).
STRICT = ForwardingPlan(_FAIL_LOUD + _KEEP_FORWARDS)


def _folded(effective: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str]]:
    """``ssh -G`` lines with option names folded, as OpenSSH compares them."""
    return ((str(key).strip().casefold(), value) for key, value in effective)


def _forward_settings(effective: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """Every forward setting in ``ssh -G`` output, as a sorted multiset."""
    return tuple(sorted(
        (key, " ".join(value.split()))
        for key, value in _folded(effective) if key in _FORWARD_KEYS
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


def _read(host: str, effective: Iterable[tuple[str, str]]) -> _Effective:
    """``ssh -G`` output as folded values and far-side TCP ports bound."""
    values: dict[str, str] = {}
    remote_ports: Counter[int] = Counter()
    for key, value in _folded(effective):
        if key not in _FORWARD_KEYS:
            values.setdefault(key, value.strip().casefold())
            continue
        port = _remote_tcp_port(host, value) if key == "remoteforward" else None
        if port is not None:
            remote_ports[port] += 1
    return _Effective(values, remote_ports)


def _wanted(requested: Sequence[str]) -> Counter[int]:
    wanted: Counter[int] = Counter()
    for fwd in requested:
        port = owned_forward_port(fwd)
        if port is None:
            raise ValueError("Unsupported SSH forward specification")
        wanted[port] += 1
    return wanted


def _refuse_overlap(host: str, declared: Counter[int], wanted: Counter[int]) -> None:
    """Refuse a declared remote forward on a requested far-side TCP port.

    Ports are compared as ``ssh -G`` prints them (numeric, whatever the
    configuration's spelling) and regardless of bind address: ``sshd`` binds
    each forward separately, so a declared forward on a requested port either
    takes the listener or fails beside it.
    """
    if any(port in wanted for port in declared):
        raise ValueError(
            f"A forward the SSH configuration for {host} declares contends for "
            "a requested -R port; a self-contained client must own every "
            "listener it relies on"
        )


def plan_forwarding(
    host: str, declared: Iterable[tuple[str, str]], requested: Sequence[str],
) -> ForwardingPlan:
    """Choose how the client treats forwards from its configuration.

    ``declared`` is ``ssh -G`` output for the client's command line without
    the ``requested`` forwards and without forwarding overrides, so it shows
    exactly the forwards the profile, an ``Include`` or a ``Match`` declares.
    (A resolution that already carried the requested forwards could not tell
    them apart: ``ssh -G`` folds a declared forward identical to a requested
    one into a single entry.)

    - None declared: the client owns exactly the requested forwards, keeps them
      (``ClearAllForwardings=no``) and ends when one cannot be established
      (``ExitOnForwardFailure=yes``). When forwards are requested and the
      configuration silences every log message, it also logs at ``FATAL`` so
      the refusal that ends it stays readable on stderr.
    - Declared, none requested: the declared forwards run exactly as
      configured, best-effort and unowned, as with a plain ``ssh <alias>``;
      the client does not end when one fails.
    - Declared and requested, with no declared remote forward on a requested
      far-side TCP port (declared local, dynamic and far-side socket forwards
      never contend): both are kept, and ``ExitOnForwardFailure`` is left to
      the configuration, so a requested forward that fails to bind surfaces
      later (for example as a failed credential request), not at launch.
      Requested forwards remain owned and reserved.
    - A declared remote forward on a requested far-side TCP port, identical to
      the request or not, is refused whichever plan would apply.
    - ``ClearAllForwardings=yes``: kept as configured when nothing is
      requested; refused otherwise, because the client could not keep the
      forwards it needs.

    Raises ``ValueError`` without echoing configuration values.
    """
    declared = tuple(declared)
    read = _read(host, declared)
    wanted = _wanted(requested)
    if read.values.get("clearallforwardings") == "yes":
        if wanted:
            raise ValueError(
                f"The SSH configuration for {host} clears all forwarding; a "
                "self-contained client cannot keep the forwards it needs"
            )
        return ForwardingPlan(_FAIL_LOUD, forwards=_forward_settings(declared), clears=True)
    _refuse_overlap(host, read.remote_ports, wanted)
    forwards = _forward_settings(declared)
    if forwards:
        return ForwardingPlan(_KEEP_FORWARDS, forwards=forwards)
    if wanted and read.values.get("loglevel") in _SILENT:
        return ForwardingPlan(STRICT.options + _AUDIBLE)
    return STRICT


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
    :func:`plan_forwarding`) its forward settings must be exactly the plan's
    declared forwards plus one remote forward per requested port: no declared
    forward may be lost or sit on a requested port, and nothing else may be
    bound. Without declared forwards it must also keep its forwards and exit
    when one fails, unless the plan keeps the configuration's clearing of all
    forwarding, and must not silence the message naming a requested forward
    that failed (``-q`` overrides any ``LogLevel``). Raises ``ValueError``
    without echoing configuration values.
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
    if wanted and not plan.profile_forwards and read.values.get("loglevel") in _SILENT:
        raise ValueError(
            f"The effective SSH configuration for {host} sets loglevel to a value "
            "that silences every message; a self-contained client that ends on "
            "a failed forward must report which one"
        )
    _refuse_overlap(host, _read(host, plan.forwards).remote_ports, wanted)
    missing = wanted - read.remote_ports
    if missing:
        # Requested ports are the caller's own values, never configuration.
        detail = ", ".join(f"-R {port}" for port in sorted(missing.elements()))
        raise ValueError(
            f"The effective SSH configuration for {host} does not bind every "
            f"requested forward (missing {detail}); a self-contained client must "
            "own every listener it relies on"
        )
    final = Counter(_forward_settings(effective))
    declared = Counter(_forward_settings(plan.forwards))
    if declared - final:
        raise ValueError(
            f"The effective SSH configuration for {host} resolved its forwards "
            "inconsistently; a self-contained client cannot rely on it"
        )
    bound: Counter[int] = Counter()
    for key, value in (final - declared).elements():
        port = _remote_tcp_port(host, value) if key == "remoteforward" else None
        if port is None or port not in wanted:
            raise ValueError(
                f"The effective SSH configuration for {host} binds forwards that "
                "were not requested; a self-contained client cannot rely on it"
            )
        bound[port] += 1
    if bound != wanted:
        raise ValueError(
            f"A forward the effective SSH configuration for {host} binds contends "
            "for a requested -R port; a self-contained client must own every "
            "listener it relies on"
        )
