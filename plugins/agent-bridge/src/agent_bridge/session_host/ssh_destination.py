"""Destination pinning for far-side mesh SSH Session Hosts.

A mesh endpoint names an SSH alias, but the alias is resolved again on every
connection: if the profile is retargeted while a Host runs (a different
``HostName``, ``Port`` or ``User``, or a removed ``Host`` block), a restarted
bridge would inspect a different machine, find no authority there and could
release the original Host's record while that Host still runs.

So the launch records the destination OpenSSH resolved (``ssh -G``) and every
connection made for that Host pins it on the command line (``-o HostName``,
``-o Port``, ``-o User``, plus ``HostKeyAlias`` when the profile sets one), so
forwards and control commands keep reaching the original machine as the
original login user. A transport rebuilt from
an endpoint also re-resolves the profile and compares: any drift, a missing or
invalid record, or a resolution failure raises :class:`SshDestinationError`, an
inconclusive ``ConnectionError`` that keeps the record and target ownership.
Errors name the changed fields only, never their values, and never chain the
underlying exception (its message can carry the login user, host or raw
``ssh`` output).

Resolved and recorded values are validated exactly as received: nothing is
stripped or otherwise normalized first, so a value with stray whitespace is
malformed rather than silently repaired.

The recorded destination always carries the far side's machine id
(``/etc/machine-id``): a launch that cannot read one records nothing, and a
record without a well-formed one is malformed, so "same machine" never rests
on the SSH routing fields alone.

OpenSSH matches option names case-insensitively and keeps the *first* value it
obtains for each, so a forced option is only enforced when no earlier spelling
of it survives. :func:`forced_options` therefore removes every prior spelling
(``hostname``, ``HOSTNAME``, ...) before placing the forced value, and rejects
a key that is not a bare keyword (``"HostName=x"`` or ``"HostName x"`` would
smuggle a second value past that check). It removes only forced and decided
keywords: options OpenSSH accumulates (``IdentityFile``, ``CertificateFile``,
forwardings, ``SendEnv``) keep every spelling, in order.

Supported profile surface: the far-side transport only takes an SSH profile
name (:func:`profile_alias`), and every ``ssh`` command the bridge runs for a
far-side Session Host targets that bare alias, as in ``ssh borealis``: never
``user@alias``, and never a ``-l`` or ``-p`` override. The profile decides the
user, port and host; the ``-o`` pins above only hold later connections to what
it resolved at launch. Its profile source must return exactly the alias (plus
the ``ssh -G`` view); a source that also supplies a login user, port, config
file, ``HostName``, identity file, proxy command, ``-o`` options or a process
environment is refused, value-free, by :class:`PinnedProfileSource`, because
the exported config and endpoint could not carry them to the ``-L`` forward.
That forward resolves the same alias's profile itself, so nothing it needs is
lost.

Frozen route: OpenSSH evaluates its configuration again in every ``ssh``
process (a ``Match exec`` block can answer differently later), and a
``ProxyJump`` hop runs a separate client that reads the profile on its own. So
each route the bridge uses for a far-side Session Host (the control master
and its commands, the stop, the ``-L`` forward) is frozen first
(:func:`frozen_route`, ssh-manager's ``freeze_ssh_config``): the profile's
``ssh -G`` view is resolved once, checked and written to a private file, and
every process on that route runs ``-F <that file>``, so the vetted options are
the ones that run. For the control master and its commands that one
resolution is also the one the destination and its pins are read from
(:class:`PinnedProfileSource`); the pins and the no-forwarding options
(:data:`NO_FORWARDING_OPTIONS`, which also turn off agent and X11 forwarding
and local commands) are command-line ``-o`` options, which win over the file.
That ``-F`` is the only one: it is derived from the
profile's own resolution, never supplied by a caller. A route through a
``ProxyJump``, ``ProxyCommand`` or tunnel device, or a profile that adds a
forward, is refused before any connection, and ssh-manager refuses any final
command line on that route that adds a proxy, ``Match``, ``Include``, tunnel
device, backgrounding or second ``-F``. The file lives in ssh-manager's fixed
per-user store, whose every ancestor is checked; the frozen config records
that store, so later checks never re-read the home directory. A Windows
bridge is refused until that store is ACL-checked; a freeze that outlives its
deadline is a :class:`SshTransportTimeout`, inconclusive like any other.

Pinned values are passed back to OpenSSH as ``-o`` options, which it may
expand (``%`` tokens, and ``${VAR}`` references in newer releases), so a
resolved or recorded ``HostName``, ``User`` or ``HostKeyAlias`` containing
``%`` or ``$`` is malformed rather than re-expanded into another value.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Protocol

from ssh_manager import (
    SSHConfig,
    UnsupportedSSHPlatformError,
    UnsupportedSSHRouteError,
    freeze_ssh_config,
)
from ssh_manager.redaction import raise_detached

#: Resolved fields that identify where a connection lands.
DESTINATION_KEYS = ("hostname", "port", "user", "hostkeyalias")
REQUIRED_KEYS = ("hostname", "port", "user")
#: The far side's ``/etc/machine-id``, recorded next to the SSH destination.
MACHINE_ID_KEY = "machine_id"
#: Fields every recorded destination must carry.
RECORD_REQUIRED_KEYS = (*REQUIRED_KEYS, MACHINE_ID_KEY)
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")
_PIN_OPTIONS = (
    ("hostname", "HostName"), ("port", "Port"), ("user", "User"),
    ("hostkeyalias", "HostKeyAlias"),
)
_TOKEN = re.compile(r"[^\s\x00-\x1f\x7f]+")
#: An SSH profile name: what ``ssh <alias>`` takes, and nothing OpenSSH could
#: read as a user (``@``), port (``:``), option (leading ``-``), token (``%``),
#: path (``/``) or a second argument (whitespace).
_PROFILE_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: Characters OpenSSH may expand in a ``-o`` value (``%h``, ``${VAR}``).
_EXPANDED = ("%", "$")
_CASELESS_KEYS = frozenset({"hostname", "hostkeyalias"})
#: ``-o`` options a forward or relay tunnel also forces: no agent or X11
#: channel and no local command, whatever the profile says.
NO_CHANNEL_OPTIONS = {
    "ForwardAgent": "no",
    "ForwardX11": "no",
    "ForwardX11Trusted": "no",
    "PermitLocalCommand": "no",
}
#: ``-o`` options for a connection that must carry no forwarding at all.
#: OpenSSH applies ``ClearAllForwardings`` to command-line ``-L``/``-R`` too,
#: so it is never set on a config that feeds a forward or relay supervisor.
#: ``ClearAllForwardings`` leaves agent and X11 forwarding alone, so those are
#: forced off as well (:data:`NO_CHANNEL_OPTIONS`).
NO_FORWARDING_OPTIONS = {"ClearAllForwardings": "yes", **NO_CHANNEL_OPTIONS}
#: Options ssh-manager decides for each connection. It places its own
#: ``ControlPath``/``ControlMaster``/``ControlPersist`` *after* caller options,
#: so a caller's spelling would win; none may come from a profile or record.
CONTROL_OPTIONS = ("ControlMaster", "ControlPath", "ControlPersist", "BatchMode")
#: Case-folded keywords OpenSSH accumulates instead of keeping the first value
#: (ssh_config(5): each ``IdentityFile``/``CertificateFile``/forwarding/
#: ``SendEnv`` occurrence adds to a list). :func:`forced_options` keeps every
#: spelling of these unless one is itself forced or decided.
ADDITIVE_OPTIONS = frozenset({
    "identityfile", "certificatefile", "localforward", "remoteforward",
    "dynamicforward", "sendenv",
})
#: Keywords :func:`pinned_config` decides (or deliberately leaves unset).
PINNED_KEYWORDS = (
    *(option for _key, option in _PIN_OPTIONS), *NO_FORWARDING_OPTIONS, *CONTROL_OPTIONS,
)
_KEYWORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")


class SshDestinationError(ConnectionError):
    """The pinned SSH destination cannot be confirmed (inconclusive, never dead)."""


class SshTransportError(SshDestinationError):
    """A far-side SSH operation failed or timed out (inconclusive, never dead).

    Raised in place of every connection, command, timeout or OS failure at
    the transport boundary. The message names the operation only and the
    original exception is never chained (neither ``__cause__`` nor
    ``__context__``): ssh-manager errors carry the login user, host and raw
    ``ssh`` stderr.
    """


class SshTransportTimeout(SshTransportError):
    """A far-side SSH operation outlived its deadline (inconclusive, never dead).

    Deliberately not a ``TimeoutError``: it stays a value-free
    :class:`SshTransportError` (a ``ConnectionError``) for callers that only
    know that type, while callers that treat a slow far side differently from
    a failed one can tell the two apart.
    """


class SshEndpointError(SshDestinationError, ValueError):
    """A recorded ``kind="ssh"`` endpoint is malformed.

    Both a ``ValueError`` (the record is unusable) and, through
    :class:`SshDestinationError`, an inconclusive ``ConnectionError``: a
    corrupt record never proves a Host dead. Messages name the field, never
    its value.
    """


def strict_port(value: object) -> int | None:
    """A TCP port from a record or profile, else ``None``.

    Accepts an ``int`` (never a ``bool``) or a canonical decimal string (no
    sign, whitespace or leading zeros) in ``1..65535``; anything else --
    floats, ``"0123"``, ``" 22"``, lists -- is rejected rather than coerced.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        port = value
    elif (
        isinstance(value, str) and value.isascii() and value.isdigit()
        and len(value) <= 5 and str(int(value)) == value
    ):
        port = int(value)
    else:
        return None
    return port if 0 < port <= 65535 else None


