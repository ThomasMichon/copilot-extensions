"""Far-side mesh SSH Session Host spawner: guarded, value-free launch.

:class:`MeshSshSpawner` reuses :class:`CodeSpaceSpawner`'s bundle shipping,
detached launch, forwarding and Host-owned stop, and changes only what a
persistent mesh machine needs:

* **Launch refusal.** A launch first passes the read-only gate in
  :mod:`.ssh_relaunch_gate` (usable Linux boot and process evidence, an
  indexed launch inspected only on its recorded machine and matched by nonce
  and both PIDs, and an empty old session), and refuses -- raising
  :class:`RemoteSpawnCleanupPendingError` -- otherwise. An unreachable
  machine, a drifted destination or unparseable output refuses too.
* **Durable admission.** A detached launch outlives the bridge, so the caller
  supplies ``launch_admission``: it durably records the ``(session, nonce)``
  submission before the launch command is sent and refuses while an earlier
  submission is unresolved. Without it the spawner refuses to launch.
* **Value-free diagnostics.** ssh and far-side output can carry the login
  user, destination, remote home or machine identity. Every error this
  spawner raises is detached from any cause or context, and keeps its text
  only for the spawner's own typed errors (see :func:`_launch_failure`);
  every forward or relay it starts logs and raises without them
  (``redact_ssh_diagnostics``), and the Host log never leaves the far side.
* **Verified bundle.** A bundle already on the far side is trusted only once
  its directory is private to the account and the bundle, not a symlink,
  matches the local size and SHA-256.

Stopping a launch that failed after the Host started (and
:meth:`~CodeSpaceSpawner.abort_spawned`) is inherited: the Host-owned verified
stop (:mod:`.remote_stop`), which retires the authority file only once the far
side proves the launch gone. The bridge sends no signal of its own.

Entry point: :func:`build_ssh_spawner`, which the far-side wiring in session
start consumes; restart-time recovery of a mesh Host builds on
:meth:`MeshSshSpawner.expect_record`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, cast

from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION
from ssh_manager.redaction import raise_detached

from .deferred_cleanup import DeferredCleanup
from .endpoints import CredentialRelayReadinessError
from .spawner import (
    CodeSpaceSpawner,
    RemoteLaunchStageError,
    RemoteSpawnCleanupPendingError,
    SpawnedHost,
)
from .ssh_destination import SshDestinationError, SshEndpointError, SshTransportError
from .ssh_probe import parse_authority, remote_failure
from .ssh_relaunch_gate import IndexedLaunch, relaunch_refusal
from .ssh_transport import (
    MeshSshTransport,
    far_side_ssh_supported,
    ssh_remote_dir,
    ssh_transport_from_endpoint,
)

if TYPE_CHECKING:
    from ..spawn_target import SpawnTarget
    from .host_index import HostRecord

log = logging.getLogger("agent-bridge.session-host.ssh-spawner")

#: Durably records a ``(session_id, nonce)`` launch submission before it is
#: sent, raising to refuse it (see :class:`MeshSshSpawner`).
LaunchAdmission = Callable[[str, str], Awaitable[None]]

#: Default bound for :meth:`MeshSshSpawner.aclose`.
CLOSE_TIMEOUT = 20.0
_POLL_INTERVAL = 0.5
#: One deadline for a whole prelaunch inspection: resolving the remote home,
#: the probe and the session census.
INSPECT_TIMEOUT = 45.0
_STATE_READ_TIMEOUT = 15.0


class MeshReadyTimeout(TimeoutError):
    """The launched Host published no valid ready state within ``ready_timeout``."""


#: The spawner's own errors, matched by exact type: their text is written by
#: the bridge (session ids, stage names, exit status, value-free transport
#: outcomes), so they keep it and their type. Anything else -- including an
#: error a callback raises with similar wording -- is redacted.
_VALUE_FREE = frozenset({
    RemoteSpawnCleanupPendingError, CredentialRelayReadinessError, RemoteLaunchStageError,
    MeshReadyTimeout, SshDestinationError, SshEndpointError, SshTransportError,
})


def _launch_failure(exc: Exception) -> Exception:
    """A value-free stand-in for a failed mesh launch (see :data:`_VALUE_FREE`).

    The base spawner re-raises ssh-manager errors (login user, destination,
    raw stderr) and callbacks may raise backend output; callers record
    ``str(exc)`` in event logs and retry markers.
    """
    if type(exc) in _VALUE_FREE:
        return type(exc)(str(exc))
    if isinstance(exc, TimeoutError):
        return TimeoutError("the mesh SSH Session Host launch timed out")
    kind = ConnectionError if isinstance(exc, OSError) else RuntimeError
    return kind(f"the mesh SSH Session Host launch failed ({type(exc).__name__})")


def _ready_state(out: object, session_id: str, nonce: str) -> dict[str, Any] | None:
    """The Host's published receipt for this launch once it runs, else None.

    The far-side text is parsed as written (never stripped first). The receipt
    must be a version-2 authority with the full process identity the verified
    stop needs (:func:`.ssh_probe.parse_authority`), name this launch's nonce,
    be ``running``, and publish the protocol version the bundle preflight
    accepted. A partial or corrupt file keeps the launch waiting instead of
    raising mid-launch.
    """
    if not isinstance(out, str) or not out:
        return None
    try:
        data = json.loads(out)
    except ValueError:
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
        or type(protocol) is not int or protocol != PROTOCOL_VERSION
    ):
        return None
    return data


class MeshSshSpawner(CodeSpaceSpawner):
    """:class:`CodeSpaceSpawner` for POSIX mesh SSH hosts (see the module docstring)."""

    #: Its forward and credential relays log and raise value-free (no ssh
    #: argv, destination or stderr), and a relay failure is logged by stage.
    redact_ssh_diagnostics = True

    def __init__(
        self, *args: Any, launch_admission: LaunchAdmission | None = None, **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._launch_admission = launch_admission
        self._indexed: dict[str, IndexedLaunch] = {}
        #: Tracks cancellation cleanup that outlived one of this spawner's
        #: deadlines (see :class:`DeferredCleanup`); :meth:`aclose` drains it.
        self._cleanup = DeferredCleanup()

    async def aclose(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Drain this spawner's and its transport's deferred cleanup within ``timeout``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await self._cleanup.aclose(timeout)
        close = getattr(self.transport, "aclose", None)
        if callable(close):
            await close(max(deadline - loop.time(), 0.0))

    def expect_record(self, record: Any) -> None:
        """Register an indexed launch for the prelaunch gate (:mod:`.ssh_relaunch_gate`).

        An indexed Host published an authority file, and only the Host-owned
        stop retires it once the launch is proven gone, so a relaunch is
        inspected -- and sent -- only through a transport bound to the
        record's machine (:meth:`.IndexedLaunch.binds`); a record this
        spawner's transport does not reach refuses the launch. Raises
        ``ValueError`` (naming no value) for a record that is not a valid
        mesh launch.
        """
        session_id = getattr(record, "session_id", None)
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("mesh SSH Session Host record has an invalid session id")
        self._indexed[session_id] = IndexedLaunch.from_record(record)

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
        the transport reports as a lost SSH connection is never taken for "not
        ready yet": its ``ConnectionError`` ends the poll, and the base launch
        then retires the Host or reports its cleanup pending.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout
        command = f"cat {shlex.quote(state_remote)} 2>/dev/null || true"
        while (remaining := deadline - loop.time()) > 0:
            budget = min(remaining, _STATE_READ_TIMEOUT)
            try:
                _rc, out, _err = await self._cleanup.within(
                    self._transport.run(command, timeout=budget), budget,
                )
            except TimeoutError:
                continue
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
        """
        raise ConnectionError(
            f"mesh SSH Session Host recovery is not available for {session_id}"
        )

    async def _admit_launch(self, session_id: str, nonce: str) -> None:
        # Runs just before the detached launch is sent: nothing runs yet, so a
        # refusal here leaves nothing to clean up on the far side.
        try:
            if self._launch_admission is None:
                raise LookupError
            await self._launch_admission(session_id, nonce)
        except Exception:
            pending = RemoteSpawnCleanupPendingError(
                f"could not durably admit the mesh Session Host launch for {session_id}; "
                "refusing to submit it"
            )
        else:
            return
        raise_detached(pending)

    async def _refusal(self, session_id: str) -> str | None:
        """The gate's refusal for this launch; raises when it cannot be inspected."""
        indexed = self._indexed.get(session_id)
        if indexed is not None and not indexed.binds(self.transport, self._remote_dir):
            return "the transport is not bound to the indexed launch's machine"

        async def inspect() -> str | None:
            return await relaunch_refusal(
                self.transport, await self._authority_path(session_id), session_id, indexed,
                cleanup=self._cleanup,
            )

        return await self._cleanup.within(inspect(), INSPECT_TIMEOUT)

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        """Launch once the read-only gate allows it and the caller admitted it.

        Refuses -- raising :class:`RemoteSpawnCleanupPendingError`, so callers
        keep the session's ownership and never retry it as an ordinary
        failure -- without a ``launch_admission``, when an indexed launch
        (:meth:`expect_record`) is not reached through a transport bound to
        its machine, when the gate (:mod:`.ssh_relaunch_gate`) refuses or
        cannot inspect the far side (unreachable, drifted, unparseable, past
        its deadline), and when the admission fails. Every error this raises
        is value-free (see :func:`_launch_failure`) and detached from any cause
        or context, including an exception the caller is handling.
        """
        failure: Exception
        try:
            if self._launch_admission is None:
                reason: str | None = "no durable launch admission was supplied"
            else:
                reason = await self._refusal(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            failure = RemoteSpawnCleanupPendingError(
                f"could not inspect the earlier mesh Session Host state for "
                f"{session_id}; refusing to launch over it"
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
        raise_detached(failure)


async def _launch_remote_dir(transport: MeshSshTransport) -> str:
    """The per-user Host directory below the far-side home, value-free on failure.

    A destination drift keeps its value-free :class:`SshDestinationError`; a
    deadline is a ``TimeoutError``; any other unusable reply (a failed or
    malformed home check, a home not below ``/``, no machine id) is an
    inconclusive destination, a ``ConnectionError``.
    """
    failure: Exception
    try:
        return ssh_remote_dir(await transport.home_dir())
    except asyncio.CancelledError:
        raise
    except SshDestinationError as exc:
        failure = type(exc)(str(exc))
    except TimeoutError:
        failure = TimeoutError("resolving the mesh SSH Session Host directory timed out")
    except Exception:
        failure = ConnectionError("could not resolve the mesh SSH Session Host directory")
    raise_detached(failure)


async def build_ssh_spawner(
    target: SpawnTarget,
    *,
    ready_timeout: float = 120.0,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    reverse_forwards: Iterable[str] | None = None,
    require_relay_ready: bool = False,
    relay_ready_timeout: float | None = None,
    transport: MeshSshTransport | None = None,
    record: HostRecord | None = None,
    launch_admission: LaunchAdmission | None = None,
) -> MeshSshSpawner:
    """Build the far-side Session Host spawner for a POSIX mesh SSH target.

    Raises ``ValueError`` unless :func:`.ssh_transport.far_side_ssh_supported`
    accepts ``target``: a target that cannot use a far-side Host is refused,
    with no local-Host fallback. ``reverse_forwards`` are credential-relay
    specs from :func:`.ssh_transport.plan_ssh_auth_hooks`.

    ``launch_admission(session_id, nonce)`` must durably record a launch
    submission before it is sent and raise while an earlier one for the
    session is unresolved; the caller clears it once the launch is indexed, or
    once :meth:`MeshSshSpawner.spawn` raises anything but
    :class:`RemoteSpawnCleanupPendingError`. Without it, ``spawn`` refuses.

    Relaunching an indexed session passes its ``record``: the transport is then
    rebuilt from the recorded endpoint (pinned to the recorded machine, see
    :func:`.ssh_transport.ssh_transport_from_endpoint`) and the record is
    registered with :meth:`MeshSshSpawner.expect_record`; a record that is not
    a valid mesh launch for this target's alias raises
    :class:`RemoteSpawnCleanupPendingError`. Otherwise the far-side home is
    resolved over SSH, so the bundle and logs live in a per-user ``0700``
    directory; an unusable reply raises a value-free ``ConnectionError`` (or
    ``TimeoutError``). Every error is detached from any cause or context.
    """
    if not far_side_ssh_supported(target):
        raise_detached(ValueError("target does not support a far-side SSH Session Host"))
    forwards = list(reverse_forwards or [])
    indexed: IndexedLaunch | None = None
    if record is not None:
        try:
            indexed = IndexedLaunch.from_record(record)
        except ValueError:
            indexed = None
        if indexed is None or indexed.alias != target.host:
            raise_detached(RemoteSpawnCleanupPendingError(
                f"the indexed mesh Session Host record for {record.session_id} does not "
                "name this target's SSH profile; refusing to relaunch it"
            ))
        transport = transport or ssh_transport_from_endpoint(
            record.endpoint, reverse_forwards=forwards,
        )
        remote_dir = indexed.remote_dir
    else:
        transport = transport or MeshSshTransport(str(target.host), reverse_forwards=forwards)
        remote_dir = await _launch_remote_dir(transport)
    transport.remote_dir = remote_dir
    spawner = MeshSshSpawner(
        transport,
        remote_dir=remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
        launch_admission=launch_admission,
    )
    if record is not None:
        spawner.expect_record(record)
    return spawner
