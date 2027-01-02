"""Re-check a generated data forward without moving its existing ACP callback."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any

from ssh_manager.generated_profile import GeneratedHostProfile
from zdd.private_protocol import Deadline, PrivateIPCError, Refusal

from ..acp_client import AcpClient
from ..acp_current_requests import PendingOccurrence
from ..committed_cleanup import run_held
from ..session_host import far_side_client
from ..session_host.acp_adapter import AcpStreams
from ..session_host.ssh_destination import SshDestinationError, SshTransportError
from ..session_host.ssh_transport import MeshSshTransport
from .acp_driver import AcpSessionDriver
from .driver_transport import DriverRemoteVenueTransport
from .mesh_profile import (
    ForwardReadback, _read_owner_export, close_readback_forward, establish_owned_forward, owns_generated_forward,
    retry_readback_forwards,
)
from .reconciler import ConnectedHost
from .transports import HostRegistration, TransportUnavailableError, TunnelHandle


@dataclass(frozen=True)
class HostedConnectionReadback:
    """One authenticated cursor sample and original waiter, not far-owner placement authority."""

    occurrence: PendingOccurrence = field(repr=False)
    session_id: str = field(repr=False)
    acp_session_id: str = field(repr=False)
    launch_id: str = field(repr=False)
    generation: str = field(repr=False)
    attachment_epoch: int
    last_acked: int


@dataclass(frozen=True, repr=False)
class _Incumbent:
    connected: ConnectedHost
    registration: HostRegistration
    attachment: far_side_client.Attachment
    tunnel: TunnelHandle
    client: AcpClient
    streams: AcpStreams
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    tracking: object
    connection: object
    waiter: asyncio.Future[Any]
    child_pid: int
    readback: HostedConnectionReadback


def _observe(driver: AcpSessionDriver) -> _Incumbent:
    client = driver.acp_client
    streams = driver._streams
    connected = driver._connected
    attachment = connected.attachment
    registration = connected.registration
    if (
        type(client) is not AcpClient or type(streams) is not AcpStreams
        or type(connected) is not ConnectedHost or type(attachment) is not far_side_client.Attachment
        or type(registration) is not HostRegistration or registration.protocol_version != 2
        or type(attachment.attachment_epoch) is not int or attachment.attachment_epoch <= 0
        or driver._closed or driver._client_closed or driver._streams_closed or driver._host_closed
        or driver._transport_lost_seen or connected._client_closed or connected._tunnel_closed
        or driver._tracking._inner is not attachment.client
        or streams.reader.at_eof() or streams.writer.is_closing() or streams.child_exit_code is not None
        or len(streams._tasks) != 2 or any(task.done() for task in streams._tasks)
        or client._connection is None or not client.acp_session_id
        or client.acp_session_id != driver.acp_session_id
        or not attachment.client.child_alive
    ):
        raise TransportUnavailableError("hosted-incumbent-unavailable")
    binding = driver._readback_stream_binding
    if binding is None or any(
        actual is not selected
        for actual, selected in zip((client, streams.reader, streams.writer, client._connection), binding, strict=True)
    ):
        raise TransportUnavailableError("hosted-incumbent-rebound")
    current = client.current_requests.hosted_waiter(client)
    if current is None:
        raise TransportUnavailableError("hosted-callback-unknown")
    waiter, occurrence = current
    return _Incumbent(
        connected, registration, attachment, connected.tunnel, client, streams, streams.reader, streams.writer,
        driver._tracking, client._connection, waiter, attachment.hello.child_pid,
        HostedConnectionReadback(
            occurrence, registration.session_id, client.acp_session_id, registration.launch_id,
            attachment.generation, attachment.attachment_epoch, driver.last_acked,
        ),
    )


def _require_same(driver: AcpSessionDriver, original: _Incumbent) -> None:
    current = _observe(driver)
    if (
        current.connected is not original.connected or current.registration is not original.registration
        or current.attachment is not original.attachment or current.client is not original.client
        or current.tunnel is not original.tunnel or current.tracking is not original.tracking
        or current.streams is not original.streams or current.connection is not original.connection
        or current.reader is not original.reader or current.writer is not original.writer
        or current.waiter is not original.waiter or current.child_pid != original.child_pid
        or current.readback != original.readback
    ):
        raise TransportUnavailableError("hosted-incumbent-changed")


async def _export_resolution(
    owner: DriverRemoteVenueTransport, mesh: MeshSshTransport, deadline: Deadline,
) -> GeneratedHostProfile:
    try:
        async with owner._readback_export_lock:
            admission = threading.Lock()
            aborted = False
            started = False

            def export() -> dict[str, Any]:
                nonlocal started
                with admission:
                    if aborted or owner._closing:
                        raise PrivateIPCError(Refusal.CANCELLED)
                    started = True
                return _read_owner_export(mesh.host_alias, timeout=deadline.remaining())

            deadline.remaining()
            pending = asyncio.get_running_loop().run_in_executor(None, export)
            try:
                payload = await asyncio.shield(pending)
            except asyncio.CancelledError:
                with admission:
                    aborted = True
                    if not started:
                        pending.cancel()
                while not pending.done():
                    try:
                        await asyncio.wait({pending})
                    except asyncio.CancelledError:
                        continue
                if not pending.cancelled():
                    pending.exception()
                raise
            deadline.remaining()
        return GeneratedHostProfile.from_payload(payload, mesh.host_alias)
    except (TransportUnavailableError, ValueError):
        raise TransportUnavailableError("hosted-forward-resolution-changed") from None


async def readback_hosted_connection(
    transport: DriverRemoteVenueTransport, driver: AcpSessionDriver, deadline: Deadline,
) -> HostedConnectionReadback:
    """Inspect an independently opened data forward and return only to the same live callback owner."""
    if (
        type(transport) is not DriverRemoteVenueTransport or type(driver) is not AcpSessionDriver
        or type(transport._transport) is not MeshSshTransport
        or not transport._transport.requires_forward_identity or transport._closing
    ):
        raise TransportUnavailableError("hosted-forward-unqualified")
    mesh = transport._transport
    original = _observe(driver)
    registration = original.registration
    if not owns_generated_forward(transport, original.tunnel, registration):
        raise TransportUnavailableError("hosted-forward-owner-mismatch")
    if registration.boot_id is None or registration.host_start_ticks is None:
        raise TransportUnavailableError("hosted-forward-unqualified")
    def require_owner() -> None:
        deadline.remaining()
        if transport._closing or transport._transport is not mesh or not owns_generated_forward(
            transport, original.tunnel, registration,
        ):
            raise TransportUnavailableError("hosted-forward-unqualified")
        _require_same(driver, original)

    async def attempt() -> HostedConnectionReadback:
        profile = await _export_resolution(transport, mesh, deadline)
        try:
            await mesh.verify_generated_resolution(profile, timeout=deadline.remaining())
        except (SshDestinationError, SshTransportError):
            raise TransportUnavailableError("hosted-forward-resolution-changed") from None

        async def recheck_resolution() -> None:
            if await _export_resolution(transport, mesh, deadline) != profile:
                raise TransportUnavailableError("hosted-forward-resolution-changed")
            require_owner()

        probe = ForwardReadback(
            original.tunnel, original.readback.generation, original.child_pid, original.readback.last_acked,
            original.readback.attachment_epoch, deadline, before_sample=recheck_resolution,
        )
        async with transport._readback_probe_lock:
            require_owner()
            if not await retry_readback_forwards(transport, registration.session_id):
                raise TransportUnavailableError("hosted-forward-unqualified")
            require_owner()
            candidate = await establish_owned_forward(transport, registration, readback=probe)
            closed, interrupted = await run_held(
                lambda: close_readback_forward(transport, registration.session_id, candidate), "hosted-readback",
            )
            if interrupted:
                raise asyncio.CancelledError
            if not closed:
                raise TransportUnavailableError("hosted-forward-cleanup-unconfirmed")
        require_owner()
        return original.readback

    try:
        timeout = deadline.remaining()
        result = await transport._readback_cleanup.within(attempt(), timeout)
        require_owner()
        return result
    except (TimeoutError, asyncio.TimeoutError):
        raise TransportUnavailableError("hosted-forward-deadline") from None
    except PrivateIPCError as error:
        if error.reason not in (Refusal.DEADLINE, Refusal.CANCELLED):
            raise
        message = "hosted-forward-cancelled" if error.reason is Refusal.CANCELLED else "hosted-forward-deadline"
        raise TransportUnavailableError(message) from None
