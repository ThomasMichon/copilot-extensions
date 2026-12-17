"""Provider-owned credential-env staging/cleanup for trusted driver-exec plugins."""

from __future__ import annotations

from typing import Any

from . import copilot_process_auth as process_auth
from . import runtime_drivers
from .config import ContainersConfig, SECURITY_PROFILE_LABEL, TRUSTED_PROFILE
from .resolver import host_gh_token
from .session_host_context import guard_cleanup_path
from .ssh_transport import cleanup_remote_env, container_environment, write_remote_env


def _route_handle(route: Any, fleet_name: str | None, target: str) -> str:
    if route is not None and fleet_name:
        return f"{fleet_name}.{route.instance_id}"
    return target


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
    inspected = route.driver.inspect(route.name, instance_id=route.instance_id)
    labels = (inspected.get("Config") or {}).get("Labels") or {}
    if labels.get(SECURITY_PROFILE_LABEL) != TRUSTED_PROFILE:
        raise RuntimeError("Restricted containers cannot receive host credential staging")
    resolved_fleet = fleet_name or labels.get("agent-containers.fleet")
    fleet = config.fleets.get(resolved_fleet) if isinstance(resolved_fleet, str) else None
    if fleet is None or fleet.restricted or fleet.security_profile != TRUSTED_PROFILE:
        raise RuntimeError("Restricted containers cannot receive host credential staging")
    forward, relay_enabled = config.credentials_for(fleet)
    plan = runtime_drivers.launch_plan(fleet, route.name, relay_enabled)
    if plan.ssh:
        raise RuntimeError("runtime-proxy stage-env requires a driver-exec member")
    handle = _route_handle(route, resolved_fleet, target)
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
    resolved_fleet = fleet_name
    if not resolved_fleet:
        inspected = route.driver.inspect(route.name, instance_id=route.instance_id)
        labels = (inspected.get("Config") or {}).get("Labels") or {}
        raw_fleet = labels.get("agent-containers.fleet")
        resolved_fleet = raw_fleet if isinstance(raw_fleet, str) else None
    handle = _route_handle(route, resolved_fleet, target)
    checked = guard_cleanup_path(handle, user, remote_env)
    if cleanup_remote_env(handle, user, checked) is False:
        raise RuntimeError("driver-exec environment cleanup could not be confirmed")
