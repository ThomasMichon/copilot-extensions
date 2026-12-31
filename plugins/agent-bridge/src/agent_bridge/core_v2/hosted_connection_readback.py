"""Re-check a generated data forward without moving its existing ACP callback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from ssh_manager.generated_profile import GeneratedHostProfile
from zdd.private_protocol import Deadline

from ..acp_client import AcpClient
from ..acp_current_requests import PendingOccurrence
from ..session_host import far_side_client, far_side_v2
from ..session_host.acp_adapter import AcpStreams
from ..session_host.ssh_destination import SshDestinationError, SshTransportError
from ..session_host.ssh_transport import MeshSshTransport
from .acp_driver import AcpSessionDriver
from .driver_transport import DriverRemoteVenueTransport
from .mesh_profile import _read_owner_export, establish_owned_forward, owns_generated_forward
from .reconciler import ConnectedHost
from .transports import HostRegistration, TransportUnavailableError, TunnelHandle, tunnel_dial


@dataclass(frozen=True)
class HostedConnectionReadback:
    """Data-route and original local waiter evidence, not far-owner placement authority."""

    occurrence: PendingOccurrence = field(repr=False)
    session_id: str = field(repr=False)
    acp_session_id: str = field(repr=False)
    launch_id: str = field(repr=False)
    generation: str = field(repr=False)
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
    current = client.current_requests.hosted_waiter(client)
    if current is None:
        raise TransportUnavailableError("hosted-callback-unknown")
    waiter, occurrence = current
    return _Incumbent(
        connected, registration, attachment, connected.tunnel, client, streams, streams.reader, streams.writer,
        driver._tracking, client._connection, waiter, attachment.hello.child_pid,
        HostedConnectionReadback(
            occurrence, registration.session_id, client.acp_session_id, registration.launch_id,
            attachment.generation, driver.last_acked,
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


async def _export_resolution(mesh: MeshSshTransport, deadline: Deadline) -> GeneratedHostProfile:
    try:
        payload = await asyncio.wait_for(
            asyncio.to_thread(_read_owner_export, mesh.host_alias), deadline.remaining(),
        )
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
    secret = transport._lookup_secret(registration.session_id, registration.launch_id)
    if secret is None:
        raise TransportUnavailableError("hosted-forward-unqualified")
    auth = far_side_v2.make_auth(secret, registration.session_id, registration.launch_id)
    expected = far_side_v2.expected_identity(
        port=registration.remote_port, host_pid=registration.host_pid,
        host_start_ticks=registration.host_start_ticks, boot_id=registration.boot_id,
        host_generation=original.readback.generation,
    )
    lock = transport._borrow_cleanup_lock(registration.session_id)
    try:
        await asyncio.wait_for(lock.acquire(), deadline.remaining())
        try:
            if transport._closing or transport._unclosed_tunnels.get(registration.session_id):
                raise TransportUnavailableError("hosted-forward-unqualified")
            profile = await _export_resolution(mesh, deadline)
            try:
                await mesh.verify_generated_resolution(profile, timeout=deadline.remaining())
            except (SshDestinationError, SshTransportError):
                raise TransportUnavailableError("hosted-forward-resolution-changed") from None
            _require_same(driver, original)
            if transport._closing or transport._transport is not mesh or not owns_generated_forward(
                transport, original.tunnel, registration,
            ):
                raise TransportUnavailableError("hosted-forward-unqualified")
            candidate = await asyncio.wait_for(
                establish_owned_forward(transport, registration), deadline.remaining(),
            )
            if candidate is original.tunnel:
                raise TransportUnavailableError("hosted-forward-not-independent")
            independent = True
            try:
                host, port = tunnel_dial(candidate)
                independent = (host, port) != tunnel_dial(original.tunnel)
                if not independent:
                    raise TransportUnavailableError("hosted-forward-not-independent")
                result = await far_side_client.inspect(host, port, auth, expected, timeout=deadline.remaining())
                snapshot = result.get("snapshot")
                if (
                    result.get("state") != "responsive" or result.get("generation") != original.readback.generation
                    or type(snapshot) is not dict or snapshot.get("child_alive") is not True
                    or snapshot.get("child_pid") != original.child_pid
                    or snapshot.get("frontend_ack") != original.readback.last_acked
                    or snapshot.get("max_seq") != original.readback.last_acked
                ):
                    raise TransportUnavailableError("hosted-forward-changed")
            finally:
                if independent and not await transport._close_or_retain(registration.session_id, candidate):
                    raise TransportUnavailableError("hosted-forward-cleanup-unconfirmed")
            if await _export_resolution(mesh, deadline) != profile:
                raise TransportUnavailableError("hosted-forward-resolution-changed")
            deadline.remaining()
            if transport._closing or transport._transport is not mesh or not owns_generated_forward(
                transport, original.tunnel, registration,
            ):
                raise TransportUnavailableError("hosted-forward-unqualified")
            _require_same(driver, original)
            return original.readback
        finally:
            lock.release()
    finally:
        transport._release_cleanup_lock(registration.session_id)