def safe_token(value: object) -> bool:
    """A non-empty string with no whitespace or control characters."""
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def profile_alias(value: object) -> bool:
    """Whether ``value`` is a bare SSH profile name, as in ``ssh borealis``.

    ASCII letters and digits, then also ``.``, ``_`` or ``-``. That refuses
    anything OpenSSH would read as more than a ``Host`` name: ``user@alias``,
    ``alias:port``, a leading ``-`` (an option), ``%`` tokens, ``/`` and
    whitespace. Every ssh command the bridge runs for a far-side mesh Session
    Host targets only such a name.
    """
    return isinstance(value, str) and _PROFILE_ALIAS.fullmatch(value) is not None


def pin_value(value: object) -> bool:
    """A destination value OpenSSH gets back verbatim as a ``-o`` option.

    A :func:`safe_token` without ``%`` or ``$``, which OpenSSH may expand.
    """
    return safe_token(value) and not any(char in str(value) for char in _EXPANDED)


def checked_remote_path(path: object) -> str:
    """``path`` if it is an absolute, normalized POSIX path below ``/``.

    Far-side paths are derived from the verified remote home; anything else
    (relative, ``..``/``.`` components, repeated or trailing slashes, a leading
    ``//``, ``/`` itself, control characters, non-strings) raises
    ``ValueError`` before a command is built.
    """
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or path == "/"
        or posixpath.normpath(path) != path
        or any(char in path for char in "\0\r\n")
    ):
        raise ValueError(
            "far-side Session Host paths must be absolute, normalized POSIX paths"
        )
    return path


