"""Default ``VenueTransport`` builder translating ``SpawnTarget`` into ``core_v2`` transports."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from agent_bridge.transport import SpawnTarget

from .driver_transport import DriverRemoteVenueTransport
from .local_driver_transport import LocalDriverVenueTransport
from .session_view import deserialize_spawn_target
from .transports import VenueCapabilities, VenueTransport


def _merged_env(target: SpawnTarget, metadata: Mapping[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = dict(target.env)
    raw_overrides = metadata.get("env_overrides")
    if isinstance(raw_overrides, Mapping):
        for key, value in raw_overrides.items():
            merged[str(key)] = str(value)
    return merged


def _merged_child_argv(target: SpawnTarget, metadata: Mapping[str, Any]) -> list[str]:
    if target.spawn_command:
        base = [str(item) for item in target.spawn_command]
    elif target.copilot_path:
        base = [str(target.copilot_path), "--acp"]
    else:
        base = ["copilot", "--acp"]
    extra: list[str] = list(target.copilot_args)
    raw_extra = metadata.get("copilot_args")
    if isinstance(raw_extra, list):
        extra.extend(str(item) for item in raw_extra)
    return [*base, *extra]


def build_venue_transport(session_id: str, metadata: Mapping[str, Any]) -> VenueTransport:
    """Build a ``LocalDriverVenueTransport`` or ``DriverRemoteVenueTransport`` from metadata.

    Adapts a serialized :class:`SpawnTarget` plus structured launch overrides
    (``env_overrides``, ``copilot_args``, CodeSpace/Container/SSH coordinates)
    into the corresponding Copilot Driver ``VenueTransport``.
    """
    fallback_cwd = str(metadata.get("cwd") or os.getcwd())
    target = deserialize_spawn_target(metadata.get("target"), fallback_cwd)
    child_argv = _merged_child_argv(target, metadata)
    merged_env = _merged_env(target, metadata)

    if isinstance(target.codespace, dict) and target.codespace.get("name"):
        from agent_bridge.session_host.codespace_transport import CodeSpaceTransport

        cs_name = str(target.codespace["name"])
        cs_repo = str(target.codespace.get("repo") or "")
        remote = CodeSpaceTransport(cs_name, cs_repo)
        return DriverRemoteVenueTransport(
            remote,
            venue_id=f"codespace:{cs_name}",
            child_argv=child_argv,
            cwd=target.cwd,
            capabilities=VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=False,
            ),
        )

    if isinstance(target.container, dict) and target.container.get("name"):
        from agent_bridge.session_host.container_transport import ContainerTransport

        c_name = str(target.container["name"])
        ssh_cfg = target.container.get("ssh")
        if not isinstance(ssh_cfg, dict):
            raise ValueError(f"Container target {c_name!r} is missing SSH coordinates")
        raw_state_cmd = target.container.get("state_command")
        state_cmd = (
            [str(item) for item in raw_state_cmd]
            if isinstance(raw_state_cmd, list)
            else []
        )
        remote_c = ContainerTransport(c_name, dict(ssh_cfg), state_command=state_cmd)
        return DriverRemoteVenueTransport(
            remote_c,
            venue_id=f"container:{c_name}",
            child_argv=child_argv,
            cwd=target.cwd,
            capabilities=VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=True,
            ),
        )

    if target.type == "ssh" and target.host:
        from agent_bridge.session_host.ssh_transport import MeshSshTransport

        remote_ssh = MeshSshTransport(target.host)
        return DriverRemoteVenueTransport(
            remote_ssh,
            venue_id=f"ssh:{target.host}",
            child_argv=child_argv,
            cwd=target.cwd,
            capabilities=VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=True,
            ),
        )

    return LocalDriverVenueTransport(
        child_argv=child_argv,
        venue_id="local",
        cwd=target.cwd,
        base_env=merged_env or None,
    )
