"""Passive identity and cache adapters for the conversation inventory."""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Mapping
from typing import Any

LOCAL_COLD_WARM_WAIT_SECONDS = 5.0


class ArchiveEvidence(dict[str, Any]):
    """Keep an owner deadline in memory without adding it to the wire contract."""

    def __init__(self, value: dict[str, Any], valid_until: float | None) -> None:
        super().__init__(value)
        self.valid_until = valid_until
        # Nested evidence keeps its own deadline until a projection snapshots it.
        self._expire(self)

    def _expire(self, value: dict[str, Any]) -> None:
        if self.valid_until is not None and time.monotonic() >= self.valid_until:
            if "availability" in value:
                value.update(
                    availability="unavailable",
                    reason=value.get("reason") or "owner_read_incomplete",
                )
            else:
                value.update(completeness="incomplete", freshness="stale")

    def snapshot(self) -> dict[str, Any]:
        value = {name: _resolved(item) for name, item in self.items()}
        self._expire(value)
        return value


def _resolved(value: Any) -> Any:
    if isinstance(value, ArchiveEvidence):
        return value.snapshot()
    if isinstance(value, dict):
        return {name: _resolved(item) for name, item in value.items()}
    return value


def local_machine(resolver: Any) -> str | None:
    value = getattr(getattr(resolver, "_local_machine", None), "key", None)
    return value if isinstance(value, str) and value else None


def _worktree_observation(
    session: dict[str, Any],
    resolver: Any,
    discovery: dict[str, Any],
) -> dict[str, Any] | None:
    from .workspace_transport_identity import identity

    owner = session.get("agent_name")
    if not isinstance(owner, str):
        return None
    config = getattr(resolver, "agents", {}).get(owner)
    if (
        config is None
        or not getattr(config, "worktree_discovery", False)
        or not config.project
        or config.project != session.get("project")
        or identity(resolver, owner)
        != (
            session.get("target_type"),
            session.get("target_host"),
        )
    ):
        return None
    observation = discovery.get("sources", {}).get(owner)
    return observation if isinstance(observation, dict) else None