def remote_failure(rc: int, err: str | None) -> str:
    """``rc=N, stderr present|empty``: how a far-side command failed.

    Far-side output is never echoed into exceptions or logs: it can carry the
    remote home, machine id or other identity of the far side. Only its
    presence is reported (ssh-manager already drops trailing whitespace).
    """
    return f"rc={rc}, stderr {'present' if err else 'empty'}"


class _Source(Protocol):
    def get_ssh_config(self) -> SSHConfig: ...


def destination_of(config: SSHConfig) -> dict[str, str]:
    """The resolved destination fields of ``config`` (``ssh -G`` first).

    Values are returned exactly as resolved (an ``int`` port as its decimal
    string); a port that is not a canonical TCP port becomes ``""``. Callers
    validate them with :func:`pin_value` before recording anything.
    """
    resolved = {key.casefold(): value for key, value in config.effective_config}
    fallback = {"hostname": config.hostname, "port": config.port, "user": config.user}
    destination: dict[str, str] = {}
    for key in DESTINATION_KEYS:
        value = resolved.get(key) or fallback.get(key)
        if value not in (None, ""):
            destination[key] = str(value)
    if "port" in destination:
        destination["port"] = _port(destination["port"])
    return destination


def _port(value: object) -> str:
    port = strict_port(value)
    return "" if port is None else str(port)


