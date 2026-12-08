"""Far-side mesh SSH Session Host spawner: guarded, value-free fresh launch.

:class:`MeshSshSpawner` reuses :class:`CodeSpaceSpawner`'s bundle shipping,
detached launch, forwarding and Host-owned stop, and changes only what a
persistent mesh machine needs:

* **Fresh launch only.** A launch first runs one read-only probe and refuses
  -- raising :class:`RemoteSpawnCleanupPendingError` -- unless the far side
  shows a Linux boot id, a readable pid 1 and the full ``/proc`` view the
  verified stop needs to confirm an exit (:func:`.remote_stop.procfs_view_command`),
  and no earlier launch's authority file exists for the session. Relaunching
  over an earlier launch is not supported here. The launch command itself
  never deletes an existing authority file either: it exits
  :data:`~.spawner.STATE_EXISTS_EXIT`, starting nothing, when one appeared
  after the probe. An unreachable machine, a drifted destination or
  unparseable output refuses too.
* **Durable admission.** A detached launch outlives the bridge, so the caller
  supplies ``launch_admission``: it holds the session's launch lock from the
  probe until the launched Host is indexed, and ``launch_admission`` checks
  (through the launch fence) that the session still has no index row and an
  unchanged owner generation before it durably records the ``(session,
  nonce)`` submission. It runs just before the launch command is sent and
  raises to refuse it. Without it the spawner refuses to launch.
* **Private state directory.** The authority file's directory, like the
  bundle cache, must be one no other account could replace, nor any
  directory or symlink on the way to it: the probe checks it read-only (an
  absent authority file proves nothing in a directory another account could
  swap), and it is created ``0700`` before the launch is admitted.
* **No credential relays yet.** A relay's reverse forward runs on its own SSH
  connection, which the per-command machine-identity guard cannot check, so a
  launch that would carry one is refused before any SSH call (see
  :data:`RELAYS_UNSUPPORTED`).
* **Value-free diagnostics.** ssh and far-side output can carry the login
  user, destination, remote home or machine identity. Every error this
  spawner raises is detached from any cause or context, and keeps its text
  only for the spawner's own typed errors (see :func:`_launch_failure`);
  the forward it starts logs and raises without them
  (``redact_ssh_diagnostics``), and the Host log never leaves the far side.
* **Verified bundle.** A bundle already on the far side is trusted only once
  its directory and every ancestor are safe from other accounts, and the
  bundle, owned by the account and not a symlink or hard link, matches the
  local size and SHA-256.

Stopping a launch that failed after the Host started (and
:meth:`~CodeSpaceSpawner.abort_spawned`) is inherited: the Host-owned verified
stop (:mod:`.remote_stop`), which retires the authority file only once the far
side proves the launch gone. The bridge sends no signal of its own.

Entry point: :func:`build_ssh_spawner`, which the far-side wiring in session
start consumes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, NoReturn, cast

from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION
from remote_login_shell import wrap_login_shell
from ssh_manager.redaction import raise_detached

from .deferred_cleanup import DeferredCleanup
from .endpoints import CredentialRelayReadinessError
from .remote_stop import parse_procfs_view, procfs_view_command
from .spawner import (
    CodeSpaceSpawner,
    RemoteLaunchStageError,
    RemoteSpawnCleanupPendingError,
    SpawnedHost,
)
from .ssh_destination import (
    SshDestinationError,
    SshEndpointError,
    SshTransportError,
    SshTransportTimeout,
)
from .ssh_probe import parse_authority, probe_host, remote_failure
from .ssh_remote_scripts import (
    DIRECTORY_SAFE,
    DIRECTORY_UNSAFE,
    private_directory_check,
    private_directory_script,
    sh_command,
)
from .ssh_transport import (
    MeshSshTransport,
    far_side_ssh_supported,
    ssh_login_shell,
    ssh_remote_dir,
)

if TYPE_CHECKING:
    from ..spawn_target import SpawnTarget
    from .host_index import HostRecord

log = logging.getLogger("agent-bridge.session-host.ssh-spawner")

#: Checks the session is still unindexed under the caller's launch lock and
#: durably records a ``(session_id, nonce)`` launch submission before it is
#: sent, raising to refuse it (see the module docstring).
LaunchAdmission = Callable[[str, str], Awaitable[None]]

#: Why a mesh launch carrying credential-relay reverse forwards is refused: a
#: relay rides its own SSH connection, and nothing yet proves that connection
#: reaches the machine the transport verified, so the bridge's credential
#: relay could be exposed to another server.
RELAYS_UNSUPPORTED = (
    "credential relays are not supported for mesh SSH Session Hosts yet"
)
#: Default bound for :meth:`MeshSshSpawner.aclose`.
CLOSE_TIMEOUT = 20.0
_POLL_INTERVAL = 0.5
#: One deadline for a whole prelaunch inspection: resolving the remote home,
#: the probe and the ``/proc`` view check.
INSPECT_TIMEOUT = 45.0
_STATE_READ_TIMEOUT = 15.0


class MeshReadyTimeout(TimeoutError):
    """The launched Host published no valid ready state within ``ready_timeout``."""


#: The spawner's own errors, matched by exact type: their text is written by
#: the bridge (session ids, value-free transport outcomes), so they keep it
#: and their type. A :class:`RemoteLaunchStageError` is rendered from its
#: fields instead (:meth:`~.spawner.RemoteLaunchStageError.value_free`): the
#: base spawner raises it with far-side output too. Anything else --
#: including a subclass of one of these (whose ``value_free`` or text another
#: module controls) or an error a callback raises with similar wording -- is
#: redacted.
_VALUE_FREE = frozenset({
    RemoteSpawnCleanupPendingError, CredentialRelayReadinessError,
    MeshReadyTimeout, SshDestinationError, SshEndpointError, SshTransportError,
})


def _launch_failure(exc: Exception) -> Exception:
    """A value-free stand-in for a failed mesh launch (see :data:`_VALUE_FREE`).

    The base spawner re-raises ssh-manager errors (login user, destination,
    raw stderr) and callbacks may raise backend output; callers record
    ``str(exc)`` in event logs and retry markers. A transport timeout
    (:class:`SshTransportTimeout`) is reported as a ``TimeoutError``.
    """
    if type(exc) is RemoteLaunchStageError:
        return exc.value_free()
    if isinstance(exc, SshTransportTimeout):
        return TimeoutError("the mesh SSH Session Host launch timed out")
    if type(exc) in _VALUE_FREE:
        return type(exc)(str(exc))
    if isinstance(exc, TimeoutError):
        return TimeoutError("the mesh SSH Session Host launch timed out")
    kind = ConnectionError if isinstance(exc, OSError) else RuntimeError
    return kind(f"the mesh SSH Session Host launch failed ({type(exc).__name__})")


async def _raise_detached(error: Exception) -> NoReturn:
    """Raise ``error`` detached, from the task's ordinary resume path.

    A failure that reached the running task through a throw (a failed
    future, a cancellation) unwinds the rest of the way through that throw,
    and CPython chains the exception every awaiting frame is handling onto
    whatever unwinds past it -- after :func:`raise_detached` cleared it.
    Resuming once first (as :func:`ssh_manager.redaction.redacted_call`
    does) raises ``error`` through the ordinary path instead. Every error
    an async function here raises goes through this.
    """
    await asyncio.sleep(0)
    raise_detached(error)


def _ready_state(out: object, session_id: str, nonce: str) -> dict[str, Any] | None:
    """The Host's published receipt for this launch once it runs, else None.

    The far-side text is parsed as written (never stripped first). The receipt
    must be a version-2 authority with the full process identity the verified
    stop needs (:func:`.ssh_probe.parse_authority`), name this launch's nonce,
    be ``running``, run under the ``acp`` lifetime policy the launch requested
    (the only policy the verified stop may terminate), and publish the
    protocol version the bundle preflight accepted. A partial, corrupt or
    too deeply nested file keeps the launch waiting instead of raising
    mid-launch.
    """
    if not isinstance(out, str) or not out:
        return None
    try:
        data = json.loads(out)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or type(data.get("pid")) is not int:
        return None
    try:
        authority = parse_authority(data, session_id)
    except ValueError:
        return None
    protocol = data.get("protocol_version")
    if (
        authority.nonce != nonce or authority.state != "running"
        or data.get("lifetime_policy") != "acp"
        or type(protocol) is not int or protocol != PROTOCOL_VERSION
    ):
        return None
    return data


def _directory_reply(rc: int, out: object) -> str | None:
    """``"safe"``/``"unsafe"`` for a private-directory script's reply, else None."""
    # The reply is read raw: one trailing newline aside, it must be exact.
    reply = out[:-1] if isinstance(out, str) and out.endswith("\n") else out
    if rc != 0:
        return None
    return {DIRECTORY_SAFE: "safe", DIRECTORY_UNSAFE: "unsafe"}.get(cast(str, reply))