def normalize_targets(
    targets: list[dict[str, Any]],
    resolver: Any,
    discovery: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Keep transport addresses separate from configured execution identities."""
    host = local_machine(resolver)
    aliases: dict[str, str | None] = {}
    normalized = []
    for item in targets:
        field = "session" if item.get("kind") == "managed" else "registration"
        row = item.get(field) or {}
        machine = row.get("machine")
        if item.get("kind") == "managed":
            address = row.get("target_host")
            if row.get("target_type") == "local":
                machine = machine or host
            elif row.get("target_type") == "ssh" and isinstance(address, str):
                if address not in aliases:
                    resolve = getattr(resolver, "resolve_ssh_environment", None)
                    try:
                        owner, _environment = (
                            resolve(address) if callable(resolve) else (None, None)
                        )
                        key = getattr(owner, "key", None)
                        aliases[address] = key if isinstance(key, str) and key else None
                    except ValueError:
                        aliases[address] = None
                machine = machine or aliases[address]
        elif item.get("kind") == "session_host" and row.get("boundary") == "local":
            machine = machine or host
        if item.get("kind") == "managed":
            observation = _worktree_observation(row, resolver, discovery or {})
            if observation is not None:
                item = {**item, "worktree_observation": observation}
        normalized.append({**item, field: {**row, "machine": machine}} if row else item)
    return normalized


def _local_source_names(resolver: Any) -> tuple[set[str], set[str], set[str]]:
    from .routes.worktree_refresh import worktree_sources

    configured = worktree_sources(resolver)
    inventory = getattr(resolver, "inventory_sources", None) or {}
    expected = {
        name
        for name, config in configured.items()
        if name not in inventory and config.project and config.worktree_discovery
        and not config.host and not config.provider
    }
    covered_projects = {
        configured[name].project for name in expected if configured[name].project
    }
    visible = {
        name for name in inventory if name in configured
        and configured[name].project and configured[name].worktree_discovery
    }
    inventory_only = {
        name for name in visible if not configured[name].host and not configured[name].provider
    }
    is_loopback = getattr(resolver, "_is_local_loopback_agent", None)
    if callable(is_loopback):
        for name, config in configured.items():
            if (
                config.project
                and config.worktree_discovery
                and config.host
                and not config.provider
                and is_loopback(config)
            ):
                visible.add(name)
                if name not in inventory and config.project not in covered_projects:
                    expected.add(name)
                    covered_projects.add(config.project)
    return expected, visible, inventory_only


def canonical_local_machine_for_context(
    raw: str, resolver: Any,
) -> str | None:
    """Return canonical local key when a local envelope reports an uncustomized raw hostname."""
    import json
    from machine_transport.machine_environment import MachineEnvironment
    from .routes.worktree_reporting import reported_context

    host = local_machine(resolver)
    if host is None:
        return None
    try:
        data = json.loads(raw)
        context = reported_context(data)
    except (ValueError, TypeError):
        return None
    if context is None:
        return None
    execution_machine, rep_host_raw, rep_env_raw = context
    if execution_machine == host:
        return host
    if not (execution_machine.strip() and rep_host_raw.strip() and rep_env_raw.strip()):
        return None
    cand = execution_machine.strip().casefold()
    machines = getattr(resolver, "machines", None)
    if isinstance(machines, Mapping):
        foreign = {
            key.strip().casefold()
            for key in machines
            if isinstance(key, str) and key.strip() and key.strip().casefold() != host.casefold()
        }
        if cand in foreign:
            return None
    rep_host = rep_host_raw.strip().casefold()
    rep_short = rep_host.split(".", 1)[0]
    rep_env = rep_env_raw.strip().casefold()
    expected_fallbacks = {
        MachineEnvironment(rep_host, rep_env).logical_machine,
        MachineEnvironment(rep_short, rep_env).logical_machine,
    }
    if cand not in expected_fallbacks:
        return None
    local_cfg = getattr(resolver, "_local_machine", None)
    local_env = getattr(resolver, "_local_platform", None) or getattr(
        local_cfg, "execution_platform", None,
    )
    if not isinstance(local_env, str) or not local_env.strip():
        return None
    if rep_env != local_env.strip().casefold():
        return None
    cfg_hostname = getattr(local_cfg, "hostname", None)
    local_host = (
        cfg_hostname.strip().casefold()
        if isinstance(cfg_hostname, str) and cfg_hostname.strip()
        else socket.gethostname().strip().casefold()
    )
    if not local_host:
        return None
    if rep_host == local_host:
        return host
    # Only collapse to the unqualified short name when at least one side is
    # unqualified; distinct qualified FQDNs sharing a short label never match.
    if "." in rep_host and "." in local_host:
        return None
    return host if rep_short == local_host.split(".", 1)[0] else None


def cached_local_worktrees(
    request: Any, *, warm: bool = True, sampled_at: float | None = None,
) -> dict[str, Any]:
    """Read local worktree observations and warm local-only sources without touching remotes."""
    from .routes import worktrees
    from .routes.worktree_refresh import FRESH_SECONDS, freshness_fields
    from .local_session_catalog import REPOSITORY_INVENTORY_UNAVAILABLE

    resolver = getattr(request.app.state, "resolver", None)
    host = local_machine(resolver)
    if host is None:
        return {
            "groups": {},
            "discovery": {
                "version": 1,
                "freshness": "unknown",
                "completeness": "incomplete",
                "cache_only": True,
                "scope": "local",
                "diagnostic": "local_identity_unknown",
            },
        }
    cache = worktrees.cache_for_app(request.app)
    expected, visible, inventory_only = _local_source_names(resolver)
    if warm and (expected or inventory_only):
        warm_local = getattr(cache, "warm_local_if_stale", None)
        if callable(warm_local):
            warm_local(expected | inventory_only)
    cached = cache.get_all()
    metadata = cache._refresh.metadata(sampled_at=sampled_at)
    inventory_sources = getattr(resolver, "inventory_sources", None) or {}
    # Local-loopback aliases for a project already covered by an expected local
    # authority stay visible for diagnostics, but never contribute duplicate rows
    # or poison complete_strict when a fleet crawl populates their cache.
    redundant_loopbacks = visible - expected - set(inventory_sources)
    groups = {
        name: [entry.to_dict() for entry in entries if entry.machine.casefold() == host.casefold()]
        for name, entries in cached.items()
        if name not in redundant_loopbacks
        and (
            name in expected
            or any(entry.machine.casefold() == host.casefold() for entry in entries)
        )
    }
    legacy_names = expected | set(groups) | inventory_only
    observations = {
        name: {
            **metadata.get("sources", {}).get(name, {
                **freshness_fields(age=None, budget=FRESH_SECONDS,
                                   last_attempt=None, last_success=None),
                "freshness": "unknown",
                "completeness": "unknown",
                "diagnostic": "cache_not_observed",
            }),
            "authoritative": name in expected,
            "legacy_counted": name in legacy_names,
            "inventory_only": name in inventory_only,
        }
        for name in sorted(legacy_names | visible)
    }
    authoritative = [observations[name] for name in expected]
    mismatch = any(
        entry.machine.casefold() != host.casefold()
        for name in expected for entry in cached.get(name, [])
    )
    catalog_available = not getattr(resolver, "repository_inventory_unavailable", False)
    complete = (
        catalog_available
        and not mismatch
        and all(item.get("completeness") == "complete" for item in authoritative)
    )
    fresh = all(item.get("freshness") == "fresh" for item in authoritative)
    inventory_mismatch = any(
        entry.machine.casefold() != host.casefold()
        for name in inventory_only for entry in cached.get(name, [])
    )
    legacy_complete = complete and not inventory_mismatch and all(
        observations[name].get("freshness") == "fresh"
        and observations[name].get("completeness") == "complete"
        for name in legacy_names
    )
    diagnostic = (
        REPOSITORY_INVENTORY_UNAVAILABLE if not catalog_available
        else "execution_identity_mismatch" if mismatch
        else "local_cache_incomplete" if not complete
        else "local_cache_stale" if not fresh
        else None
    )
    return {
        "groups": groups,
        "discovery": {
            **metadata,
            "sources": observations,
            "cache_only": True,
            "scope": "local",
            "freshness": "fresh" if fresh else "stale",
            "completeness": "complete" if complete else "incomplete",
            "complete_strict": legacy_complete,
            "repository_inventory": {
                "availability": "available" if catalog_available else "unavailable",
                "reason": None if catalog_available else REPOSITORY_INVENTORY_UNAVAILABLE,
            },
            "diagnostic": diagnostic,
            "legacy_diagnostic": (
                "execution_identity_mismatch" if inventory_mismatch and catalog_available
                else "local_cache_incomplete" if diagnostic == "local_cache_stale" or (
                    diagnostic is None and not legacy_complete
                ) else diagnostic
            ),
        },
    }


async def local_worktrees(
    request: Any, *, cold_wait: float | None = None, report_sample: bool = False,
    transport_free: bool = False,
) -> dict[str, Any]:
    """Warm local-only worktree sources, waiting briefly when cold or expired."""
    from .routes import worktrees

    resolver = getattr(request.app.state, "resolver", None)
    host = local_machine(resolver)
    expected, _visible, inventory_only = (
        _local_source_names(resolver) if host is not None else (set(), set(), set())
    )
    if transport_free:
        from .routes.worktree_refresh import worktree_sources

        # A local-identity loopback can still use an SSH carrier.
        configured = worktree_sources(resolver)
        selected = {name for name in expected if not configured[name].host}
    else:
        # Preserve the bounded legacy read for useful local inventory rows
        # without making their presence a requirement for negotiated coverage.
        selected = expected | inventory_only
    wait_limit = LOCAL_COLD_WARM_WAIT_SECONDS if cold_wait is None else max(0.0, cold_wait)
    if selected:
        cache = worktrees.cache_for_app(request.app)
        sources = cached_local_worktrees(request, warm=False)["discovery"].get("sources", {})
        needs_wait = any(sources.get(name, {}).get("freshness") != "fresh" for name in selected)
        warm_local = getattr(cache, "warm_local_if_stale", None)
        task = warm_local(selected) if callable(warm_local) else None
        if task is None and needs_wait:
            in_flight = getattr(cache._refresh, "_local_task", None)
            if isinstance(in_flight, asyncio.Task) and not in_flight.done():
                task = in_flight
        if needs_wait and isinstance(task, asyncio.Task) and wait_limit > 0:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_limit)
            except (TimeoutError, asyncio.TimeoutError, RuntimeError):
                pass
    sampled_at = time.monotonic()
    result = cached_local_worktrees(request, warm=False, sampled_at=sampled_at)
    result["discovery"]["wait_limit_seconds"] = wait_limit if selected else 0.0
    if report_sample:
        result["sampled_at"] = sampled_at
    return result
