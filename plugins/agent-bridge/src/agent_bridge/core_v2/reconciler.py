"""Unified registration-file rediscovery and SessionHost/ACP reconnect loop.

When an SSH connection drops or the local bridge daemon restarts, the remote
Copilot Driver SessionHost keeps running. ``RegistrationReconciler`` reads
live target registration files through ``VenueTransport.list_registrations``,
opens a fresh tunnel, and reattaches to SessionHost/ACP from ``last_acked``
without requiring distributed positive-proof chains.
"""

from __future__ import annotations

import asyncio
import inspect as py_inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from agent_bridge.session_host import far_side_client, far_side_v2

from .transports import (
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueTransport,
    select_registration,
    tunnel_dial,
)

if TYPE_CHECKING:
    from ssh_manager import UnixEndpoint


class ReconcileOutcome(str, Enum):
    """Outcome of a single registration-file rediscovery and attach pass."""

    RECONNECTED = "reconnected"
    UNREACHABLE = "unreachable"
    SKIPPED_SLEEPING = "skipped_sleeping"
    ABSENT = "absent"
    ATTACH_REFUSED = "attach_refused"


@dataclass(frozen=True)
class SessionHostTarget:
    """Bridge-side coordinates needed to rediscover and reattach a SessionHost."""

    session_id: str
    secret_hex: str = field(repr=False)
    launch_id: str | None = None
    last_acked: int = 0
    expected_host_pid: int | None = None
    expected_start_ticks: int | None = None
    expected_boot_id: str | None = None
    expected_pidns: str | None = None


@dataclass
class ConnectedHost:
    """Live tunnel + SessionHost/ACP attachment produced by reconciliation."""

    registration: HostRegistration
    tunnel: TunnelHandle
    attachment: Any = field(repr=False)
    _client_closed: bool = field(default=False, init=False, repr=False)
    _tunnel_closed: bool = field(default=False, init=False, repr=False)

    async def close(self) -> None:
        """Close the attachment client and underlying tunnel idempotently.

        Each resource is marked closed only after its cleanup completes so a
        failed or cancelled close can be retried cleanly.
        """
        try:
            if not self._client_closed:
                client = getattr(self.attachment, "client", self.attachment)
                closer = getattr(client, "aclose", None) or getattr(client, "close", None)
                if callable(closer):
                    res = closer()
                    if py_inspect.isawaitable(res):
                        await res
                self._client_closed = True
        finally:
            if not self._tunnel_closed:
                await self.tunnel.close()
                self._tunnel_closed = True


@dataclass(frozen=True)
class ReconcileResult:
    """Result of one rediscovery/reconnect attempt."""

    outcome: ReconcileOutcome
    connected: ConnectedHost | None = None
    registration: HostRegistration | None = None
    reason: str | None = None


AttachFn = Callable[
    ["str | UnixEndpoint", int | None, HostRegistration, SessionHostTarget],
    Awaitable[Any],
]


async def attach_driver_v2(
    connect_host: str | UnixEndpoint,
    connect_port: int | None,
    reg: HostRegistration,
    target: SessionHostTarget,
    *,
    timeout: float = far_side_client.ATTACH_TIMEOUT_S,
) -> far_side_client.Attachment:
    """Authenticate and attach to a Copilot Driver v2 SessionHost via ``open_attach``."""
    if reg.host_start_ticks is None or reg.boot_id is None:
        raise far_side_v2.FarSideError("bad-arguments")
    auth = far_side_v2.make_auth(target.secret_hex, target.session_id, reg.launch_id)
    expected = far_side_v2.expected_identity(
        port=reg.remote_port,
        host_pid=reg.host_pid,
        host_start_ticks=reg.host_start_ticks,
        boot_id=reg.boot_id,
    )
    return await far_side_client.open_attach(
        connect_host,
        connect_port,
        auth,
        expected,
        last_acked=target.last_acked,
        timeout=timeout,
    )


def _identity_matches(reg: HostRegistration, target: SessionHostTarget) -> bool:
    if target.expected_host_pid is not None and reg.host_pid != target.expected_host_pid:
        return False
    if target.expected_start_ticks is not None and reg.host_start_ticks != target.expected_start_ticks:
        return False
    if target.expected_boot_id is not None and reg.boot_id != target.expected_boot_id:
        return False
    if target.expected_pidns is not None and reg.pidns != target.expected_pidns:
        return False
    return True


