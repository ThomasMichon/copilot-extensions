"""Re-resolve the data route without moving the original hosted ACP waiter."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_host.host_custody import boot_id, process_start_ticks
from ssh_manager.generated_profile import GeneratedHostProfile
from zdd.private_protocol import Deadline

from agent_bridge.acp_client import AcpClient
from agent_bridge.core_v2 import hosted_connection_readback as readback, mesh_profile
from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver
from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport, ForwardTunnel
from agent_bridge.core_v2.reconciler import ConnectedHost
from agent_bridge.core_v2.transports import DirectTunnel, HostRegistration, TransportUnavailableError
from agent_bridge.session_host import far_side_client
from agent_bridge.session_host.ssh_transport import MeshSshTransport
from test_acp_current_requests import permission
from test_session_host_v2_auth import _auth, _expected

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("network"),
    pytest.mark.effect("process"),
    pytest.mark.skipif(sys.platform != "linux", reason="requires an exact v2 Host identity"),
]

_ACP = """
import json, sys
for raw in sys.stdin:
    request = json.loads(raw)
    if request.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
            "result": {"protocolVersion": 1, "agentCapabilities": {}}}), flush=True)
"""

_PROFILE = (
    b"Host mesh-fixture\n    HostName mesh-fixture.example\n    User fixture\n"
    b"    Port 22\n    StrictHostKeyChecking yes\n"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "same", "unknown", "changed-profile", "late-profile", "missing-profile", "foreign-owner",
    "same-endpoint", "changed-host", "changed-cursor", "lost-owner",
    "changed-waiter",
])
async def test_readback_refuses_drift_and_returns_to_the_same_original_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    profile = GeneratedHostProfile("mesh-fixture", "a" * 64, _PROFILE)
    mesh = MeshSshTransport("mesh-fixture", generated=profile)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _ACP, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    auth = _auth()
    server = SessionHost(child, v2_auth=auth, lifetime_policy="acp")
    port = await server.serve()

    class Forward:
        async def establish(self) -> int:
            return port

        async def cancel(self) -> None:
            pass

    venue = DriverRemoteVenueTransport(
        mesh, venue_id="fixture", child_argv=(sys.executable,), forward_factory=lambda *_: Forward(),
    )
    venue.register_secret(auth.sid, auth.launch_id, auth.key.hex())
    mesh._identity = ("/fixture", "a" * 32)
    selected_profile, selected_mesh, selected_venue = profile, mesh, venue
    if case == "foreign-owner":
        selected_profile = GeneratedHostProfile(
            "other-fixture", "e" * 64, _PROFILE.replace(b"mesh-fixture", b"other-fixture"),
        )
        selected_mesh = MeshSshTransport("other-fixture", generated=selected_profile)
        selected_mesh._identity = mesh._identity
        selected_venue = DriverRemoteVenueTransport(
            selected_mesh, venue_id="other-fixture", child_argv=(sys.executable,),
        )
        selected_venue.register_secret(auth.sid, auth.launch_id, auth.key.hex())
    driver: AcpSessionDriver | None = None
    waiter_task: asyncio.Task[object] | None = None
    opened = 0
    verified = 0
    closed: list[DirectTunnel] = []
    relay: asyncio.Server | None = None
    relay_done = asyncio.Event()
    generation = server._inspection_generation
    try:
        attachment = await far_side_client.open_attach("127.0.0.1", port, auth, _expected(port), last_acked=0)
        registration = HostRegistration(
            auth.sid, auth.launch_id, port, os.getpid(),
            int(process_start_ticks(os.getpid())), boot_id(),
        )
        incumbent = await mesh_profile.establish_owned_forward(venue, registration)
        connected = ConnectedHost(registration, incumbent, attachment)
        driver = AcpSessionDriver(
            connected, AcpDriverConfig(str(tmp_path), acp_session_id="synthetic-session", auto_approve=False),
        )
        assert await driver.connect(adopt=True) == "synthetic-session"
        client = driver.acp_client
        assert type(client) is AcpClient
        if case != "unknown":
            waiter_task = await permission(client)
        waiter = client._pending_permission_future
        assert client.current_requests.snapshot(client).availability == "unknown"

        class Candidate(DirectTunnel):
            async def close(self) -> None:
                closed.append(self)
                assert relay is not None
                relay.close()
                await relay.wait_closed()
                if case != "same-endpoint":
                    await asyncio.wait_for(relay_done.wait(), 2)

        async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            peer_reader, peer_writer = await asyncio.open_connection("127.0.0.1", port)

            async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()

            tasks = [asyncio.create_task(pump(reader, peer_writer)), asyncio.create_task(pump(peer_reader, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                writer.close()
                peer_writer.close()
                await asyncio.gather(writer.wait_closed(), peer_writer.wait_closed(), return_exceptions=True)
                relay_done.set()

        def export(alias: str) -> dict[str, object]:
            assert alias == selected_mesh.host_alias
            if case == "missing-profile":
                raise TransportUnavailableError("missing fixture profile")
            return (GeneratedHostProfile("mesh-fixture", "b" * 64, _PROFILE)
                    if case == "changed-profile" or (case == "late-profile" and opened) else selected_profile).payload()

        async def verify(command: str, *, timeout: float) -> tuple[int, str, str]:
            nonlocal verified
            assert command == "true" and 0 < timeout <= 3
            verified += 1
            return 0, "", ""

        async def open_forward(owner: DriverRemoteVenueTransport, reg: HostRegistration) -> DirectTunnel:
            nonlocal opened, relay
            assert owner is selected_venue and reg is registration
            opened += 1
            if case == "changed-host":
                server._inspection_generation = "0" * 32
            elif case == "changed-cursor":
                server._ack_cursor += 1
            elif case == "changed-waiter":
                assert client._pending_permission_id is not None
                client.resolve_permission(client._pending_permission_id, "allow")
            elif case == "lost-owner":
                assert isinstance(incumbent, ForwardTunnel) and incumbent.on_close is not None
                incumbent.on_close()
            if case == "same-endpoint":
                return Candidate("127.0.0.1", port)
            relay = await asyncio.start_server(proxy, "127.0.0.1", 0)
            return Candidate("127.0.0.1", int(relay.sockets[0].getsockname()[1]))

        monkeypatch.setattr(readback, "establish_owned_forward", open_forward)
        monkeypatch.setattr(readback, "_read_owner_export", export)
        monkeypatch.setattr(selected_mesh, "run", verify)
        if case == "same":
            result = await readback.readback_hosted_connection(venue, driver, Deadline(3))
            found = client.current_requests.hosted_waiter(client)
            assert found is not None and result.occurrence == found[1] and found[0] is waiter
            assert result.acp_session_id == "synthetic-session"
            assert result.last_acked == server.ack_cursor == driver.last_acked
        else:
            with pytest.raises(TransportUnavailableError, match="hosted-"):
                await readback.readback_hosted_connection(selected_venue, driver, Deadline(3))
        assert opened == verified == int(case not in ("unknown", "changed-profile", "missing-profile", "foreign-owner"))
        assert len(closed) == opened - int(case == "same-endpoint")
        assert driver.acp_client is client and driver._connected is connected
        assert connected.tunnel is incumbent and connected.attachment is attachment
        assert server._front is not None and not server._front.closed
        if waiter is not None and case != "changed-waiter":
            assert waiter is client._pending_permission_future and not waiter.done()
    finally:
        server._inspection_generation = generation
        if relay is not None:
            relay.close()
            await relay.wait_closed()
        if waiter_task is not None:
            waiter_task.cancel()
            await asyncio.gather(waiter_task, return_exceptions=True)
        if driver is not None:
            await driver.close()
        if selected_venue is not venue:
            await selected_venue.aclose()
        await venue.aclose()
        await server.close()
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(child.communicate(), 3)
