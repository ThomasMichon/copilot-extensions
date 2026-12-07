"""Far-side mesh SSH Session Host spawner: guarded, value-free launch.

:class:`MeshSshSpawner` reuses :class:`CodeSpaceSpawner`'s bundle shipping,
detached launch, forwarding and Host-owned stop, and changes only what a
persistent mesh machine needs:

* **Launch refusal.** A mesh machine's authority file outlives reboots and its
  PIDs can belong to unrelated processes of the same account, so a launch
  first inspects the earlier Host read-only (:mod:`.ssh_probe`) and refuses --
  raising :class:`RemoteSpawnCleanupPendingError` -- unless that Host is
  provably dead or never published an authority. An unreachable machine, a
  drifted destination or unparseable output refuses too.
* **Value-free diagnostics.** ssh and far-side output can carry the login
  user, destination, remote home or machine identity. Every error this
  spawner raises and every forward or relay it starts logs and raises without
  them (``redact_ssh_diagnostics``), and the Host log never leaves the far
  side.
* **Verified bundle.** A bundle already on the far side is trusted only once
  its size and SHA-256 match the local one.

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
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from .deferred_cleanup import DeferredCleanup
from .endpoints import CredentialRelayReadinessError
from .spawner import CodeSpaceSpawner, RemoteSpawnCleanupPendingError, SpawnedHost
from .ssh_destination import SshDestinationError
from .ssh_probe import (
    AuthorityProbe,
    HostAuthority,
    host_liveness,
    parse_authority,
    probe_host,
    remote_failure,
    valid_pid,
)
from .ssh_transport import MeshSshTransport, far_side_ssh_supported, ssh_remote_dir

if TYPE_CHECKING:
    from ..spawn_target import SpawnTarget
    from .host_index import HostRecord

log = logging.getLogger("agent-bridge.session-host.ssh-spawner")

#: Default bound for :meth:`MeshSshSpawner.aclose`.
CLOSE_TIMEOUT = 20.0
_POLL_INTERVAL = 0.5
#: One deadline for a whole prelaunch inspection: resolving the remote home
#: and every probe it takes to classify the earlier Host.
INSPECT_TIMEOUT = 45.0
_STATE_READ_TIMEOUT = 15.0
#: Launch failures whose text the bridge itself writes (session ids, relay
#: ports, value-free transport outcomes); they keep their type so callers can
#: still classify them.
_LOCAL_LAUNCH_ERRORS = (
    RemoteSpawnCleanupPendingError, CredentialRelayReadinessError, SshDestinationError,
)
#: The base launch's own messages. For a mesh Host their far-side detail comes
#: only from :meth:`MeshSshSpawner._remote_failure_detail` (exit status and
#: stderr presence) and :meth:`MeshSshSpawner._poll_state`, so they stay.
_LAUNCH_MESSAGE_PREFIX = "remote Session Host "


def _authority_of(probe: AuthorityProbe, session_id: str) -> HostAuthority | None:
    if probe.authority != "present" or probe.record is None:
        return None
    try:
        return parse_authority(probe.record, session_id)
    except ValueError:
        return None


def _launch_failure(exc: Exception) -> Exception:
    """A value-free, unchained stand-in for a failed mesh launch.

    The base spawner re-raises ssh-manager errors (login user, destination,
    raw stderr) and chains them under its own; callers record ``str(exc)`` in
    event logs and retry markers. Only the bridge's own refusals keep their
    text and type.
    """
    if isinstance(exc, _LOCAL_LAUNCH_ERRORS):
        return type(exc)(str(exc))
    if type(exc) in (RuntimeError, TimeoutError) and str(exc).startswith(_LAUNCH_MESSAGE_PREFIX):
        return type(exc)(str(exc))
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return TimeoutError("the mesh SSH Session Host launch timed out")
    kind = ConnectionError if isinstance(exc, OSError) else RuntimeError
    return kind(f"the mesh SSH Session Host launch failed ({type(exc).__name__})")


def _ready_state(out: object, session_id: str, nonce: str) -> dict[str, Any] | None:
    """The Host's published state for this launch once it is ready, else None.

    The far-side text is parsed as written (never stripped first) and every
    field the launch then uses is type- and range-checked, so a partial or
    corrupt file keeps the launch waiting instead of raising mid-launch.
    """
    if not isinstance(out, str) or not out:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("port")
    protocol = data.get("protocol_version", 1)
    if not (
        data.get("session_id") == session_id and data.get("nonce") == nonce
        and type(port) is int and 1 <= port <= 65535
        and valid_pid(data.get("pid")) and valid_pid(data.get("child_pid"))
        and type(protocol) is int and protocol >= 1
    ):
        return None
    return data


class MeshSshSpawner(CodeSpaceSpawner):
    """:class:`CodeSpaceSpawner` for POSIX mesh SSH hosts (see the module docstring)."""

    #: Its forward and credential relays log and raise value-free (no ssh
    #: argv, destination or stderr), and a relay failure is logged by stage.
    redact_ssh_diagnostics = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._expected: dict[str, tuple[int, int]] = {}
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
        """Register an indexed launch's PIDs for the prelaunch inspection.

        An indexed Host published an authority file, and only the Host-owned
        stop retires it once the launch is proven gone. A missing file with an
        indexed record is therefore accepted only once those PIDs are provably
        gone: a launch interrupted before it published one, or a file removed
        out of band, must not let a second Host start beside the first.
        """
        session_id = getattr(record, "session_id", None)
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("mesh SSH Session Host record has an invalid session id")
        pids = (getattr(record, "host_pid", None), getattr(record, "child_pid", None))
        # ``None``/``0`` mean "not recorded"; anything else is an in-range pid.
        if not all(pid is None or pid == 0 and type(pid) is int or valid_pid(pid) for pid in pids):
            raise ValueError("mesh SSH Session Host record has invalid PIDs")
        self._expected[session_id] = (pids[0] or 0, pids[1] or 0)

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
        raise TimeoutError(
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

    async def _expected_gone(self, session_id: str) -> bool:
        # Without indexed PIDs a missing authority proves nothing (a launch can
        # be interrupted before it publishes one), so it stays inconclusive.
        if session_id not in self._expected:
            return False
        pids = tuple(pid for pid in self._expected[session_id] if pid > 1)
        if not pids:
            return False
        probe = await probe_host(self.transport, "", pids, cleanup=self._cleanup)
        return bool(probe.boot_id) and all(probe.process(pid).gone for pid in pids)

    async def _observe(self, session_id: str) -> tuple[AuthorityProbe, bool]:
        """Read the earlier Host's state for ``session_id`` under one deadline.

        Returns the authority probe and -- for an absent authority -- whether
        the indexed PIDs (:meth:`expect_record`) are provably gone. Every
        failure (an unreachable or drifted machine, malformed output, the
        deadline, an SSH connection the transport reports lost) raises a
        value-free, unchained ``ConnectionError``: the state is unknown, never
        "absent" or "dead"; cancellation cleanup that outlives the deadline is
        tracked, never awaited. A destination that no longer matches the
        recorded one keeps its :class:`SshDestinationError` type and the
        destination module's own message, which names the drifted fields but
        never their values. Cancellation propagates.
        """
        async def observe() -> tuple[AuthorityProbe, bool]:
            probe = await probe_host(
                self.transport, await self._authority_path(session_id),
                cleanup=self._cleanup,
            )
            gone = probe.authority == "absent" and await self._expected_gone(session_id)
            return probe, gone

        failure: ConnectionError
        try:
            return await self._cleanup.within(observe(), INSPECT_TIMEOUT)
        except TimeoutError:
            failure = ConnectionError(
                f"inspecting the earlier mesh Session Host for {session_id} timed out"
            )
        except SshDestinationError as exc:
            failure = type(exc)(str(exc))
        except Exception:
            failure = ConnectionError(
                f"inspecting the earlier mesh Session Host for {session_id} failed"
            )
        # Raised outside the handler, so neither ``__cause__`` nor
        # ``__context__`` carries the transport's error text.
        raise failure

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        """Launch unless an earlier Host for this session is not provably dead.

        Any state other than "no authority" or "provably dead" -- including a
        machine that cannot be reached, an alias that no longer resolves to the
        recorded machine, or probe output that cannot be parsed -- raises
        :class:`RemoteSpawnCleanupPendingError`, so callers keep the session's
        ownership and never retry the launch as an ordinary failure. When the
        caller registered the indexed launch (:meth:`expect_record`), a missing
        authority is accepted only once those PIDs are provably gone. Every
        error this raises is value-free and unchained (see
        :func:`_launch_failure`).
        """
        observed: tuple[AuthorityProbe, bool] | None
        try:
            observed = await self._observe(session_id)
        except ConnectionError:
            observed = None
        if observed is None:
            raise RemoteSpawnCleanupPendingError(
                f"could not inspect the earlier mesh Session Host state for "
                f"{session_id}; refusing to launch over it"
            )
        probe, gone = observed
        if probe.authority == "absent" and session_id in self._expected and not gone:
            raise RemoteSpawnCleanupPendingError(
                f"the indexed mesh Session Host processes for {session_id} may still "
                "run without an authority record; refusing to launch over them"
            )
        if probe.authority != "absent":
            authority = _authority_of(probe, session_id)
            verdict = "malformed" if authority is None else host_liveness(probe, authority)
            if verdict != "dead":
                raise RemoteSpawnCleanupPendingError(
                    f"an earlier mesh Session Host for {session_id} is {verdict} "
                    f"(authority {probe.authority}); refusing to launch over it"
                )
        failure: Exception | None = None
        try:
            return await super().spawn(child_argv, cwd=cwd, env=env, session_id=session_id)
        except Exception as exc:
            failure = _launch_failure(exc)
        raise failure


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
) -> MeshSshSpawner:
    """Build the far-side Session Host spawner for a POSIX mesh SSH target.

    Raises ``ValueError`` unless :func:`.ssh_transport.far_side_ssh_supported`
    accepts ``target``. Resolves the remote home over SSH (raising
    ``ConnectionError`` or ``TimeoutError`` when the machine is unreachable) so
    the bundle and logs live in a per-user ``0700`` directory.
    ``reverse_forwards`` are credential-relay specs from
    :func:`.ssh_transport.plan_ssh_auth_hooks`.
    """
    if not far_side_ssh_supported(target):
        raise ValueError("target does not support a far-side SSH Session Host")
    transport = transport or MeshSshTransport(
        str(target.host), reverse_forwards=reverse_forwards,
    )
    transport.remote_dir = ssh_remote_dir(await transport.home_dir())
    return MeshSshSpawner(
        transport,
        remote_dir=transport.remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
    )
