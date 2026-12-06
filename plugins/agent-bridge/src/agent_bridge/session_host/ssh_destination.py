"""Destination pinning for far-side mesh SSH Session Hosts.

A mesh endpoint names an SSH alias, but the alias is resolved again on every
connection: if the profile is retargeted while a Host runs (a different
``HostName``, ``Port`` or ``User``, or a removed ``Host`` block), a restarted
bridge would inspect a different machine, find no authority there and could
release the original Host's record while that Host still runs.

So the launch records the destination OpenSSH resolved (``ssh -G``) and every
connection made for that Host pins it on the command line (``-o HostName``,
``-o Port``, plus ``HostKeyAlias`` when the profile sets one), so forwards and
control commands keep reaching the original machine. A transport rebuilt from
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

Supported profile surface: the far-side transport only takes the alias, an
explicit login user and port, and an ``ssh_config`` file. Its profile source
must return exactly those (plus the ``ssh -G`` view); a source that also
supplies a ``HostName``, identity file, proxy command, ``-o`` options or a
process environment is refused, value-free, by :class:`PinnedProfileSource`,
because the exported config and endpoint could not carry them to the ``-L``
forward and relay supervisors. Those processes read the same profile
themselves (alias plus config file), so nothing they need is lost.
"""

from __future__ import annotations

import posixpath
import re
import threading
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Protocol

from ssh_manager import SSHConfig

#: Resolved fields that identify where a connection lands.
DESTINATION_KEYS = ("hostname", "port", "user", "hostkeyalias")
REQUIRED_KEYS = ("hostname", "port", "user")
#: The far side's ``/etc/machine-id``, recorded next to the SSH destination.
MACHINE_ID_KEY = "machine_id"
#: Fields every recorded destination must carry.
RECORD_REQUIRED_KEYS = (*REQUIRED_KEYS, MACHINE_ID_KEY)
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")
_PIN_OPTIONS = (("hostname", "HostName"), ("port", "Port"), ("hostkeyalias", "HostKeyAlias"))
_TOKEN = re.compile(r"[^\s\x00-\x1f\x7f]+")
_CASELESS_KEYS = frozenset({"hostname", "hostkeyalias"})
#: ``-o`` options for a connection that must carry no forwarding at all.
#: OpenSSH applies ``ClearAllForwardings`` to command-line ``-L``/``-R`` too,
#: so it is never set on a config that feeds a forward or relay supervisor.
NO_FORWARDING_OPTIONS = {"ClearAllForwardings": "yes"}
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
    *(option for _key, option in _PIN_OPTIONS),
    "User", "ClearAllForwardings", *CONTROL_OPTIONS,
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
    validate them with :func:`safe_token` before recording anything.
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
    characters; the port is canonical decimal.
    """
    if not isinstance(value, Mapping):
        return None
    destination: dict[str, str] = {}
    for key in (*DESTINATION_KEYS, MACHINE_ID_KEY):
        item = value.get(key)
        if item is None:
            continue
        if not safe_token(item):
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
    """``-o`` options that force every connection onto ``destination``."""
    return {
        option: destination[key]
        for key, option in _PIN_OPTIONS
        if destination.get(key)
    }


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
    stored copy. The stored copy must still be exactly that pin map: each of
    the derived pins present once in any letter case (OpenSSH matches option
    names case-insensitively and keeps the first value, so ``hostname`` beside
    ``HostName`` is ambiguous), as a single-line string equal to the derived
    value, and no other option. Anything else raises a value-free
    :class:`SshEndpointError`; a stored pin naming another machine than the
    recorded destination is refused, never followed.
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
    if stored != expected:
        raise _malformed_endpoint("ssh.extra_options")
    return derived


def supported_profile(resolved: SSHConfig, requested: SSHConfig) -> bool:
    """Whether a profile source returned only what the transport supports.

    The supported surface is a whitelist: ``host_alias``, ``user``, ``port``
    and ``config_file`` exactly as ``requested``, plus the ``ssh -G`` view
    (``effective_config``) that :func:`destination_of` reads. A ``hostname``,
    ``identity_file``, ``proxy_command``, any ``extra_options`` or a
    ``process_env`` would reach the control master but not
    :meth:`~.ssh_transport.MeshSshTransport.ssh_config` or its endpoint, so a
    forward rebuilt after a restart would connect differently; none is needed
    because every ``ssh`` process re-reads the alias's profile itself.
    """
    return (
        resolved.host_alias == requested.host_alias
        and resolved.user == requested.user
        and resolved.port == requested.port
        and resolved.config_file == requested.config_file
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
    ``RemoteForward`` or ``DynamicForward`` must not ride the control master.
    The transport's exported config (:func:`pinned_config`), which ``-L``
    forwards and relay supervisors use, does not carry that option.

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
        anyway, because the pinned ``HostName``/``Port`` options override the
        profile. Profile drift is instead detected when a transport is rebuilt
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
        try:
            config = self._inner.get_ssh_config()
        except Exception:  # noqa: BLE001 -- normalized below, never chained
            config = None
        if not isinstance(config, SSHConfig):
            # Raised outside the handler: the resolver's message (alias, user,
            # raw ssh -G output) must not ride along as __context__.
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
        malformed = [key for key, value in destination.items() if not safe_token(value)]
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
        # A rebuilt transport's connections derive their pins from the one
        # recorded destination (equal to the resolved one, see above).
        pinned = pinned_config(
            config, self._expected if self._expected is not None else destination,
        )
        self.destination = destination
        return replace(
            pinned,
            extra_options=forced_options(
                pinned.extra_options, NO_FORWARDING_OPTIONS, decided=CONTROL_OPTIONS,
            ),
        )


def pinned_config(config: SSHConfig, destination: Mapping[str, Any]) -> SSHConfig:
    """``config`` (alias level) with the login user and destination pins applied.

    The pins replace every spelling of ``HostName``, ``Port`` and
    ``HostKeyAlias`` in ``config.extra_options`` (see :func:`forced_options`);
    ``User``, ``ClearAllForwardings`` and the ssh-manager control options are
    dropped, so the login user is ``config.user`` (``user@alias``) and the
    config can feed ``-L``/``-R`` supervisors. An explicit ``port`` or ``user``
    that disagrees with ``destination`` would precede the pin on the command
    line, so it raises a value-free :class:`SshDestinationError` instead.
    """
    user = config.user or str(destination["user"])
    if user != destination["user"] or (
        config.port is not None and str(config.port) != destination.get("port")
    ):
        raise SshDestinationError(
            "the mesh SSH profile's explicit login user or port disagrees with "
            "its resolved destination"
        )
    return replace(
        config,
        user=user,
        extra_options=forced_options(
            config.extra_options, pin_options(destination), decided=PINNED_KEYWORDS,
        ),
    )