def parse_destination(value: object) -> dict[str, str] | None:
    """A recorded destination, or ``None`` when it is missing or malformed.

    ``hostname``, ``port``, ``user`` and a well-formed ``machine_id`` are all
    mandatory; only ``hostkeyalias`` is optional (recorded when the profile
    sets one). Every value is a string without whitespace or control
    characters, ``%`` or ``$`` (see :func:`pin_value`); the port is canonical
    decimal.
    """
    if not isinstance(value, Mapping):
        return None
    destination: dict[str, str] = {}
    for key in (*DESTINATION_KEYS, MACHINE_ID_KEY):
        item = value.get(key)
        if item is None:
            continue
        if not pin_value(item):
            return None
        destination[key] = str(item)
    if any(not destination.get(key) for key in RECORD_REQUIRED_KEYS):
        return None
    if _port(destination["port"]) != destination["port"]:
        return None
    if not _MACHINE_ID.fullmatch(destination[MACHINE_ID_KEY]):
        return None
    return destination


def machine_id_of(text: object) -> str:
    """``text`` if it is exactly a machine id (32 lowercase hex), else ``""``.

    The far side's line is matched as received: surrounding whitespace makes
    it malformed rather than being stripped.
    """
    if isinstance(text, str) and _MACHINE_ID.fullmatch(text):
        return text
    return ""


def changed_fields(expected: Mapping[str, str], current: Mapping[str, str]) -> list[str]:
    """Names of the destination fields that differ (values are never returned).

    Values compare exactly, except ``hostname`` and ``hostkeyalias``, which
    compare case-insensitively because DNS names are; nothing is stripped.
    """
    def norm(key: str, value: str | None) -> str:
        value = value or ""
        return value.casefold() if key in _CASELESS_KEYS else value

    return [
        key for key in DESTINATION_KEYS
        if norm(key, expected.get(key)) != norm(key, current.get(key))
    ]


def option_keyword(key: object) -> str | None:
    """``key`` case-folded if it is a bare ASCII ``ssh_config`` keyword, else ``None``."""
    if isinstance(key, str) and _KEYWORD.fullmatch(key):
        return key.casefold()
    return None


def forced_options(
    base: Mapping[str, object],
    forced: Mapping[str, str],
    *,
    decided: tuple[str, ...] = (),
) -> dict[str, str]:
    """``forced`` first, then ``base`` without any spelling of a forced/decided option.

    Every option is emitted as ``-o key=value`` and OpenSSH keeps the first
    value per case-insensitive keyword, so the result holds exactly one
    spelling of each forced option, carrying the forced value, and none of a
    ``decided`` one. Only forced and decided keywords are removed. For the
    remaining options OpenSSH's own rule is mirrored: a later spelling of a
    single-valued keyword is dropped as OpenSSH would ignore it, while every
    spelling of an accumulating keyword (:data:`ADDITIVE_OPTIONS`, such as
    ``IdentityFile``) is kept, in order. A key that is not a bare keyword, a
    non-string value or a value with a NUL or line break raises a value-free
    :class:`SshDestinationError`.
    """
    removed = {name.casefold() for name in (*forced, *decided)}
    result = dict(forced)
    seen = set(removed)
    for key, value in base.items():
        keyword = option_keyword(key)
        if (
            keyword is None or not isinstance(value, str)
            or any(char in value for char in "\0\r\n")
        ):
            raise SshDestinationError("the mesh SSH profile carries a malformed -o option")
        if keyword in seen:
            continue
        if keyword not in ADDITIVE_OPTIONS:
            seen.add(keyword)
        result[str(key)] = value
    return result


def pin_options(destination: Mapping[str, str]) -> dict[str, str]:
    """``-o`` options that force every connection onto ``destination``.

    A value that is not a :func:`pin_value` raises a value-free
    :class:`SshDestinationError`: OpenSSH could expand it into another one.
    """
    pins = {
        option: destination[key]
        for key, option in _PIN_OPTIONS
        if destination.get(key)
    }
    if not all(pin_value(value) for value in pins.values()):
        raise SshDestinationError("the mesh SSH destination cannot be pinned verbatim")
    return pins


