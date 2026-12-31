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
directory. The far side is verified once per transport, single-flight, and
the identity stored first is immutable: a concurrent or later reply naming
another machine is refused, never stored. Once verified, the identity is
never trusted across connections:
every later command carries :func:`~.ssh_remote_scripts.identity_guard`, which re-checks the
machine id and home in the same remote invocation, so neither a replacement
ControlMaster nor a fresh per-command connection (when ssh-manager cannot
multiplex) can run a command on another machine behind unchanged routing.

Paths: every far-side path is absolute and normalized
(:func:`~.ssh_destination.checked_remote_path`) and shell-quoted; a file is
installed only over a non-directory, non-symlink path. Far-side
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
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from remote_login_shell import POSIX_LOGIN_SHELLS
from ssh_manager import (
    ConnectionManager,
    MultiplexMode,
    SSHConfig,
    SSHProfileSource,
    detect_platform,
    get_default_manager,
    is_transient_ssh_failure,
)
from ssh_manager.connection_info import GuardedInputUnavailable, InputAdmission
from ssh_manager.generated_profile import GeneratedHostProfile, RetainedGeneratedProfile

from .deferred_cleanup import CLOSE_TIMEOUT, DeferredCleanup
from .ssh_destination import (
    MACHINE_ID_KEY,
    PinnedProfileSource,
    SshDestinationError,
    SshEndpointError,
    SshTransportError,
    checked_pin_options,
    checked_profile_name,
    checked_remote_path,
    machine_id_of,
    parse_destination,
    pinned_config,
    profile_alias,
    recorded_destination,
    remote_failure,
    strict_port,
)

