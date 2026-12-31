"""Records for the SSH connection and its owned child channels."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

from .config_sources import SSHConfig
from .platform import PlatformInfo


@dataclass
class ConnectionInfo:
    """Information about an active SSH master connection."""

    host: str
    config: SSHConfig
    socket_path: Path
    master_process: asyncio.subprocess.Process | None
    platform: PlatformInfo
    port_forwards: list[str] = field(default_factory=list)
    connection_identity: str = ""
    child_processes: list[asyncio.subprocess.Process] = field(default_factory=list)
    # Every subprocess, including a Windows proxy child, uses the owning
    # ConfigSource's environment rather than a different ambient account.
    env: dict[str, str] | None = None
    session_forwards_confirmed: bool = False

    @property
    def multiplexed(self) -> bool:
        return self.platform.supports_control_master


def carrier_transport_identity(info: ConnectionInfo) -> str:
    """Key a carrier by SSH routing plus tunnels inherited by its process."""
    forwards = sorted(
        " ".join(str(forward).split())
        for forward in getattr(info, "port_forwards", [])
    )
    if not forwards:
        return info.connection_identity
    encoded = json.dumps(
        {"connection_identity": info.connection_identity, "port_forwards": forwards},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class DirectConnectionRetirement:
    """Keep retired direct connections out of admission until their children exit."""

    def __init__(self) -> None:
        self.pending: dict[str, ConnectionInfo] = {}

    async def disconnect(
        self, host: str, active: dict[str, ConnectionInfo], carriers: Collection[str],
        terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]],
    ) -> None:
        info = self.pending.get(host)
        if info is None:
            info = active.get(host)
            if info is None:
                return
            if info.multiplexed or info.master_process is not None or carrier_transport_identity(info) in carriers:
                raise RuntimeError("Confirmed SSH disconnect requires an owned direct connection")
            self.pending[host] = active.pop(host)
        for child in tuple(info.child_processes):
            if child.returncode is None:
                await terminate(child)
            if child.returncode is None:
                raise TimeoutError("SSH child exit was not confirmed")
            if child in info.child_processes:
                info.child_processes.remove(child)
        del self.pending[host]
