"""Transport-free reads of the local spoke's agent and worktree owners."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .federation_wire import CollectionStatus

if TYPE_CHECKING:
    from fastapi import FastAPI


async def local_agents(app: FastAPI) -> list[dict[str, Any]]:
    resolver = getattr(app.state, "resolver", None)
    if (
        resolver is None
        or not getattr(app.state, "topology_ready", True)
        or getattr(resolver, "repository_inventory_unavailable", False)
    ):
        raise RuntimeError("local agent roster is not ready")
    rows = []
    for config in resolver.agents.values():
        if config.provider or not config.spawnable_as_target:
            continue
        if config.host and not resolver._is_local_loopback_agent(config):
            continue
        row = dict(resolver._agent_to_dict(config))
        row.pop("env", None)
        rows.append(row)
    return rows


async def local_owned_worktrees(app: FastAPI) -> tuple[list[dict[str, Any]], CollectionStatus]:
    from .bridge_observations import local_machine
    from .routes.worktree_refresh import worktree_sources
    from .routes.worktrees import cache_for_app, is_native_local_source

    resolver = app.state.resolver
    machine = local_machine(resolver)
    if not machine or getattr(resolver, "repository_inventory_unavailable", False):
        raise RuntimeError("local worktree ownership is unknown")
    configured = worktree_sources(resolver)
    inventory_only = getattr(resolver, "inventory_sources", None) or {}
    owners = {
        name for name, cfg in configured.items()
        if cfg.project and cfg.worktree_discovery and is_native_local_source(cfg, resolver)
    }
    if not owners:
        return [], "complete"

    cache = cache_for_app(app)
    warm = cache.warm_local_if_stale(owners, transport_free=True)
    if warm is not None:
        await asyncio.shield(warm)
    if app.state.resolver is not resolver or worktree_sources(resolver) != configured:
        raise RuntimeError("local worktree source selection changed")
    groups = cache.get_all()
    observations = cache._refresh.metadata().get("sources", {})
    rows: dict[str, dict[str, Any]] = {}
    completeness: CollectionStatus = "complete"
    for owner in sorted(
        owners, key=lambda name: (name in inventory_only, bool(configured[name].host), name),
    ):
        state = observations.get(owner, {})
        if state.get("completeness") != "complete" or state.get("freshness") != "fresh":
            completeness = "incomplete"
            continue
        for item in groups.get(owner, ()):
            if item.machine != machine:
                raise RuntimeError("local worktree observation changed execution owner")
            row = item.to_dict()
            previous = rows.get(item.id)
            if previous is not None and previous.get("path") != row.get("path"):
                raise RuntimeError("ambiguous local worktree identity")
            rows.setdefault(item.id, {**row, "agent": owner})
    return list(rows.values()), completeness