def _malformed_endpoint(field: str) -> SshEndpointError:
    return SshEndpointError(f"the mesh SSH endpoint field {field} is malformed")


def recorded_destination(value: object) -> dict[str, str]:
    """The endpoint's recorded ``ssh_destination`` (see :func:`parse_destination`).

    A missing or malformed record raises a value-free :class:`SshEndpointError`.
    """
    destination = parse_destination(value)
    if destination is None:
        raise _malformed_endpoint("ssh_destination")
    return destination


def checked_pin_options(options: object, destination: Mapping[str, str]) -> dict[str, str]:
    """The destination pins, derived from ``destination``, once ``options`` agrees.

    An endpoint serializes its pins in ``ssh.extra_options`` for generic
    readers, but they duplicate ``ssh_destination``. Every mesh consumer uses
    the pins this returns, derived from the recorded destination, never the
    stored copy. The stored copy must still be exactly that pin map, or that
    map without ``User`` (a record written before the login user was pinned,
    which carried it as ``ssh.user`` instead): each pin present once in any
    letter case (OpenSSH matches option names case-insensitively and keeps the
    first value, so ``hostname`` beside ``HostName`` is ambiguous), as a
    single-line string equal to the derived value, and no other option.
    Anything else raises a value-free :class:`SshEndpointError`; a stored pin
    naming another machine or user than the recorded destination is refused,
    never followed. The returned map always includes the ``User`` pin.
    """
    derived = pin_options(destination)
    expected = {option.casefold(): value for option, value in derived.items()}
    if not isinstance(options, Mapping):
        raise _malformed_endpoint("ssh.extra_options")
    stored: dict[str, str] = {}
    for key, value in options.items():
        keyword = option_keyword(key)
        if (
            keyword is None or keyword in stored or keyword not in expected
            or not isinstance(value, str) or any(char in value for char in "\0\r\n")
        ):
            raise _malformed_endpoint("ssh.extra_options")
        stored[keyword] = value
    legacy = {keyword: value for keyword, value in expected.items() if keyword != "user"}
    if stored not in (expected, legacy):
        raise _malformed_endpoint("ssh.extra_options")
    return derived


#: Recorded ``ssh`` fields outside the supported profile surface: the
#: transport refuses a profile that supplies them (see
#: :func:`supported_profile`), so no mesh launch records one.
UNSUPPORTED_SSH_FIELDS = ("hostname", "identity_file", "proxy_command", "config_file")


def checked_profile_name(ssh: Mapping[str, Any], destination: Mapping[str, str]) -> str:
    """The profile alias of a recorded endpoint's ``ssh`` section.

    ``ssh.host_alias`` must be a :func:`profile_alias`. A mesh endpoint
    records no login user, port or config file: the profile decides them and
    the ``-o`` pins hold them. A record written before that change carries
    ``ssh.user`` (and possibly ``ssh.port``); each is accepted only when it
    equals the recorded destination's value, and never used to build an SSH
    target. Anything else raises a value-free :class:`SshEndpointError`.
    """
    alias = ssh.get("host_alias")
    if not profile_alias(alias):
        raise _malformed_endpoint("ssh.host_alias")
    user = ssh.get("user")
    if user is not None and user != destination["user"]:
        raise _malformed_endpoint("ssh.user")
    port = ssh.get("port")
    if port is not None:
        checked = strict_port(port)
        if checked is None or str(checked) != destination["port"]:
            raise _malformed_endpoint("ssh.port")
    for name in UNSUPPORTED_SSH_FIELDS:
        if ssh.get(name) is not None:
            raise _malformed_endpoint(f"ssh.{name}")
    return str(alias)


def supported_profile(resolved: SSHConfig, requested: SSHConfig) -> bool:
    """Whether a profile source returned only what the transport supports.

    The supported surface is a whitelist: the requested ``host_alias`` and the
    ``ssh -G`` view (``effective_config``) that :func:`destination_of` reads.
    A login ``user``, ``port``, ``config_file``, ``hostname``,
    ``identity_file``, ``proxy_command``, any ``extra_options`` or a
    ``process_env`` would reach the control master but not
    :meth:`~.ssh_transport.MeshSshTransport.ssh_config` or its endpoint, so a
    forward rebuilt after a restart would connect differently; none is needed
    because every route freezes the alias's own profile.
    """
    return (
        resolved.host_alias == requested.host_alias
        and resolved.user is None
        and resolved.port is None
        and resolved.config_file is None
        and resolved.hostname is None
        and resolved.identity_file is None
        and resolved.proxy_command is None
        and not resolved.extra_options
        and resolved.process_env is None
    )


