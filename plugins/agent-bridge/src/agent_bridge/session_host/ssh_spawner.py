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
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol

from .spawner import CodeSpaceSpawner, RemoteHostDeadError, RemoteSpawnCleanupPendingError, SpawnedHost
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
)

if TYPE_CHECKING:
    from ssh_manager import SSHConfig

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
_RELAY_SPEC = re.compile(r"([1-9][0-9]{0,4}):127\.0\.0\.1:([1-9][0-9]{0,4})")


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

    return LocalForward(config, remote_port, ready_timeout=15.0)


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
    ) -> None:
        self._config = config
        self._authority = authority
        self._forward_factory = forward_factory
        self._client_factory = client_factory
        self._forward: _Forward | None = None
        self._port = 0
        self.sent = False

    async def attempt(self, timeout: float) -> None:
        if self.sent:
            return
        try:
            await asyncio.wait_for(self._send(), max(timeout, 0.1))
        except (ConnectionError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
            log.debug("Session Host TERMINATE attempt failed: %s", exc)
            await self._drop_forward()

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

    async def _drop_forward(self) -> None:
        forward, self._forward = self._forward, None
        if forward is not None:
            with contextlib.suppress(Exception):
                await forward.cancel()

    async def close(self) -> None:
        await self._drop_forward()


async def _drain(client: _Client) -> None:
    async for _frame in client.frames():
        pass


async def _budgeted_probe(
    transport: ProbeTransport,
    path: str,
    pids: tuple[int, ...],
    deadline: float,
) -> AuthorityProbe | None:
    """One probe bounded by what is left of the stop budget.

    The transport gets the same timeout, and the outer ``wait_for`` holds the
    bound even if a transport spends extra time connecting first. ``None``
    means the budget ran out before the probe could answer (inconclusive).
    """
    budget = min(deadline - asyncio.get_running_loop().time(), _PROBE_TIMEOUT_CAP)
    if budget < _PROBE_TIMEOUT_FLOOR:
        return None
    try:
        return await asyncio.wait_for(
            probe_host(transport, path, pids, timeout=budget), budget,
        )
    except (TimeoutError, asyncio.TimeoutError):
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
) -> bool:
    """Stop one far-side Host without signalling any far-side process.

    Returns True only when the authority names this exact launch (session and
    nonce) and every recorded process it still owns (the Host, plus its child
    unless the Host already published ``child_exited``) is then proven gone.
    A missing or foreign authority, a Host that never accepts TERMINATE, or a
    process that does not exit before ``timeout`` returns False so the caller
    keeps the record and target ownership. Every probe and TERMINATE attempt
    is bounded by what is left of ``timeout``, so a stalled machine also ends
    the stop as False within the budget; only tearing down a forward this
    stop opened (after a failed attempt, or on return) adds that forward's own
    bounded termination grace. A transport failure while probing raises
    ``ConnectionError`` (also inconclusive).
    """
    if not state_file or not nonce:
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    probe = await _budgeted_probe(transport, state_file, (), deadline)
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
    pids = owned_pids(authority)
    baseline = {pid: probe.process(pid) for pid in pids}
    if host_liveness(probe, authority) == "dead":
        return True
    terminator = _Terminator(
        config, authority, forward_factory=forward_factory,
        client_factory=client_factory,
    )
    try:
        while True:
            remaining = deadline - loop.time()
            if not terminator.sent and remaining >= 2 * _PROBE_TIMEOUT_FLOOR:
                # Leave at least half of what is left for the verifying probe.
                await terminator.attempt(min(remaining / 2, _ATTEMPT_TIMEOUT))
            current = await _budgeted_probe(transport, "", pids, deadline)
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
        await terminator.close()


