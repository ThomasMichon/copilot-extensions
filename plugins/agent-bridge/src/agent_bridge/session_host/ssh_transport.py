"""Far-side Session Host transport for POSIX machine-mesh SSH targets.

A mesh SSH target (``SpawnTarget(type="ssh", host=<alias>)``) can host its
Session Host on the far machine instead of the bridge machine, like a
CodeSpace or trusted container. This module supplies the boundary-specific,
effect-free building blocks for the ``"ssh"`` boundary; nothing here launches,
stops or recovers a Host:

* :class:`MeshSshTransport` -- a :class:`RemoteTransport` over ssh-manager,
  resolving the alias through the same ``ssh -G`` profile the mesh launch uses.
* :func:`far_side_ssh_supported` -- whether a target can use a far-side Host.
* :func:`plan_ssh_auth_hooks` -- maps auth hooks onto Session Host relay
  supervisors and child environment.
* :func:`ssh_remote_child_argv` -- the child command in the target's POSIX
  login shell.
* :func:`ssh_transport_from_endpoint` -- the restart-time transport rebuilt
  from a ``kind="ssh"`` endpoint descriptor.

Destination: every connection for a Host pins the machine OpenSSH resolved at
launch (see :mod:`.ssh_destination`), and the endpoint records it together with
the far side's machine id, which is mandatory: a far side without a readable,
well-formed machine id cannot launch a Host. A transport rebuilt from an
endpoint refuses, as inconclusive, to inspect through an alias that now
resolves elsewhere, or that reaches a different machine id, home or Host
directory.

Paths: every far-side path is absolute and normalized
(:func:`~.ssh_destination.checked_remote_path`) and shell-quoted. Far-side
values (home, machine id) are validated exactly as printed; only one
documented trailing ``/`` on the home is dropped.

Failures: each public operation runs under one deadline covering argument
encoding, profile resolution, connection, rebuild verification, file reads
and the command. Any connection, command, encoding, timeout or OS failure
becomes a value-free :class:`~.ssh_destination.SshTransportError` (an
inconclusive ``ConnectionError``) with no chained exception; that includes an
``ssh`` failure ssh-manager returns as a result instead of raising (exit 255,
or a dropped connection, see ``is_transient_ssh_failure``), which is never
read as the far-side command's answer and never replayed. ``CancelledError``
always propagates. The deadline holds even while ssh-manager reaps a
cancelled ``ssh`` process: that cleanup is handed to the transport's
:class:`~.deferred_cleanup.DeferredCleanup` and finished by :meth:`aclose`.

Lifetime: the transport's private ControlMaster only carries short control
commands (bundle copy, preflight, authority reads), and it clears every
forwarding its SSH profile would add (``ClearAllForwardings=yes``). A Host
launched under
``setsid nohup ... &`` survives the launching channel, and its ``-L`` forward
and credential-relay supervisors run as their own ``ssh -N`` processes with
multiplexing forced off (``ControlMaster=no``, ``ControlPath=none``), so
closing this master -- or restarting the bridge -- never ends a Host.
"""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from remote_login_shell import POSIX_LOGIN_SHELLS
from ssh_manager import (
    ConnectionManager,
    SSHConfig,
    SSHProfileSource,
    get_default_manager,
    is_transient_ssh_failure,
)

from .deferred_cleanup import CLOSE_TIMEOUT, DeferredCleanup
from .ssh_destination import (
    MACHINE_ID_KEY,
    PinnedProfileSource,
    SshDestinationError,
    SshEndpointError,
    SshTransportError,
    checked_remote_path,
    machine_id_of,
    parse_destination,
    pinned_config,
    remote_failure,
    safe_token,
    strict_port,
)

if TYPE_CHECKING:
    from ..spawn_target import SpawnTarget

#: Per-user bundle/log directory below the remote home. Mesh machines can be
#: multi-user, so a shared ``/tmp`` directory would let another local account
#: block or replace the bundle this bridge then executes.
REMOTE_DIR_SUFFIX = ".cache/agent-bridge/session-host"
_KEY_PREFIX = "session-host-ssh:"
_WINDOWS_SHELLS = frozenset({"pwsh", "powershell", "cmd"})
_RESOLVE_TIMEOUT = 30.0
_HOME_TIMEOUT = 30.0
_PATH_TIMEOUT = 30.0
_COPY_TIMEOUT = 180.0
#: Last line of the home/machine-id reply. ssh-manager drops trailing
#: whitespace from stdout, so the values are followed by this marker line and
#: read exactly as printed: a home ending in a space keeps it.
HOME_END_MARKER = "__AGENT_BRIDGE_HOME_END__"
#: Where the far side's machine id is read from, first readable file wins.
MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")
#: ``expected_destination`` default: a launch, which records the destination.
_LAUNCH: Any = object()
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_T = TypeVar("_T")


