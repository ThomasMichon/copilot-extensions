"""Passive potential-placement reads over already loaded owner data."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .agent_roster_passive import cached_snapshot, frozen_snapshot
from .potential_targets import project as project_targets
from .routes.worktree_refresh import worktree_source_token, worktree_sources
from .workspace_transport_identity import assignment_transport

router = APIRouter()


def _transport(resolver: Any, owner: str) -> dict[str, Any] | None:
    return assignment_transport(resolver, owner)


def _agents(resolver: Any) -> list[dict[str, Any]]:
    rows = []
    for config in resolver.agents.values():
        if config.managed or not config.spawnable_as_target:
            continue
        transport = _transport(resolver, config.name)
        machine = resolver.machine_key_for_agent(config)
        local = getattr(resolver, "_local_machine", None)
        if machine is None and transport is not None and transport["type"] == "local" and local is not None:
            machine = local.key
        rows.append({
            "kind": "root" if config.supports_worktrees is True else "agent",
            "handle": config.name, "owner": config.name, "project": config.project,
            "global_scope": config.project is None,
            "machine": machine, "namespace": config.provider,
            "directory": config.cwd, "supports_worktrees": config.supports_worktrees,
            "source": "configured", "observation": {"freshness": "configured"},
            "transport": transport,
        })
    return rows


def _workspaces(state: Any, resolver: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from zdd.private_protocol import PrivateIPCError
    from .worktree_runtime import FrozenWorktrees

    cache = getattr(state, "worktree_discovery_cache", None)
    if cache is None:
        return [], {"complete": False, "freshness": "unknown", "reason": "cache-unavailable"}
    if isinstance(cache, FrozenWorktrees):
        if cache._snapshot_resolver is not resolver:
            return [], {"complete": False, "freshness": "unknown", "reason": "cache-unavailable"}
        try:
            groups = cache.get_all()
        except PrivateIPCError:
            return [], {"complete": False, "freshness": "unknown", "reason": "cache-invalid"}
    else:
        if (
            getattr(cache, "_resolver", None) is not resolver
            or cache._refresh.token != worktree_source_token(resolver)
        ):
            return [], {"complete": False, "freshness": "unknown", "reason": "cache-unavailable"}
        groups = cache.get_all()
    evidence = cache._refresh.metadata(max_age=max(30.0, cache._interval))
    sources = worktree_sources(resolver)
    rows = []
    for owner, entries in groups.items():
        config = sources.get(owner)
        if config is None:
            continue
        observation = evidence["sources"].get(owner, {"freshness": "unknown"})
        for entry in entries:
            rows.append({
                "kind": "worktree", "handle": entry.id, "owner": owner,
                "project": config.project, "machine": entry.machine,
                "directory": entry.path, "namespace": config.provider,
                "last_session_id": entry.last_session_id,
                "session_count": entry.session_count,
                "source": "worktrees", "observation": dict(observation),
                "supports_worktrees": True,
                "transport": _transport(resolver, owner),
            })
    return rows, {
        **evidence,
        "complete": evidence["completeness"] == "complete" and evidence["freshness"] == "fresh",
    }


def _namespaces(state: Any, resolver: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from zdd.private_protocol import PrivateIPCError
    from .roster_runtime import FrozenRoster

    cache = getattr(state, "agent_roster_cache", None)
    if cache is None or getattr(cache, "resolver", None) is not resolver:
        return [], {"complete": False, "freshness": "unknown", "reason": "cache-unavailable"}
    if isinstance(cache, FrozenRoster):
        try:
            report = frozen_snapshot(
                resolver.namespace_resolvers, cache.private_payload(), now=time.monotonic(),
            )
        except PrivateIPCError:
            return [], {"complete": False, "freshness": "unknown", "reason": "cache-invalid"}
    else:
        report = cached_snapshot(cache)
    rows = []
    for row in report["rows"]:
        rows.append({
            "kind": "venue", "handle": row["name"], "owner": row["name"],
            "namespace": row["namespace"], "machine": row.get("machine_key"),
            "project": row.get("project"), "projects": row.get("projects") or [],
            "global_scope": row.get(
                "global_scope", not row.get("project") and not row.get("projects"),
            ),
            "supports_worktrees": row.get("supports_worktrees"),
            "declared_state": row.get("state"), "source": "namespaces",
            "observation": row["observation"],
        })
    return rows, {key: value for key, value in report.items() if key != "rows"}


def _remote(resolver: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    catalog = getattr(resolver, "remote_acp_catalog", None)
    if catalog is None:
        return [], {"complete": False, "freshness": "unknown", "reason": "catalog-unavailable"}
    rows = {}
    report = catalog.contribution_report
    for name, contribution in report.targets.items():
        scopes = contribution.scopes
        binding = catalog.bindings.get(name)
        bound_project = (
            binding.project if binding is not None and binding.plugin == contribution.plugin
            and ("global" in scopes or "project:" + (binding.project or "") in scopes)
            else None
        )
        rows[name] = {
            "kind": "remote_acp", "handle": "remote-acp:" + name,
            "owner": contribution.plugin, "namespace": "remote-acp",
            "projects": [bound_project] if bound_project else [
                scope.removeprefix("project:") for scope in scopes if scope.startswith("project:")
            ],
            "global_scope": "global" in scopes and not bound_project,
            "supports_worktrees": False,
            "declared_state": (
                "unavailable" if contribution.plugin in report.unavailable_owners
                or contribution.reason else "binding-unverified"
            ),
            "source": "remote-acp", "observation": {"freshness": "unknown"},
        }
    for name in catalog.targets:
        rows[name] = {
            "kind": "remote_acp", "handle": "remote-acp:" + name,
            "owner": "remote-acp", "namespace": "remote-acp", "global_scope": True,
            "projects": [], "supports_worktrees": False, "declared_state": "configured",
            "source": "remote-acp", "observation": {"freshness": "configured"},
        }
    # This catalog retains declarations, not a current discovery/authentication verdict.
    return list(rows.values()), {
        "complete": False, "freshness": "unknown", "reason": "cached-declarations",
        "unavailable_owner_count": len(report.unavailable_owners),
        "error_count": len(report.errors),
    }


def inventory(state: Any, **scope: Any) -> dict[str, Any]:
    resolver = getattr(state, "resolver", None)
    if resolver is None:
        return project_targets([], [], {"resolver": {
            "complete": False, "freshness": "unknown", "reason": "unavailable",
        }}, **scope)
    rows = _agents(resolver)
    errors = getattr(resolver, "topology_errors", ())
    ready = getattr(state, "topology_ready", False) is True
    sources: dict[str, Any] = {"configured": {
        "complete": ready and not errors,
        "freshness": "configured" if ready else "unknown", "error_count": len(errors),
    }}
    if not ready:
        sources["configured"]["reason"] = "topology-not-ready"
    for name, (observed, evidence) in (
        ("worktrees", _workspaces(state, resolver)),
        ("namespaces", _namespaces(state, resolver)),
        ("remote-acp", _remote(resolver)),
    ):
        sources[name] = evidence
        rows.extend(observed)
    if getattr(resolver, "repository_inventory_unavailable", False):
        from .local_session_catalog import REPOSITORY_INVENTORY_UNAVAILABLE

        for name in ("configured", "worktrees"):
            sources[name] = {
                **sources[name], "complete": False, "completeness": "incomplete",
                "repository_inventory": {
                    "availability": "unavailable", "reason": REPOSITORY_INVENTORY_UNAVAILABLE,
                },
            }
    sessions = []
    manager = getattr(state, "session_manager", None)
    for session in manager.list_sessions() if manager is not None else []:
        target = session.target
        sessions.append({
            "session_id": session.session_id, "native_session_id": session.acp_session_id,
            "agent_name": session.agent_name, "worktree_id": target.worktree_id,
            "status": session.status.value, "project": target.project, "directory": target.cwd,
            "machine": getattr(target, "execution_space_key", None),
            "transport": {
                "type": target.type, "host": target.host, "user": getattr(target, "user", None),
            },
        })
    sources["managed-assignments"] = {
        "complete": manager is not None, "freshness": "in-memory" if manager else "unknown",
    }
    return project_targets(rows, sessions, sources, **scope)


@router.get("/api/v1/potential-targets")
async def list_potential_targets(
    request: Request, project: str | None = None, all_projects: bool = False,
    machine: str | None = None, namespace: str | None = None,
) -> dict[str, Any]:
    try:
        return inventory(
            request.app.state, project=project, all_projects=all_projects,
            machine=machine, namespace=namespace,
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
