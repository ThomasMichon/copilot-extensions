"""Pre-admission acquisition of the generated profile owned by Agent SSH."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from zdd.private_protocol import Deadline

from .transports import (
    HostRegistration, TransportUnavailableError, TunnelHandle, UnixForwardTunnel,
    create_tcp_forward, tunnel_dial,
)

KEY = "generated_mesh_profile"
IDENTITY_KEY = "generated_mesh_identity"

if TYPE_CHECKING:
    from ssh_manager import SSHConfig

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

    from agent_bridge.session_host.deferred_cleanup import CLOSE_TIMEOUT, retain_cleanup

    owner._closing = True
    probes = start_readback_retirement(owner)

    async def wait_on_probes() -> None:
        await asyncio.shield(probes)

    async def settle() -> None:
        for lock, _references in tuple(owner._cleanup_locks.values()):
            async with lock:
                pass
        await close()
        if await transport.aclose(CLOSE_TIMEOUT, before_profile_close=wait_on_probes) is False:
            raise TransportUnavailableError("generated-forward-cleanup-pending")

    task = owner._close_task
    if task is None or task.done():
        task = owner._close_task = retain_cleanup(asyncio.create_task(settle()))
    await asyncio.shield(task)


def start_readback_retirement(owner: DriverRemoteVenueTransport) -> asyncio.Task[None]:
    return owner._readback_cleanup.start_retirement(lambda: _settle_readbacks(owner))


async def _settle_readbacks(owner: DriverRemoteVenueTransport) -> None:
    from agent_bridge.session_host.deferred_cleanup import CLOSE_TIMEOUT

    await _settle_end_observer(owner, CLOSE_TIMEOUT)
    for sid in {sid for sid, _ in owner._retained_readback_tunnels.values()}:
        await retry_readback_forwards(owner, sid)
    if owner._retained_readback_tunnels:
        raise TransportUnavailableError("hosted-forward-cleanup-unconfirmed")


@contextlib.asynccontextmanager
async def drain_venue_readbacks(
    owner: DriverRemoteVenueTransport, sid: str, *, timeout: float | None = None,
) -> AsyncIterator[Callable[[], None]]:
    from agent_bridge.session_host.deferred_cleanup import CLOSE_TIMEOUT

    async def settle() -> None:
        await _settle_readbacks(owner)
        if not await owner._settle_unclosed_tunnels(sid):
            raise TransportUnavailableError("hosted-forward-cleanup-unconfirmed")
        try:
            await owner.close_relays()
        except Exception as exc:
            raise TransportUnavailableError("hosted-relay-cleanup-unconfirmed") from exc

    with owner._readback_cleanup.draining(settle) as (task, commit):
        if not (await asyncio.wait({task}, timeout=CLOSE_TIMEOUT if timeout is None else timeout))[0]:
            raise TransportUnavailableError("hosted-forward-cleanup-pending")
        task.result()
        yield commit


async def settle_unsent_mesh_commands(owner: DriverRemoteVenueTransport) -> bool:
    from agent_bridge.session_host.deferred_cleanup import CLOSE_TIMEOUT
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    transport = owner._transport
    if not isinstance(transport, MeshSshTransport):
        return True
    await transport._cleanup.aclose(CLOSE_TIMEOUT)
    return transport._cleanup.pending == 0


@contextlib.asynccontextmanager
async def drain_venue_mesh_commands(
    owner: DriverRemoteVenueTransport, *, timeout: float,
) -> AsyncIterator[Callable[[], None] | None]:
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    transport = owner._transport
    if not isinstance(transport, MeshSshTransport):
        yield None
        return

    async def settle() -> None:
        for close in tuple(transport._forwards):
            await close()
        try:
            await transport.close_generated_profile_for_end()
        except Exception as exc:
            raise TransportUnavailableError("hosted-ssh-profile-cleanup-unconfirmed") from exc

    with transport._cleanup.draining(settle) as (task, commit):
        if not (await asyncio.wait({task}, timeout=timeout))[0]:
            raise TransportUnavailableError("hosted-ssh-cleanup-pending")
        task.result()

        yield commit


async def _settle_end_observer(owner: DriverRemoteVenueTransport, timeout: float) -> None:
    observer = owner._end_observer_transport
    if observer is not None:
        if not await observer.aclose(timeout):
            raise TransportUnavailableError("session-end-observer-cleanup-pending")
        owner._end_observer_transport = None


async def verify_mesh_end_absence(
    owner: DriverRemoteVenueTransport, sid: str, remaining: Callable[[], float],
) -> None:
    """Observe the original venue after ordinary SSH admission is drained."""
    from zdd.private_protocol import PrivateIPCError
    from agent_bridge.session_host.ssh_transport import MeshSshTransport
    from .driver_transport import DriverRemoteVenueTransport
    from .end_observer import list_verified_bundle
    from .stop_forward_custody import require_original_ssh_venue

    await _settle_end_observer(owner, remaining())
    mesh = owner._transport
    require_original_ssh_venue(mesh)
    bundle, remote_dir = owner.end_observer, owner._remote_dir
    if type(mesh) is not MeshSshTransport or mesh._selected_generated is None or bundle is None or remote_dir is None:
        raise TransportUnavailableError("session-end-original-venue-unverified")
    reader = MeshSshTransport(
        mesh.host_alias, generated=mesh._selected_generated, generated_identity=mesh._generated_identity,
    )
    owner._end_observer_transport = reader

    async def verify() -> None:
        observer = DriverRemoteVenueTransport(
            reader, venue_id=owner.venue_id, child_argv=owner._child_argv, remote_dir=remote_dir,
            list_timeout_s=remaining(),
        )
        if await observer._verify_remote_bundle(remote_dir, bundle.name, bundle.size, bundle.digest) != "MATCH":
            raise TransportUnavailableError("preprovisioned-remote-observer-unavailable")
        if await list_verified_bundle(observer, f"{remote_dir}/{bundle.name}", sid, require_complete=True):
            raise TransportUnavailableError("session-end-target-unconfirmed")

    try:
        timeout = remaining()
        await asyncio.wait_for(verify(), timeout)
    finally:
        try:
            timeout = remaining()
        except (PrivateIPCError, TimeoutError):
            timeout = 0.0
        await _settle_end_observer(owner, timeout)


class GeneratedForwardUnavailable(TransportUnavailableError):
    """The forward could not see a Host; guarded rediscovery may prove absence."""


def owns_generated_forward(owner: DriverRemoteVenueTransport, tunnel: TunnelHandle, reg: HostRegistration) -> bool:
    entry = owner._admitted_generated_forwards.get(id(tunnel))
    return entry is not None and entry[0] is owner._transport and entry[1] is tunnel and entry[2] is reg


async def close_readback_forward(owner: DriverRemoteVenueTransport, sid: str, tunnel: TunnelHandle) -> bool:
    owner._retained_readback_tunnels[id(tunnel)] = (sid, tunnel)
    try:
        await tunnel.close()
    except Exception:
        return False
    owner._retained_readback_tunnels.pop(id(tunnel), None)
    return True


async def retry_readback_forwards(owner: DriverRemoteVenueTransport, sid: str) -> bool:
    settled = True
    for session, tunnel in tuple(owner._retained_readback_tunnels.values()):
        if session == sid and not await close_readback_forward(owner, sid, tunnel):
            settled = False
    return settled and not owner._unclosed_tunnels.get(sid)


@dataclass(frozen=True)
class ForwardReadback:
    incumbent: TunnelHandle = field(repr=False)
    generation: str = field(repr=False)
    child_pid: int
    cursor: int
    attachment_epoch: int
    deadline: Deadline = field(repr=False)
    before_sample: Callable[[], Awaitable[None]] | None = field(default=None, repr=False)


def _new_private_tunnel(config: SSHConfig, port: int, *, caller_owned: bool = False) -> UnixForwardTunnel:
    from ssh_manager import PrivateUnixForward

    return UnixForwardTunnel(PrivateUnixForward(config, port, caller_owned=caller_owned))


async def establish_owned_forward(
    owner: DriverRemoteVenueTransport, reg: HostRegistration, *,
    readback: ForwardReadback | None = None, caller_owned: bool = False,
    before_exec: Callable[[int, int, dict[str, object]], Awaitable[None]] | None = None,
) -> TunnelHandle:
    """Establish and authenticate a route while the caller holds its session lock."""
    from .driver_transport import ForwardTunnel

    transport = owner._transport
    generated = bool(getattr(transport, "requires_forward_identity", False))
    if readback is not None:
        if not generated or os.name != "posix":
            raise TransportUnavailableError("hosted-forward-unqualified")
    remote_port = reg.remote_port
    use_private = readback is not None or (owner._forward_factory is None and os.name == "posix")
    tunnel: ForwardTunnel | UnixForwardTunnel

    def retain_forward(tunnel: TunnelHandle) -> Callable[[], None]:
        if readback is not None:
            owner._retained_readback_tunnels[id(tunnel)] = (reg.session_id, tunnel)

            def close_probe() -> None:
                owner._retained_readback_tunnels.pop(id(tunnel), None)

            return close_probe
        release: Callable[[], None] = transport.hold_forward(tunnel.close)

        def close_ordinary() -> None:
            owner._admitted_generated_forwards.pop(id(tunnel), None)
            release()

        return close_ordinary

    try:
        for name in ("ensure_gh_env", "ensure_route"):
            ensure = getattr(transport, name, None)
            if callable(ensure):
                await ensure()
        config = transport.ssh_config()
        if use_private:
            tunnel = (
                _new_private_tunnel(config, remote_port, caller_owned=True)
                if caller_owned else _new_private_tunnel(config, remote_port)
            )
            if generated:
                tunnel.on_close = retain_forward(tunnel)
            try:
                if before_exec is not None:
                    callback = before_exec
                    socket_forward = tunnel.forward

                    async def publish_forward(guardian: int, native: int) -> None:
                        await callback(guardian, native, socket_forward.socket_directory_witness())

                    await tunnel.establish(before_exec=publish_forward)
                else:
                    await tunnel.establish()
            except BaseException:
                if tunnel.forward.cleanup_pending:
                    if readback is None:
                        owner._retain_tunnel(reg.session_id, tunnel)
                elif tunnel.on_close is not None:
                    tunnel.on_close()
                raise
        else:
            if before_exec is not None:
                raise TransportUnavailableError("gated-forward-custody-unavailable")
            factory = owner._forward_factory
            forward = (
                factory(config, remote_port) if factory is not None
                else create_tcp_forward(config, remote_port, owner._boundary == "ssh")
            )
            tunnel = ForwardTunnel(forward, "127.0.0.1", int(await forward.establish()))
            if generated:
                tunnel.on_close = retain_forward(tunnel)
    except Exception as exc:
        if readback is not None and type(exc) is TransportUnavailableError:
            raise
        description = (
            "private tunnel establish failed" if use_private
            else f"tunnel establish failed for remote port {remote_port}"
        )
        raise TransportUnavailableError(f"{description} ({type(exc).__name__})") from None
    if generated:
        try:
            if readback is not None and (
                tunnel is readback.incumbent or tunnel_dial(tunnel) == tunnel_dial(readback.incumbent)
            ):
                raise TransportUnavailableError("hosted-forward-not-independent")
            if readback is not None and readback.before_sample is not None:
                await readback.before_sample()
            await verify_forward_peer(
                tunnel, reg, owner._lookup_secret(reg.session_id, reg.launch_id), readback=readback,
            )
            if owner._closing or owner._transport is not transport:
                raise TransportUnavailableError("forward-owner-closing")
            if readback is None:
                owner._admitted_generated_forwards[id(tunnel)] = (transport, tunnel, reg)
        except BaseException:
            if readback is None:
                await owner._close_or_retain(reg.session_id, tunnel)
            else:
                await close_readback_forward(owner, reg.session_id, tunnel)
            raise
    return tunnel


def _read_owner_export(alias: str, *, timeout: float = 8.0) -> dict[str, Any]:
    from ssh_manager.generated_profile import GeneratedHostProfile

    executable = shutil.which("agent-ssh")
    if executable is None or os.name != "posix":
        raise TransportUnavailableError("Generated mesh profile owner unavailable")
    try:
        result = subprocess.run(
            [executable, "export-generated-profile", alias, "--json"],
            env={**os.environ, "AGENT_SSH_NO_SELFPROVISION": "1"},
            capture_output=True, check=True, timeout=min(timeout, 8.0),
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
    tunnel: TunnelHandle, registration: HostRegistration, secret: str | None, *,
    readback: ForwardReadback | None = None,
) -> None:
    """Authenticate the forwarded endpoint, not a separate SSH command route."""
    from agent_bridge.session_host import far_side_client, far_side_v2

    if secret is None or registration.host_start_ticks is None or registration.boot_id is None:
        raise TransportUnavailableError("Generated mesh forward lacks recorded Host identity")
    auth = far_side_v2.make_auth(secret, registration.session_id, registration.launch_id)
    expected = far_side_v2.expected_identity(
        port=registration.remote_port, host_pid=registration.host_pid,
        host_start_ticks=registration.host_start_ticks, boot_id=registration.boot_id,
        host_generation=readback.generation if readback is not None else None,
    )
    host, port = tunnel_dial(tunnel)
    if readback is None:
        result = await far_side_client.inspect(host, port, auth, expected)
    else:
        result = await far_side_client.inspect(
            host, port, auth, expected, timeout=readback.deadline.remaining(), include_attachment=True,
        )
        snapshot = result.get("snapshot")
        if (
            result.get("state") != "responsive" or result.get("generation") != readback.generation
            or type(snapshot) is not dict or snapshot.get("child_alive") is not True
            or snapshot.get("child_pid") != readback.child_pid or snapshot.get("frontend_ack") != readback.cursor
            or snapshot.get("max_seq") != readback.cursor
            or snapshot.get("attachment_epoch") != readback.attachment_epoch
        ):
            raise TransportUnavailableError("hosted-forward-changed")
        return
    if result.get("state") == "unavailable":
        raise GeneratedForwardUnavailable("Generated mesh forward could not reach the recorded Host")
    if result.get("state") != "responsive":
        raise TransportUnavailableError("Generated mesh forward did not authenticate the recorded Host")
