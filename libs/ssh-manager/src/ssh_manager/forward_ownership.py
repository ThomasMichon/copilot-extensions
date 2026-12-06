"""Forward ownership for an SSH client that runs beside a ControlMaster.

A self-contained client (see ``ConnectionManager.direct_stdio_command``) must
own every listener it relies on. Listeners named by the connection's configured
forwards are reserved for ssh invocations the manager spawns (its ControlMaster,
or each command in direct mode); a client sharing one would either fail to bind
it or ride a listener that disappears with the manager's connection. Profiles,
``Include`` and ``Match`` blocks can add forwards, multiplexing or proxy routes
that no partial reading of the configuration reveals, so the client's final
command line is checked against the effective configuration OpenSSH itself
resolves for it (``ssh -G``); see :mod:`ssh_manager.self_contained_launch`.

Forwards the configuration itself declares keep their usual best-effort
semantics, as with a plain ``ssh <alias>``: the client neither owns nor
guarantees them (see :func:`plan_forwarding`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

_FORWARD_FLAGS = frozenset({"-L", "-R", "-D"})
# -L and -D both bind a listener on this side; -R binds one on the far side.
_NAMESPACES = {"-L": "local", "-D": "local", "-R": "remote"}
_LABELS = {"local": "-L/-D", "remote": "-R"}
_EFFECTIVE_NAMESPACES = {
    "localforward": "local", "dynamicforward": "local", "remoteforward": "remote",
}

# ssh keeps the first value it obtains for each option and command-line
# options precede every configuration file, Include and Match block, so these
# win when they come first on the command line.
MULTIPLEX_OFF_OPTIONS = ("-o", "ControlMaster=no", "-o", "ControlPath=none")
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


def _fields(spec: str) -> list[tuple[str, bool]] | None:
    """Split ``spec`` on colons without losing empty fields.

    Each field is ``(text, bracketed)``; a bracketed field (``[::1]``) keeps its
    colons and must end the spec or precede a colon. ``None`` for a malformed
    spec, including backslash escapes, which OpenSSH would unescape.
    """
    if "\\" in spec:
        return None
    fields: list[tuple[str, bool]] = []
    index = 0
    while True:
        if spec.startswith("[", index):
            close = spec.find("]", index)
            if close < 0:
                return None
            field, bracketed, index = spec[index + 1:close], True, close + 1
            if index < len(spec) and spec[index] != ":":
                return None
        else:
            colon = spec.find(":", index)
            end = len(spec) if colon < 0 else colon
            field, bracketed, index = spec[index:end], False, end
            if "[" in field or "]" in field:
                return None
        fields.append((field, bracketed))
        if index >= len(spec):
            return fields
        index += 1


def _is_path(field: tuple[str, bool]) -> bool:
    # OpenSSH reads any unbracketed field containing a slash as a socket path.
    return not field[1] and "/" in field[0]


def _port(field: tuple[str, bool]) -> str | None:
    text = field[0]
    if field[1] or not text.isascii() or not text.isdigit() or int(text) > 65535:
        return None
    return str(int(text))


def _listen(field: tuple[str, bool]) -> str | None:
    if _is_path(field):
        return field[0]
    return _port(field)


def forward_listener(forward: str) -> tuple[str, str] | None:
    """The ownership key -- ``(namespace, port or socket)`` -- a forward binds.

    ``forward`` is ``"<flag> <spec>"``, for example ``"-R 9857:127.0.0.1:9857"``.
    ``-L`` and ``-D`` share the ``"local"`` listener namespace and ``-R`` uses
    ``"remote"``. The bind address is ignored, so every spelling of an address
    (default, empty, ``localhost``, ``*``, ``0.0.0.0``, ``[::1]``) contends for
    the same port. Every field is checked: ``None`` for any spec with an empty
    or malformed required field.
    """
    flag, _, spec = forward.strip().partition(" ")
    spec = spec.strip()
    if flag not in _FORWARD_FLAGS or not spec or " " in spec:
        return None
    fields = _fields(spec)
    if fields is None:
        return None
    dynamic = flag == "-D" or (
        flag == "-R" and len(fields) <= 2 and not _is_path(fields[-1])
    )
    if dynamic:
        # A dynamic (SOCKS) forward: ``[bind_address:]port``.
        if len(fields) > 2:
            return None
        listen_fields = len(fields)
    else:
        connect = 1 if _is_path(fields[-1]) else 2
        listen_fields = len(fields) - connect
        if listen_fields not in (1, 2):
            return None
        if connect == 2 and (not fields[-2][0] or _port(fields[-1]) is None):
            return None
    listen_field = fields[listen_fields - 1]
    if listen_fields == 2 and _is_path(listen_field):
        return None
    if listen_fields == 2 and _is_path(fields[0]):
        return None
    listen = _listen(listen_field)
    if listen is None:
        return None
    return _NAMESPACES[flag], listen


def owned_forward_args(
    host: str,
    connection_forwards: Iterable[str],
    requested: Sequence[str],
) -> list[str]:
    """Argv for ``requested`` forwards that a self-contained client owns alone.

    Raises ``ValueError`` when a requested listener is reserved by the
    connection's configured forwards or repeats an earlier request (``-L`` and
    ``-D`` share one local listener namespace), or when a forward cannot be
    parsed. Port 0 asks for a freshly allocated listener, so it never contends.
    """
    held = {
        listener for listener in map(forward_listener, connection_forwards)
        if listener is not None and listener[1] != "0"
    }
    args: list[str] = []
    for fwd in requested:
        listener = forward_listener(fwd)
        if listener is None:
            raise ValueError("Unsupported SSH forward specification")
        if listener[1] != "0":
            if listener in held:
                raise ValueError(
                    f"An SSH {_LABELS[listener[0]]} forward reuses a listener reserved "
                    f"by the connection to {host} or an earlier request; a "
                    "self-contained client needs its own"
                )
            held.add(listener)
        args.extend(fwd.split(None, 1))
    return args


def _effective_listen(value: str) -> str | None:
    words = value.split()
    if not words:
        return None
    fields = _fields(words[0])
    if fields is None or len(fields) > 2:
        return None
    if len(fields) == 2 and _is_path(fields[1]):
        return None
    return _listen(fields[-1])


def _check_route(
    host: str, raw: Mapping[str, str], proxy: str | None, *, rewritten: bool,
) -> None:
    jump = raw.get("proxyjump")
    command = raw.get("proxycommand")
    if jump is not None and jump.casefold() != "none":
        raise ValueError(
            f"The effective SSH configuration for {host} keeps a ProxyJump route "
            "that was not forced independent of the manager"
        )
    if proxy is None:
        unexpected = command is not None and command.casefold() != "none"
    else:
        unexpected = command != proxy or (
            rewritten and raw.get("proxyusefdpass", "no").casefold() != "no"
        )
    if unexpected:
        raise ValueError(
            f"The effective SSH configuration for {host} does not use the "
            "independent proxy route prepared for it"
        )


@dataclass(frozen=True)
class ForwardingPlan:
    """How a self-contained client treats forwards; see :func:`plan_forwarding`.

    ``options`` go on the client's command line ahead of every profile option.
    ``profile_forwards`` marks forwards the configuration declares beside the
    requested ones: they stay best-effort and unowned, so forward failures do
    not end the client. ``clears`` marks a configuration that clears all
    forwarding, kept as configured for a client that requests none.
    """

    options: tuple[str, ...]
    profile_forwards: bool = False
    clears: bool = False


# Requested forwards only: the client owns them all and ends if one fails.
STRICT = ForwardingPlan(_FAIL_LOUD + _KEEP_FORWARDS)


def _read(
    host: str, effective: Iterable[tuple[str, str]],
) -> tuple[dict[str, str], dict[str, str], Counter[tuple[str, str]]]:
    """``ssh -G`` output as folded values, raw values and bound listeners."""
    values: dict[str, str] = {}
    raw: dict[str, str] = {}
    listeners: Counter[tuple[str, str]] = Counter()
    dynamic: Counter[str] = Counter()
    to_socket: Counter[str] = Counter()
    for key, value in effective:
        namespace = _EFFECTIVE_NAMESPACES.get(key)
        if namespace is None:
            raw.setdefault(key, value.strip())
            values.setdefault(key, value.strip().casefold())
            continue
        listen = _effective_listen(value)
        if listen is None:
            raise ValueError(f"Unrecognised effective SSH {key} for {host}")
        listeners[(namespace, listen)] += 1
        words = value.split()
        if key == "dynamicforward":
            dynamic[listen] += 1
        elif key == "localforward" and len(words) > 1 and "/" in words[1]:
            to_socket[listen] += 1
    # ``ssh -G`` also prints each local forward to a socket path as a dynamic
    # forward on the same listener; discount only those echoes.
    for listen, count in to_socket.items():
        listeners[("local", listen)] -= min(count, dynamic[listen])
    return values, raw, +listeners


def _wanted(requested: Sequence[str]) -> Counter[tuple[str, str]]:
    wanted: Counter[tuple[str, str]] = Counter()
    for fwd in requested:
        listener = forward_listener(fwd)
        if listener is None:
            raise ValueError("Unsupported SSH forward specification")
        wanted[listener] += 1
    return wanted


def _refuse_contention(
    host: str, declared: Counter[tuple[str, str]], wanted: Counter[tuple[str, str]],
) -> None:
    """Refuse a declared forward on a requested listener (port 0 never contends)."""
    for namespace, listen in declared:
        if listen != "0" and (namespace, listen) in wanted:
            raise ValueError(
                f"A forward the SSH configuration for {host} declares contends for "
                f"a requested {_LABELS[namespace]} listener; a self-contained client "
                "must own every listener it relies on"
            )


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
    - Declared and requested on distinct listeners (``-L``/``-D`` share the
      local namespace, ``-R`` uses the remote one, port 0 never contends):
      both are kept, and ``ExitOnForwardFailure`` is left to the configuration,
      so a requested forward that fails to bind surfaces later (for example as
      a failed credential request), not at launch. Requested forwards remain
      owned and reserved. A declared forward on a requested listener is
      refused.
    - ``ClearAllForwardings=yes``: kept as configured when nothing is
      requested; refused otherwise, because the client could not keep the
      forwards it needs.

    Raises ``ValueError`` without echoing configuration values.
    """
    values, _, listeners = _read(host, effective)
    wanted = _wanted(requested)
    if values.get("clearallforwardings") == "yes":
        if wanted:
            raise ValueError(
                f"The SSH configuration for {host} clears all forwarding; a "
                "self-contained client cannot keep the forwards it needs"
            )
        return ForwardingPlan(_FAIL_LOUD, clears=True)
    declared = listeners - wanted
    if not declared:
        return STRICT
    _refuse_contention(host, declared, wanted)
    return ForwardingPlan(_KEEP_FORWARDS, profile_forwards=True)