def home_command(machine_id_paths: Sequence[str] = MACHINE_ID_PATHS) -> str:
    """The POSIX shell command whose reply :func:`parse_home_reply` reads.

    Every field is printed by ``printf '%s\\n'`` on its own line, so the reply
    is always exactly three lines: the home, the machine id (empty when no
    file is readable) and :data:`HOME_END_MARKER`. Command substitution drops
    any trailing newlines from the captured machine-id file and ``printf``
    adds exactly one, so the id line ends the same whether or not the file
    ends in a newline and never runs into the marker. Other whitespace is
    kept for the caller to reject.
    """
    reads = " || ".join(f"cat {shlex.quote(path)} 2>/dev/null" for path in machine_id_paths)
    return (
        "printf '%s\\n' \"$HOME\"; "
        f"printf '%s\\n' \"$({reads} || true)\"; "
        f"printf '%s\\n' {HOME_END_MARKER}"
    )


_HOME_COMMAND = home_command()

#: ``push_file`` exit status: the copy's size or SHA-256 differs from the source.
COPY_CORRUPT_EXIT = 97
#: ``push_file`` exit status: the far side has no tool to compute a SHA-256.
COPY_UNVERIFIABLE_EXIT = 98
#: ``verify_file`` replies (exactly one line).
VERIFY_MATCH = "__AGENT_BRIDGE_FILE_MATCH__"
VERIFY_MISMATCH = "__AGENT_BRIDGE_FILE_MISMATCH__"
VERIFY_UNVERIFIABLE = "__AGENT_BRIDGE_FILE_UNVERIFIABLE__"
_PY_SHA256 = "import hashlib,sys;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"


def _read_and_digest(local_path: str) -> tuple[bytes, int, str]:
    payload = Path(local_path).read_bytes()
    return payload, len(payload), hashlib.sha256(payload).hexdigest()


def _sh_command(script: str) -> str:
    """Run ``script`` under ``sh`` whatever the login shell; stdin is passed on."""
    return f"sh -c {shlex.quote(script)}"


def _digest_lines(source: str, unavailable: str) -> str:
    """Set ``digest`` to the SHA-256 of ``source`` (a quoted shell word).

    Uses ``sha256sum``, ``shasum -a 256`` or ``python3`` (which the Session
    Host itself requires), first found wins; ``unavailable`` runs when none
    exists or the tool fails.
    """
    return (
        "if command -v sha256sum >/dev/null 2>&1; then\n"
        f"  digest=$(sha256sum < {source}) || {unavailable}\n"
        "elif command -v shasum >/dev/null 2>&1; then\n"
        f"  digest=$(shasum -a 256 < {source}) || {unavailable}\n"
        "elif command -v python3 >/dev/null 2>&1; then\n"
        f"  digest=$(python3 -I -S -c {shlex.quote(_PY_SHA256)} < {source}) || {unavailable}\n"
        f"else\n  {unavailable}\nfi\n"
        'digest=${digest%% *}\n'
    )


def install_script(path: str, size: int, digest: str) -> str:
    """POSIX script installing stdin at ``path`` only if it arrives intact.

    The bytes go to a private temporary file next to ``path``; its size and
    SHA-256 must equal ``size``/``digest`` before ``mv`` renames it into
    place. Any failure removes the temporary file: a size or digest mismatch
    exits :data:`COPY_CORRUPT_EXIT`, a missing hash tool
    :data:`COPY_UNVERIFIABLE_EXIT`, anything else with its own status.
    """
    checked_remote_path(path)
    parent = shlex.quote(posixpath.dirname(path))
    return (
        f"umask 077 && mkdir -p {parent} && chmod 700 {parent} || exit $?\n"
        f"tmp={shlex.quote(f'{path}.tmp.')}$$\n"
        'fail() { rm -f "$tmp"; exit "$1"; }\n'
        'cat > "$tmp" || fail $?\n'
        'chmod 600 "$tmp" || fail $?\n'
        "size=$(wc -c < \"$tmp\" | tr -d '[:space:]')\n"
        f'[ "$size" = {int(size)} ] || fail {COPY_CORRUPT_EXIT}\n'
        + _digest_lines('"$tmp"', f"fail {COPY_UNVERIFIABLE_EXIT}")
        + f'[ "$digest" = {shlex.quote(digest)} ] || fail {COPY_CORRUPT_EXIT}\n'
        f'mv -f "$tmp" {shlex.quote(path)} || fail $?\n'
    )


