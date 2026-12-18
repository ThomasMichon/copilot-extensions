"""Transport-free reads of the local spoke's agent and worktree owners."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import Request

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
        if config.host or config.provider or not config.spawnable_as_target:
            continue
        row = dict(resolver._agent_to_dict(config))
        row.pop("env", None)
        rows.append(row)
    return rows


async def local_owned_worktrees(app: FastAPI) -> list[dict[str, Any]]:
    from .bridge_observations import local_worktrees
    from .routes.worktree_refresh import worktree_sources

    request = Request({"type": "http", "app": app, "headers": []})
    report = await local_worktrees(request, transport_free=True)
    discovery = report["discovery"]
    if discovery["completeness"] != "complete" or discovery["freshness"] != "fresh":
        raise RuntimeError("local worktree observation is incomplete or stale")
    resolver = app.state.resolver
    configured = worktree_sources(resolver)
    observations = discovery["sources"]
    return [
        {**entry, "agent": owner}
        for owner, entries in report["groups"].items()
        if owner in configured and not configured[owner].host and not configured[owner].provider
        and observations[owner]["authoritative"] is True
        for entry in entries
    ]
