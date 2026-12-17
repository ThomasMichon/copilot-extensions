"""Provider-owned credential-env staging/cleanup for trusted driver-exec plugins."""

from __future__ import annotations

from typing import Any

from . import copilot_process_auth as process_auth
from . import runtime_drivers
from .config import ContainersConfig, SECURITY_PROFILE_LABEL, TRUSTED_PROFILE
from .lifecycle import DockerContainerInfo
from .resolver import host_gh_token
from .session_host_context import guard_cleanup_path
from .ssh_transport import cleanup_remote_env, container_environment, write_remote_env


def _bind_inspected_route(
    route: Any,
    target: str,
    fleet_name: str | None,
) -> tuple[dict[str, Any], str, str]:
    """Inspect the pinned member incarnation and register its routed handle."""
    inspected = route.driver.inspect(route.name, instance_id=route.instance_id)
    labels = (inspected.get("Config") or {}).get("Labels") or {}
    resolved_fleet = fleet_name or labels.get("agent-containers.fleet")
    if not isinstance(resolved_fleet, str) or not resolved_fleet:
        raise RuntimeError("runtime-proxy target is missing its fleet binding")
    instance_id = route.instance_id or str(inspected.get("Id") or target)
    info = DockerContainerInfo(
        name=route.name,
        container_id=instance_id,
        image=str((inspected.get("Config") or {}).get("Image") or ""),
        state="running",
        status="running",
        labels=dict(labels) if isinstance(labels, dict) else {},
        fleet=resolved_fleet,
        security_profile=str(labels.get(SECURITY_PROFILE_LABEL) or ""),
        driver=route.driver.name,
    )
    if not runtime_drivers.bind_member(route.driver, info, include_bare_id=False):
        raise RuntimeError("runtime-proxy driver registration was superseded")
    return labels, resolved_fleet, runtime_drivers.route_handle(info)


def stage_driver_exec_env(
    config: ContainersConfig,
    route: Any,
    target: str,
    user: str,
    *,
    fleet_name: str | None = None,
) -> str | None:
    """Stage forwarded host credentials into a trusted driver-exec member."""
    if route is None:
        route = runtime_drivers.owner_of(target)
    if route is None:
        raise RuntimeError("runtime-proxy stage-env target is not a runtime-driver member")
    labels, resolved_fleet, handle = _bind_inspected_route(route, target, fleet_name)
    if labels.get(SECURITY_PROFILE_LABEL) != TRUSTED_PROFILE:
        raise RuntimeError("Restricted containers cannot receive host credential staging")
    fleet = config.fleets.get(resolved_fleet)
    if fleet is None or fleet.restricted or fleet.security_profile != TRUSTED_PROFILE:
        raise RuntimeError("Restricted containers cannot receive host credential staging")
    forward, relay_enabled = config.credentials_for(fleet)
    plan = runtime_drivers.launch_plan(fleet, route.name, relay_enabled)
    if plan.ssh:
        raise RuntimeError("runtime-proxy stage-env requires a driver-exec member")
    launch_env = container_environment(handle, user)
    if forward:
        token = host_gh_token()
        if not token:
            raise RuntimeError(
                "forward_gh_token is enabled but `gh auth token` returned nothing"
            )
        launch_env["GH_TOKEN"] = token
    return process_auth.stage_env(
        handle, user, launch_env, write_remote_env, config=config, fleet=fleet,
    )


def cleanup_driver_exec_env(
    route: Any,
    target: str,
    user: str,
    remote_env: str,
    *,
    fleet_name: str | None = None,
) -> None:
    """Validate and remove a previously staged driver-exec environment file."""
    if route is None:
        route = runtime_drivers.owner_of(target)
    if route is None:
        raise RuntimeError("runtime-proxy cleanup-env target is not a runtime-driver member")
    _labels, _resolved_fleet, handle = _bind_inspected_route(route, target, fleet_name)
    checked = guard_cleanup_path(handle, user, remote_env)
    if cleanup_remote_env(handle, user, checked) is False:
        raise RuntimeError("driver-exec environment cleanup could not be confirmed")
