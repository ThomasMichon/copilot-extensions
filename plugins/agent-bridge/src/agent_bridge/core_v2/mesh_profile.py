"""Pre-admission acquisition of the generated profile owned by Agent SSH."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from typing import Any

from .transports import TransportUnavailableError

KEY = "generated_mesh_profile"
IDENTITY_KEY = "generated_mesh_identity"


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
