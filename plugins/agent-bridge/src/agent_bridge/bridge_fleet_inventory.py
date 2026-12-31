"""Bounded fleet reads through the existing authenticated remote Bridge carrier."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time
from typing import TYPE_CHECKING, Any

from .bridge_inventory import _scope_path, inventory
from .bridge_merge import merge_rows
from .bridge_native_activity import unlisted_live_candidate
from .remote_errors import RemoteBridgeError

if TYPE_CHECKING:
    from .bridge_fleet_coverage import CoverageRound

MAX_HOSTS = 16
HOST_CONCURRENCY = MAX_HOSTS
HOST_TIMEOUT = 15.0
FLEET_TIMEOUT = 60.0
HOST_FAILURE_COOLDOWN_INITIAL = 30.0
HOST_FAILURE_COOLDOWN_MAX = 120.0
_MAX_ADMISSION_ENTRIES = 256
_UNREACHABLE_ERROR_CODES = frozenset({
    "carrier_unavailable",
    "remote_operation_timeout",
    "remote_bridge_unavailable",
})
_ANSWERED_ERROR_CODES = frozenset({
    "remote_bridge_error", "unsupported_operation", "unsupported_version",
})


@dataclass
class _HostAdmission:
    """Bounded unreachable-host cooldown for multi-host fleet inventory reads."""

    consecutive_failures: int = 0
    retry_at: float | None = None
    probing: bool = False
    last_reason: str = "carrier_unavailable"

    def is_suppressed(self, now: float) -> bool:
        return self.retry_at is not None and (now < self.retry_at or self.probing)

    def admit(self, now: float) -> bool:
        if self.retry_at is None:
            return True
        if now < self.retry_at or self.probing:
            return False
        self.probing = True
        return True

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.retry_at = None
        self.probing = False

    def record_unreachable(self, now: float, reason: str) -> None:
        self.consecutive_failures += 1
        self.last_reason = reason
        # Saturate the exponent before multiplying so persistently offline hosts never overflow.
        shift = min(self.consecutive_failures - 1, 10)
        cooldown = min(
            HOST_FAILURE_COOLDOWN_INITIAL * (1 << shift),
            HOST_FAILURE_COOLDOWN_MAX,
        )
        self.retry_at = now + cooldown
        self.probing = False

    def cancel_probe(self) -> None:
        self.probing = False


def _host_admissions(state: Any) -> dict[str, _HostAdmission] | None:
    admissions = getattr(state, "_fleet_host_admissions", None)
    if isinstance(admissions, dict):
        return admissions
    created: dict[str, _HostAdmission] = {}
    try:
        setattr(state, "_fleet_host_admissions", created)
    except (AttributeError, TypeError):
        return None
    return created


def _is_unreachable_error(error: Exception) -> bool:
    if isinstance(error, (TimeoutError, asyncio.TimeoutError, OSError)):
        return True
    return isinstance(error, RemoteBridgeError) and error.code in _UNREACHABLE_ERROR_CODES


def _record_host_unreachable(
    admissions: dict[str, _HostAdmission], host: str, reason: str,
) -> None:
    entry = admissions.get(host)
    if entry is None:
        if len(admissions) >= _MAX_ADMISSION_ENTRIES:
            victim = next((key for key, item in admissions.items() if not item.probing), None)
            if victim is not None:
                del admissions[victim]
        entry = _HostAdmission()
        admissions[host] = entry
    entry.record_unreachable(time.monotonic(), reason)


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
    *,
    deadline: float | None = None,
    coverage: CoverageRound | None = None,
    include_retained_managed: bool = False,
    activity_focus: str | None = None,
) -> dict[str, dict[str, Any]]:
    from .bridge_declared_fleet import is_local_route
    from .remote_operations import RemoteOperationService, validate_host

    selected = list(dict.fromkeys(validate_host(host) for host in hosts))
    resolver = request.app.state.resolver
    service = getattr(request.app.state, "remote_operations", None)
    service = service or RemoteOperationService(resolver)
    admissions = _host_admissions(request.app.state)
    use_cooldown = admissions is not None and len(selected) > 1
    limit = asyncio.Semaphore(HOST_CONCURRENCY)
    options: dict[str, Any] = {"activity_focus": activity_focus} if activity_focus is not None else {}
    if include_retained_managed:
        options["include_retained_managed"] = True

    async def read(host: str) -> tuple[str, dict[str, Any]]:
        local_route = is_local_route(resolver, host)
        if not local_route and use_cooldown and admissions is not None:
            entry = admissions.get(host)
            if entry is not None and entry.is_suppressed(time.monotonic()):
                return host, {
                    "availability": "unavailable",
                    "reason": entry.last_reason,
                    "complete": False,
                }
        async with limit:
            claimed_probe = False
            try:
                if not local_route and use_cooldown and admissions is not None:
                    entry = admissions.get(host)
                    if entry is not None:
                        if not entry.admit(time.monotonic()):
                            return host, {
                                "availability": "unavailable",
                                "reason": entry.last_reason,
                                "complete": False,
                            }
                        claimed_probe = entry.probing
                if coverage is not None:
                    coverage.started[host] = time.monotonic()
                    if local_route:
                        coverage.observe_answer(host)
                if local_route:
                    result = await asyncio.wait_for(
                        inventory(request, local_only=True, **options), HOST_TIMEOUT,
                    )
                else:
                    if include_retained_managed:
                        try:
                            coro = service.bridge_inventory(host, **options)
                        except TypeError:
                            coro = service.bridge_inventory(host)
                    else:
                        coro = service.bridge_inventory(host, **options)
                    result = await asyncio.wait_for(coro, HOST_TIMEOUT)
                validated = validate_report(result)
                if coverage is not None:
                    coverage.observe_answer(host)
                if not local_route and admissions is not None:
                    existing = admissions.pop(host, None)
                    if existing is not None:
                        existing.record_success()
                return host, {
                    **validated,
                    "availability": "available",
                    **({"local": True} if local_route else {}),
                    **(
                        {"retained_complete": type(result.get("identity_version")) is int and result["identity_version"] >= 3}
                        if include_retained_managed
                        else {}
                    ),
                    "identity_complete": type(result.get("identity_version")) is int
                    and result["identity_version"] >= 2,
                    "activity_complete": result.get("activity_version") == 1
                    and result.get("activity_complete") is True,
                    **({"activity_reason": "native_activity_unsupported"}
                       if result.get("activity_version") != 1 else {}),
                }
            except asyncio.CancelledError:
                if claimed_probe and admissions is not None and host in admissions:
                    admissions[host].cancel_probe()
                raise
            except (
                RemoteBridgeError,
                OSError,
                ValueError,
                TimeoutError,
                asyncio.TimeoutError,
            ) as error:
                reason = (
                    error.code
                    if isinstance(error, RemoteBridgeError)
                    else type(error).__name__
                )
                answered = (
                    isinstance(error, ValueError)
                    or isinstance(error, RemoteBridgeError) and (
                        error.code in _ANSWERED_ERROR_CODES
                        or error.details.get("bridge_inventory_answered") is True
                    )
                )
                if coverage is not None and answered:
                    coverage.observe_answer(host)
                if not local_route and admissions is not None:
                    if answered:
                        admissions.pop(host, None)
                    elif _is_unreachable_error(error):
                        _record_host_unreachable(admissions, host, reason)
                    elif claimed_probe and host in admissions:
                        admissions[host].cancel_probe()
                peer_mismatch: dict[str, Any] | None = None
                if isinstance(error, RemoteBridgeError) and (
                    error.code in ("unsupported_operation", "unsupported_version")
                    or error.status == 426
                ):
                    mismatch_reason = (
                        error.code
                        if error.code in ("unsupported_operation", "unsupported_version")
                        else "unsupported_version"
                    )
                    peer_mismatch = {
                        "kind": "version_or_capability",
                        "reason": mismatch_reason,
                    }
                    for field in ("required_version", "hosting_version"):
                        val = error.details.get(field)
                        if type(val) is int and val >= 0:
                            peer_mismatch[field] = val
                return host, {
                    "availability": "unavailable",
                    "reason": reason,
                    "complete": False,
                    **({"peer_mismatch": peer_mismatch} if peer_mismatch is not None else {}),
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


def _report(
    observations: dict[str, dict[str, Any]],
    *,
    strict_complete: bool | None = None,
    scope_by_host: bool = False,
    **scope: Any,
) -> dict[str, Any]:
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
            # Distinct execution routes on the same machine stay independently routable.
            if scope_by_host or not identity_scope[0]:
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
    matching = [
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
    ]
    bridges = matching
    unlisted_live = []
    if scope.get("active"):
        bridges = [row for row in matching if row.get("active") is True]
        unlisted_live = [
            candidate for row in matching if (candidate := unlisted_live_candidate(row))
        ]
    activities_known = all(
        result.get("activity_complete") is True for result in observations.values()
    ) and all(row.get("active") is not None for row, _conflict in reconciled)
    identities_agree = not any(conflict for _row, conflict in reconciled)
    consistent = identities_agree and (not scope.get("active") or activities_known)
    sources_hosts: dict[str, dict[str, Any]] = {}
    for host, result in observations.items():
        entry = {key: value for key, value in result.items() if key != "bridges"}
        if entry.get("availability") == "available" and "peer_mismatch" not in entry:
            missing_caps: list[str] = []
            if entry.get("identity_complete") is False:
                missing_caps.append("bridge_inventory_v2")
            if scope.get("active") and entry.get("activity_reason") == "native_activity_unsupported":
                missing_caps.append("bridge_activity")
            if missing_caps:
                entry["peer_mismatch"] = {
                    "kind": "capability",
                    "missing_capabilities": missing_caps,
                }
        sources_hosts[host] = entry
    return {
        "version": 1,
        "identity_version": 2,
        "activity_version": 1,
        "activity_complete": activities_known,
        "bridges": bridges,
        **({"unlisted_live": unlisted_live} if unlisted_live else {}),
        "complete": consistent and all(
            result["complete"] is True and result.get("identity_complete") is True
            for result in observations.values()
        ),
        **({"complete_strict": consistent and strict_complete} if strict_complete is not None else {}),
        "sources": {
            "hosts": sources_hosts,
        },
    }


async def fleet_inventory(
    request: Any, hosts: list[str], *, coverage: bool = False,
    activity_focus: str | None = None, transport: str = "auto", **scope: Any,
) -> dict[str, Any]:
    from .bridge_fleet_coverage import CoverageRound
    from .bridge_fleet_reflection import reflected_fleet_inventory, should_use_reflection

    if should_use_reflection(request, transport):
        return await reflected_fleet_inventory(
            request, hosts, coverage=coverage, activity_focus=activity_focus, **scope,
        )
    if not hosts or len(hosts) > MAX_HOSTS:
        raise ValueError(f"select between 1 and {MAX_HOSTS} Bridge hosts")
    round_ = CoverageRound(request.app.state)
    focus: dict[str, Any] = {"activity_focus": activity_focus} if activity_focus is not None else {}
    observations = await _observe_hosts(request, hosts, coverage=round_, **focus)
    return _fleet_report(observations, round_, report_coverage=coverage, **scope)


async def declared_fleet_inventory(
    request: Any, excluded: list[str], *, coverage: bool = False,
    activity_focus: str | None = None, transport: str = "auto", **scope: Any,
) -> dict[str, Any]:
    from .bridge_declared_fleet import declared_sources
    from .bridge_fleet_coverage import CoverageRound
    from .bridge_fleet_reflection import (
        reflected_declared_fleet_inventory,
        should_use_reflection,
    )

    if should_use_reflection(request, transport):
        return await reflected_declared_fleet_inventory(
            request, excluded, coverage=coverage, activity_focus=activity_focus, **scope,
        )
    hosts, unavailable, providers = declared_sources(request.app.state, excluded)
    round_ = CoverageRound(request.app.state)
    focus: dict[str, Any] = {"activity_focus": activity_focus} if activity_focus is not None else {}
    observations = await _observe_hosts(request, hosts, deadline=FLEET_TIMEOUT, coverage=round_, **focus)
    return _fleet_report(
        {**observations, **unavailable}, round_, providers=providers,
        report_coverage=coverage, **scope,
    )


def _fleet_report(
    observations: dict[str, dict[str, Any]], coverage: CoverageRound,
    *, providers: dict[str, Any] | None = None, report_coverage: bool, **scope: Any,
) -> dict[str, Any]:
    reached, unreachable, excluded, topology = (
        coverage.partition(observations) if report_coverage
        else (observations, {}, [], {})
    )
    discovered = (providers is None or providers.get("complete") is True) and not topology
    strict = bool(observations) and discovered and not (
        unreachable or excluded
    ) and all(
        result.get("complete") is True and result.get("identity_complete") is True
        and result.get("complete_strict") is not False for result in reached.values()
    )
    suitable = {
        host: {**result, "complete": result.get("complete_authoritative") is True}
        if report_coverage and result.get("source_freshness_version") == 1
        else result
        for host, result in reached.items()
    }
    report = _report(suitable, strict_complete=strict, **scope)
    if providers is not None:
        report["sources"]["providers"] = providers
    strict = bool(report.pop("complete_strict"))
    current_hosts = 0
    for host, evidence in report["sources"]["hosts"].items():
        if not report_coverage and (
            evidence.get("availability") != "available"
            or evidence.get("source_freshness_version") != 1
        ):
            continue
        fresh, strict_fresh = coverage.refresh_host(host, evidence)
        strict = strict and strict_fresh is not False
        evidence["complete"] = fresh and evidence.get("complete") is True and (
            evidence.get("identity_complete") is True
            and (not scope.get("active") or evidence.get("activity_complete") is True)
        )
        current_hosts += int(evidence["complete"])
    if not report_coverage:
        report["complete"] = strict
        return report
    report["activity_complete"] = bool(reached) and report["activity_complete"]
    report["complete_strict"] = strict
    report["complete"] = bool(reached) and report["complete"] and current_hosts == len(reached)
    report["unreachable_hosts"] = unreachable
    if excluded:
        report["excluded_hosts"] = excluded
    if topology:
        report["sources"]["topology"] = topology
    report["fleet_summary"] = {
        "version": 1,
        "reachable_count": len(reached),
        "complete_count": current_hosts,
        "unreachable_count": len(unreachable),
        "excluded_count": len(excluded),
        "discovery_complete": discovered,
    }
    return report
