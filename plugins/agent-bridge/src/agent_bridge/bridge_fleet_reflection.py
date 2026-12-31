"""Local-direct + Hub-reflected fleet Bridge inventory reads (zero SSH fan-out)."""

from __future__ import annotations

import asyncio
import copy
import math
import sys
import time
from typing import Any

from .bridge_declared_fleet import declared_sources, is_local_route
from .bridge_fleet_coverage import CoverageRound
from .bridge_fleet_inventory import HOST_TIMEOUT, MAX_HOSTS, _report, validate_report
from .bridge_inventory import inventory
from .federation_bridge_projection import (
    _age_pushed_sources,
    validate_bridge_inventory_report,
)
from .federation_reflection import (
    FederationReflectionCache,
    ReflectedSpokeState,
    ReflectionSnapshot,
)
from .federation_wire import BRIDGE_INVENTORY_SNAPSHOTS
from .remote_operations import validate_host


def should_use_reflection(request: Any, transport: str) -> bool:
    """Decide whether fleet inventory uses Hub reflection instead of SSH fan-out.

    Never silently falls back to SSH when spoke reflection is configured: both
    ``auto`` and ``federation`` stay on the zero-SSH reflection path.
    """
    if transport == "ssh":
        return False
    if transport == "federation":
        return True
    state = request.app.state
    if getattr(state, "federation_reflection", None) is not None:
        return True
    cfg = getattr(state, "config", None)
    fed_cfg = getattr(cfg, "federation", None)
    return bool(fed_cfg is not None and fed_cfg.is_active and fed_cfg.reflect_fleet_bridges)


async def _observe_local_route(
    request: Any,
    host: str,
    *,
    coverage: CoverageRound,
    activity_focus: str | None = None,
) -> dict[str, Any]:
    options: dict[str, Any] = (
        {"activity_focus": activity_focus} if activity_focus is not None else {}
    )
    coverage.started[host] = time.monotonic()
    coverage.observe_answer(host)
    try:
        result = await asyncio.wait_for(
            inventory(request, local_only=True, **options),
            HOST_TIMEOUT,
        )
        validated = validate_report(result)
        coverage.observe_answer(host)
        return {
            **validated,
            "availability": "available",
            "local": True,
            "transport": "local",
            "identity_complete": type(result.get("identity_version")) is int
            and result["identity_version"] >= 2,
            "activity_complete": result.get("activity_version") == 1
            and result.get("activity_complete") is True,
            **(
                {"activity_reason": "native_activity_unsupported"}
                if result.get("activity_version") != 1
                else {}
            ),
        }
    except (OSError, ValueError, TimeoutError, asyncio.TimeoutError) as error:
        return {
            "availability": "unavailable",
            "local": True,
            "transport": "local",
            "reason": type(error).__name__,
            "complete": False,
        }


def _finite_add(a: float, b: float) -> float:
    total = a + b
    return total if math.isfinite(total) else sys.float_info.max


def _apply_hub_expired_sources(
    evidence: dict[str, Any], expired_sources: set[str],
) -> bool:
    """Honor Hub-notified source_expired signals on the matching cached revision."""
    if not expired_sources:
        return True
    sources = evidence.get("sources")
    if not isinstance(sources, dict):
        return False
    all_authoritative_ok = True
    for key in expired_sources:
        if key.startswith("worktrees."):
            child_name = key.partition(".")[2]
            wt = sources.get("worktrees")
            if isinstance(wt, dict) and isinstance(children := wt.get("sources"), dict):
                child = children.get(child_name)
                if isinstance(child, dict):
                    child["state"] = "expired"
                    if child.get("authoritative") is not False:
                        all_authoritative_ok = False
                        wt["freshness"] = "stale"
                        if wt.get("completeness") == "complete" and not wt.get("diagnostic"):
                            wt["diagnostic"] = "local_cache_stale"
                            wt["legacy_diagnostic"] = "local_cache_incomplete"
        else:
            src = sources.get(key)
            if isinstance(src, dict):
                src["state"] = "expired"
                all_authoritative_ok = False
    if not all_authoritative_ok:
        evidence["freshness_coverage"] = "incomplete"
    return all_authoritative_ok