def check_effective_launch(
    host: str,
    effective: Iterable[tuple[str, str]],
    requested: Sequence[str],
    *,
    proxy: str | None = None,
    proxy_rewritten: bool = True,
    plan: ForwardingPlan = STRICT,
) -> None:
    """Refuse an effective configuration that is not a self-contained client.

    ``effective`` is ``ssh -G`` output for the client's final command line.
    The client must not multiplex, must stay a foreground stdio session, must
    bind every ``requested`` listener and must reach the far side directly or
    through exactly ``proxy``: the independent route prepared for it, or --
    when ``proxy_rewritten`` is false -- a non-``ssh`` ProxyCommand kept
    verbatim. Under ``plan`` (from :func:`plan_forwarding`) it must also keep
    its forwards and exit when one fails, and bind no other listener -- unless
    the plan keeps the configuration's own forwards, which must then still be
    present and must not contend for a requested listener, or keeps the
    configuration's clearing of all forwarding. Raises ``ValueError`` without
    echoing configuration values.
    """
    values, raw, listeners = _read(host, effective)
    required = dict(_REQUIRED)
    if plan.profile_forwards:
        required["exitonforwardfailure"] = _ANY
    if plan.clears:
        required["clearallforwardings"] = frozenset({"yes"})
    for key, allowed in required.items():
        if key not in values:
            raise ValueError(
                f"The effective SSH configuration for {host} leaves {key} unset; "
                f"a self-contained client needs {' or '.join(sorted(allowed))}"
            )
    for key, allowed in (*required.items(), *_IF_PRESENT.items()):
        if key in values and values[key] not in allowed:
            raise ValueError(
                f"The effective SSH configuration for {host} sets {key} to a value "
                f"a self-contained client cannot use; it needs "
                f"{' or '.join(sorted(allowed))}"
            )
    _check_route(host, raw, proxy, rewritten=proxy_rewritten)
    wanted = _wanted(requested)
    extra, missing = listeners - wanted, wanted - listeners
    if plan.profile_forwards and not missing:
        if not extra:
            # The forwards that relaxed the plan are gone on a second resolution.
            raise ValueError(
                f"The effective SSH configuration for {host} resolved its own "
                "forwards inconsistently; a self-contained client cannot rely on it"
            )
        _refuse_contention(host, extra, wanted)
        return
    if extra or missing:
        detail = "; ".join(
            f"{label} {_LABELS[namespace]} "
            f"{'socket' if '/' in listen else listen}"
            for label, found in (("unrequested", extra), ("missing", missing))
            for namespace, listen in sorted(found.elements())
        )
        raise ValueError(
            f"The effective SSH configuration for {host} does not bind exactly "
            f"the requested forwards ({detail}); a self-contained client must "
            "own every listener it binds"
        )
