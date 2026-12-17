"""Bounded fleet reads through the existing authenticated remote Bridge carrier."""

from __future__ import annotations

import asyncio
from typing import Any

from .bridge_inventory import _scope_path, inventory
from .bridge_merge import merge_rows
from .remote_errors import RemoteBridgeError

MAX_HOSTS = 16
HOST_TIMEOUT = 15.0
FLEET_TIMEOUT = 60.0


def validate_report(value: Any) -> dict[str, Any]:
    if not (
        isinstance(value, dict)
        and type(value.get("version")) is int
        and value["version"] == 1
        and isinstance(value.get("bridges"), list)
        and isinstance(value.get("sources"), dict)
        and type(value.get("complete")) is bool
        and all(
            isinstance(row, dict)
            and isinstance(row.get("handle"), str)
            and row["handle"]
            and isinstance(row.get("status"), str)
            and isinstance(row.get("control"), str)
            and (row.get("route") is None or isinstance(row["route"], dict))
            and (row.get("live") is None or type(row["live"]) is bool)
            and (row.get("active") is None or type(row["active"]) is bool)
            and all(
                row.get(key) is None or isinstance(row[key], str)
                for key in (
                    "machine",
                    "project",
                    "worktree_id",
                    "session_id",
                    "directory",
                    "namespace",
                )
            )
            for row in value["bridges"]
        )
    ):
        raise ValueError("unconfirmed_bridge_inventory")
    return value


async def _observe_hosts(
    request: Any,
    hosts: list[str],
    *, deadline: float | None = None,
) -> dict[str, dict[str, Any]]:
    from .bridge_declared_fleet import is_local_route
    from .remote_operations import RemoteOperationService, validate_host

    selected = list(dict.fromkeys(validate_host(host) for host in hosts))
    resolver = request.app.state.resolver
    service = getattr(request.app.state, "remote_operations", None)
    service = service or RemoteOperationService(resolver)
    limit = asyncio.Semaphore(4)
    # The per-host bound only keeps one slow host from delaying the others;
    # a single selected host gets the whole fleet read boundary.
    single = len(selected) == 1 and deadline is None

    async def read(host: str) -> tuple[str, dict[str, Any]]:
        async with limit:
            try:
                if is_local_route(resolver, host):
                    result = await asyncio.wait_for(
                        inventory(request, local_only=True), HOST_TIMEOUT
                    )
                elif single:
                    result = await asyncio.wait_for(
                        service.bridge_inventory(host, timeout=FLEET_TIMEOUT), FLEET_TIMEOUT
                    )
                else:
                    result = await asyncio.wait_for(service.bridge_inventory(host), HOST_TIMEOUT)
                return host, {
                    "availability": "available",
                    **validate_report(result),
                    "identity_complete": type(result.get("identity_version")) is int
                    and result["identity_version"] >= 2,
                    "activity_complete": result.get("activity_version") == 1
                    and result.get("activity_complete") is True,
                    **({"activity_reason": "native_activity_unsupported"}
                       if result.get("activity_version") != 1 else {}),
                }
            except (
                RemoteBridgeError,
                OSError,
                ValueError,
                TimeoutError,
                asyncio.TimeoutError,
            ) as error:
                return host, {
                    "availability": "unavailable",
                    "reason": error.code
                    if isinstance(error, RemoteBridgeError)
                    else type(error).__name__,
                    "complete": False,
                }

    if deadline is None:
        return dict(await asyncio.gather(*(read(host) for host in selected)))
    tasks = {asyncio.create_task(read(host)): host for host in selected}
    if not tasks:
        return {}
    try:
        done, pending = await asyncio.wait(tasks, timeout=deadline)
        observations = dict(task.result() for task in done)
        for task in pending:
            observations[tasks[task]] = {
                "availability": "unavailable", "reason": "fleet_read_timeout", "complete": False,
            }
        return observations
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _report(observations: dict[str, dict[str, Any]], **scope: Any) -> dict[str, Any]:
    scoped_rows: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    native_workspaces: dict[tuple[Any, ...], set[str]] = {}
    for host, result in observations.items():
        for original in result.get("bridges", []):
            row = {**original, "route": {**(original.get("route") or {}), "host": host}}
            row["route"].setdefault("handle", row["handle"])
            identity_scope: tuple[Any, ...] = (
                row.get("machine"),
                row.get("project"),
                row.get("namespace"),
                _scope_path(row.get("directory")),
            )
            # Missing execution identity cannot establish equivalence across hosts.
            if not identity_scope[0]:
                identity_scope = (host, *identity_scope)
            scoped_rows.append((identity_scope, row))
            if row.get("session_id") and row.get("worktree_id"):
                native_workspaces.setdefault(
                    (*identity_scope, row["session_id"]), set(),
                ).add(row["worktree_id"])
    seen: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for identity_scope, row in scoped_rows:
        workspaces = native_workspaces.get((*identity_scope, row.get("session_id")), set())
        # Resolve against all observations so arrival order cannot choose a workspace.
        workspace = row.get("worktree_id")
        if not workspace and len(workspaces) == 1:
            workspace = next(iter(workspaces))
        kind, identity = ("worktree_id", workspace) if workspace else next(
            (key, row[key]) for key in ("session_id", "handle") if row.get(key)
        )
        seen.setdefault((*identity_scope, kind, identity), []).append(row)
    reconciled = [merge_rows(rows) for rows in seen.values()]
    bridges = [
        row
        for row, _conflict in reconciled
        if not any(
            value is not None and row.get(name) != value
            for name, value in (
                ("project", scope.get("project")),
                ("machine", scope.get("machine")),
                ("namespace", scope.get("namespace")),
                ("status", scope.get("status")),
            )
        )
        and (not scope.get("live") or row.get("live") is True)
        and (not scope.get("active") or row.get("active") is True)
    ]
    return {
        "version": 1,
        "identity_version": 2,
        "activity_version": 1,
        "activity_complete": all(
            result.get("activity_complete") is True for result in observations.values()
        ) and all(row.get("active") is not None for row, _conflict in reconciled),
        "bridges": bridges,
        "complete": not any(conflict for _row, conflict in reconciled)
        and all(
            result["complete"] is True and result.get("identity_complete") is True
            for result in observations.values()
        ) and (not scope.get("active") or (
            all(result.get("activity_complete") is True for result in observations.values())
            and all(row.get("active") is not None for row, _conflict in reconciled)
        )),
        "sources": {
            "hosts": {
                host: {key: value for key, value in result.items() if key != "bridges"}
                for host, result in observations.items()
            }
        },
    }


async def fleet_inventory(
    request: Any, hosts: list[str], **scope: Any,
) -> dict[str, Any]:
    if not hosts or len(hosts) > MAX_HOSTS:
        raise ValueError(f"select between 1 and {MAX_HOSTS} Bridge hosts")
    return _report(await _observe_hosts(request, hosts), **scope)


async def declared_fleet_inventory(
    request: Any, excluded: list[str], **scope: Any,
) -> dict[str, Any]:
    from .bridge_declared_fleet import declared_sources

    hosts, unavailable, providers = declared_sources(request.app.state, excluded)
    observations = await _observe_hosts(request, hosts, deadline=FLEET_TIMEOUT)
    report = _report({**observations, **unavailable}, **scope)
    report["sources"]["providers"] = providers
    report["complete"] = report["complete"] and providers.get("complete") is True
    return report