def verify_script(path: str, size: int, digest: str) -> str:
    """POSIX script printing whether ``path`` has ``size`` bytes and ``digest``.

    Prints exactly one of :data:`VERIFY_MATCH`, :data:`VERIFY_MISMATCH` (also
    for a missing, non-regular or unreadable file) or
    :data:`VERIFY_UNVERIFIABLE`.
    """
    checked_remote_path(path)
    target = shlex.quote(path)
    return (
        f"[ -f {target} ] && [ -r {target} ] || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n"
        f"size=$(wc -c < {target} | tr -d '[:space:]')\n"
        f'[ "$size" = {int(size)} ] || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n'
        + _digest_lines(target, f"{{ echo {VERIFY_UNVERIFIABLE}; exit 0; }}")
        + f'if [ "$digest" = {shlex.quote(digest)} ]; then echo {VERIFY_MATCH}; '
        f"else echo {VERIFY_MISMATCH}; fi\n"
    )


class SshRemoteError(RuntimeError):
    """The far side answered, but not usably (value-free).

    A launch that finds no usable home or machine id, or a failed bundle
    copy. Messages report the exit status and whether stderr was present,
    never far-side output.
    """


#: Errors this module raises itself, already value-free and unchained.
_OWN_ERRORS = (SshDestinationError, SshRemoteError)


class _ConnectionLost(Exception):
    """ssh-manager returned an ``ssh`` failure as a command result."""


