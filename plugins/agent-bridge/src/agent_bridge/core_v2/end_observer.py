"""Revalidate a previously verified remote observer without staging files."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .transports import TransportUnavailableError

if TYPE_CHECKING:
    from .driver_transport import DriverRemoteVenueTransport
    from .session_view import CoreV2SessionRecord, SessionRegistryStore
    from .transports import HostRegistration, VenueTransport


@dataclass(frozen=True)
class ObserverBundle:
    name: str
    size: int
    digest: str

    @classmethod
    def decode(cls, raw: object) -> ObserverBundle:
        if (
            type(raw) is not dict or set(raw) != {"name", "size", "digest"}
            or type(raw["name"]) is not str
            or not re.fullmatch(r"[a-zA-Z0-9_-]+\.pyz", raw["name"])
            or type(raw["size"]) is not int or raw["size"] <= 0
            or type(raw["digest"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", raw["digest"])
        ):
            raise ValueError("Invalid exact-end observer fingerprint")
        return cls(**raw)


def restore_observer(
    registry: SessionRegistryStore, record: CoreV2SessionRecord, transport: VenueTransport,
) -> None:
    if record.exact_end_phase is None:
        return
    from .driver_transport import DriverRemoteVenueTransport
    from .end_retirement import read_fence

    if isinstance(transport, DriverRemoteVenueTransport) and transport.venue_id == record.venue_id:
        fence = read_fence(registry, record.session_id)
        if fence is not None:
            transport.end_observer = fence.observer


async def ensure_bundle(venue: DriverRemoteVenueTransport, *, read_only: bool) -> str:
    from .driver_transport import _file_size_and_sha256
    from .stop_forward_custody import require_original_ssh_venue

    if read_only:
        require_original_ssh_venue(venue._transport)
    async with venue._bundle_lock:
        if not read_only and venue._remote_bundle_path is not None:
            return venue._remote_bundle_path
        remote_dir = await venue._resolve_remote_dir()
        if read_only and (previous := venue.end_observer) is not None:
            verdict = await venue._verify_remote_bundle(
                remote_dir, previous.name, previous.size, previous.digest,
            )
            if verdict == "MATCH":
                return f"{remote_dir}/{previous.name}"
            if verdict == "DIR_UNSAFE":
                raise TransportUnavailableError(
                    "remote bundle cache directory failed ownership/permission check"
                )
        try:
            local_path, _sha = await asyncio.to_thread(venue._bundle_builder)
            size, digest = await asyncio.to_thread(_file_size_and_sha256, local_path)
        except Exception as exc:
            raise TransportUnavailableError(
                f"driver bundle build failed ({type(exc).__name__})"
            ) from exc
        verdict = await venue._verify_remote_bundle(remote_dir, local_path.name, size, digest)
        if verdict == "DIR_UNSAFE":
            raise TransportUnavailableError(
                "remote bundle cache directory failed ownership/permission check"
            )
        if verdict == "MATCH":
            remote_bundle = f"{remote_dir}/{local_path.name}"
        elif read_only:
            raise TransportUnavailableError("preprovisioned-remote-observer-unavailable")
        else:
            remote_bundle = await venue._install_remote_bundle(
                local_path, remote_dir, size, digest,
            )
        venue.end_observer = ObserverBundle(local_path.name, size, digest)
        if not read_only:
            venue._remote_bundle_path = remote_bundle
        return remote_bundle


async def list_verified_bundle(
    venue: DriverRemoteVenueTransport, bundle: str, session_id: str, *, require_complete: bool,
) -> list[HostRegistration]:
    from agent_bridge.session_host import far_side_v2
    from .driver_transport import _registrations_from_listing

    try:
        command = far_side_v2.list_command(bundle, session_id, require_complete=require_complete)
    except far_side_v2.FarSideError as exc:
        raise ValueError(f"invalid list arguments: {exc.code}") from None
    rc, out, _err = await venue._run_remote(command, timeout=venue._list_timeout_s)
    try:
        listing = far_side_v2.parse_list(rc, out, session_id=session_id)
    except far_side_v2.FarSideRefusal as refusal:
        if refusal.code == "bad-session":
            raise ValueError("invalid session_id") from None
        raise TransportUnavailableError(f"registration-list-{refusal.code}") from None
    except far_side_v2.FarSideError as exc:
        if exc.code == "no-reply":
            await venue._invalidate_bundle(bundle)
        raise TransportUnavailableError(f"registration-list-{exc.code}") from None
    return _registrations_from_listing(listing, session_id=session_id, require_complete=require_complete)