def _normalize_reflected_spoke(
    entry: ReflectedSpokeState, *, now_mono: float
) -> tuple[dict[str, Any], float]:
    if entry.report is None:
        raise ValueError("reflected spoke lacks report")
    local_residence = max(0.0, now_mono - entry.received_mono)
    elapsed_s = _finite_add(max(0.0, entry.base_elapsed_s), local_residence)
    result = copy.deepcopy(entry.report)
    validate_bridge_inventory_report(result)
    normalized: dict[str, Any] = {
        **result,
        "availability": "available",
        "transport": "federation_reflection",
        "spoke_id": entry.spoke_id,
        "spoke_status": entry.status,
        "age_seconds": elapsed_s,
        "identity_complete": type(result.get("identity_version")) is int
        and result["identity_version"] >= 2,
        "activity_complete": result.get("activity_version") == 1
        and result.get("activity_complete") is True,
        **(
            {"activity_reason": "native_activity_unsupported"}
            if result.get("activity_version") != 1
            else {}
        ),
    }
    return normalized, elapsed_s


def _project_reflected_group(
    host_key: str,
    group: list[ReflectedSpokeState],
    *,
    now_mono: float,
    reached: dict[str, dict[str, Any]],
    reached_elapsed: dict[str, float],
    reached_expired: dict[str, set[str]],
    unreachable: dict[str, dict[str, Any]],
    ambiguous_routes: set[str],
) -> float | None:
    connected = [s for s in group if s.status == "connected"]
    if len(connected) > 1:
        ambiguous_routes.add(host_key)
        reached[host_key] = {
            "availability": "unavailable",
            "transport": "federation_reflection",
            "reason": "ambiguous_spoke_route",
            "conflicting_spokes": sorted(s.spoke_id for s in connected),
            "complete": False,
            "bridges": [],
        }
        return None
    if len(connected) == 1:
        spoke = connected[0]
        if spoke.report is not None:
            try:
                obs, elapsed_s = _normalize_reflected_spoke(spoke, now_mono=now_mono)
            except (ValueError, TypeError, KeyError):
                reached[host_key] = {
                    "availability": "unavailable",
                    "transport": "federation_reflection",
                    "spoke_id": spoke.spoke_id,
                    "spoke_status": spoke.status,
                    "reason": "invalid_bridge_inventory",
                    "last_seen": spoke.last_seen,
                    "complete": False,
                    "bridges": [],
                }
                return None
            reached[host_key] = obs
            reached_elapsed[host_key] = elapsed_s
            if spoke.expired_sources:
                reached_expired[host_key] = set(spoke.expired_sources)
            return elapsed_s
        entry_obs: dict[str, Any] = {
            "availability": "unavailable",
            "transport": "federation_reflection",
            "spoke_id": spoke.spoke_id,
            "spoke_status": spoke.status,
            "reason": (
                (spoke.error_reason or "bridge_inventory_pending")
                if spoke.bridge_inventory_supported
                else "bridge_inventory_unsupported"
            ),
            "last_seen": spoke.last_seen,
            "complete": False,
            "bridges": [],
        }
        if not spoke.bridge_inventory_supported:
            entry_obs["peer_mismatch"] = {
                "kind": "capability",
                "missing_capabilities": [BRIDGE_INVENTORY_SNAPSHOTS],
            }
        reached[host_key] = entry_obs
        return None

    latest = max(group, key=lambda s: (s.revision, s.received_mono))
    unreachable[host_key] = {
        "reason": f"spoke_{latest.status}",
        "last_seen": latest.last_seen,
        "spoke_id": latest.spoke_id,
    }
    return None