class MeshSshTransport:
    """OpenSSH :class:`RemoteTransport` into one machine-mesh SSH alias."""

    boundary = "ssh"

    def __init__(
        self,
        host_alias: str,
        *,
        user: str | None = None,
        port: int | None = None,
        config_file: str | None = None,
        reverse_forwards: Iterable[str] | None = None,
        manager: ConnectionManager | None = None,
        source: Any | None = None,
        expected_destination: object = _LAUNCH,
    ) -> None:
        if not ssh_token(host_alias):
            raise ValueError("mesh SSH Session Host requires a valid host alias")
        if user is not None and not ssh_token(user):
            raise ValueError("mesh SSH Session Host user is not a valid user name")
        self._config = SSHConfig(
            host_alias=host_alias, user=user, port=port, config_file=config_file,
        )
        rebuilt = expected_destination is not _LAUNCH
        self._expected = parse_destination(expected_destination) if rebuilt else None
        self._source = PinnedProfileSource(
            source or SSHProfileSource(
                host_alias=host_alias, user=user, port=port, config_file=config_file,
                resolve_timeout=_RESOLVE_TIMEOUT,
            ),
            expected=self._expected,
            require_expected=rebuilt,
        )
        self._manager = manager or get_default_manager()
        # A key distinct from the interactive mesh path's alias key: sharing it
        # would make ensure_connected tear down that master's -R forwards. Once
        # the destination is pinned the key covers it too, so transports for
        # different machines behind one alias never share a master.
        self._key = _transport_key(self._config)
        self._pinned = False
        self._reverse_forwards = list(reverse_forwards or [])
        if any(relay_spec_port(spec) is None for spec in self._reverse_forwards):
            raise ValueError("mesh SSH Session Host reverse forwards must be relay specs")
        self._home_dir: str | None = None
        self._machine_id: str | None = None
        self._cleanup = DeferredCleanup()
        #: Launch directory, recorded in the endpoint for restart-time spawners.
        self.remote_dir: str | None = None

    @property
    def host_alias(self) -> str:
        return self._config.host_alias

    async def run(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        """Run ``command`` on the far side within ``timeout`` seconds overall.

        Raises :class:`SshDestinationError` when the alias cannot be resolved
        or, for a rebuilt transport, no longer reaches the recorded machine
        (checked once, before the first command, within the same deadline),
        and :class:`SshTransportError` when the connection or command fails
        or the deadline passes. An ``ssh`` failure that ssh-manager returns as
        a result (exit 255, or a nonzero exit with a dropped-connection
        message) is such a connection failure, not the command's own answer.
        """
        return await self._bounded(
            "command", timeout,
            lambda deadline: self._run_until(command, deadline, input_bytes=input_bytes),
        )

    async def _run_until(
        self, command: str, deadline: float, *, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        await self._pin_destination()
        if self._expected is not None and self._home_dir is None:
            await self._read_home(deadline)
        return await self._exec(command, deadline, input_bytes=input_bytes)

    async def _exec(
        self, command: str, deadline: float, *, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        # ensure_connected is idempotent and replaces a dead master, so a
        # long-lived recovery transport keeps working across master loss.
        await self._manager.ensure_connected(self._key, self._source, [])
        result = await self._manager.exec_command(
            self._key, command, timeout=_remaining(deadline), input_bytes=input_bytes,
        )
        if getattr(result, "timed_out", False):
            raise TimeoutError
        exit_code = getattr(result, "exit_code", None)
        # ssh's own failures (exit 255, a reset or dropped connection) come
        # back as a result; they say nothing about the far-side command.
        if type(exit_code) is not int or is_transient_ssh_failure(result):
            raise _ConnectionLost
        stdout = getattr(result, "stdout", "")
        stderr = getattr(result, "stderr", "")
        return (
            exit_code,
            stdout if isinstance(stdout, str) else "",
            stderr if isinstance(stderr, str) else "",
        )

    async def run_script(
        self, script: str, *, timeout: float = 60.0,
    ) -> tuple[int, str, str]:
        """Run a POSIX shell script fed over stdin rather than argv.

        The script is encoded inside the operation's deadline, so a script
        that cannot be encoded fails like any other command (value-free).
        """
        async def body(deadline: float) -> tuple[int, str, str]:
            return await self._run_until("sh -s", deadline, input_bytes=script.encode())

        return await self._bounded("command", timeout, body)

    async def path_exists(self, remote_path: str, *, timeout: float = _PATH_TIMEOUT) -> bool:
        """Whether ``remote_path`` (absolute, normalized) is a regular file.

        A connection failure raises :class:`SshTransportError`; it is never
        reported as a missing file.
        """
        path = checked_remote_path(remote_path)
        _rc, out, _err = await self.run(
            f"test -f {shlex.quote(path)} && echo __EXISTS__ || true",
            timeout=timeout,
        )
        return "__EXISTS__" in (out or "")

    async def _pin_destination(self) -> None:
        """Resolve the alias once and pin its destination on every connection."""
        if self._pinned:
            return
        await asyncio.to_thread(self._source.get_ssh_config)
        self._config = pinned_config(self._config, self._source.destination)
        self._key = _transport_key(self._config)
        self._pinned = True

    async def home_dir(self, *, timeout: float = _HOME_TIMEOUT) -> str:
        """The far-side home; a rebuilt transport also verifies the machine."""
        if self._home_dir is not None:
            return self._home_dir

        async def body(deadline: float) -> str:
            await self._pin_destination()
            return await self._read_home(deadline)

        return await self._bounded("home check", timeout, body)

    async def _read_home(self, deadline: float) -> str:
        """Read the far-side home and machine id; verify them when rebuilt.

        Both are validated exactly as printed: a leading space makes the home
        relative, a trailing space is kept, and only one trailing ``/`` is
        dropped. Errors never echo far-side output.
        """
        rc, out, err = await self._exec(_HOME_COMMAND, deadline)
        # Unverifiable is inconclusive for a recorded Host, a failure at launch.
        error = SshDestinationError if self._expected is not None else SshRemoteError
        if rc != 0:
            raise error(f"could not read the remote home ({remote_failure(rc, err)})")
        reply = parse_home_reply(out)
        if reply is None:
            raise error("could not read the remote home: the reply is malformed")
        raw_home, raw_machine_id = reply
        home = raw_home[:-1] if raw_home.endswith("/") and raw_home != "/" else raw_home
        if not _is_home(home):
            raise error(
                "the remote home is not an absolute, normalized directory below /"
            )
        machine_id = machine_id_of(raw_machine_id)
        if not machine_id:
            # Without it a record could not tell this machine from another
            # behind the same routing, so nothing is launched or inspected.
            raise error("the far side reports no readable, well-formed machine id")
        if self._expected is not None:
            if not self.remote_dir:
                raise SshDestinationError(
                    "the Session Host endpoint records no Session Host directory"
                )
            if self.remote_dir != ssh_remote_dir(home):
                raise SshDestinationError(
                    "the mesh SSH alias now reaches a different home directory "
                    "than the recorded Session Host's"
                )
            if self._expected[MACHINE_ID_KEY] != machine_id:
                raise SshDestinationError(
                    "the mesh SSH alias now reaches a machine with a different "
                    "machine id than the recorded Session Host's"
                )
        self._home_dir = home
        self._machine_id = machine_id
        return home

    async def push_file(
        self, local_path: str, remote_path: str, *, timeout: float = _COPY_TIMEOUT,
    ) -> None:
        """Atomically install ``local_path`` as a private (0600) far-side file.

        ``remote_path`` must be absolute and normalized, below a directory
        other than ``/`` (that directory is created and made ``0700``). The
        bytes land in a temporary file whose size and SHA-256 must match the
        local file before it is renamed into place; ``cat`` succeeds on a
        stream cut short, so without that check a truncated copy would be
        installed (and later reused as cached). A mismatch removes the
        temporary file and raises a value-free :class:`SshRemoteError`; the
        copy is never replayed. One ``timeout`` covers reading and hashing the
        local file and the copy.
        """
        path = checked_remote_path(remote_path)
        directory = posixpath.dirname(path)
        if directory == "/":
            raise ValueError("refusing to install a Session Host file directly below /")

        async def body(deadline: float) -> tuple[int, str, str]:
            payload, size, digest = await asyncio.to_thread(_read_and_digest, local_path)
            command = _sh_command(install_script(path, size, digest))
            return await self._run_until(command, deadline, input_bytes=payload)

        rc, _out, err = await self._bounded("bundle copy", timeout, body)
        if rc == COPY_CORRUPT_EXIT:
            raise SshRemoteError("mesh Session Host bundle copy did not arrive intact")
        if rc == COPY_UNVERIFIABLE_EXIT:
            raise SshRemoteError(
                "mesh Session Host bundle copy could not be verified: the far side "
                "has no SHA-256 tool"
            )
        if rc != 0:
            raise SshRemoteError(
                f"mesh Session Host bundle copy failed ({remote_failure(rc, err)})"
            )

    async def verify_file(
        self, local_path: str, remote_path: str, *, timeout: float = _PATH_TIMEOUT,
    ) -> bool:
        """Whether ``remote_path`` is a regular file identical to ``local_path``.

        Compares size and SHA-256 on the far side, so a cached bundle left
        truncated or altered is replaced rather than trusted. ``False`` when
        the file is absent or differs. A far side without a SHA-256 tool or a
        malformed reply raises a value-free :class:`SshRemoteError`; a
        connection failure raises :class:`SshTransportError` and is never read
        as "absent".
        """
        path = checked_remote_path(remote_path)

        async def body(deadline: float) -> tuple[int, str, str]:
            _payload, size, digest = await asyncio.to_thread(_read_and_digest, local_path)
            return await self._run_until(
                _sh_command(verify_script(path, size, digest)), deadline,
            )

        rc, out, err = await self._bounded("bundle check", timeout, body)
        if rc != 0:
            raise SshRemoteError(
                f"mesh Session Host bundle check failed ({remote_failure(rc, err)})"
            )
        # ssh-manager drops the reply's trailing newline; nothing else is trimmed.
        reply = out[:-1] if isinstance(out, str) and out.endswith("\n") else out
        if reply == VERIFY_UNVERIFIABLE:
            raise SshRemoteError(
                "mesh Session Host bundle check is impossible: the far side has no "
                "SHA-256 tool"
            )
        if reply not in (VERIFY_MATCH, VERIFY_MISMATCH):
            raise SshRemoteError("mesh Session Host bundle check reply is malformed")
        return reply == VERIFY_MATCH

    def ssh_config(self) -> SSHConfig:
        """Alias-level config, carrying the destination pins once connected.

        Each ``ssh -N`` forward still reads the profile itself (identity,
        proxy, ...), but the pinned ``HostName``/``Port`` options win.
        """
        return self._config

    def destination(self) -> dict[str, str]:
        """The pinned destination plus far-side machine id, once both are known."""
        if not self._pinned or self._machine_id is None:
            return {}
        if self._expected is not None:
            return dict(self._expected)
        return {**self._source.destination, MACHINE_ID_KEY: self._machine_id}

    def endpoint_extra(self) -> dict[str, Any]:
        extra: dict[str, Any] = {"mesh_host": self.host_alias}
        if self.remote_dir:
            extra["remote_dir"] = self.remote_dir
        destination = self.destination()
        if destination:
            extra["ssh_destination"] = destination
        return extra

    def reverse_forwards(self) -> list[str]:
        return list(self._reverse_forwards)

    async def aclose(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Finish cleanup that operations abandoned at their deadline.

        Bounded by ``timeout``; cleanup still running afterwards stays
        referenced until it settles. The transport's ControlMaster is left to
        ssh-manager, as before.
        """
        await self._cleanup.aclose(timeout)

    async def _bounded(
        self, what: str, timeout: float, body: Callable[[float], Awaitable[_T]],
    ) -> _T:
        """Run ``body(deadline)`` under one ``timeout``; normalize every failure.

        This module's own errors pass through unchanged; any other exception --
        ssh-manager ``ConnectionError``/``RuntimeError``, ``OSError``, an
        encoding error, a timeout, an ``ssh`` failure returned as a result --
        becomes a value-free :class:`SshTransportError` raised outside the
        handler, so neither ``__cause__`` nor ``__context__`` carries the
        original (whose message can hold the login user, host or raw ``ssh``
        output). The caller gets control back at the deadline even while
        ssh-manager is still reaping a cancelled ``ssh`` process; that cleanup
        is tracked for :meth:`aclose`. ``CancelledError`` is a
        ``BaseException`` and always propagates.
        """
        budget = max(timeout, 0.0)
        outcome = "failed"
        try:
            deadline = asyncio.get_running_loop().time() + budget
            return await self._cleanup.within(body(deadline), budget)
        except _OWN_ERRORS:
            raise
        except _ConnectionLost:
            outcome = "lost its SSH connection"
        except (TimeoutError, asyncio.TimeoutError):
            outcome = "timed out"
        except Exception:  # noqa: BLE001 -- normalized below, never chained
            pass
        raise SshTransportError(f"the mesh SSH Session Host {what} {outcome}")


def parse_home_reply(out: object) -> tuple[str, str] | None:
    """``(home, machine_id)`` lines exactly as the far side printed them.

    The reply is exactly the three lines :func:`home_command` prints: the
    home, the machine id (empty when unreadable) and the
    :data:`HOME_END_MARKER` line. Any other shape (truncated output, a missing
    or glued marker, a missing or extra line) is ``None``. Nothing is stripped
    here: the caller validates both values as received.
    """
    if not isinstance(out, str):
        return None
    body = out[:-1] if out.endswith("\n") else out
    if not body.endswith(f"\n{HOME_END_MARKER}"):
        return None
    lines = body[: -len(HOME_END_MARKER)].split("\n")
    if len(lines) == 3 and lines[2] == "":
        return lines[0], lines[1]
    return None


def _remaining(deadline: float) -> float:
    """Seconds left before ``deadline`` (event-loop time), never negative."""
    return max(deadline - asyncio.get_running_loop().time(), 0.0)


def ssh_token(value: object) -> bool:
    """An SSH alias or user name that cannot be read as an option.

    Non-empty, without whitespace or control characters, and not starting
    with ``-``.
    """
    return safe_token(value) and not str(value).startswith("-")


def _shell(target: SpawnTarget) -> str:
    shell = getattr(target, "ssh_shell", None)
    return (shell if isinstance(shell, str) and shell else "bash").strip().lower()


def far_side_ssh_supported(target: SpawnTarget) -> bool:
    """Whether ``target`` can run its Session Host on the far machine.

    True only for an unelevated ``ssh`` target with a valid host alias whose
    remote shell is a documented POSIX login shell, and
    whose auth hooks are a list that can all ride credential-relay
    supervisors (see :func:`plan_ssh_auth_hooks`). Windows shells, unknown or
    wrongly typed shells, malformed hooks, elevated targets and other target
    kinds keep a bridge-machine Host.
    """
    if getattr(target, "type", None) != "ssh" or not ssh_token(getattr(target, "host", None)):
        return False
    if getattr(target, "elevated", False):
        return False
    if getattr(target, "codespace", None) or getattr(target, "container", None):
        return False
    shell = getattr(target, "ssh_shell", None)
    if shell is not None and not isinstance(shell, str):
        return False
    shell = _shell(target)
    if shell in _WINDOWS_SHELLS or shell not in POSIX_LOGIN_SHELLS:
        return False
    hooks = getattr(target, "auth_hooks", None)
    if hooks is None:
        return True
    if not isinstance(hooks, (list, tuple)):
        return False
    return all(_classify_hook(hook).kind != "unsupported" for hook in hooks)


def ssh_remote_child_argv(command: str, target: SpawnTarget) -> list[str]:
    """Wrap the mesh child command in the target's POSIX login shell."""
    shell = _shell(target)
    if shell not in POSIX_LOGIN_SHELLS:
        raise ValueError("far-side SSH Session Host needs a POSIX login shell")
    return [shell, "-lc", command]


@dataclass(frozen=True)
class SshAuthPlan:
    """How resolved auth hooks map onto a far-side Session Host launch."""

    reverse_forwards: tuple[str, ...] = ()
    env: Mapping[str, str] | None = None
    dead_ports: tuple[int, ...] = ()
    unsupported_hooks: tuple[str, ...] = ()


@dataclass(frozen=True)
class _HookClass:
    """One auth hook classified: ``env-only``, ``relay`` or ``unsupported``."""

    kind: str
    name: str
    env: Mapping[str, str]
    port: int = 0


def _hook_env(value: object) -> dict[str, str] | None:
    """Hook environment as ``str -> str``, or ``None`` when malformed."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        return None
    env: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            return None
        if isinstance(item, bool) or not isinstance(item, (str, int)) or "\0" in str(item):
            return None
        env[key] = str(item)
    return env


def _unset_port(value: object) -> bool:
    return value is None or (type(value) is int and value == 0)


def _classify_hook(hook: object) -> _HookClass:
    """Classify one auth hook; malformed hooks are ``unsupported``, never raised.

    A missing, ``None`` or legacy ``0`` ``local_port`` forwards nothing (the
    topology default), and the same for ``remote_port`` means "same as
    ``local_port``". Any other port must be an ``int`` (not ``bool``) or a
    canonical decimal string in ``1..65535``; a malformed name, port or
    environment makes the hook unsupported and its environment is dropped.
    """
    from ..transport import RELAY_HOOK_NAME

    if not isinstance(hook, Mapping):
        return _HookClass("unsupported", "unknown", {})
    raw_name = hook.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else "unknown"
    env = _hook_env(hook.get("env"))
    if (raw_name is not None and not isinstance(raw_name, str)) or env is None:
        return _HookClass("unsupported", name, {})
    if _unset_port(hook.get("local_port")):
        return _HookClass("env-only", name, env)
    local_port = strict_port(hook.get("local_port"))
    raw_remote = hook.get("remote_port")
    remote_port = local_port if _unset_port(raw_remote) else strict_port(raw_remote)
    if local_port is None or remote_port is None:
        return _HookClass("unsupported", name, {})
    if name != RELAY_HOOK_NAME or remote_port != local_port:
        return _HookClass("unsupported", name, env)
    return _HookClass("relay", name, env, local_port)


def relay_spec_port(spec: object) -> int | None:
    """The port of a well-formed ``<port>:127.0.0.1:<port>`` relay spec."""
    if not isinstance(spec, str):
        return None
    parts = spec.split(":")
    if len(parts) != 3 or parts[1] != "127.0.0.1" or parts[0] != parts[2]:
        return None
    return strict_port(parts[0])


def plan_ssh_auth_hooks(
    hooks: Iterable[object],
    *,
    port_alive: Callable[[int], bool] | None = None,
) -> SshAuthPlan:
    """Map effective auth hooks to relay ``-R`` specs plus child environment.

    ``hooks`` should already be resolved to the live relay port (the mesh
    launch's ``_effective_auth_hooks``). Session Host relay supervisors speak
    the credential-relay protocol and bind ``<port>:127.0.0.1:<port>``, so only
    the credential-relay hook with matching ports can ride them; any other
    port-forwarding hook -- and any malformed hook (non-mapping, wrongly typed
    name, a port that is not an ``int``/canonical decimal in ``1..65535``, or
    a malformed environment) -- is reported in ``unsupported_hooks`` so the
    caller keeps a bridge-machine Host; nothing here raises on hook content.
    Hook environment is returned for the caller to embed in the child
    command, since the Host does not forward the spawn ``env``; a malformed
    hook's environment is never merged.
    """
    if port_alive is None:
        from ..transport import _check_port_alive
        port_alive = _check_port_alive
    specs: list[str] = []
    env: dict[str, str] = {}
    dead: list[int] = []
    unsupported: list[str] = []
    for hook in hooks:
        classified = _classify_hook(hook)
        env.update(classified.env)
        if classified.kind == "unsupported":
            unsupported.append(classified.name)
        elif classified.kind == "relay":
            if not port_alive(classified.port):
                dead.append(classified.port)
            else:
                spec = f"{classified.port}:127.0.0.1:{classified.port}"
                if spec not in specs:
                    specs.append(spec)
    return SshAuthPlan(tuple(specs), env, tuple(dead), tuple(unsupported))


def _is_remote_path(path: object) -> bool:
    """Whether :func:`checked_remote_path` accepts ``path`` unchanged."""
    try:
        return checked_remote_path(path) == path
    except ValueError:
        return False


def _is_home(home: str) -> bool:
    """A usable far-side home: absolute, normalized and never ``/`` itself.

    A home of ``/`` would put the Host's state directly below the filesystem
    root (``/.cache/...``), outside any per-user directory.
    """
    return _is_remote_path(home)


def ssh_remote_dir(home: str) -> str:
    """Per-user ``0700`` bundle/log directory below a remote home."""
    if not _is_home(home):
        raise ValueError("a Session Host directory needs a home below /")
    return f"{home}/{REMOTE_DIR_SUFFIX}"


def ssh_connection_key(config: SSHConfig) -> str:
    """Connection identity that keeps a raw unset port apart from port 22."""
    # connection_identity normalizes an unset port to 22, but an unset port
    # lets the SSH profile choose (for example 2222) while an explicit 22
    # overrides it: those can be different machines, so keep them apart.
    if config.port is None:
        port = "profile"
    else:
        checked = strict_port(config.port) if type(config.port) is int else None
        if checked is None:
            raise SshEndpointError("the mesh SSH connection port is not a valid TCP port")
        port = str(checked)
    return f"{config.connection_identity}:port={port}"


def _transport_key(config: SSHConfig) -> str:
    return f"{_KEY_PREFIX}{config.ssh_target}:{ssh_connection_key(config)}"


def _endpoint_text(value: object, field: str) -> str | None:
    """An optional single-line string field; malformed is :class:`SshEndpointError`."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or any(c in value for c in "\0\r\n"):
        raise SshEndpointError(f"the mesh SSH endpoint field {field} is malformed")
    return value


def _endpoint_fields(endpoint: object) -> dict[str, Any]:
    """The transport fields of a ``kind="ssh"`` endpoint, strictly validated.

    Raises :class:`SshEndpointError` (inconclusive, a ``ValueError`` too)
    naming the malformed field, never its value.
    """
    if not isinstance(endpoint, Mapping) or endpoint.get("kind") != "ssh":
        raise SshEndpointError("endpoint is not a mesh SSH Session Host endpoint")
    ssh = endpoint.get("ssh")
    if not isinstance(ssh, Mapping):
        raise SshEndpointError("the mesh SSH endpoint field ssh is malformed")
    if not ssh_token(ssh.get("host_alias")):
        raise SshEndpointError("the mesh SSH endpoint field ssh.host_alias is malformed")
    user = ssh.get("user")
    if user is not None and not ssh_token(user):
        raise SshEndpointError("the mesh SSH endpoint field ssh.user is malformed")
    port = ssh.get("port")
    if port is not None:
        port = strict_port(port)
        if port is None:
            raise SshEndpointError("the mesh SSH endpoint field ssh.port is malformed")
    forwards = endpoint.get("reverse_forwards")
    if forwards is None:
        forwards = []
    if not isinstance(forwards, list) or any(relay_spec_port(spec) is None for spec in forwards):
        raise SshEndpointError("the mesh SSH endpoint field reverse_forwards is malformed")
    remote_dir = endpoint.get("remote_dir")
    if remote_dir not in (None, "") and not _is_remote_path(remote_dir):
        raise SshEndpointError("the mesh SSH endpoint field remote_dir is malformed")
    return {
        "host_alias": str(ssh["host_alias"]),
        "user": user,
        "port": port,
        "config_file": _endpoint_text(ssh.get("config_file"), "ssh.config_file"),
        "reverse_forwards": list(forwards),
        "remote_dir": remote_dir or None,
        "expected_destination": endpoint.get("ssh_destination"),
    }


def ssh_transport_from_endpoint(
    endpoint: object, *, manager: ConnectionManager | None = None,
) -> MeshSshTransport:
    """Rebuild the mesh transport recorded in a ``kind="ssh"`` endpoint.

    Every connection field is validated here: a wrongly typed or out-of-range
    alias, user, port (an ``int``, not ``bool``, or a canonical decimal string
    in ``1..65535``), config file, relay spec or Host directory raises
    :class:`SshEndpointError`, which is inconclusive. The transport only
    connects to the destination the endpoint recorded; a missing destination
    record, a missing Host directory or any drift surfaces as
    :class:`SshDestinationError` on first use, so recovery classifies it as
    inconclusive too.
    """
    fields = _endpoint_fields(endpoint)
    transport = MeshSshTransport(
        fields["host_alias"],
        user=fields["user"],
        port=fields["port"],
        config_file=fields["config_file"],
        reverse_forwards=fields["reverse_forwards"],
        manager=manager,
        expected_destination=fields["expected_destination"],
    )
    transport.remote_dir = fields["remote_dir"]
    return transport