class MeshSshSpawner(CodeSpaceSpawner):
    """:class:`CodeSpaceSpawner` for POSIX mesh SSH hosts (see the module docstring)."""

    #: Its forward and credential relays log and raise value-free (no ssh
    #: argv, destination or stderr), and a relay failure is logged by stage.
    redact_ssh_diagnostics = True
    #: A mesh Host outlives the bridge: a launch never deletes an existing
    #: authority file (see :func:`~.spawner.build_remote_launch`).
    replace_launch_state = False

    def __init__(
        self, *args: Any, launch_admission: LaunchAdmission | None = None,
        launch_shell: str = "bash", **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._launch_admission = launch_admission
        #: The target's validated POSIX login shell, which runs the launch.
        self.launch_shell = launch_shell
        #: Tracks cancellation cleanup that outlived one of this spawner's
        #: deadlines (see :class:`DeferredCleanup`); :meth:`aclose` drains it.
        self._cleanup = DeferredCleanup()

    def _preflight_command(self, remote_bundle: str) -> str:
        """The support check, under the same login shell (and ``python3``) as the launch."""
        return wrap_login_shell(super()._preflight_command(remote_bundle), self.launch_shell)

    def _relay_specs(self) -> list[str]:
        """Credential-relay specs from the spawner and its transport (see :meth:`spawn`)."""
        get_reverse = getattr(self.transport, "reverse_forwards", None)
        transport_specs = get_reverse() if callable(get_reverse) else []
        return list(self._reverse_forwards) + list(transport_specs or [])

    async def aclose(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Drain this spawner's and its transport's deferred cleanup within ``timeout``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await self._cleanup.aclose(timeout)
        close = getattr(self.transport, "aclose", None)
        if callable(close):
            await close(max(deadline - loop.time(), 0.0))

    async def _ensure_bundle(self, local_path: str, remote_path: str) -> None:
        # The bundle name is its content hash, but a file under that name is
        # only trusted once its size and SHA-256 match; otherwise it is
        # replaced (the copy itself is verified before it is installed).
        transport = cast(MeshSshTransport, self.transport)
        if not await transport.verify_file(local_path, remote_path):
            await transport.push_file(local_path, remote_path)

    def _remote_failure_detail(self, rc: int, out: str, err: str) -> str:
        # Far-side output can carry paths and machine identity; never echo it.
        return f"({remote_failure(rc, err)})"

    async def _poll_state(
        self,
        state_remote: str,
        log_remote: str,
        *,
        session_id: str,
        nonce: str,
    ) -> dict[str, Any]:
        """Wait for this launch's published state under one ready deadline.

        Unlike the base poll, each read is bounded by what is left of
        ``ready_timeout``, the state is validated strictly (see
        :func:`_ready_state`), and the Host log is never read: it stays on the
        far side, so nothing it records can reach a bridge error or log. A read
        that times out (a ``TimeoutError`` or the transport's
        :class:`SshTransportTimeout`) or whose ``cat`` fails (the file is not
        there yet) is retried, after the usual poll interval, until the ready
        deadline; only a read that succeeded is parsed. A read the transport
        reports as a lost SSH connection is never taken for "not ready yet":
        its ``ConnectionError`` ends the poll, and the base launch then
        retires the Host or reports its cleanup pending.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout
        command = f"cat {shlex.quote(state_remote)} 2>/dev/null"
        while (remaining := deadline - loop.time()) > 0:
            budget = min(remaining, _STATE_READ_TIMEOUT)
            out: object = None
            try:
                rc, read, _err = await self._cleanup.within(
                    self._transport.run(command, timeout=budget), budget,
                )
            except (TimeoutError, SshTransportTimeout):
                pass
            else:
                if rc == 0:
                    out = read
            state = _ready_state(out, session_id, nonce)
            if state is not None:
                return state
            await asyncio.sleep(min(_POLL_INTERVAL, max(deadline - loop.time(), 0)))
        raise MeshReadyTimeout(
            f"remote Session Host did not report ready within {self._ready_timeout}s "
            "(the Host log stays on the far side)"
        )

    async def recover_record(self, session_id: str) -> HostRecord | None:
        """Inconclusive for a mesh Host until its restart-time recovery lands.

        Mesh records are not routed to authority recovery yet; this override
        keeps the base read (whose errors echo far-side output) off a mesh
        machine if one ever is, and a ``ConnectionError`` keeps the record.
        The error is detached from any exception the caller is handling.
        """
        await _raise_detached(ConnectionError(
            f"mesh SSH Session Host recovery is not available for {session_id}"
        ))

    async def _admit_launch(self, session_id: str, nonce: str) -> bool:
        # Runs just before the detached launch is sent: nothing runs yet, so a
        # refusal here leaves nothing to clean up on the far side. The
        # authority file's directory is created private first (the launch
        # command's own mkdir/chmod then find it in place): nothing on the way
        # to it may be replaceable by another account, or a swapped directory
        # could hide or redirect the receipt the verified stop relies on.
        stage = "prepare the far side's Session Host state directory"
        try:
            if self._launch_admission is None:
                raise LookupError
            authority = await self._authority_path(session_id)
            rc, out, _err = await self.transport.run(
                sh_command(private_directory_script(authority)),
                timeout=_STATE_READ_TIMEOUT, raw_stdout=True,
            )
            if _directory_reply(rc, out) != "safe":
                raise PermissionError
            stage = "durably admit the mesh Session Host launch"
            await self._launch_admission(session_id, nonce)
        except Exception:
            pending = RemoteSpawnCleanupPendingError(
                f"could not {stage} for {session_id}; refusing to submit it"
            )
        else:
            return True
        await _raise_detached(pending)

    async def _refusal(self, session_id: str) -> str | None:
        """Why a fresh launch must not proceed, or ``None``; raises when it cannot inspect.

        A read-only check that no other account could replace the authority
        file's directory or anything on the way to it
        (:func:`.ssh_remote_scripts.private_directory_check`), one read-only
        probe (authority file, boot id and pid 1) and the verified stop's own
        ``/proc`` view check, under one deadline. Nothing here signals or
        changes the far side.
        """

        async def inspect() -> str | None:
            authority = await self._authority_path(session_id)
            # An "absent" authority file only counts once no other account
            # could have replaced the directory it lives in (or anything on
            # the way to it): such a swap could hide an earlier launch.
            rc, out, _err = await self.transport.run(
                sh_command(private_directory_check(authority)),
                timeout=_STATE_READ_TIMEOUT, raw_stdout=True,
            )
            directory = _directory_reply(rc, out)
            if directory is None:
                raise ConnectionError("unreadable state directory check")
            if directory == "unsafe":
                return (
                    "the far side's Session Host state directory is not private "
                    "to this account"
                )
            probe = await probe_host(
                self.transport, authority, (1,), cleanup=self._cleanup,
            )
            if not probe.boot_id or probe.process(1).status != "present":
                return "the far side shows no usable Linux boot id and process table"
            if probe.authority != "absent":
                return (
                    f"an earlier launch's authority file is {probe.authority}; "
                    "relaunching over it is not supported"
                )
            rc, out, _err = await self.transport.run(
                procfs_view_command(), timeout=_STATE_READ_TIMEOUT, raw_stdout=True,
            )
            view = parse_procfs_view(rc, out)
            if view != "full":
                return (
                    f"the far side's /proc view is {view}, so the verified stop "
                    "could not confirm the Host's exit"
                )
            return None

        return await self._cleanup.within(inspect(), INSPECT_TIMEOUT)

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        """Launch a fresh Host once the probe allows it and the caller admitted it.

        Refuses -- raising :class:`RemoteSpawnCleanupPendingError`, so callers
        keep the session's ownership and never retry it as an ordinary
        failure -- before any SSH call when the spawner or its transport
        carries credential-relay reverse forwards (see :data:`RELAYS_UNSUPPORTED`)
        or no ``launch_admission`` was supplied, when the probe
        (:meth:`_refusal`) refuses or cannot inspect the far side
        (unreachable, drifted, unparseable, past its deadline), when the
        admission fails, and when the launch command finds an authority file
        that appeared after the probe. Every error this raises is value-free
        (see :func:`_launch_failure`) and detached from any cause or context,
        including an exception the caller is handling.
        """
        failure: Exception
        try:
            if self._relay_specs():
                reason: str | None = RELAYS_UNSUPPORTED
            elif self._launch_admission is None:
                reason = "no durable launch admission was supplied"
            else:
                reason = await self._refusal(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            failure = RemoteSpawnCleanupPendingError(
                f"could not inspect the far side before launching a mesh Session "
                f"Host for {session_id}; refusing to launch"
            )
        else:
            if reason is None:
                try:
                    return await super().spawn(
                        child_argv, cwd=cwd, env=env, session_id=session_id,
                    )
                except Exception as exc:
                    failure = _launch_failure(exc)
            else:
                failure = RemoteSpawnCleanupPendingError(
                    f"refusing to launch a mesh Session Host for {session_id}: {reason}"
                )
        await _raise_detached(failure)


def _launch_transport(alias: str) -> MeshSshTransport | None:
    """A relay-free launch transport for ``alias``, or ``None`` if it refuses it."""
    try:
        return MeshSshTransport(alias)
    except ValueError:
        return None


def _has_relays(transport: object) -> bool:
    """Whether ``transport`` carries reverse forwards (or cannot say), value-free."""
    get_reverse = getattr(transport, "reverse_forwards", None)
    if not callable(get_reverse):
        return False
    try:
        return bool(list(get_reverse() or []))
    except Exception:
        return True


async def _launch_remote_dir(transport: MeshSshTransport) -> str:
    """The per-user Host directory below the far-side home, value-free on failure.

    A destination drift keeps its value-free :class:`SshDestinationError`; a
    deadline (including the transport's :class:`SshTransportTimeout`) is a
    ``TimeoutError``; any other unusable reply (a failed or
    malformed home check, a home not below ``/``, no machine id) is an
    inconclusive destination, a ``ConnectionError``.
    """
    failure: Exception
    try:
        return ssh_remote_dir(await transport.home_dir())
    except asyncio.CancelledError:
        raise
    except SshTransportTimeout:
        failure = TimeoutError("resolving the mesh SSH Session Host directory timed out")
    except TimeoutError:
        failure = TimeoutError("resolving the mesh SSH Session Host directory timed out")
    except Exception as exc:
        # Only the transport's own errors keep their text: matched by exact
        # type (see :data:`_VALUE_FREE`), never a subclass.
        failure = (
            type(exc)(str(exc)) if type(exc) in (SshDestinationError, SshTransportError)
            else ConnectionError("could not resolve the mesh SSH Session Host directory")
        )
    await _raise_detached(failure)


async def build_ssh_spawner(
    target: SpawnTarget,
    *,
    ready_timeout: float = 120.0,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    transport: MeshSshTransport | None = None,
    launch_admission: LaunchAdmission | None = None,
) -> MeshSshSpawner:
    """Build the far-side Session Host spawner for a POSIX mesh SSH target.

    Raises ``ValueError`` unless :func:`.ssh_transport.far_side_ssh_supported`
    accepts ``target``: a target that cannot use a far-side Host is refused,
    with no local-Host fallback. A supplied ``transport`` must reach
    ``target``'s own SSH profile and carry no credential-relay reverse
    forwards (see :data:`RELAYS_UNSUPPORTED`); otherwise this raises
    ``ValueError`` before any SSH call.
    The launch command runs under ``target``'s own POSIX login shell
    (:func:`.ssh_transport.ssh_login_shell`).

    The spawner launches only fresh Hosts (see the module docstring).
    ``launch_admission(session_id, nonce)`` runs under the caller's session
    launch lock, which the caller holds from :meth:`MeshSshSpawner.spawn`
    until the launched Host is indexed. It must verify through the launch
    fence that the session has no index row and an unchanged owner
    generation, durably record the submission before it is sent, and raise
    otherwise or while an earlier submission for the session is unresolved.
    The caller clears it once the launch is indexed, or once ``spawn`` raises
    anything but :class:`RemoteSpawnCleanupPendingError`. Without it,
    ``spawn`` refuses.

    The far-side home is resolved over SSH, so the bundle and logs live in a
    per-user ``0700`` directory; an unusable reply raises a value-free
    ``ConnectionError`` (``TimeoutError`` past its deadline). Every error is
    detached from any cause or context.
    """
    unsupported = "target does not support a far-side SSH Session Host"
    if not far_side_ssh_supported(target):
        await _raise_detached(ValueError(unsupported))
    if transport is None:
        transport = _launch_transport(str(target.host))
        if transport is None:
            await _raise_detached(ValueError(unsupported))
    elif getattr(transport, "host_alias", None) != target.host:
        await _raise_detached(
            ValueError("the supplied transport does not reach this target's SSH profile"),
        )
    elif _has_relays(transport):
        await _raise_detached(ValueError(RELAYS_UNSUPPORTED))
    remote_dir = await _launch_remote_dir(transport)
    transport.remote_dir = remote_dir
    return MeshSshSpawner(
        transport,
        remote_dir=remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        launch_admission=launch_admission, launch_shell=ssh_login_shell(target),
    )
