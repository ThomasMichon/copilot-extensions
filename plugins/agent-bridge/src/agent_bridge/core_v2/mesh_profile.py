"""Pre-admission acquisition of the generated profile owned by Agent SSH."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .transports import HostRegistration, TransportUnavailableError, TunnelHandle, tunnel_dial

KEY = "generated_mesh_profile"
IDENTITY_KEY = "generated_mesh_identity"

if TYPE_CHECKING:
    from .driver_transport import DriverRemoteVenueTransport


async def close_venue_transport(owner: DriverRemoteVenueTransport) -> None:
    transport = owner._transport
    generated = bool(getattr(transport, "requires_forward_identity", False))

    async def close() -> None:
        try:
            await owner.close_pending_tunnels()
        finally:
            await owner.close_relays()

    if not generated:
        await close()
        return

    async def settle() -> None:
        for lock, _references in tuple(owner._cleanup_locks.values()):
            async with lock:
                pass
        await close()
        await transport.aclose()

    from agent_bridge.session_host.deferred_cleanup import retain_cleanup

    owner._closing = True
    task = owner._close_task
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        task = owner._close_task = retain_cleanup(asyncio.create_task(settle()))
    await asyncio.shield(task)


class GeneratedForwardUnavailable(TransportUnavailableError):
    """The forward could not see a Host; guarded rediscovery may prove absence."""


def _read_owner_export(alias: str) -> dict[str, Any]:
    from ssh_manager.generated_profile import GeneratedHostProfile

    executable = shutil.which("agent-ssh")
    if executable is None or os.name != "posix":
        raise TransportUnavailableError("Generated mesh profile owner unavailable")
    try:
        result = subprocess.run(
            [executable, "export-generated-profile", alias, "--json"],
            env={**os.environ, "AGENT_SSH_NO_SELFPROVISION": "1"},
            capture_output=True, check=True, timeout=8.0,
        )
        profile = GeneratedHostProfile.from_payload(json.loads(result.stdout), alias)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    else:
        return profile.payload()
    raise TransportUnavailableError("Generated mesh profile not admitted")


async def prepare_mesh_profile(metadata: dict[str, Any]) -> None:
    """Ignore caller-supplied proof; acquire it from the actual profile owner."""
    metadata.pop(KEY, None)
    metadata.pop(IDENTITY_KEY, None)
    target = metadata.get("target")
    if not isinstance(target, Mapping) or target.get("type") != "ssh" or os.name != "posix":
        return
    alias = target.get("host")
    from agent_bridge.session_host.ssh_destination import MACHINE_ID_KEY, profile_alias
    from agent_bridge.session_host.ssh_transport import MeshSshTransport
    from ssh_manager.generated_profile import GeneratedHostProfile

    if not isinstance(alias, str) or not profile_alias(alias):
        raise TransportUnavailableError("Generated mesh profile alias unavailable")
    payload = await asyncio.to_thread(_read_owner_export, alias)
    profile = GeneratedHostProfile.from_payload(payload, alias)
    reader = MeshSshTransport(alias, generated=profile)
    try:
        home = await reader.home_dir()
        machine_id = reader.destination().get(MACHINE_ID_KEY)
        if not machine_id:
            raise TransportUnavailableError("Generated mesh target identity unavailable")
    finally:
        await reader.aclose()
    metadata[KEY] = payload
    metadata[IDENTITY_KEY] = [home, machine_id]


async def verify_forward_peer(
    tunnel: TunnelHandle, registration: HostRegistration, secret: str | None,
) -> None:
    """Authenticate the forwarded endpoint, not a separate SSH command route."""
    from agent_bridge.session_host import far_side_client, far_side_v2

    if secret is None or registration.host_start_ticks is None or registration.boot_id is None:
        raise TransportUnavailableError("Generated mesh forward lacks recorded Host identity")
    auth = far_side_v2.make_auth(secret, registration.session_id, registration.launch_id)
    expected = far_side_v2.expected_identity(
        port=registration.remote_port, host_pid=registration.host_pid,
        host_start_ticks=registration.host_start_ticks, boot_id=registration.boot_id,
    )
    host, port = tunnel_dial(tunnel)
    result = await far_side_client.inspect(host, port, auth, expected)
    if result.get("state") == "unavailable":
        raise GeneratedForwardUnavailable("Generated mesh forward could not reach the recorded Host")
    if result.get("state") != "responsive":
        raise TransportUnavailableError("Generated mesh forward did not authenticate the recorded Host")
