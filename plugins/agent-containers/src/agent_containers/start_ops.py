"""Target resolution and gated start for whole fleets and single members."""

from __future__ import annotations

from collections.abc import Callable

from . import lifecycle
from .config import RESTRICTED_PROFILE, ContainersConfig, FleetConfig
from .external_driver import is_member_ready
from .lifecycle import ContainerNotFoundError, DockerContainerInfo
from .lifecycle_ownership import lifecycle_blocker, require_internal_fleet


def _start_member(
    config: ContainersConfig,
    fleet: FleetConfig | None,
    member: DockerContainerInfo,
    *,
    start_container_fn: Callable[[str], None],
) -> bool:
    """Validate ownership and restricted policy, then start one member if needed."""
    reason = lifecycle_blocker(
        config,
        member.name,
        member.labels,
        getattr(member, "container_id", None),
    )
    if reason:
        raise RuntimeError(reason)
    if member.is_running and is_member_ready(member):
        return False
    is_restricted = bool(fleet and fleet.restricted) or member.security_profile == RESTRICTED_PROFILE
    if is_restricted:
        if fleet is None or not fleet.restricted or member.security_profile != RESTRICTED_PROFILE:
            raise RuntimeError(
                f"Container '{member.name}' security profile does not match its fleet"
            )
        errors = lifecycle.restricted_policy_errors(
            member,
            fleet,
            workspace_folder=fleet.workspace_folder or config.workspace_folder,
            exec_user=fleet.exec_user or config.exec_user,
        )
        if errors:
            raise RuntimeError(
                f"Container '{member.name}' does not satisfy the restricted "
                f"security policy: {'; '.join(errors)}"
            )
    start_container_fn(member.name)
    return True


def _find_single_member(config: ContainersConfig, name: str) -> DockerContainerInfo | None:
    """Resolve one container by name across runtime drivers and Docker."""
    info = lifecycle.get_container(config, name)
    if info is not None:
        return info
    fleets = (getattr(config, "fleets", None) or {}).values()
    driver_fleets = [f for f in fleets if getattr(f, "driver", None)]
    if driver_fleets:
        from . import runtime_drivers

        if not runtime_drivers.has_docker_fleets(config):
            return None
    try:
        return lifecycle._resolve_member_info(config, name)
    except ContainerNotFoundError:
        return None


def start_target(
    config: ContainersConfig,
    target: str,
    *,
    fleet_members_fn: Callable[[ContainersConfig, str], list[DockerContainerInfo]],
    start_container_fn: Callable[[str], None],
) -> list[str]:
    """Start all stopped/unready members in a fleet, or a single named container."""
    fleet = config.fleets.get(target)
    if fleet is not None:
        require_internal_fleet(fleet)
        started: list[str] = []
        for member in fleet_members_fn(config, target):
            if _start_member(config, fleet, member, start_container_fn=start_container_fn):
                started.append(member.name)
        return started

    single = _find_single_member(config, target)
    if single is None:
        raise RuntimeError(
            f"Fleet or container '{target}' is not defined in containers.yaml "
            "and no matching container was found"
        )
    member_fleet = lifecycle._resolve_member_fleet(config, single)
    if member_fleet is not None:
        require_internal_fleet(member_fleet)
    if _start_member(config, member_fleet, single, start_container_fn=start_container_fn):
        return [single.name]
    return []
