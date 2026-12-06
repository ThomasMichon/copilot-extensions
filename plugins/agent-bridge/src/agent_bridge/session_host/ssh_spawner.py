"""Far-side mesh SSH Session Host spawner with a no-signal lifecycle.

:class:`MeshSshSpawner` reuses :class:`CodeSpaceSpawner`'s bundle shipping,
detached launch and forwarding, but replaces every path that could signal a
far-side process. A mesh machine is persistent: its authority file outlives
reboots and its PIDs can belong to unrelated processes of the same account, so
the bridge never sends a signal there. Instead:

* **Stop** asks the Host itself to terminate its child over a
  nonce-authenticated attach (the Host tree-kills the child and exits), then
  confirms exit with a read-only probe (:mod:`.ssh_probe`).
* **Launch** refuses to replace an authority record that is not provably dead,
  so a second Host for the same session can never overwrite a live one.
* **Recovery** adopts a live Host, reports a provably dead one, and treats
  every other state -- a lone survivor, a start-time mismatch, an unreadable
  machine -- as inconclusive, keeping the record and target ownership.

The bridge never deletes the authority file; the next launch replaces it once
the probe proves the recorded Host dead.

Entry points: :func:`build_ssh_spawner` for a launch,
:func:`ssh_spawner_from_endpoint` and :func:`ssh_recovery_group_key` for
restart-time recovery, and :func:`stop_mesh_host_record` for an explicit stop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import shlex
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Protocol, cast

from .deferred_cleanup import DeferredCleanup
from .endpoints import CredentialRelayReadinessError, ssh_config_from_endpoint
from .spawner import CodeSpaceSpawner, RemoteHostDeadError, RemoteSpawnCleanupPendingError, SpawnedHost
from .ssh_destination import SshDestinationError, parse_destination
from .ssh_endpoint import validate_mesh_endpoint
from .ssh_probe import (
    AuthorityProbe,
    HostAuthority,
    ProbeTransport,
    ProcessProbe,
    exited_since,
    host_liveness,
    owned_pids,
    parse_authority,
    probe_host,
    remote_failure,
    valid_pid,
)

from .ssh_transport import (
    MeshSshTransport,
    far_side_ssh_supported,
    relay_spec_port,
    ssh_connection_key,
    ssh_remote_dir,
    ssh_transport_from_endpoint,
)

if TYPE_CHECKING:
    from ssh_manager import ConnectionManager, SSHConfig

    from ..spawn_target import SpawnTarget
    from .host_index import HostRecord

log = logging.getLogger("agent-bridge.session-host.ssh-spawner")

STOP_TIMEOUT = 20.0
_POLL_INTERVAL = 0.5
_DRAIN_TIMEOUT = 5.0
_ATTEMPT_TIMEOUT = 10.0
#: Each stop probe gets at most the remaining stop budget, capped here; less
#: than the floor left means the stop ends inconclusive instead of overrunning.
_PROBE_TIMEOUT_CAP = 10.0
_PROBE_TIMEOUT_FLOOR = 0.5
#: Least bound given to tearing down a stop's own forward, even past its deadline.
_CLOSE_FLOOR = 0.1
#: One deadline for a whole prelaunch or recovery inspection: resolving the
#: remote home and every probe it takes to classify the earlier Host.
INSPECT_TIMEOUT = 45.0
_STATE_READ_TIMEOUT = 15.0
#: Largest recorded ``created_at`` (seconds since the epoch) recovery accepts.
_MAX_EPOCH = 2**53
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


class _Forward(Protocol):
    async def establish(self) -> int: ...

    async def cancel(self) -> None: ...


class _Client(Protocol):
    async def attach(self, last_acked: int = 0, *, nonce: bytes = b"") -> Any: ...

    async def terminate(self) -> None: ...

    def frames(self) -> Any: ...

    async def close(self) -> None: ...


ForwardFactory = Callable[["SSHConfig", int], _Forward]
ClientFactory = Callable[[int], Awaitable[_Client]]


def _default_forward(config: SSHConfig, remote_port: int) -> _Forward:
    from ssh_manager import LocalForward

    return LocalForward(config, remote_port, ready_timeout=15.0, redact_diagnostics=True)


async def _default_client(port: int) -> _Client:
    from agent_remote_driver.session_host.client import SessionHostClient

    client: _Client = await SessionHostClient.connect("127.0.0.1", port=port)
    return client


def _authority_of(probe: AuthorityProbe, session_id: str) -> HostAuthority | None:
    if probe.authority != "present" or probe.record is None:
        return None
    try:
        return parse_authority(probe.record, session_id)
    except ValueError:
        return None


def _all_exited(
    authority: HostAuthority,
    baseline: Mapping[int, ProcessProbe],
    probe: AuthorityProbe,
) -> bool:
    if not probe.boot_id:
        return False
    rebooted = probe.boot_id != authority.boot_id
    return all(
        exited_since(before, probe.process(pid), rebooted=rebooted)
        for pid, before in baseline.items()
    )


class _Terminator:
    """One TERMINATE request over a lazily established ``-L`` forward.

    The Host rejects a new front while an earlier connection is still open,
    and the bridge's previous connection may take a moment to drop, so each
    attempt is single-shot and the caller retries between read-only probes.
    """

    def __init__(
        self,
        config: SSHConfig,
        authority: HostAuthority,
        *,
        forward_factory: ForwardFactory,
        client_factory: ClientFactory,
        cleanup: DeferredCleanup,
    ) -> None:
        self._config = config
        self._authority = authority
        self._forward_factory = forward_factory
        self._client_factory = client_factory
        self._cleanup = cleanup
        self._forward: _Forward | None = None
        self._port = 0
        self.sent = False

    async def attempt(self, timeout: float) -> None:
        if self.sent:
            return
        budget = max(timeout, _CLOSE_FLOOR)
        deadline = asyncio.get_running_loop().time() + budget
        try:
            # ``within``, not ``wait_for``: a forward whose ``ssh`` is killed
            # on cancellation reaps it shielded, which must not hold the stop
            # past its budget; that reap is tracked by ``cleanup`` instead.
            await self._cleanup.within(self._send(), budget)
        except Exception as exc:
            # Any failure (a refused forward, a busy or malformed Host reply)
            # only means this attempt did not land; the caller's read-only
            # probe decides. The error text can carry the SSH destination and
            # raw stderr, so only its type is logged.
            log.debug("Session Host TERMINATE attempt failed (%s)", type(exc).__name__)
            await self._drop_forward(deadline - asyncio.get_running_loop().time())

    async def _send(self) -> None:
        if self._forward is None:
            forward = self._forward_factory(self._config, self._authority.port)
            self._forward = forward
            self._port = await forward.establish()
        client = await self._client_factory(self._port)
        try:
            await client.attach(0, nonce=self._authority.nonce.encode())
            await client.terminate()
            self.sent = True
            with contextlib.suppress(
                ConnectionError, OSError, TimeoutError, asyncio.TimeoutError,
            ):
                await asyncio.wait_for(_drain(client), _DRAIN_TIMEOUT)
        finally:
            with contextlib.suppress(Exception):
                await client.close()

    async def _drop_forward(self, timeout: float) -> None:
        """Cancel the forward within ``timeout``; a slower teardown is tracked."""
        forward, self._forward = self._forward, None
        if forward is not None:
            with contextlib.suppress(Exception):
                await self._cleanup.within(forward.cancel(), max(timeout, _CLOSE_FLOOR))

    async def close(self, timeout: float) -> None:
        await self._drop_forward(timeout)


async def _drain(client: _Client) -> None:
    async for _frame in client.frames():
        pass


async def _budgeted_probe(
    transport: ProbeTransport,
    path: str,
    pids: tuple[int, ...],
    deadline: float,
    cleanup: DeferredCleanup,
) -> AuthorityProbe | None:
    """One probe bounded by what is left of the stop budget.

    The probe holds that bound itself (even for a transport that spends
    extra time connecting first, or whose cancellation cleanup is slow:
    ``cleanup`` tracks it). ``None`` means the budget ran out before the
    probe could answer (inconclusive). Any other failure, including an SSH
    connection the transport reports lost, raises ``ConnectionError``.
    """
    budget = min(deadline - asyncio.get_running_loop().time(), _PROBE_TIMEOUT_CAP)
    if budget < _PROBE_TIMEOUT_FLOOR:
        return None
    try:
        return await cleanup.within(
            probe_host(transport, path, pids, timeout=budget, cleanup=cleanup), budget,
        )
    except TimeoutError:
        return None


async def stop_mesh_host(
    transport: ProbeTransport,
    config: SSHConfig,
    *,
    state_file: str,
    session_id: str,
    nonce: str,
    timeout: float = STOP_TIMEOUT,
    forward_factory: ForwardFactory = _default_forward,
    client_factory: ClientFactory = _default_client,
    cleanup: DeferredCleanup | None = None,
) -> bool:
    """Stop one far-side Host without signalling any far-side process.

    Returns True only when the authority names this exact launch (session and
    nonce) and every recorded process it still owns (the Host, plus its child
    unless the Host already published ``child_exited``) is then proven gone.
    TERMINATE is sent only when the first probe classifies the Host ``live``.
    A missing or foreign authority, an inconclusive first probe (a lone
    survivor, a start-time mismatch, no boot id), a Host that never accepts
    TERMINATE, or a process that does not exit before ``timeout`` returns
    False so the caller keeps the record and target ownership. Every probe,
    TERMINATE attempt and forward teardown is bounded by what is left of
    ``timeout``, so a stalled machine also ends the stop as False within the
    budget (plus at most :data:`_CLOSE_FLOOR` to start tearing down a forward
    this stop opened). Cancellation cleanup that outlives the budget (a
    killed ``ssh`` being reaped) keeps running, tracked by ``cleanup`` (the
    caller's, for the caller to close, or a private one) and never delays the
    verdict. A transport failure while probing, including an SSH connection
    the transport reports lost, raises ``ConnectionError`` (also
    inconclusive).
    """
    if not state_file or not nonce:
        return False
    tracker = cleanup if cleanup is not None else DeferredCleanup()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    probe = await _budgeted_probe(transport, state_file, (), deadline, tracker)
    if probe is None:
        log.warning("Mesh Session Host stop for %s ran out of time probing", session_id)
        return False
    authority = _authority_of(probe, session_id)
    if authority is None or authority.nonce != nonce:
        log.warning(
            "Mesh Session Host stop for %s found no matching authority (%s)",
            session_id, probe.authority,
        )
        return False
    verdict = host_liveness(probe, authority)
    if verdict == "dead":
        return True
    if verdict != "live":
        # A lone survivor, a start-time mismatch or missing boot evidence: the
        # recorded Host cannot be confirmed, so nothing is sent and the caller
        # keeps the record and target ownership.
        log.warning(
            "Mesh Session Host stop for %s is inconclusive (state=%s); "
            "not sending TERMINATE", session_id, authority.state,
        )
        return False
    pids = owned_pids(authority)
    baseline = {pid: probe.process(pid) for pid in pids}
    terminator = _Terminator(
        config, authority, forward_factory=forward_factory,
        client_factory=client_factory, cleanup=tracker,
    )
    try:
        while True:
            remaining = deadline - loop.time()
            if not terminator.sent and remaining >= 2 * _PROBE_TIMEOUT_FLOOR:
                # Leave at least half of what is left for the verifying probe.
                await terminator.attempt(min(remaining / 2, _ATTEMPT_TIMEOUT))
            current = await _budgeted_probe(transport, "", pids, deadline, tracker)
            if current is not None and _all_exited(authority, baseline, current):
                return True
            if current is None or loop.time() >= deadline:
                log.warning(
                    "Mesh Session Host for %s did not exit (terminate sent: %s)",
                    session_id, terminator.sent,
                )
                return False
            await asyncio.sleep(min(_POLL_INTERVAL, deadline - loop.time()))
    finally:
        await terminator.close(deadline - loop.time())


async def stop_mesh_host_record(record: Any, endpoint: Mapping[str, Any]) -> bool:
    """:func:`stop_mesh_host` for a durable host-index record."""
    from .endpoints import ssh_config_from_endpoint
    from .ssh_transport import ssh_transport_from_endpoint

    fields = [getattr(record, name, None) for name in ("session_id", "state_file", "nonce")]
    session_id, state_file, nonce = (
        field if isinstance(field, str) else "" for field in fields
    )
    if not (session_id and state_file and nonce):
        # Never coerce: a value the bridge did not write cannot name the launch.
        log.warning(
            "Mesh Session Host stop is inconclusive: its record lacks a valid "
            "session id, state file or nonce",
        )
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STOP_TIMEOUT
    tracker = DeferredCleanup()
    transport: Any = None
    try:
        checked = validate_mesh_endpoint(endpoint)
        transport = ssh_transport_from_endpoint(checked)
        return await stop_mesh_host(
            transport,
            ssh_config_from_endpoint(checked),
            state_file=state_file,
            session_id=session_id,
            nonce=nonce,
            timeout=max(deadline - loop.time(), 0.0),
            cleanup=tracker,
        )
    except Exception as exc:
        # Never log the exception itself: ssh-manager errors carry the login
        # user, destination and raw stderr.
        log.warning(
            "Mesh Session Host stop for %s was inconclusive (%s)",
            session_id, type(exc).__name__,
        )
        return False
    finally:
        # One budget covers the whole stop: cleanup still running once it is
        # spent keeps running, referenced until it settles, without delaying
        # the verdict further.
        await tracker.aclose(max(deadline - loop.time(), 0.0))
        close = getattr(transport, "aclose", None)
        if callable(close):
            with contextlib.suppress(Exception):
                await close(max(deadline - loop.time(), 0.0))


def _launch_failure(exc: Exception) -> Exception:
    """A value-free, unchained stand-in for a failed mesh launch.

    The base spawner re-raises ssh-manager errors (login user, destination,
    raw stderr) and chains them under its own; callers record ``str(exc)`` in
    event logs and retry markers. Only the bridge's own refusals keep their
    text and type.
    """
    if isinstance(exc, _LOCAL_LAUNCH_ERRORS):
        return type(exc)(str(exc))
    timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
    if type(exc) in (RuntimeError, TimeoutError) and str(exc).startswith(_LAUNCH_MESSAGE_PREFIX):
        return type(exc)(str(exc))
    if timed_out:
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
    """:class:`CodeSpaceSpawner` for mesh SSH hosts; never signals far-side PIDs."""

    #: Its forward and credential relays log and raise value-free (no ssh
    #: argv, destination or stderr), and a relay failure is logged by stage.
    redact_ssh_diagnostics = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._expected: dict[str, tuple[int, int]] = {}
        #: Tracks cancellation cleanup that outlived one of this spawner's
        #: deadlines (see :class:`DeferredCleanup`); :meth:`aclose` drains it.
        self._cleanup = DeferredCleanup()

    async def aclose(self, timeout: float = STOP_TIMEOUT) -> None:
        """Drain this spawner's and its transport's deferred cleanup within ``timeout``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await self._cleanup.aclose(timeout)
        close = getattr(self.transport, "aclose", None)
        if callable(close):
            await close(max(deadline - loop.time(), 0.0))

    def expect_record(self, record: Any) -> None:
        """Remember an indexed record's PIDs for :meth:`recover_record`.

        An indexed Host always published an authority file and the bridge never
        deletes it, so a missing file is only "missing" (releasable) once the
        recorded PIDs are provably gone.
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

    async def _inspect(self, state_remote: str) -> AuthorityProbe:
        return await probe_host(self.transport, state_remote, cleanup=self._cleanup)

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

    async def _observe(self, session_id: str) -> tuple[str, AuthorityProbe, bool]:
        """Read the earlier Host's state for ``session_id`` under one deadline.

        Returns the authority path, its probe, and -- for an absent authority --
        whether the indexed PIDs (:meth:`expect_record`) are provably gone.
        Every failure (an unreachable or drifted machine, malformed output, the
        deadline, an SSH connection the transport reports lost) raises a
        value-free, unchained ``ConnectionError``: the state is unknown, never
        "absent" or "dead"; cancellation cleanup that outlives the deadline is
        tracked, never awaited. A destination that no longer
        matches the recorded one keeps its :class:`SshDestinationError` type
        and the destination module's own message, which names the drifted
        fields but never their values. Cancellation propagates.
        """
        async def observe() -> tuple[str, AuthorityProbe, bool]:
            state_remote = await self._authority_path(session_id)
            probe = await self._inspect(state_remote)
            gone = probe.authority == "absent" and await self._expected_gone(session_id)
            return state_remote, probe, gone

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
        authority is accepted only once those PIDs are provably gone, exactly
        as :meth:`recover_record` would require. Every error this raises is
        value-free and unchained (see :func:`_launch_failure`).
        """
        observed: tuple[str, AuthorityProbe, bool] | None
        try:
            observed = await self._observe(session_id)
        except ConnectionError:
            observed = None
        if observed is None:
            raise RemoteSpawnCleanupPendingError(
                f"could not inspect the earlier mesh Session Host state for "
                f"{session_id}; refusing to launch over it"
            )
        _state_remote, probe, gone = observed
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

    async def _abort_remote_launch(
        self,
        state_remote: str,
        session_id: str,
        *,
        expected_nonce: str | None = None,
    ) -> bool:
        """Retire a launch that failed after starting, through the Host itself."""
        return await stop_mesh_host(
            self.transport,
            self.transport.ssh_config(),
            state_file=state_remote,
            session_id=session_id,
            nonce=expected_nonce or "",
            cleanup=self._cleanup,
        )

    async def abort_spawned(self, spawned: SpawnedHost, session_id: str) -> bool:
        return await self._abort_remote_launch(
            spawned.state_file, session_id, expected_nonce=spawned.nonce,
        )

    async def recover_record(self, session_id: str) -> HostRecord | None:
        """Rebuild a HostRecord from a live far-side authority; never signals.

        Returns None when no authority exists (and any PIDs registered through
        :meth:`expect_record` are provably gone), raises
        :class:`RemoteHostDeadError` only when the recorded processes are
        provably gone (see :func:`host_liveness`), and raises ``ConnectionError``
        (inconclusive) for every other state -- including an unreachable or
        drifted machine and an inspection that outlives
        :data:`INSPECT_TIMEOUT` (see :meth:`_observe`).
        """
        from .endpoints import endpoint_from_ssh_config
        from .host_index import HostRecord

        state_remote, probe, gone = await self._observe(session_id)
        if probe.authority == "absent":
            if not gone:
                raise ConnectionError(
                    f"Remote Session Host authority is missing for {session_id} "
                    "while its recorded processes may still run"
                )
            log.info("No remote Session Host authority record for %s", session_id)
            return None
        authority = _authority_of(probe, session_id)
        if authority is None:
            raise ConnectionError(
                f"Remote Session Host authority is {probe.authority} or invalid "
                f"for {session_id}"
            )
        verdict = host_liveness(probe, authority)
        if verdict == "dead":
            raise RemoteHostDeadError(
                f"Remote Session Host is dead for {session_id} "
                f"(host_pid={authority.host_pid}, child_pid={authority.child_pid})"
            )
        if verdict != "live":
            raise ConnectionError(
                f"Remote Session Host liveness is inconclusive for {session_id} "
                f"(state={authority.state})"
            )
        state = authority.record
        fields = _recovered_fields(state, session_id)
        reverse = fields["reverse_forwards"]
        get_extra = getattr(self.transport, "endpoint_extra", None)
        extra = (get_extra() or {}) if callable(get_extra) else {}
        endpoint = endpoint_from_ssh_config(
            self.transport.ssh_config(), authority.port, 0, kind=self.boundary,
            reverse_forwards=reverse, extra=extra,
        )
        return HostRecord(
            session_id=session_id,
            port=0,
            host_pid=authority.host_pid,
            child_pid=authority.child_pid,
            host_version=fields["host_version"],
            protocol_version=fields["protocol_version"],
            state_file=state_remote,
            created_at=fields["created_at"],
            nonce=authority.nonce,
            boundary=self.boundary,
            endpoint=endpoint,
            extra={
                "recovered_from_remote": True,
                "remote_authority_v2": True,
                "child_executable": fields["child_executable"],
                "cwd": fields["cwd"],
            },
        )


def _recovered_fields(state: Mapping[str, Any], session_id: str) -> dict[str, Any]:
    """The optional authority fields a recovered record carries, type-checked.

    ``reverse_forwards`` decides which relay ports a re-established forward
    asks for, so a value the launcher could not have written (a bare string,
    a non-loopback spec) makes recovery inconclusive rather than guessing.
    """
    def bad(name: str) -> ConnectionError:
        return ConnectionError(
            f"Remote Session Host authority field {name!r} is malformed for {session_id}"
        )

    def absent_as(name: str, default: Any) -> Any:
        # Only a missing or ``null`` field takes the default; ``false``, ``0``
        # or ``""`` are not quietly read as "absent".
        value = state.get(name)
        return default if value is None else value

    protocol = absent_as("protocol_version", 1)
    if type(protocol) is not int or protocol < 1:
        raise bad("protocol_version")
    created = absent_as("created_at", 0.0)
    if not (
        # A JSON integer can exceed the float range; bound it before converting.
        type(created) is int and 0 <= created <= _MAX_EPOCH
        or type(created) is float and math.isfinite(created) and created >= 0
    ):
        raise bad("created_at")
    forwards = absent_as("reverse_forwards", [])
    if not isinstance(forwards, list) or any(relay_spec_port(spec) is None for spec in forwards):
        raise bad("reverse_forwards")
    text: dict[str, str] = {}
    for name in ("host_version", "child_executable", "cwd"):
        value = absent_as(name, "")
        if not isinstance(value, str) or "\0" in value:
            raise bad(name)
        text[name] = value
    return {
        "protocol_version": protocol,
        "created_at": float(created),
        "reverse_forwards": [str(spec) for spec in forwards],
        **text,
    }


def _spawner(
    transport: MeshSshTransport,
    remote_dir: str,
    *,
    ready_timeout: float,
    unexpected_reap_seconds: float,
    active_reap_seconds: float,
    require_relay_ready: bool = False,
    relay_ready_timeout: float | None = None,
) -> MeshSshSpawner:
    return MeshSshSpawner(
        transport,
        remote_dir=remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
    )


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

    Resolves the remote home over SSH (raising ``ConnectionError`` or
    ``TimeoutError`` when the machine is unreachable) so the bundle and logs
    live in a per-user ``0700`` directory. ``reverse_forwards`` are
    credential-relay specs from :func:`.ssh_transport.plan_ssh_auth_hooks`.
    """
    if not far_side_ssh_supported(target):
        raise ValueError("target does not support a far-side SSH Session Host")
    transport = transport or MeshSshTransport(
        str(target.host), reverse_forwards=reverse_forwards,
    )
    home = await transport.home_dir()
    transport.remote_dir = ssh_remote_dir(home)
    return _spawner(
        transport,
        transport.remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
    )


def ssh_recovery_group_key(record: Any) -> str | None:
    """Recovery group for a mesh SSH Host record, else ``None``.

    Only the mesh transport records ``boundary == "ssh"`` and it always marks
    the record ``remote_authority_v2``, so a mesh record that lacks the marker
    or whose endpoint is malformed (see :func:`validate_mesh_endpoint`) raises
    ``ValueError`` rather than being mistaken for another venue and silently
    skipped; callers must contain that to the one record.
    """
    if getattr(record, "boundary", None) != "ssh":
        return None
    extra = getattr(record, "extra", None)
    if not isinstance(extra, Mapping) or extra.get("remote_authority_v2") is not True:
        raise ValueError("mesh SSH Session Host record lacks its authority marker")
    endpoint = validate_mesh_endpoint(getattr(record, "endpoint", None))
    # Records share an inspecting spawner only when they name the same machine
    # connection (alias, user, raw port selection, config file, pinned
    # destination and machine id, ...) and launch directory; grouping by alias
    # alone could classify one Host by another's machine.
    identity = ssh_connection_key(ssh_config_from_endpoint(endpoint))
    destination = parse_destination(endpoint.get("ssh_destination")) or {}
    pinned = hashlib.sha256(
        json.dumps(destination, sort_keys=True).encode("utf-8"),
    ).hexdigest()[:16]
    return f"ssh:{identity}:{pinned}:{endpoint['remote_dir']}"


def group_mesh_record(
    groups: dict[str, tuple[Any, list[tuple[Any, Any]]]],
    session: Any,
    record: Any,
    *,
    ready_timeout: float,
    unexpected_reap_seconds: float,
    active_reap_seconds: float,
) -> bool:
    """Add an indexed mesh SSH record to its recovery group.

    Returns ``False`` for a record of another venue. Raises when a mesh record
    is malformed; ``groups`` is updated only once the record has been fully
    accepted, so the caller can hold that one session and continue.
    """
    key = ssh_recovery_group_key(record)
    if key is None:
        return False
    entry = groups.get(key)
    if entry is None:
        entry = (ssh_spawner_from_endpoint(
            record.endpoint,
            ready_timeout=ready_timeout,
            unexpected_reap_seconds=unexpected_reap_seconds,
            active_reap_seconds=active_reap_seconds,
        ), [])
    entry[0].expect_record(record)
    groups[key] = entry
    entry[1].append((session, record))
    return True


def ssh_spawner_from_endpoint(
    endpoint: Mapping[str, Any],
    *,
    ready_timeout: float = 120.0,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    manager: ConnectionManager | None = None,
) -> MeshSshSpawner:
    """Spawner for restart-time authority inspection of a mesh SSH Host.

    Rebuilt from the endpoint alone (no I/O until used), so a restarted bridge
    can classify, reattach or retire the Host without its original target.
    """
    transport = ssh_transport_from_endpoint(validate_mesh_endpoint(endpoint), manager=manager)
    if not transport.remote_dir:
        raise ValueError("mesh SSH Session Host endpoint lacks its remote_dir")
    return _spawner(
        transport,
        transport.remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
    )
