"""Select declared routes without starting providers or guessing SSH aliases."""

from __future__ import annotations

from typing import Any


def is_local_route(resolver: Any, host: str) -> bool:
    machine = getattr(resolver, "_local_machine", None)
    key = getattr(machine, "key", None)
    if not isinstance(key, str):
        return False
    environments = list(getattr(machine, "ssh_environments", ()))
    platform = getattr(resolver, "_local_platform", None)
    if host.casefold() == key.casefold() and len(environments) <= 1:
        return bool(
            not environments or platform is None
            or getattr(environments[0], "name", None) == platform
        )
    if not any(
        isinstance(alias := getattr(item, "alias", None), str)
        and alias.casefold() == host.casefold()
        for item in environments
    ):
        return False
    resolve = getattr(resolver, "resolve_ssh_environment", None)
    if not callable(resolve):
        return False
    try:
        target, environment = resolve(host)
    except ValueError:
        return False
    target_environments = list(getattr(target, "ssh_environments", ()))
    # Multi-environment carriers bind the exact alias, not the machine default.
    if len(target_environments) > 1:
        matches = [
            item for item in target_environments
            if isinstance(alias := getattr(item, "alias", None), str)
            and alias.casefold() == host.casefold()
        ]
        if len(matches) != 1:
            return False
        environment = matches[0]
    return bool(
        getattr(target, "key", None) == key
        and getattr(environment, "name", None) == platform
    )


def _declared_machine_routes(
    state: Any, excluded: list[str], *, require_ssh_ready: bool = True,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], set[str]]:
    resolver = state.resolver
    local = getattr(getattr(resolver, "_local_machine", None), "key", None)
    exclusions = {value.casefold() for value in excluded}
    known_names: set[str] = set()
    routes: dict[str, str] = {}
    observations: dict[str, dict[str, Any]] = {}
    topology_errors = getattr(resolver, "topology_errors", ())
    if topology_errors:
        observations["topology"] = {
            "availability": "unavailable", "reason": "declared_topology_incomplete",
            "complete": False, "error_count": len(topology_errors),
        }
    machines = getattr(resolver, "machines", {})
    if not isinstance(machines, dict):
        machines = {}
    for key, machine in machines.items():
        if not isinstance(key, str) or not key:
            observations["topology"] = {
                "availability": "unavailable", "reason": "malformed_machine", "complete": False,
            }
            continue
        known_names.add(key.casefold())
        environments = list(getattr(machine, "ssh_environments", ()))
        aliases = [getattr(environment, "alias", "") for environment in environments]
        known_names.update(
            alias.casefold() for alias in aliases if isinstance(alias, str) and alias
        )
        names = [key] if len(environments) <= 1 else aliases
        local_seen = False
        for name in names:
            if not isinstance(name, str) or not name:
                observations[key] = {
                    "availability": "unavailable", "reason": "declared_route_unavailable",
                    "complete": False,
                }
                continue
            known_names.add(name.casefold())
            route_names = {key.casefold(), name.casefold()}
            if len(environments) <= 1:
                route_names.update(
                    alias.casefold() for alias in aliases if isinstance(alias, str) and alias
                )
            local_route = key == local and is_local_route(resolver, name)
            local_seen = local_seen or local_route
            reason = (
                "excluded" if exclusions.intersection(route_names)
                else None if local_route
                else None if not require_ssh_ready
                else "declared_route_unavailable" if not environments
                else "declared_route_not_ready" if getattr(machine, "ssh_ready", False) is not True
                else None
            )
            if reason:
                observations[name] = {
                    "availability": "unavailable", "reason": reason, "complete": False,
                    "machine": key,
                }
            elif name in routes and routes[name] != key:
                routes.pop(name)
                observations[name] = {
                    "availability": "unavailable", "reason": "ambiguous_declared_route",
                    "complete": False,
                }
            elif name not in observations:
                routes[name] = key
        if key == local and not local_seen:
            observations["local:" + key] = {
                "availability": "unavailable", "reason": (
                    "excluded" if key.casefold() in exclusions
                    else "local_environment_unconfirmed"
                ),
                "complete": False, "machine": key,
            }
    if local and local not in machines and local not in routes and local not in observations:
        known_names.add(local.casefold())
        if local.casefold() in exclusions:
            observations[local] = {
                "availability": "unavailable", "reason": "excluded", "complete": False,
            }
        else:
            routes[local] = local
    if not routes and not observations:
        observations["topology"] = {
            "availability": "unavailable", "reason": "declared_topology_unavailable",
            "complete": False,
        }
    return routes, observations, known_names


def declared_bridge_routes(
    state: Any, excluded: list[str], *, require_ssh_ready: bool = True,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Return declared Bridge host routes without optional placement/namespace providers."""
    exclusions = {value.casefold() for value in excluded}
    routes, observations, known_names = _declared_machine_routes(
        state, excluded, require_ssh_ready=require_ssh_ready,
    )
    if any(value not in known_names for value in exclusions):
        raise ValueError("fleet exclusion does not name a declared machine, route or venue")
    return sorted(routes), observations


def declared_sources(
    state: Any,
    excluded: list[str],
    *,
    require_ssh_ready: bool = True,
    extra_known_names: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, Any]]:
    resolver = state.resolver
    exclusions = {value.casefold() for value in excluded}
    routes, observations, known_names = _declared_machine_routes(
        state, excluded, require_ssh_ready=require_ssh_ready,
    )
    known_names.update(extra_known_names)
    machines = getattr(resolver, "machines", {})
    if not isinstance(machines, dict):
        machines = {}

    if getattr(resolver, "namespace_resolvers", {}):
        from .potential_target_inventory import _namespaces

        provider_rows, providers = _namespaces(state, resolver)
    else:
        provider_rows, providers = [], {"complete": True, "freshness": "configured"}
    for row in provider_rows:
        provider_name, provider_machine = row.get("handle"), row.get("machine")
        if not isinstance(provider_name, str) or not provider_name:
            continue
        known_names.add(provider_name.casefold())
        provider_excluded = provider_name.casefold() in exclusions
        if provider_excluded and isinstance(provider_machine, str):
            for route_name, route_machine in list(routes.items()):
                if route_machine.casefold() == provider_machine.casefold():
                    routes.pop(route_name)
                    observations[route_name] = {
                        "availability": "unavailable", "reason": "excluded",
                        "complete": False, "machine": route_machine,
                    }
        if (
            isinstance(provider_machine, str) and provider_machine in machines
            and not provider_excluded
        ):
            continue
        observations[provider_name] = {
            "availability": "unavailable", "reason": (
                "excluded" if provider_excluded
                else "provider_bridge_route_unavailable"
            ),
            "complete": False, "namespace": row.get("namespace"), "machine": provider_machine,
            "observation": row.get("observation"), "declared_state": row.get("declared_state"),
        }
    if any(value not in known_names for value in exclusions):
        raise ValueError("fleet exclusion does not name a declared machine, route or venue")
    return sorted(routes), observations, providers
