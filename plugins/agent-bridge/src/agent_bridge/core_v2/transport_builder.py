"""Default ``VenueTransport`` builder translating ``SpawnTarget`` into ``core_v2`` transports."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Mapping
from typing import Any, cast

from agent_bridge.transport import (
    _CONTAINERS_POLICY_CONTEXT_ENV,
    _declares_driver_exec_policy,
    _is_agent_containers_target,
    SpawnTarget,
)

from .driver_transport import DriverRemoteVenueTransport
from .local_driver_transport import LocalDriverVenueTransport
from .session_view import deserialize_spawn_target
from .transports import VenueCapabilities, VenueTransport

_CONTAINERS_COPILOT_ARGS_ENV = "AGENT_CONTAINERS_EXEC_COPILOT_ARGS"
_CONTAINERS_EXEC_SUBDIR_ENV = "AGENT_CONTAINERS_EXEC_SUBDIR"

_LEGACY_ONLY_START_KWARGS = frozenset({
    "creation_session_id",
    "creation_before_launch",
    "worktree_writer",
    "dispatch_origin",
    "parity_fault",
    "prepared_local_launch",
    "acquisition_launch",
    "placement_anchor_dir",
})


def supports_core_v2_target(
    target: SpawnTarget | None,
    *,
    extra_kwargs: Mapping[str, Any] | None = None,
    platform: str | None = None,
    retained_ssh: bool = False,
) -> bool:
    """Return whether ``target`` and launch kwargs are supported natively by ``core_v2``.

    Unsupported shapes (``remote-acp`` peer links, elevated subdaemons,
    unresolved project/worktree targets requiring ``uses_worktree_owner``,
    retained workspace-creation/parity callbacks, and local targets on
    non-Linux platforms where the v2 subreaper launcher is unavailable)
    delegate to the legacy ``SessionManager`` instead of silently failing or
    changing execution venue. Non-Linux bridges lack recoverable exact-stop
    forwards; retained SSH rows can still rebuild their transport for reads.
    """
    eff_platform = sys.platform if platform is None else platform
    if extra_kwargs:
        for key in _LEGACY_ONLY_START_KWARGS:
            if extra_kwargs.get(key) is not None:
                return False
        if extra_kwargs.get("allow_additional_anchor") or extra_kwargs.get("placement_guarded"):
            return False
    if target is None:
        return eff_platform.startswith("linux")
    if target.type == "remote-acp" or target.elevated:
        return False
    if target.subdir is not None or target.plugin_policy is not None:
        return False
    if target.uses_worktree_owner:
        return False
    if target.type == "ssh" and not target.host:
        return False
    if isinstance(target.codespace, dict) and target.codespace.get("name"):
        # CodeSpace targets require provider credential-relay provisioning
        # (_resolve_relay_launch_env + provision_prelude) handled by legacy.
        return False
    if isinstance(target.container, dict) and target.container.get("name"):
        if target.plugin_policy == "isolated" or target.subdir:
            return False
        return isinstance(target.container.get("ssh"), dict) and (eff_platform.startswith("linux") or retained_ssh)
    if target.type == "ssh":
        if target.auth_hooks or (not eff_platform.startswith("linux") and not retained_ssh):
            return False
        from agent_bridge.session_host.ssh_transport import far_side_ssh_supported

        return far_side_ssh_supported(target)
    if target.type in {"local", "command"}:
        return eff_platform.startswith("linux")
    return False


def _merged_env(target: SpawnTarget, metadata: Mapping[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = dict(target.env)
    raw_overrides = metadata.get("env_overrides")
    if isinstance(raw_overrides, Mapping):
        for key, value in raw_overrides.items():
            merged[str(key)] = str(value)
    return merged


def _extra_copilot_args(target: SpawnTarget, metadata: Mapping[str, Any]) -> list[str]:
    extra: list[str] = list(target.copilot_args)
    raw_extra = metadata.get("copilot_args")
    if isinstance(raw_extra, list):
        extra.extend(str(item) for item in raw_extra)
    return extra


def _parse_guest_acp_command(raw_cmd: Any) -> list[str] | None:
    if isinstance(raw_cmd, list) and raw_cmd:
        return [str(item) for item in raw_cmd]
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        return shlex.split(raw_cmd)
    return None


def _remote_guest_argv(
    target: SpawnTarget,
    metadata: Mapping[str, Any],
    *,
    provider_meta: Mapping[str, Any] | None = None,
) -> list[str]:
    """Build guest-side argv without using bridge-side ``spawn_command`` wrappers."""
    guest_cmd = _parse_guest_acp_command(
        provider_meta.get("acp_command") if provider_meta is not None else None
    )
    if guest_cmd is not None:
        base = guest_cmd
    elif target.copilot_path:
        base = [str(target.copilot_path), "--acp"]
    else:
        base = ["copilot", "--acp"]
    return [*base, *_extra_copilot_args(target, metadata)]


def _local_child_argv(target: SpawnTarget, metadata: Mapping[str, Any]) -> list[str]:
    if target.spawn_command:
        base = [str(item) for item in target.spawn_command]
        if _is_agent_containers_target(target):
            # Forwarded via AGENT_CONTAINERS_EXEC_COPILOT_ARGS instead of trailing argv.
            return base
    elif target.copilot_path:
        base = [str(target.copilot_path), "--acp"]
    else:
        base = ["copilot", "--acp"]
    return [*base, *_extra_copilot_args(target, metadata)]


def acp_session_cwd(metadata: Mapping[str, Any], fallback_cwd: str) -> str:
    """Resolve the ACP ``session/new`` / ``session/load`` cwd for a ``core_v2`` session.

    Matches legacy ``session_start.py``: non-local venues (such as container
    fleets) surface their guest checkout via ``venue.workspace_folder`` (or
    ``container`` / ``codespace`` ``workspace_folder``). Prefer that guest path
    for ACP RPCs unless the caller supplied an explicit ``target.cwd``; keep
    ``fallback_cwd`` (the host spawn cwd) for local targets and venues without
    a declared workspace folder. When ``target.subdir`` is set, apply it on top
    of the selected checkout root without mutating provider metadata.
    """
    raw_target = metadata.get("target")
    if isinstance(raw_target, Mapping):
        from agent_bridge.subtree_targeting import (
            normalize_subdir,
            resolve_guest_workspace_folder,
            resolve_local_subdir,
            resolve_remote_subdir,
        )

        deserialized = deserialize_spawn_target(raw_target, fallback_cwd)
        raw_subdir = deserialized.subdir or raw_target.get("subdir")
        subdir = (
            normalize_subdir(raw_subdir)
            if isinstance(raw_subdir, str) and raw_subdir.strip()
            else None
        )
        raw_cwd = raw_target.get("cwd")
        explicit_cwd = bool(raw_target.get("explicit_cwd"))
        is_local = raw_target.get("type") == "local"
        if explicit_cwd and isinstance(raw_cwd, str) and raw_cwd.strip():
            base = raw_cwd.strip()
            if subdir:
                return (
                    resolve_local_subdir(base, subdir)
                    if is_local
                    else (resolve_remote_subdir(base, subdir) or base)
                )
            return base
        if not is_local:
            ws = resolve_guest_workspace_folder(raw_target)
            if ws:
                return (resolve_remote_subdir(ws, subdir) or ws) if subdir else ws
            if subdir:
                return resolve_remote_subdir(fallback_cwd, subdir) or fallback_cwd
        elif subdir:
            base = raw_cwd.strip() if isinstance(raw_cwd, str) and raw_cwd.strip() else fallback_cwd
            return resolve_local_subdir(base, subdir)
    return fallback_cwd


def build_venue_transport(session_id: str, metadata: Mapping[str, Any]) -> VenueTransport:
    """Build a ``LocalDriverVenueTransport`` or ``DriverRemoteVenueTransport`` from metadata.

    Adapts a serialized :class:`SpawnTarget` plus structured launch overrides
    (``env_overrides``, ``copilot_args``, CodeSpace/Container/SSH coordinates)
    into the corresponding Copilot Driver ``VenueTransport``.
    """
    fallback_cwd = str(metadata.get("cwd") or os.getcwd())
    target = deserialize_spawn_target(metadata.get("target"), fallback_cwd)
    if not supports_core_v2_target(target, retained_ssh=True):
        raise ValueError(
            f"Unsupported core_v2 target shape (type={target.type!r}, "
            f"elevated={target.elevated!r}, uses_worktree_owner={target.uses_worktree_owner!r})"
        )
    merged_env = _merged_env(target, metadata)
    from agent_bridge.portable_policy import selected_context
    from agent_bridge.subtree_targeting import (
        resolve_guest_workspace_folder,
        resolve_local_subdir,
        resolve_remote_subdir,
        retarget_guest_shell_argv,
    )

    policy_context = selected_context()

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
        raw_forwards = target.container.get("reverse_forwards")
        reverse_forwards = (
            [str(item) for item in raw_forwards]
            if isinstance(raw_forwards, list)
            else []
        )
        raw_provider = target.container.get("provider_command")
        provider_cmd = (
            [str(item) for item in raw_provider]
            if isinstance(raw_provider, list)
            else None
        )
        raw_instance = target.container.get("instance_id")
        expected_instance = (
            str(raw_instance).strip()
            if isinstance(raw_instance, str) and raw_instance.strip()
            else None
        )
        raw_runtime = target.container.get("execution_runtime")
        expected_runtime = (
            str(raw_runtime).strip()
            if isinstance(raw_runtime, str) and raw_runtime.strip()
            else None
        )
        if not state_cmd and provider_cmd:
            state_cmd = [*provider_cmd, "session-host-state", c_name]
            if expected_instance and expected_runtime:
                state_cmd.extend([
                    "--expected-instance", expected_instance,
                    "--expected-runtime", expected_runtime,
                ])
        remote_c = ContainerTransport(
            c_name,
            dict(ssh_cfg),
            state_command=state_cmd,
            reverse_forwards=reverse_forwards,
            provider_command=provider_cmd,
            expected_instance=expected_instance,
            refresh_ssh=True,
        )
        container_cwd = target.cwd
        guest_argv = _remote_guest_argv(target, metadata, provider_meta=target.container)
        if target.subdir:
            guest_root = resolve_guest_workspace_folder(target) or target.cwd
            container_cwd = resolve_remote_subdir(guest_root, target.subdir) or target.cwd
            guest_argv = retarget_guest_shell_argv(guest_argv, container_cwd)
        return DriverRemoteVenueTransport(
            remote_c,
            venue_id=f"container:{c_name}",
            child_argv=guest_argv,
            cwd=container_cwd,
            policy_context=policy_context,
            base_env=merged_env or None,
            capabilities=VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=True,
            ),
        )

    if target.type == "ssh" and target.host:
        from agent_bridge.session_host.ssh_transport import MeshSshTransport

        if os.name == "posix":
            from ssh_manager.generated_profile import GeneratedHostProfile

            from agent_bridge.session_host.ssh_destination import machine_id_of
            from agent_bridge.session_host.ssh_remote_scripts import is_home

            from .mesh_profile import IDENTITY_KEY, KEY
            from .transports import TransportUnavailableError

            try:
                profile = GeneratedHostProfile.from_payload(metadata.get(KEY), target.host)
            except ValueError:
                raise TransportUnavailableError("Recorded generated mesh profile unavailable") from None
            peer = metadata.get(IDENTITY_KEY)
            if (
                not isinstance(peer, list) or len(peer) != 2
                or not isinstance(peer[0], str) or not is_home(peer[0])
                or not isinstance(peer[1], str) or machine_id_of(peer[1]) != peer[1]
            ):
                raise TransportUnavailableError("Recorded generated mesh target identity unavailable")
            remote_ssh = MeshSshTransport(
                target.host, generated=profile, generated_identity=(peer[0], peer[1]),
            )
        else:
            remote_ssh = MeshSshTransport(target.host)
        raw_shell = target.ssh_shell
        login_shell = (
            raw_shell.strip().lower()
            if isinstance(raw_shell, str) and raw_shell.strip()
            else "bash"
        )
        ssh_cwd = (
            resolve_remote_subdir(target.cwd, target.subdir) or target.cwd
            if target.subdir
            else target.cwd
        )
        return DriverRemoteVenueTransport(
            remote_ssh,
            venue_id=f"ssh:{target.host}",
            child_argv=_remote_guest_argv(target, metadata),
            cwd=ssh_cwd,
            policy_context=policy_context,
            login_shell=login_shell,
            base_env=merged_env or None,
            capabilities=VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=True,
            ),
        )

    def _bind_from_metadata(extra_args: list[str] | None = None) -> SpawnTarget:
        from agent_bridge.venue_plugins import bind_controller_context

        raw_caller_id = metadata.get("caller_id")
        caller_id = (
            str(raw_caller_id) if isinstance(raw_caller_id, str) and raw_caller_id else None
        )
        raw_caller_owner_ref = metadata.get("caller_owner_ref")
        caller_owner_ref = (
            str(raw_caller_owner_ref)
            if isinstance(raw_caller_owner_ref, str) and raw_caller_owner_ref
            else None
        )
        raw_caller_session_id = metadata.get("caller_session_id")
        caller_session_id = (
            str(raw_caller_session_id)
            if isinstance(raw_caller_session_id, str) and raw_caller_session_id
            else None
        )
        return cast(SpawnTarget, bind_controller_context(
            target,
            caller_id=caller_id,
            caller_owner_ref=caller_owner_ref,
            caller_session_id=caller_session_id,
            copilot_args=extra_args,
        ))

    prepare_target: SpawnTarget | None = None
    if (
        target.type == "local"
        and target.local_plugin_preparation
        and not target.spawn_command
        and not target.codespace
        and not target.container
    ):
        prepare_target = _bind_from_metadata(_extra_copilot_args(target, metadata))
    merged_env.pop(_CONTAINERS_POLICY_CONTEXT_ENV, None)
    merged_env.pop(_CONTAINERS_COPILOT_ARGS_ENV, None)
    merged_env.pop(_CONTAINERS_EXEC_SUBDIR_ENV, None)
    driver_exec_target: SpawnTarget | None = None
    unset_env: list[str] = []
    if target.spawn_command and _is_agent_containers_target(target):
        from .._container_provider_env import apply_container_provider_env
        unset_env = apply_container_provider_env(target.venue, merged_env)
        extra_args = _extra_copilot_args(target, metadata)
        if extra_args:
            merged_env[_CONTAINERS_COPILOT_ARGS_ENV] = json.dumps(extra_args)
        if target.subdir:
            from ..subtree_targeting import apply_container_exec_subdir_env
            apply_container_exec_subdir_env(target, merged_env)
        if _declares_driver_exec_policy(target):
            merged_env[_CONTAINERS_POLICY_CONTEXT_ENV] = policy_context
            venue = target.venue if isinstance(target.venue, dict) else {}
            if venue.get("effective_security_profile") is not None or venue.get("related_plugins"):
                driver_exec_target = _bind_from_metadata(extra_args)
    local_cwd = (
        resolve_local_subdir(target.cwd or fallback_cwd, target.subdir)
        if target.type == "local"
        and target.subdir
        and not (target.spawn_command and _is_agent_containers_target(target))
        else target.cwd
    )
    return LocalDriverVenueTransport(
        child_argv=_local_child_argv(target, metadata),
        venue_id="local",
        cwd=local_cwd,
        policy_context=policy_context,
        base_env=merged_env or None,
        unset_env=unset_env or None,
        prepare_target=prepare_target,
        driver_exec_target=driver_exec_target,
        manual_permissions=bool(metadata.get("requires_manual_permission")),
    )