def _finalize_reflected_report(
    *,
    reached: dict[str, dict[str, Any]],
    local_hosts: set[str],
    reached_elapsed: dict[str, float],
    reached_expired: dict[str, set[str]],
    unreachable: dict[str, dict[str, Any]],
    excluded_list: list[str],
    topology: dict[str, Any],
    providers: dict[str, Any] | None,
    ambiguous_routes: set[str],
    local_coverage: CoverageRound,
    snap: ReflectionSnapshot | None,
    max_spoke_age_s: float | None,
    require_ready_feed_for_strict: bool,
    report_coverage: bool,
    scope: dict[str, Any],
) -> dict[str, Any]:
    feed_ready = snap is not None and snap.state == "ready"
    discovered = (
        (providers is None or providers.get("complete") is True)
        and not topology
        and not ambiguous_routes
        and (not require_ready_feed_for_strict or feed_ready)
    )
    suitable = {
        host: (
            {**result, "complete": result.get("complete_authoritative") is True}
            if (report_coverage or host not in local_hosts)
            and result.get("availability") == "available"
            and result.get("source_freshness_version") == 1
            else result
        )
        for host, result in reached.items()
    }
    strict_base = (
        bool(reached)
        and discovered
        and not unreachable
        and not excluded_list
        and all(
            result.get("availability") == "available"
            and result.get("complete") is True
            and result.get("identity_complete") is True
            and result.get("complete_strict") is not False
            for result in reached.values()
        )
    )
    report = _report(suitable, strict_complete=strict_base, scope_by_host=True, **scope)
    if providers is not None:
        report["sources"]["providers"] = providers
    strict = bool(report.pop("complete_strict"))

    current_hosts = 0
    for host, evidence in report["sources"]["hosts"].items():
        if evidence.get("availability") != "available":
            evidence["complete"] = False
            strict = False
            continue
        if host in local_hosts:
            if not report_coverage and evidence.get("source_freshness_version") != 1:
                current_hosts += int(
                    evidence.get("complete") is True
                    and evidence.get("identity_complete") is True
                    and (not scope.get("active") or evidence.get("activity_complete") is True)
                )
                continue
            fresh, strict_fresh = local_coverage.refresh_host(host, evidence)
        else:
            elapsed_s = reached_elapsed.get(host, 0.0)
            fresh, strict_fresh = _age_pushed_sources(evidence, elapsed_s)
            if host in reached_expired:
                if not _apply_hub_expired_sources(evidence, reached_expired[host]):
                    fresh = False
                    strict_fresh = False
        strict = strict and strict_fresh is not False
        evidence["complete"] = (
            fresh
            and evidence.get("complete") is True
            and evidence.get("identity_complete") is True
            and (not scope.get("active") or evidence.get("activity_complete") is True)
        )
        current_hosts += int(evidence["complete"])

    feed_meta: dict[str, Any] = {
        "version": 1,
        "mode": "spoke_reflection",
        "state": snap.state if snap is not None else "not_configured",
        "reason": snap.reason if snap is not None else "reflection_not_configured",
        "hub_id": snap.hub_id if snap is not None else None,
        "hub_epoch": snap.hub_epoch if snap is not None else None,
        "seq": snap.last_seq if snap is not None else 0,
        "ssh_probes": 0,
        "max_spoke_age_s": max_spoke_age_s,
    }
    strict_final = strict and bool(reached) and current_hosts == len(reached)

    if not report_coverage:
        for host_key, info in unreachable.items():
            report["sources"]["hosts"][host_key] = {
                "availability": "unavailable",
                "transport": "federation_reflection",
                "reason": info.get("reason") or "inventory_unavailable",
                **({"spoke_id": info["spoke_id"]} if info.get("spoke_id") else {}),
                **({"last_seen": info["last_seen"]} if info.get("last_seen") is not None else {}),
                "complete": False,
            }
        if topology:
            report["sources"]["topology"] = topology
        report["activity_complete"] = (
            bool(reached) and not unreachable and report["activity_complete"]
        )
        report["complete"] = strict_final
        report["federation_feed"] = feed_meta
        return report

    report["activity_complete"] = bool(reached) and report["activity_complete"]
    report["complete_strict"] = strict_final
    report["complete"] = bool(reached) and report["complete"] and current_hosts == len(reached)
    report["unreachable_hosts"] = unreachable
    if excluded_list:
        report["excluded_hosts"] = sorted(set(excluded_list))
    if topology:
        report["sources"]["topology"] = topology
    report["fleet_summary"] = {
        "version": 1,
        "reachable_count": len(reached),
        "complete_count": current_hosts,
        "unreachable_count": len(unreachable),
        "excluded_count": len(set(excluded_list)),
        "discovery_complete": discovered,
    }
    report["federation_feed"] = feed_meta
    return report


