"""Passive identity and cache adapters for the conversation inventory."""

from __future__ import annotations

import asyncio
import time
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


def _expected_local_sources(resolver: Any) -> set[str]:
    from .routes.worktree_refresh import worktree_sources

    configured = worktree_sources(resolver)
    expected = {
        name
        for name, config in configured.items()
        if config.project and config.worktree_discovery and not config.host and not config.provider
    }
    covered_projects = {
        configured[name].project for name in expected if configured[name].project
    }
    is_loopback = getattr(resolver, "_is_local_loopback_agent", None)
    if callable(is_loopback):
        for name, config in configured.items():
            if (
                name not in expected
                and config.project
                and config.worktree_discovery
                and config.host
                and not config.provider
                and config.project not in covered_projects
                and is_loopback(config)
            ):
                expected.add(name)
                covered_projects.add(config.project)
    return expected


def cached_local_worktrees(request: Any, *, warm: bool = True) -> dict[str, Any]:
    """Read local worktree observations and warm local-only sources without touching remotes."""
    from .routes import worktrees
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
    expected = _expected_local_sources(resolver)
    if warm and expected:
        warm_local = getattr(cache, "warm_local_if_stale", None)
        if callable(warm_local):
            warm_local(expected)
    metadata = cache._refresh.metadata()
    cached = cache.get_all()
    groups = {
        name: [entry.to_dict() for entry in entries if entry.machine == host]
        for name, entries in cached.items()
        if name in expected or any(entry.machine == host for entry in entries)
    }
    names = expected | set(groups)
    observations = {
        name: metadata.get("sources", {}).get(
            name,
            {
                "freshness": "unknown",
                "completeness": "unknown",
                "diagnostic": "cache_not_observed",
            },
        )
        for name in names
    }
    mismatch = any(entry.machine != host for name in expected for entry in cached.get(name, []))
    catalog_available = not getattr(resolver, "repository_inventory_unavailable", False)
    complete = (
        catalog_available
        and not mismatch
        and all(item.get("completeness") == "complete" for item in observations.values())
    )
    fresh = complete and all(item.get("freshness") == "fresh" for item in observations.values())
    return {
        "groups": groups,
        "discovery": {
            **metadata,
            "sources": observations,
            "cache_only": True,
            "scope": "local",
            "freshness": "fresh" if fresh else "unknown" if not observations else "stale",
            "completeness": "complete" if complete else "incomplete",
            "repository_inventory": {
                "availability": "available" if catalog_available else "unavailable",
                "reason": None if catalog_available else REPOSITORY_INVENTORY_UNAVAILABLE,
            },
            "diagnostic": REPOSITORY_INVENTORY_UNAVAILABLE
            if not catalog_available
            else "execution_identity_mismatch"
            if mismatch
            else (None if fresh else "local_cache_incomplete"),
        },
    }


async def local_worktrees(
    request: Any, *, cold_wait: float | None = None,
) -> dict[str, Any]:
    """Warm local-only worktree sources, waiting briefly only on an uninitialized cold cache."""
    from .routes import worktrees

    resolver = getattr(request.app.state, "resolver", None)
    host = local_machine(resolver)
    if host is None:
        return cached_local_worktrees(request, warm=False)
    cache = worktrees.cache_for_app(request.app)
    expected = _expected_local_sources(resolver)
    if expected:
        is_cold = all(
            (source := cache._refresh.sources.get(name)) is None
            or (source.updated is None and source.diagnostic is None)
            for name in expected
        )
        warm_local = getattr(cache, "warm_local_if_stale", None)
        task = warm_local(expected) if callable(warm_local) else None
        wait_limit = LOCAL_COLD_WARM_WAIT_SECONDS if cold_wait is None else cold_wait
        if is_cold and isinstance(task, asyncio.Task) and wait_limit > 0:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_limit)
            except (TimeoutError, asyncio.TimeoutError, RuntimeError):
                pass
    return cached_local_worktrees(request, warm=False)