class RegistrationReconciler:
    """Rediscovers live SessionHosts from target registration files and reconnects."""

    def __init__(self, *, attach_fn: AttachFn = attach_driver_v2) -> None:
        self._attach_fn = attach_fn
        self._unclosed_tunnels: dict[str, list[TunnelHandle]] = {}
        self._cleanup_locks: dict[str, list[Any]] = {}
        self._retirement_cleanup: dict[str, asyncio.Task[bool]] = {}

    def _borrow_cleanup_lock(self, session_id: str) -> asyncio.Lock:
        entry = self._cleanup_locks.get(session_id)
        if entry is None:
            lock = asyncio.Lock()
            self._cleanup_locks[session_id] = [lock, 1]
            return lock
        entry[1] = int(entry[1]) + 1
        lock_obj: asyncio.Lock = entry[0]
        return lock_obj

    def _release_cleanup_lock(self, session_id: str) -> None:
        entry = self._cleanup_locks.get(session_id)
        if entry is None:
            return
        remaining = int(entry[1]) - 1
        if remaining <= 0:
            self._cleanup_locks.pop(session_id, None)
        else:
            entry[1] = remaining

    def _retain_tunnel(self, session_id: str, tunnel: TunnelHandle) -> None:
        bucket = self._unclosed_tunnels.setdefault(session_id, [])
        if tunnel not in bucket:
            bucket.append(tunnel)

    async def _close_or_retain(self, session_id: str, tunnel: TunnelHandle) -> bool:
        """Close ``tunnel``, retaining it under ``session_id`` if cleanup fails or cancels."""
        try:
            await tunnel.close()
            return True
        except Exception:
            self._retain_tunnel(session_id, tunnel)
            return False
        except BaseException:
            self._retain_tunnel(session_id, tunnel)
            raise

    async def _settle_unclosed_tunnels(self, session_id: str) -> bool:
        """Serialize and retry cleanup for any unclosed tunnels for ``session_id``."""
        lock = self._borrow_cleanup_lock(session_id)
        try:
            async with lock:
                pending = list(self._unclosed_tunnels.get(session_id, ()))
                if not pending:
                    return True
                all_closed = True
                for tunnel in pending:
                    try:
                        await tunnel.close()
                    except Exception:
                        all_closed = False
                    else:
                        bucket = self._unclosed_tunnels.get(session_id)
                        if bucket is not None and tunnel in bucket:
                            bucket.remove(tunnel)
                            if not bucket:
                                self._unclosed_tunnels.pop(session_id, None)
                return all_closed and not self._unclosed_tunnels.get(session_id)
        finally:
            self._release_cleanup_lock(session_id)

    async def close_pending_tunnels(self) -> None:
        """Attempt to settle all retained unclosed tunnels across all sessions."""
        for session_id in list(self._unclosed_tunnels):
            await self._settle_unclosed_tunnels(session_id)

    async def settle_retained_tunnels(self, session_id: str, *, timeout: float) -> bool:
        from agent_bridge.session_host.deferred_cleanup import retain_cleanup

        task = self._retirement_cleanup.get(session_id)
        if task is None:
            if not self._unclosed_tunnels.get(session_id):
                return True
            task = retain_cleanup(asyncio.create_task(self._settle_unclosed_tunnels(session_id)))
            self._retirement_cleanup[session_id] = task
            task.add_done_callback(lambda _: self._retirement_cleanup.pop(session_id, None))
        done, _ = await asyncio.wait({task}, timeout=timeout)
        return bool(done) and task.result()

    async def reconcile_once(
        self,
        target: SessionHostTarget,
        transport: VenueTransport,
        *,
        passive: bool = True,
    ) -> ReconcileResult:
        """Execute one rediscovery and reconnect pass for ``target``."""
        if passive and not transport.capabilities.allow_passive_probe:
            return ReconcileResult(
                outcome=ReconcileOutcome.SKIPPED_SLEEPING,
                reason="passive-probe-disabled",
            )

        if passive and not transport.capabilities.allow_wake_on_reconcile:
            try:
                awake = await transport.is_target_awake()
            except TransportUnavailableError as exc:
                return ReconcileResult(outcome=ReconcileOutcome.UNREACHABLE, reason=str(exc) or "target-unreachable")
            if awake is False:
                return ReconcileResult(outcome=ReconcileOutcome.SKIPPED_SLEEPING, reason="target-stopped")
            if awake is not True:
                return ReconcileResult(outcome=ReconcileOutcome.UNREACHABLE, reason="target-awake-unknown")

        try:
            registrations = await transport.list_registrations(target.session_id)
        except TransportUnavailableError as exc:
            return ReconcileResult(outcome=ReconcileOutcome.UNREACHABLE, reason=str(exc) or "transport-unavailable")

        reg = select_registration(
            registrations,
            session_id=target.session_id,
            preferred_launch_id=target.launch_id,
        )
        if reg is None:
            return ReconcileResult(outcome=ReconcileOutcome.ABSENT, reason="registration-not-found")

        if not _identity_matches(reg, target):
            return ReconcileResult(
                outcome=ReconcileOutcome.ATTACH_REFUSED,
                registration=reg,
                reason="registration-identity-mismatch",
            )

        if not await self._settle_unclosed_tunnels(target.session_id):
            return ReconcileResult(
                outcome=ReconcileOutcome.UNREACHABLE,
                registration=reg,
                reason="pending-tunnel-cleanup",
            )

        try:
            tunnel = await transport.open_tunnel(reg)
        except TransportUnavailableError as exc:
            return ReconcileResult(
                outcome=ReconcileOutcome.UNREACHABLE,
                registration=reg,
                reason=str(exc) or "tunnel-unavailable",
            )

        try:
            connect_host, connect_port = tunnel_dial(tunnel)
            attachment = await self._attach_fn(connect_host, connect_port, reg, target)
        except far_side_v2.FarSideError as exc:
            await self._close_or_retain(target.session_id, tunnel)
            if exc.code in {"unavailable", "timed_out"}:
                return ReconcileResult(
                    outcome=ReconcileOutcome.UNREACHABLE,
                    registration=reg,
                    reason=exc.code,
                )
            return ReconcileResult(
                outcome=ReconcileOutcome.ATTACH_REFUSED,
                registration=reg,
                reason=exc.code,
            )
        except (TransportUnavailableError, OSError) as exc:
            await self._close_or_retain(target.session_id, tunnel)
            return ReconcileResult(
                outcome=ReconcileOutcome.UNREACHABLE,
                registration=reg,
                reason=str(exc) or type(exc).__name__,
            )
        except BaseException:
            await self._close_or_retain(target.session_id, tunnel)
            raise

        return ReconcileResult(
            outcome=ReconcileOutcome.RECONNECTED,
            connected=ConnectedHost(registration=reg, tunnel=tunnel, attachment=attachment),
            registration=reg,
        )

    async def wait_and_reconnect(
        self,
        target: SessionHostTarget,
        transport: VenueTransport,
        *,
        initial_backoff_s: float = 0.5,
        max_backoff_s: float = 15.0,
        max_attempts: int | None = None,
        passive: bool = True,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> ReconcileResult:
        """Retry ``reconcile_once`` with bounded backoff while the transport is ``UNREACHABLE``.

        Stops immediately on ``RECONNECTED``, ``ABSENT``, ``SKIPPED_SLEEPING``,
        ``ATTACH_REFUSED``, ``max_attempts``, or cancellation.
        """
        if max_attempts is not None and max_attempts < 1:
            raise ValueError("max_attempts must be >= 1 when specified")
        if (
            not math.isfinite(initial_backoff_s)
            or not math.isfinite(max_backoff_s)
            or initial_backoff_s <= 0
            or max_backoff_s <= 0
        ):
            raise ValueError("backoff values must be finite and positive")

        delay = min(initial_backoff_s, max_backoff_s)
        attempt = 0
        while True:
            attempt += 1
            result = await self.reconcile_once(target, transport, passive=passive)
            if result.outcome is not ReconcileOutcome.UNREACHABLE:
                return result
            if max_attempts is not None and attempt >= max_attempts:
                return result
            await sleep_fn(delay)
            delay = min(max_backoff_s, delay * 2.0)
