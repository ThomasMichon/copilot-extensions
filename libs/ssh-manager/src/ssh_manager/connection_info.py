"""Records for the SSH connection and its owned child channels."""

from __future__ import annotations

import asyncio
import hashlib
import json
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