class PinnedProfileSource:
    """A config source that resolves once and enforces the pinned destination.

    It feeds only the transport's own ControlMaster and multiplexed commands,
    so its config also clears every forwarding the SSH profile would add
    (:data:`NO_FORWARDING_OPTIONS`): a profile ``LocalForward``,
    ``RemoteForward``, ``DynamicForward``, agent or X11 forwarding, or local
    command must not ride the control master. The transport's exported
    config (:func:`pinned_config`), which the exact ``-L`` forward freezes on
    its own, does not carry those options. The config it returns is frozen
    (:func:`frozen_route`) from the very ``ssh -G`` view its destination is
    read from: the control master, its multiplexed commands and its
    ``-O exit`` all run that one vetted view, two ``ssh -G`` runs in all (the
    profile, and the stored copy's round trip).

    ``expected`` is the destination recorded at launch (``None`` while
    launching). ``require_expected`` marks a transport rebuilt from an endpoint:
    there, a missing or malformed record is itself inconclusive. ``requested``
    is the alias-level config the transport was built from: the resolved
    config must match it field for field (see :func:`supported_profile`), so
    the exported config and endpoint carry everything the control master got.
    A resolution failure is not cached, so a later attempt can still succeed.
    Every failure is a value-free, unchained :class:`SshDestinationError`.
    """

    def __init__(
        self,
        inner: _Source,
        *,
        requested: SSHConfig,
        expected: Mapping[str, str] | None = None,
        require_expected: bool = False,
    ) -> None:
        self._inner = inner
        self._requested = requested
        self._expected = dict(expected) if expected is not None else None
        self._require_expected = require_expected
        self._lock = threading.Lock()
        self._config: SSHConfig | None = None
        self.destination: dict[str, str] = {}

    def get_ssh_config(self) -> SSHConfig:
        with self._lock:
            if self._config is None:
                self._config = self._resolve()
            return self._config

    def refresh(self) -> SSHConfig:
        """Return the launch-pinned config; deliberately not re-resolved.

        ``ConfigSource`` requires this name: ssh-manager calls it before a
        reconnect. Re-running ``ssh -G`` there could not move the connection
        anyway, because the pinned ``HostName``/``Port``/``User`` options
        override the profile. Profile drift is instead detected when a transport is rebuilt
        from its endpoint (the first resolution compares against ``expected``)
        and the far side's home and machine id are re-checked by
        ``MeshSshTransport`` in every command (``identity_guard``), whichever
        master carries it.
        """
        return self.get_ssh_config()

    def _resolve(self) -> SSHConfig:
        if self._require_expected and self._expected is None:
            raise SshDestinationError(
                "the Session Host endpoint records no valid SSH destination"
            )
        config: SSHConfig | None
        timed_out = False
        try:
            config = self._inner.get_ssh_config()
        except subprocess.TimeoutExpired:
            config, timed_out = None, True
        except Exception:  # noqa: BLE001 -- normalized below, never chained
            config = None
        # Raised outside the handlers: the resolver's message (alias, user,
        # raw ssh -G output, a timeout's command line) must not ride along as
        # __context__. A resolution that outlives its timeout is a transport
        # timeout, as in frozen_route.
        if timed_out:
            raise SshTransportTimeout("resolving the mesh SSH profile timed out")
        if not isinstance(config, SSHConfig):
            raise SshDestinationError("could not resolve the mesh SSH profile")
        if not supported_profile(config, self._requested):
            raise SshDestinationError(
                "the mesh SSH profile source supplies connection settings the "
                "far-side Session Host does not support"
            )
        destination = destination_of(config)
        missing = [key for key in REQUIRED_KEYS if not destination.get(key)]
        if missing:
            raise SshDestinationError(
                f"the mesh SSH profile resolves no {', '.join(missing)}"
            )
        malformed = [key for key, value in destination.items() if not pin_value(value)]
        if malformed:
            raise SshDestinationError(
                f"the mesh SSH profile resolves a malformed {', '.join(malformed)}"
            )
        if self._expected is not None:
            changed = changed_fields(self._expected, destination)
            if changed:
                raise SshDestinationError(
                    "the mesh SSH profile no longer resolves to the recorded "
                    f"Session Host machine (changed: {', '.join(changed)})"
                )
        # One resolution: the view just checked is the one stored (the stored
        # copy must resolve back to it), and the pins come from it too. A
        # rebuilt transport's connections derive their pins from the one
        # recorded destination (equal to the resolved one, see above). The
        # pins and the no-forwarding options are command-line ``-o`` options,
        # which win over the stored file.
        pinned = pinned_config(
            config, self._expected if self._expected is not None else destination,
        )
        frozen = frozen_route(config, resolved=config.effective_config)
        self.destination = destination
        return replace(
            frozen,
            extra_options=forced_options(
                pinned.extra_options, NO_FORWARDING_OPTIONS, decided=CONTROL_OPTIONS,
            ),
        )