from .ssh_remote_scripts import (
    COPY_CORRUPT_EXIT,
    COPY_DESTINATION_EXIT,
    COPY_UNVERIFIABLE_EXIT,
    HOME_COMMAND,
    VERIFY_MATCH,
    VERIFY_MISMATCH,
    VERIFY_UNVERIFIABLE,
    identity_guard,
    identity_mismatch,
    install_script,
    is_home,
    is_remote_path,
    parse_home_reply,
    read_and_digest,
    sh_command,
    verify_script,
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
#: ``expected_destination`` default: a launch, which records the destination.
_LAUNCH: Any = object()
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_T = TypeVar("_T")


class SshRemoteError(RuntimeError):
    """The far side answered, but not usably (value-free).

    A launch that finds no usable home or machine id, or a failed bundle
    copy. Messages report the exit status and whether stderr was present,
    never far-side output.
    """


#: Errors this module raises itself, already value-free and unchained.
_OWN_ERRORS = (SshDestinationError, SshRemoteError, GuardedInputUnavailable)


class _ConnectionLost(Exception):
    """ssh-manager returned an ``ssh`` failure as a command result."""


class MeshSshTransport:
    """OpenSSH :class:`RemoteTransport` into one machine-mesh SSH profile.

    It takes only the profile name (``host_alias``), and every ``ssh`` it
    starts targets that bare alias, as in ``ssh borealis``: the profile
    decides the login user, port and config file.
    """

    boundary = "ssh"
    guards_launch_input = True

    def __init__(
        self,
        host_alias: str,
        *,
        reverse_forwards: Iterable[str] | None = None,
        manager: ConnectionManager | None = None,
        source: Any | None = None,
        expected_destination: object = _LAUNCH,
        generated: GeneratedHostProfile | None = None,
        generated_identity: tuple[str, str] | None = None,
    ) -> None:
        # Only an SSH profile name, as in ``ssh borealis``: the profile decides
        # the login user, port and config, so none can be supplied here.
        if not profile_alias(host_alias):
            raise ValueError("a mesh SSH connection takes only an SSH profile name")
        self._config = SSHConfig(host_alias=host_alias)
        rebuilt = expected_destination is not _LAUNCH
        self._expected = parse_destination(expected_destination) if rebuilt else None
        self._selected_generated = generated
        self._generated: RetainedGeneratedProfile | None = None
        self._profile_needs_restore = False
        self._retained_profile_cleanup: list[RetainedGeneratedProfile] = []
        self._generated_identity = generated_identity
        self._source: PinnedProfileSource | RetainedGeneratedProfile
        if generated is not None:
            if generated.alias != host_alias or source is not None or rebuilt or reverse_forwards:
                raise SshDestinationError("Generated mesh profile does not match its invocation")
            self._generated = RetainedGeneratedProfile(generated)
            self._source = self._generated
            self._config = self._generated.ssh_config(forwarding=True)
            self._manager = manager or ConnectionManager(
                replace(detect_platform(), mode=MultiplexMode.DIRECT),
            )
        else:
            self._source = PinnedProfileSource(
                source or SSHProfileSource(
                    host_alias=host_alias, resolve_timeout=_RESOLVE_TIMEOUT,
                ),
                requested=self._config,
                expected=self._expected,
                require_expected=rebuilt,
            )
            self._manager = manager or get_default_manager()
        # A key distinct from the interactive mesh path's alias key: sharing it
        # would make ensure_connected tear down that master's -R forwards. Once
        # the destination is pinned the key covers it too, so transports for
        # different machines behind one alias never share a master.
        self._key = _transport_key(self._config)
        self._pinned = generated is not None
        self._reverse_forwards = list(reverse_forwards or [])
        if any(relay_spec_port(spec) is None for spec in self._reverse_forwards):
            raise ValueError("mesh SSH Session Host reverse forwards must be relay specs")
        #: ``(home, machine id)`` the far side reported first; stored once and
        #: never replaced (see :meth:`_establish`).
        self._identity: tuple[str, str] | None = None
        self._establish_lock = asyncio.Lock()
        self._cleanup = DeferredCleanup()
        self._forwards: set[Callable[[], Awaitable[None]]] = set()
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
        before_input: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[int, str, str]:
        """Run ``command`` on the far side within ``timeout`` seconds overall.

        Raises :class:`SshDestinationError` when the alias cannot be resolved,
        when the far side has no usable home or machine id or, for a rebuilt
        transport, no longer reaches the recorded machine (read once, before
        the first command, within the same deadline), and whenever the
        connection a command runs on reaches another machine id or home
        (checked by every command, see :func:`~.ssh_remote_scripts.identity_guard`).
        :class:`SshTransportError` when the connection or command fails
        or the deadline passes. An ``ssh`` failure that ssh-manager returns as
        a result (exit 255, or a nonzero exit with a dropped-connection
        message) is such a connection failure, not the command's own answer.
        """
        return await self._bounded(
            "command", timeout,
            lambda deadline: self._run_until(command, deadline, input_bytes=input_bytes, before_input=before_input),
        )

    async def _run_until(
        self, command: str, deadline: float, *, input_bytes: bytes | None = None,
        before_input: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[int, str, str]:
        await self._establish(deadline)
        return await self._exec(command, deadline, input_bytes=input_bytes, guarded=True, before_input=before_input)

    async def _establish(self, deadline: float) -> tuple[str, str]:
        """Pin the destination and verify the far side, once per transport.

        Single-flight: concurrent first uses wait for one verification instead
        of each reading the far side, so two connections that reach different
        machines cannot both become "the" identity. The identity stored first
        is immutable for the transport's lifetime; a caller that waited uses
        it, and its command is refused by the identity guard if its own
        connection reaches another machine. A failed verification stores
        nothing, so the next caller verifies afresh.
        """
        self._restore_generated_profile()
        if self._identity is None:
            async with self._establish_lock:
                if self._identity is None:
                    await self._pin_destination()
                    await self._read_home(deadline)
        if self._identity is None:  # pragma: no cover -- _read_home stores or raises
            raise SshDestinationError("the mesh SSH far side was not verified")
        return self._identity

    async def _exec(
        self,
        command: str,
        deadline: float,
        *,
        input_bytes: bytes | None = None,
        guarded: bool = False,
        before_input: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[int, str, str]:
        """Run one far-side command; ``guarded`` prefixes :func:`~.ssh_remote_scripts.identity_guard`.

        The verified identity is never trusted across connections: the master
        this runs on may be a replacement for one that died, or (without
        multiplexing) a fresh connection, and either can reach another machine
        behind unchanged routing. So every command after verification checks
        the machine id and home in the same remote invocation.
        """
        if guarded:
            if self._identity is None:
                raise SshDestinationError("the mesh SSH far side was not verified")
            home, machine_id = self._identity
            command = f"{identity_guard(machine_id, home)}\n{command}"
        # ensure_connected is idempotent and replaces a dead master, so a
        # long-lived recovery transport keeps working across master loss. The
        # shared manager's own logs, launches and errors for this key stay
        # value-free (its ``redact_diagnostics`` policy, sticky for the key).
        cleanup = {"retry_retired_direct": True} if self._generated is not None else {}
        await self._manager.ensure_connected(
            self._key, self._source, [], redact_diagnostics=True, **cleanup,
        )
        admission: InputAdmission = {"before_input": before_input} if before_input is not None else {}
        result = await self._manager.exec_command(
            self._key, command, timeout=_remaining(deadline), input_bytes=input_bytes,
            redact_diagnostics=True, **admission,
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
        out = stdout if isinstance(stdout, str) else ""
        err = stderr if isinstance(stderr, str) else ""
        if guarded and identity_mismatch(exit_code, err):
            raise SshDestinationError(
                "the mesh SSH connection now reaches a different machine or home "
                "than the one verified"
            )
        return exit_code, out, err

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
        """Resolve the alias once and pin its destination on every connection.

        A rebuilt transport pins the destination its endpoint recorded (the
        resolved one must match it, see :class:`PinnedProfileSource`), so its
        exported config derives from the single recorded copy.
        """
        if self._pinned:
            return
        await asyncio.to_thread(self._source.get_ssh_config)
        destination = self._expected if self._expected is not None else self._source.destination
        self._config = pinned_config(self._config, destination)
        self._key = _transport_key(self._config)
        self._pinned = True

    async def home_dir(self, *, timeout: float = _HOME_TIMEOUT) -> str:
        """The far-side home; a rebuilt transport also verifies the machine.

        Verified once (see :meth:`_establish`); later calls return the home
        stored first without reading the far side again.
        """
        if self._identity is not None:
            return self._identity[0]

        async def body(deadline: float) -> str:
            return (await self._establish(deadline))[0]

        return await self._bounded("home check", timeout, body)

    async def _read_home(self, deadline: float) -> str:
        """Read the far-side home and machine id; verify them when rebuilt.

        The reply becomes the identity every later command re-checks through
        :func:`~.ssh_remote_scripts.identity_guard`. It is stored only when
        none is: a reply differing from the stored identity is refused
        (value-free) and never replaces it. Called only from
        :meth:`_establish`, which serializes first use.

        Both are validated exactly as printed: a leading space makes the home
        relative, a trailing space is kept, and only one trailing ``/`` is
        dropped. Errors never echo far-side output.
        """
        rc, out, err = await self._exec(HOME_COMMAND, deadline)
        # Unverifiable is inconclusive for a recorded Host, a failure at launch.
        error = SshDestinationError if self._expected is not None else SshRemoteError
        if rc != 0:
            raise error(f"could not read the remote home ({remote_failure(rc, err)})")
        reply = parse_home_reply(out)
        if reply is None:
            raise error("could not read the remote home: the reply is malformed")
        raw_home, raw_machine_id = reply
        home = raw_home[:-1] if raw_home.endswith("/") and raw_home != "/" else raw_home
        if not is_home(home):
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
        identity = (home, machine_id)
        if self._generated_identity is not None and identity != self._generated_identity:
            raise SshDestinationError("Generated mesh profile reached a different recorded target")
        if self._identity is not None and self._identity != identity:
            raise SshDestinationError(
                "the mesh SSH far side differs from the identity this transport "
                "verified first"
            )
        self._identity = identity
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
            payload, size, digest = await asyncio.to_thread(read_and_digest, local_path)
            command = sh_command(install_script(path, size, digest))
            return await self._run_until(command, deadline, input_bytes=payload)

        rc, _out, err = await self._bounded("bundle copy", timeout, body)
        if rc == COPY_CORRUPT_EXIT:
            raise SshRemoteError("mesh Session Host bundle copy did not arrive intact")
        if rc == COPY_UNVERIFIABLE_EXIT:
            raise SshRemoteError(
                "mesh Session Host bundle copy could not be verified: the far side "
                "has no SHA-256 tool"
            )
        if rc == COPY_DESTINATION_EXIT:
            raise SshRemoteError(
                "mesh Session Host bundle copy destination is a directory or symlink"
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
            _payload, size, digest = await asyncio.to_thread(read_and_digest, local_path)
            return await self._run_until(
                sh_command(verify_script(path, size, digest)), deadline,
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
        """The bare profile alias, carrying the destination pins once connected.

        The generated route instead supplies its retained copy as ``-F``.
        On the legacy route, this is the control master's config. The profile
        source is refused unless it returns exactly the requested alias (see
        :func:`~.ssh_destination.supported_profile`), so an endpoint serialized
        from it rebuilds the same connection. Its SSH target is the alias
        alone (no login user, port or config file); each ``ssh -N`` forward
        still reads the profile itself (identity, proxy, ...) through the
        alias, and the pinned ``HostName``/``Port``/``User``/``HostKeyAlias``
        options win.
        """
        self._restore_generated_profile()
        if self._generated is not None:
            return self._generated.ssh_config(forwarding=True)
        return self._config

    async def ensure_route(self) -> None:
        """Check the command-side route; the new forward must authenticate separately."""
        if self._generated is not None:
            await self.home_dir()

    async def verify_generated_resolution(self, profile: GeneratedHostProfile, *, timeout: float) -> None:
        """Check the current owner export and the far identity without replacing the pinned route."""
        if self._identity is None or self._selected_generated is None or profile != self._selected_generated:
            raise SshDestinationError("Generated mesh route no longer matches the original admission")
        status, _out, _err = await self.run("true", timeout=timeout)
        if status != 0:
            raise SshDestinationError("Generated mesh route's far identity could not be rechecked")

    @property
    def requires_forward_identity(self) -> bool:
        return self._generated is not None

    def destination(self) -> dict[str, str]:
        """The pinned destination plus far-side machine id, once both are known."""
        if not self._pinned or self._identity is None:
            return {}
        if self._expected is not None:
            return dict(self._expected)
        return {**self._source.destination, MACHINE_ID_KEY: self._identity[1]}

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

    def hold_forward(self, close: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        self._forwards.add(close)
        return lambda: self._forwards.discard(close)

    def _restore_generated_profile(self) -> None:
        if not self._profile_needs_restore:
            return
        if self._cleanup.admission_blocked:
            raise SshTransportError("the mesh SSH profile is retiring")
        assert self._selected_generated is not None
        restored = RetainedGeneratedProfile(self._selected_generated)
        try:
            config = restored.ssh_config(forwarding=True)
        except BaseException:
            restored.close()
            raise
        self._generated = self._source = restored
        self._config, self._key = config, _transport_key(config)
        self._profile_needs_restore = False

    async def close_generated_profile_for_end(self) -> None:
        """Close scratch copies; only the same immutable profile can be restored on retry."""
        if self._generated is not None and not self._profile_needs_restore:
            await self._manager.disconnect(self._key, redact_diagnostics=True, require_exit=True)
            self._retained_profile_cleanup.append(self._generated)
            self._profile_needs_restore = True
        for profile in tuple(self._retained_profile_cleanup):
            await asyncio.to_thread(profile.close)
            self._retained_profile_cleanup.remove(profile)

    async def aclose(
        self, timeout: float = CLOSE_TIMEOUT, *, before_profile_close: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Finish cleanup that operations abandoned at their deadline.

        Return whether cleanup settled within ``timeout``. Unfinished cleanup
        stays referenced until it settles. The transport's ControlMaster is
        left to ssh-manager, as before.
        """
        if self._generated is None:
            await self._cleanup.aclose(timeout)
            return self._cleanup.pending == 0
        async def settle() -> None:
            for close in tuple(self._forwards):
                await close()
            if before_profile_close is not None:
                await before_profile_close()
            await self.close_generated_profile_for_end()

        return await self._cleanup.retire(settle, timeout)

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


def _remaining(deadline: float) -> float:
    """Seconds left before ``deadline`` (event-loop time), never negative."""
    return max(deadline - asyncio.get_running_loop().time(), 0.0)


def _shell(target: SpawnTarget) -> str:
    shell = getattr(target, "ssh_shell", None)
    return (shell if isinstance(shell, str) and shell else "bash").strip().lower()


def far_side_ssh_supported(target: SpawnTarget) -> bool:
    """Whether ``target`` can run its Session Host on the far machine.

    True only for an unelevated ``ssh`` target whose host is an SSH profile
    name (:func:`~.ssh_destination.profile_alias`), whose remote shell is a
    documented POSIX login shell, and whose auth hooks are a list that can all
    ride credential-relay supervisors (see :func:`plan_ssh_auth_hooks`). Windows shells, unknown or
    wrongly typed shells, malformed hooks, elevated targets and other target
    kinds keep a bridge-machine Host.
    """
    if getattr(target, "type", None) != "ssh" or not profile_alias(getattr(target, "host", None)):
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


def ssh_remote_dir(home: str) -> str:
    """Per-user ``0700`` bundle/log directory below a remote home."""
    if not is_home(home):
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


def _endpoint_fields(endpoint: object) -> dict[str, Any]:
    """The transport fields of a ``kind="ssh"`` endpoint, strictly validated.

    The recorded ``ssh_destination`` is the single source of the machine: it
    is parsed here, the SSH target is only the recorded profile alias (a
    legacy ``ssh.user``/``ssh.port`` must agree with the destination and is
    then ignored, see :func:`.checked_profile_name`), and the serialized pins
    must be exactly the ones it derives (see :func:`.checked_pin_options`).
    Raises :class:`SshEndpointError` (inconclusive, a ``ValueError`` too)
    naming the malformed field, never its value.
    """
    if not isinstance(endpoint, Mapping) or endpoint.get("kind") != "ssh":
        raise SshEndpointError("endpoint is not a mesh SSH Session Host endpoint")
    destination = recorded_destination(endpoint.get("ssh_destination"))
    ssh = endpoint.get("ssh")
    if not isinstance(ssh, Mapping):
        raise SshEndpointError("the mesh SSH endpoint field ssh is malformed")
    alias = checked_profile_name(ssh, destination)
    forwards = endpoint.get("reverse_forwards")
    if forwards is None:
        forwards = []
    if not isinstance(forwards, list) or any(relay_spec_port(spec) is None for spec in forwards):
        raise SshEndpointError("the mesh SSH endpoint field reverse_forwards is malformed")
    remote_dir = endpoint.get("remote_dir")
    if remote_dir not in (None, "") and not is_remote_path(remote_dir):
        raise SshEndpointError("the mesh SSH endpoint field remote_dir is malformed")
    checked_pin_options(ssh.get("extra_options"), destination)
    return {
        "host_alias": alias,
        "reverse_forwards": list(forwards),
        "remote_dir": remote_dir or None,
        "expected_destination": destination,
    }


def ssh_transport_from_endpoint(
    endpoint: object, *, manager: ConnectionManager | None = None,
) -> MeshSshTransport:
    """Rebuild the mesh transport recorded in a ``kind="ssh"`` endpoint.

    Every connection field is validated here: an alias that is not an SSH
    profile name, a legacy user or port (an ``int``, not ``bool``, or a
    canonical decimal string in ``1..65535``) that disagrees with the recorded
    destination, a config file, relay spec or Host directory raises
    :class:`SshEndpointError`, which is inconclusive, as does a missing or
    malformed destination record or serialized pins that disagree with it.
    The rebuilt transport targets the bare alias.
    The transport only connects to the destination the endpoint recorded and
    derives its pins from that record; a missing Host directory or any drift
    surfaces as :class:`SshDestinationError` on first use, so recovery
    classifies it as inconclusive too.
    """
    fields = _endpoint_fields(endpoint)
    transport = MeshSshTransport(
        fields["host_alias"],
        reverse_forwards=fields["reverse_forwards"],
        manager=manager,
        expected_destination=fields["expected_destination"],
    )
    transport.remote_dir = fields["remote_dir"]
    return transport