async def stop_mesh_host_record(record: Any, endpoint: Mapping[str, Any]) -> bool:
    """:func:`stop_mesh_host` for a durable host-index record."""
    from .endpoints import ssh_config_from_endpoint
    from .ssh_transport import ssh_transport_from_endpoint

    session_id = str(getattr(record, "session_id", "") or "")
    try:
        return await stop_mesh_host(
            ssh_transport_from_endpoint(endpoint),
            ssh_config_from_endpoint(dict(endpoint)),
            state_file=str(getattr(record, "state_file", "") or ""),
            session_id=session_id,
            nonce=str(getattr(record, "nonce", "") or ""),
        )
    except Exception:
        log.warning(
            "Mesh Session Host stop for %s was inconclusive", session_id, exc_info=True,
        )
        return False


class MeshSshSpawner(CodeSpaceSpawner):
    """:class:`CodeSpaceSpawner` for mesh SSH hosts; never signals far-side PIDs."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._expected: dict[str, tuple[int, int]] = {}

    def expect_record(self, record: Any) -> None:
        """Remember an indexed record's PIDs for :meth:`recover_record`.

        An indexed Host always published an authority file and the bridge never
        deletes it, so a missing file is only "missing" (releasable) once the
        recorded PIDs are provably gone.
        """
        self._expected[str(record.session_id)] = (
            int(getattr(record, "host_pid", 0) or 0),
            int(getattr(record, "child_pid", 0) or 0),
        )

    async def _inspect(self, state_remote: str) -> AuthorityProbe:
        return await probe_host(self.transport, state_remote)

    async def _expected_gone(self, session_id: str) -> bool:
        pids = tuple(pid for pid in self._expected.get(session_id, ()) if pid > 1)
        if session_id not in self._expected:
            return True
        if not pids:
            return False
        probe = await probe_host(self.transport, "", pids)
        return bool(probe.boot_id) and all(probe.process(pid).gone for pid in pids)

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        """Launch unless an earlier Host for this session is not provably dead."""
        state_remote = await self._authority_path(session_id)
        probe = await self._inspect(state_remote)
        if probe.authority != "absent":
            authority = _authority_of(probe, session_id)
            verdict = "malformed" if authority is None else host_liveness(probe, authority)
            if verdict != "dead":
                raise RemoteSpawnCleanupPendingError(
                    f"an earlier mesh Session Host for {session_id} is {verdict} "
                    f"(authority {probe.authority}); refusing to launch over it"
                )
        return await super().spawn(child_argv, cwd=cwd, env=env, session_id=session_id)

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
        provably gone (see :func:`host_liveness`), and raises ``ConnectionError`` (inconclusive) for every
        other state.
        """
        from .endpoints import endpoint_from_ssh_config
        from .host_index import HostRecord

        state_remote = await self._authority_path(session_id)
        probe = await self._inspect(state_remote)
        if probe.authority == "absent":
            if not await self._expected_gone(session_id):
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


def _relay_spec(spec: object) -> str | None:
    if not isinstance(spec, str):
        return None
    match = _RELAY_SPEC.fullmatch(spec)
    if match is None or not all(int(port) <= 65535 for port in match.groups()):
        return None
    return spec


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

    protocol = state.get("protocol_version", 1)
    if not isinstance(protocol, int) or isinstance(protocol, bool) or protocol < 1:
        raise bad("protocol_version")
    created = state.get("created_at") or 0.0
    if (
        not isinstance(created, (int, float)) or isinstance(created, bool)
        or not math.isfinite(created) or created < 0
    ):
        raise bad("created_at")
    raw_forwards = state.get("reverse_forwards") or []
    if not isinstance(raw_forwards, list):
        raise bad("reverse_forwards")
    forwards = [_relay_spec(spec) for spec in raw_forwards]
    if any(spec is None for spec in forwards):
        raise bad("reverse_forwards")
    text: dict[str, str] = {}
    for name in ("host_version", "child_executable", "cwd"):
        value = state.get(name) or ""
        if not isinstance(value, str):
            raise bad(name)
        text[name] = value
    return {
        "protocol_version": protocol,
        "created_at": float(created),
        "reverse_forwards": [spec for spec in forwards if spec is not None],
        **text,
    }