#: How long freezing a route may take, all of its ``ssh -G`` runs together.
FREEZE_TIMEOUT = 15.0


def frozen_route(
    config: SSHConfig, *, resolved: tuple[tuple[str, str], ...] | None = None,
) -> SSHConfig:
    """``config`` frozen to one vetted ``ssh -G`` view (see the module docs).

    ``resolved`` is that view when the caller already resolved exactly
    ``config``'s command line; it is stored instead of resolving again.

    Raises a value-free, unchained :class:`SshDestinationError`: a Windows
    bridge, or a route through a proxy or tunnel device, is reported as
    unsupported; a freeze that outlives :data:`FREEZE_TIMEOUT` as
    :class:`SshTransportTimeout` (still inconclusive, never dead); anything
    else (an unresolvable profile, a profile that adds forwarding, a file
    that cannot be stored privately) as a profile that cannot be frozen.
    """
    error: SshDestinationError
    try:
        return freeze_ssh_config(config, timeout=FREEZE_TIMEOUT, resolved=resolved)
    except UnsupportedSSHPlatformError:
        error = SshDestinationError(
            "far-side Session Hosts over mesh SSH are unsupported on a Windows "
            "bridge until the frozen profile store is ACL-checked"
        )
    except UnsupportedSSHRouteError:
        error = SshDestinationError(
            "the mesh SSH profile routes through a proxy or tunnel, which "
            "far-side Session Hosts do not support yet"
        )
    except subprocess.TimeoutExpired:
        error = SshTransportTimeout("freezing the mesh SSH profile timed out")
    except Exception:  # normalized below, never chained
        error = SshDestinationError("could not freeze the mesh SSH profile")
    # Raised detached: ssh -G's stderr, a timeout's command line and OS errors
    # can name the destination, the login user or local paths.
    raise_detached(error)


def pinned_config(config: SSHConfig, destination: Mapping[str, Any]) -> SSHConfig:
    """``config`` (a bare profile alias) with the destination pins applied.

    The pins replace every spelling of ``HostName``, ``Port``, ``User`` and
    ``HostKeyAlias`` in ``config.extra_options`` (see :func:`forced_options`);
    the no-forwarding options (:data:`NO_FORWARDING_OPTIONS`) and the
    ssh-manager control options are dropped, so the config can feed
    ``-L``/``-R`` supervisors. Its SSH target is the
    alias alone: OpenSSH keeps the first value it obtains for an option, so
    the command-line ``-o User``/``-o Port`` pins win over the profile without
    composing ``user@alias`` or adding ``-l``/``-p``. A ``config`` that is not
    a :func:`profile_alias` or that carries a login user, port or config file
    raises a value-free :class:`SshDestinationError` instead.
    """
    if (
        not profile_alias(config.host_alias)
        or config.user is not None or config.port is not None
        or config.config_file is not None
    ):
        raise SshDestinationError(
            "a mesh SSH connection takes only an SSH profile name"
        )
    return replace(
        config,
        extra_options=forced_options(
            config.extra_options, pin_options(destination), decided=PINNED_KEYWORDS,
        ),
    )