def _reflection_unavailable_reason(snap: ReflectionSnapshot | None) -> str:
    if snap is None:
        return "reflection_not_configured"
    if snap.reason:
        return snap.reason
    return f"reflection_{snap.state}"


def _build_route_maps(
    resolver: Any,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build (alias_cf -> canonical_route, route_cf -> machine_key_cf) maps.

    Single-environment machines collapse their machine key and environment alias
    onto one canonical route (the machine key, matching ``declared_sources``).
    Multi-environment machines preserve each environment alias as a distinct
    execution route while mapping every alias back to its machine key for
    machine-wide exclusions.
    """
    alias_to_canonical: dict[str, str] = {}
    route_to_machine_cf: dict[str, str] = {}
    machines = getattr(resolver, "machines", {})
    if not isinstance(machines, dict):
        return alias_to_canonical, route_to_machine_cf
    for key, machine in machines.items():
        if not isinstance(key, str) or not key:
            continue
        key_cf = key.casefold()
        envs = list(getattr(machine, "ssh_environments", ()))
        aliases = [
            alias for env in envs
            if isinstance(alias := getattr(env, "alias", None), str) and alias
        ]
        if len(envs) <= 1:
            alias_to_canonical[key_cf] = key
            route_to_machine_cf[key_cf] = key_cf
            for alias in aliases:
                alias_cf = alias.casefold()
                alias_to_canonical[alias_cf] = key
                route_to_machine_cf[alias_cf] = key_cf
        else:
            route_to_machine_cf[key_cf] = key_cf
            for alias in aliases:
                alias_cf = alias.casefold()
                alias_to_canonical[alias_cf] = alias
                route_to_machine_cf[alias_cf] = key_cf
    return alias_to_canonical, route_to_machine_cf


def _canonical_route(name: str, alias_to_canonical: dict[str, str]) -> str:
    return alias_to_canonical.get(name.casefold(), name)


def _is_route_excluded(
    route_name: str,
    exclusions_cf: set[str],
    alias_to_canonical: dict[str, str],
    route_to_machine_cf: dict[str, str],
) -> bool:
    if not exclusions_cf:
        return False
    raw_cf = route_name.casefold()
    canon_cf = _canonical_route(route_name, alias_to_canonical).casefold()
    machine_cf = route_to_machine_cf.get(raw_cf) or route_to_machine_cf.get(canon_cf)
    if raw_cf in exclusions_cf or canon_cf in exclusions_cf:
        return True
    if machine_cf is not None and machine_cf in exclusions_cf:
        return True
    return any(
        _canonical_route(ex, alias_to_canonical).casefold() == canon_cf
        for ex in exclusions_cf
    )


def _group_reflected(
    snap: ReflectionSnapshot | None,
    *,
    alias_to_canonical: dict[str, str] | None = None,
) -> tuple[dict[str, list[ReflectedSpokeState]], dict[str, str]]:
    by_route_cf: dict[str, list[ReflectedSpokeState]] = {}
    canonical: dict[str, str] = {}
    if snap is None or snap.state != "ready":
        return by_route_cf, canonical
    maps = alias_to_canonical or {}
    for entry in sorted(snap.spokes, key=lambda s: s.spoke_id):
        route_key = _canonical_route(entry.route_host, maps)
        route_cf = route_key.casefold()
        canonical.setdefault(route_cf, route_key)
        by_route_cf.setdefault(route_cf, []).append(entry)
    return by_route_cf, canonical


def _dedupe_explicit_hosts(
    resolver: Any,
    hosts: list[str],
    alias_to_canonical: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Deduplicate explicit hosts by canonical execution route (case-insensitive).

    Equivalent spellings of a local or single-environment execution route (case
    variants or a single-environment machine key and its alias) collapse to one
    read, while distinct same-machine environments (e.g. Windows + WSL) stay
    separate.
    """
    local_targets: list[str] = []
    remote_targets: list[str] = []
    seen_local = False
    seen_remote_cf: set[str] = set()
    for raw in hosts:
        host = validate_host(raw)
        if is_local_route(resolver, host):
            if not seen_local:
                local_targets.append(host)
                seen_local = True
        else:
            canon = _canonical_route(host, alias_to_canonical)
            cf = canon.casefold()
            if cf not in seen_remote_cf:
                seen_remote_cf.add(cf)
                remote_targets.append(canon)
    return local_targets, remote_targets


async def reflected_declared_fleet_inventory(
    request: Any,
    excluded: list[str],
    *,
    coverage: bool = False,
    activity_focus: str | None = None,
    **scope: Any,
) -> dict[str, Any]:
    """Build declared fleet Bridge inventory locally + from Hub reflection (0 SSH)."""
    state = request.app.state
    resolver = state.resolver
    cache: FederationReflectionCache | None = getattr(state, "federation_reflection", None)
    alias_to_canonical, route_to_machine_cf = _build_route_maps(resolver)

    extra_known: set[str] | frozenset[str] = (
        cache.known_route_names() if (cache is not None and excluded) else frozenset()
    )

    routes, unavailable, providers = declared_sources(
        state, excluded, require_ssh_ready=False, extra_known_names=extra_known,
    )
    exclusions_cf = {value.casefold() for value in excluded}
    local_coverage = CoverageRound(state)

    reached: dict[str, dict[str, Any]] = {}
    reached_elapsed: dict[str, float] = {}
    reached_expired: dict[str, set[str]] = {}
    unreachable: dict[str, dict[str, Any]] = {}
    excluded_list: list[str] = []
    topology: dict[str, Any] = {}
    ambiguous_routes: set[str] = set()
    local_hosts: set[str] = set()
    remote_targets: list[str] = []
    seen_routes_cf: set[str] = set()
    max_spoke_age_s: float | None = None

    local_targets: list[str] = []
    for route in routes:
        seen_routes_cf.add(_canonical_route(route, alias_to_canonical).casefold())
        if is_local_route(resolver, route):
            local_targets.append(route)
        else:
            remote_targets.append(route)

    # 1. Local execution routes first, then capture fresh reflection snapshot after local I/O.
    local_results: list[dict[str, Any]] = []
    if local_targets:
        local_results = list(await asyncio.gather(*(
            _observe_local_route(
                request, host, coverage=local_coverage, activity_focus=activity_focus,
            )
            for host in local_targets
        )))

    # Re-read reflection cache AFTER local I/O so disconnect/expiry during local wait is seen!
    snap = cache.snapshot() if cache is not None else None
    by_route_cf, canonical = _group_reflected(snap, alias_to_canonical=alias_to_canonical)

    for name, info in list(unavailable.items()):
        reason = info.get("reason")
        canon_cf = _canonical_route(name, alias_to_canonical).casefold()
        if name == "topology":
            topology = info
        elif reason == "excluded":
            excluded_list.append(name)
            seen_routes_cf.add(canon_cf)
        elif reason == "provider_bridge_route_unavailable" and canon_cf in by_route_cf:
            remote_targets.append(name)
            seen_routes_cf.add(canon_cf)
        else:
            unreachable[name] = {
                "reason": reason or "inventory_unavailable",
                "last_seen": None,
            }
            seen_routes_cf.add(canon_cf)

    for host, obs in zip(local_targets, local_results, strict=True):
        local_hosts.add(host)
        if obs.get("availability") == "available":
            reached[host] = obs
        else:
            unreachable[host] = {
                "reason": obs.get("reason") or "local_inventory_unavailable",
                "last_seen": None,
            }
        # Detect any unexcluded remote spoke falsely claiming our own local execution route.
        local_canon_cf = _canonical_route(host, alias_to_canonical).casefold()
        remote_claimants = [
            s for s in by_route_cf.get(local_canon_cf, ())
            if s.status == "connected" and s.spoke_id.casefold() not in exclusions_cf
        ]
        if remote_claimants:
            ambiguous_routes.add(host)
            local_spoke = cache.local_spoke_id if cache is not None else host
            for rogue in remote_claimants:
                conflict_key = f"{host}#conflict:{rogue.spoke_id}"
                reached[conflict_key] = {
                    "availability": "unavailable",
                    "transport": "federation_reflection",
                    "reason": "ambiguous_spoke_route",
                    "route_host": host,
                    "conflicting_spokes": sorted({local_spoke, rogue.spoke_id}),
                    "complete": False,
                    "bridges": [],
                }

    # Include any additional reflected remote spokes not yet in local topology.
    if snap is not None and snap.state == "ready":
        for route_cf, group in sorted(by_route_cf.items()):
            if route_cf in seen_routes_cf:
                continue
            host_key = canonical[route_cf]
            remaining_spokes = [
                s for s in group if s.spoke_id.casefold() not in exclusions_cf
            ]
            if (
                _is_route_excluded(
                    host_key, exclusions_cf, alias_to_canonical, route_to_machine_cf,
                )
                or not remaining_spokes
            ):
                excluded_list.append(host_key)
                seen_routes_cf.add(route_cf)
                continue
            if is_local_route(resolver, host_key):
                continue
            remote_targets.append(host_key)
            seen_routes_cf.add(route_cf)

    # 2. Remote execution routes: pure in-memory reflection lookup (zero SSH).
    unready_reason = (
        None if (snap is not None and snap.state == "ready")
        else _reflection_unavailable_reason(snap)
    )
    now_mono = snap.now_mono if snap is not None else time.monotonic()
    effective_remote_targets: list[str] = []
    for host in sorted(dict.fromkeys(remote_targets)):
        if _is_route_excluded(
            host, exclusions_cf, alias_to_canonical, route_to_machine_cf,
        ):
            excluded_list.append(host)
            continue
        if unready_reason is None:
            matched_probe = by_route_cf.get(
                _canonical_route(host, alias_to_canonical).casefold(),
            )
            if matched_probe and not any(
                s.spoke_id.casefold() not in exclusions_cf for s in matched_probe
            ):
                excluded_list.append(host)
                continue
        effective_remote_targets.append(host)

    if activity_focus is not None and effective_remote_targets:
        raise ValueError(
            "activity_focus requires direct host observation and is not supported "
            "for remote hosts over federation reflection; pass transport='ssh'"
        )

    for host in effective_remote_targets:
        if unready_reason is not None:
            unreachable[host] = {"reason": unready_reason, "last_seen": None}
            continue
        matched_group = by_route_cf.get(_canonical_route(host, alias_to_canonical).casefold())
        if not matched_group:
            unreachable[host] = {"reason": "spoke_not_enrolled", "last_seen": None}
            continue
        unexcluded_group = [
            s for s in matched_group if s.spoke_id.casefold() not in exclusions_cf
        ]
        if not unexcluded_group:
            excluded_list.append(host)
            continue
        elapsed_s = _project_reflected_group(
            host,
            unexcluded_group,
            now_mono=now_mono,
            reached=reached,
            reached_elapsed=reached_elapsed,
            reached_expired=reached_expired,
            unreachable=unreachable,
            ambiguous_routes=ambiguous_routes,
        )
        if elapsed_s is not None:
            max_spoke_age_s = (
                elapsed_s if max_spoke_age_s is None else max(max_spoke_age_s, elapsed_s)
            )

    return _finalize_reflected_report(
        reached=reached,
        local_hosts=local_hosts,
        reached_elapsed=reached_elapsed,
        reached_expired=reached_expired,
        unreachable=unreachable,
        excluded_list=excluded_list,
        topology=topology,
        providers=providers,
        ambiguous_routes=ambiguous_routes,
        local_coverage=local_coverage,
        snap=snap,
        max_spoke_age_s=max_spoke_age_s,
        require_ready_feed_for_strict=True,
        report_coverage=coverage,
        scope=scope,
    )


async def reflected_fleet_inventory(
    request: Any,
    hosts: list[str],
    *,
    coverage: bool = False,
    activity_focus: str | None = None,
    **scope: Any,
) -> dict[str, Any]:
    """Read explicit Bridge hosts locally + from Hub reflection (0 SSH)."""
    if not hosts or len(hosts) > MAX_HOSTS:
        raise ValueError(f"select between 1 and {MAX_HOSTS} Bridge hosts")
    state = request.app.state
    resolver = state.resolver
    alias_to_canonical, _route_to_machine_cf = _build_route_maps(resolver)
    local_targets, remote_targets = _dedupe_explicit_hosts(
        resolver, hosts, alias_to_canonical,
    )
    if activity_focus is not None and remote_targets:
        raise ValueError(
            "activity_focus requires direct host observation and is not supported "
            "for remote hosts over federation reflection; pass transport='ssh'"
        )
    cache: FederationReflectionCache | None = getattr(state, "federation_reflection", None)
    local_coverage = CoverageRound(state)

    reached: dict[str, dict[str, Any]] = {}
    reached_elapsed: dict[str, float] = {}
    reached_expired: dict[str, set[str]] = {}
    unreachable: dict[str, dict[str, Any]] = {}
    ambiguous_routes: set[str] = set()
    local_hosts: set[str] = set()
    max_spoke_age_s: float | None = None

    if local_targets:
        local_results = await asyncio.gather(*(
            _observe_local_route(
                request, host, coverage=local_coverage, activity_focus=activity_focus,
            )
            for host in local_targets
        ))
        for host, obs in zip(local_targets, local_results, strict=True):
            local_hosts.add(host)
            if obs.get("availability") == "available":
                reached[host] = obs
            else:
                unreachable[host] = {
                    "reason": obs.get("reason") or "local_inventory_unavailable",
                    "last_seen": None,
                }

    # Capture route-scoped reflection snapshot AFTER local I/O without copying unrelated spokes.
    wanted_routes_cf = {
        _canonical_route(h, alias_to_canonical).casefold()
        for h in (*local_targets, *remote_targets)
    }
    snap = (
        cache.snapshot(
            route_filter=lambda rh: _canonical_route(rh, alias_to_canonical).casefold()
            in wanted_routes_cf,
        )
        if cache is not None
        else None
    )
    by_route_cf, _canonical = _group_reflected(snap, alias_to_canonical=alias_to_canonical)
    # Detect any remote connected spoke claiming a locally observed explicit host.
    for host in local_targets:
        local_canon_cf = _canonical_route(host, alias_to_canonical).casefold()
        remote_claimants = [
            s for s in by_route_cf.get(local_canon_cf, ())
            if s.status == "connected"
        ]
        if remote_claimants:
            ambiguous_routes.add(host)
            local_spoke = cache.local_spoke_id if cache is not None else host
            for rogue in remote_claimants:
                conflict_key = f"{host}#conflict:{rogue.spoke_id}"
                reached[conflict_key] = {
                    "availability": "unavailable",
                    "transport": "federation_reflection",
                    "reason": "ambiguous_spoke_route",
                    "route_host": host,
                    "conflicting_spokes": sorted({local_spoke, rogue.spoke_id}),
                    "complete": False,
                    "bridges": [],
                }
    unready_reason = (
        None if (snap is not None and snap.state == "ready")
        else _reflection_unavailable_reason(snap)
    )
    now_mono = snap.now_mono if snap is not None else time.monotonic()
    for host in remote_targets:
        if unready_reason is not None:
            unreachable[host] = {"reason": unready_reason, "last_seen": None}
            continue
        group = by_route_cf.get(_canonical_route(host, alias_to_canonical).casefold())
        if not group:
            unreachable[host] = {"reason": "spoke_not_enrolled", "last_seen": None}
            continue
        elapsed_s = _project_reflected_group(
            host,
            group,
            now_mono=now_mono,
            reached=reached,
            reached_elapsed=reached_elapsed,
            reached_expired=reached_expired,
            unreachable=unreachable,
            ambiguous_routes=ambiguous_routes,
        )
        if elapsed_s is not None:
            max_spoke_age_s = (
                elapsed_s if max_spoke_age_s is None else max(max_spoke_age_s, elapsed_s)
            )

    return _finalize_reflected_report(
        reached=reached,
        local_hosts=local_hosts,
        reached_elapsed=reached_elapsed,
        reached_expired=reached_expired,
        unreachable=unreachable,
        excluded_list=[],
        topology={},
        providers=None,
        ambiguous_routes=ambiguous_routes,
        local_coverage=local_coverage,
        snap=snap,
        max_spoke_age_s=max_spoke_age_s,
        require_ready_feed_for_strict=bool(remote_targets),
        report_coverage=coverage,
        scope=scope,
    )


__all__ = [
    "reflected_declared_fleet_inventory",
    "reflected_fleet_inventory",
    "should_use_reflection",
]
