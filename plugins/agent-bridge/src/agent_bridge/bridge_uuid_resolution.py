"""Read-only bare-UUID conversation resolution across local and federated inventory."""

from __future__ import annotations

import asyncio
import time
from typing import Any
import uuid

from .bridge_inventory import BridgeSelectionError, _scope_machine, _scope_path, _source_complete

CAPABILITY = "bridge_uuid_resolution"
_UUID_SCALAR_KEYS = (
    "session_id",
    "managed_session_id",
    "registered_session_id",
    "retained_managed_session_id",
)
_UUID_LIST_KEYS = ("observed_session_ids", "identity_aliases")
_OWNER_KEYS = (
    "managed_session_id",
    "registered_session_id",
    "retained_managed_session_id",
)


def is_bare_uuid(value: object) -> bool:
    """Return True only for a canonical 36-character hyphenated UUID."""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def row_matches_uuid(row: dict[str, Any], target_uuid: str) -> bool:
    """Match only exact session identity fields, never workspace handles."""
    if not is_bare_uuid(target_uuid):
        return False
    needle = target_uuid.lower()
    for key in _UUID_SCALAR_KEYS:
        val = row.get(key)
        if isinstance(val, str) and is_bare_uuid(val) and val.lower() == needle:
            return True
    for key in _UUID_LIST_KEYS:
        values = row.get(key)
        if isinstance(values, list) and any(
            isinstance(item, str) and is_bare_uuid(item) and item.lower() == needle
            for item in values
        ):
            return True
    return False


def _has_admission_owner(row: dict[str, Any]) -> bool:
    return any(isinstance(row.get(key), str) and bool(row.get(key)) for key in _OWNER_KEYS)


def _same_passive_conversation(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """True only when two observations name the same conversation with concrete identity."""
    first_machine = _scope_machine(first.get("machine"))
    second_machine = _scope_machine(second.get("machine"))
    first_session = first.get("session_id")
    second_session = second.get("session_id")
    if (
        not first_machine
        or first_machine != second_machine
        or not isinstance(first_session, str)
        or not isinstance(second_session, str)
        or first_session.lower() != second_session.lower()
    ):
        return False
    first_wt = first.get("worktree_id")
    second_wt = second.get("worktree_id")
    first_dir = _scope_path(first.get("directory"))
    second_dir = _scope_path(second.get("directory"))
    first_project = first.get("project")
    second_project = second.get("project")
    if first_project and second_project and first_project != second_project:
        return False
    if first_wt and second_wt:
        if first_wt != second_wt:
            return False
    elif first_wt or second_wt:
        return False
    if first_dir and second_dir:
        if first_dir != second_dir:
            return False
    elif first_dir or second_dir:
        return False
    return bool(first_wt or first_dir)


def _active_local_owner_confirmed(
    row: dict[str, Any],
    target_uuid: str,
    local_sources: dict[str, Any] | None,
) -> bool:
    """True only when target_uuid is bound to a fresh, current local owner on this daemon."""
    if not isinstance(local_sources, dict):
        return False
    if row.get("control_reason") in ("identity_ambiguous", "retained_head_unknown"):
        return False
    needle = target_uuid.lower()
    session_id = row.get("session_id")
    session_matches = isinstance(session_id, str) and session_id.lower() == needle

    managed_id = row.get("managed_session_id")
    if isinstance(managed_id, str) and managed_id and row.get("live") is not False:
        if (managed_id.lower() == needle or session_matches) and _source_complete(
            local_sources.get("managed")
        ):
            return True

    registered_id = row.get("registered_session_id")
    if (
        isinstance(registered_id, str)
        and registered_id.lower() == needle
        and row.get("live") is True
        and _source_complete(local_sources.get("extension"))
    ):
        return True

    row_sources = row.get("sources")
    if isinstance(row_sources, list) and session_matches and row.get("live") is True:
        for host_source in ("session_host", "standalone_session_host"):
            if host_source in row_sources and _source_complete(local_sources.get(host_source)):
                return True
    return False


def resolve_uuid_observations(
    target_uuid: str,
    observations: list[tuple[str | None, bool, dict[str, Any]]],
    *,
    complete_strict: bool,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    sources: dict[str, Any] | None = None,
    allow_local_active_fallback: bool = False,
) -> dict[str, Any]:
    """Resolve one bare UUID from pre-merge per-host observations.

    Fail-closed contract:
    - Two or more distinct matches (or an ambiguous row) -> 409 ambiguous_bridge_selector
      even if other sources were incomplete.
    - Incomplete in-scope inventory -> 503 bridge_inventory_incomplete, except when the
      sole conflict-free match is bound to a fresh, current local owner on this daemon
      (in which case complete/complete_strict remain False).
    - Zero matches with complete inventory -> 404 bridge_not_found.
    - Unique exact match with complete inventory -> resolved row plus exact route host.
    """
    if not is_bare_uuid(target_uuid):
        raise BridgeSelectionError(400, "invalid_bridge_selector")

    candidates: list[tuple[str | None, bool, dict[str, Any]]] = []
    for route_host, is_local, report in observations:
        for original in report.get("bridges", []):
            if not isinstance(original, dict):
                continue
            if project is not None and original.get("project") != project:
                continue
            if machine is not None and _scope_machine(original.get("machine")) != _scope_machine(machine):
                continue
            if namespace is not None and original.get("namespace") != namespace:
                continue
            if not row_matches_uuid(original, target_uuid):
                continue
            if original.get("control_reason") in ("identity_ambiguous", "retained_head_unknown"):
                raise BridgeSelectionError(409, "ambiguous_bridge_selector")
            row = dict(original)
            if not is_local and route_host:
                row["route"] = {**(row.get("route") or {}), "host": route_host}
                row["route"].setdefault("handle", row.get("handle"))
            merged_existing = False
            for idx, (_prev_host, _prev_local, prev_row) in enumerate(candidates):
                if not _same_passive_conversation(prev_row, row):
                    continue
                prev_owned = _has_admission_owner(prev_row)
                curr_owned = _has_admission_owner(row)
                # Two distinct admission owners for the same UUID are always ambiguous.
                if prev_owned and curr_owned:
                    raise BridgeSelectionError(409, "ambiguous_bridge_selector")
                if curr_owned and not prev_owned:
                    candidates[idx] = (route_host, is_local, row)
                merged_existing = True
                break
            if not merged_existing:
                candidates.append((route_host, is_local, row))

    if len(candidates) > 1:
        raise BridgeSelectionError(409, "ambiguous_bridge_selector")
    if not complete_strict:
        local_sources = (
            sources.get("local")
            if isinstance(sources, dict) and isinstance(sources.get("local"), dict)
            else None
        )
        if allow_local_active_fallback and len(candidates) == 1:
            _chosen_host, chosen_local, chosen_row = candidates[0]
            if chosen_local and _active_local_owner_confirmed(
                chosen_row, target_uuid, local_sources,
            ):
                return {
                    "version": 1,
                    "bridge": chosen_row,
                    "resolved_host": None,
                    "local": True,
                    "complete": False,
                    "complete_strict": False,
                    "sources": sources if sources is not None else {},
                }
        raise BridgeSelectionError(503, "bridge_inventory_incomplete")
    if not candidates:
        raise BridgeSelectionError(404, "bridge_not_found")

    chosen_host, chosen_local, chosen_row = candidates[0]
    return {
        "version": 1,
        "bridge": chosen_row,
        "resolved_host": None if chosen_local else chosen_host,
        "local": chosen_local,
        "complete": True,
        "complete_strict": True,
        "sources": sources if sources is not None else {},
    }


def _standalone_local_topology(resolver: Any) -> bool:
    """True only when no federated machines or topology errors exist."""
    if resolver is None:
        return True
    machines = getattr(resolver, "machines", None)
    topology_errors = getattr(resolver, "topology_errors", ())
    return not machines and not topology_errors


async def resolve_uuid_inventory(
    request: Any,
    session_uuid: str,
    *,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Read configured local and federated inventory without launching or resuming."""
    from .bridge_declared_fleet import declared_bridge_routes, is_local_route
    from .bridge_fleet_coverage import CoverageRound
    from .bridge_fleet_inventory import FLEET_TIMEOUT, _observe_hosts
    from .bridge_inventory import inventory

    if not is_bare_uuid(session_uuid):
        raise BridgeSelectionError(400, "invalid_bridge_selector")

    resolver = getattr(request.app.state, "resolver", None)
    round_ = CoverageRound(request.app.state)

    if host is not None:
        local_route = is_local_route(resolver, host)
        if local_route:
            local_started = time.monotonic()
            local_report = await inventory(
                request, local_only=True, include_retained_managed=True,
            )
            strict = bool(local_report.get("complete_strict", local_report.get("complete")))
            if local_report.get("source_freshness_version") == 1:
                local_key = str(local_report.get("host") or host)
                round_.started[local_key] = local_started
                round_.observe_answer(local_key)
                local_fresh, local_strict_fresh = round_.refresh_host(local_key, local_report)
                strict = bool(strict and local_fresh and local_strict_fresh is not False)
            return resolve_uuid_observations(
                session_uuid,
                [(host, True, local_report)],
                complete_strict=strict,
                project=project,
                machine=machine,
                namespace=namespace,
                sources={"local": local_report.get("sources", {})},
                allow_local_active_fallback=True,
            )
        observed = await _observe_hosts(
            request, [host], coverage=round_, include_retained_managed=True,
        )
        evidence = observed.get(host, {})
        strict = False
        retained_ok = (
            evidence.get("retained_complete") is True
            or (
                type(evidence.get("identity_version")) is int
                and evidence["identity_version"] >= 3
            )
        )
        if (
            evidence.get("availability") == "available"
            and evidence.get("complete") is True
            and evidence.get("identity_complete") is True
            and retained_ok
            and evidence.get("complete_strict") is not False
        ):
            fresh, strict_fresh = round_.refresh_host(host, evidence)
            strict = bool(fresh and strict_fresh is not False)
        host_observations: list[tuple[str | None, bool, dict[str, Any]]] = (
            [(host, False, evidence)] if evidence.get("availability") == "available" else []
        )
        return resolve_uuid_observations(
            session_uuid,
            host_observations,
            complete_strict=strict,
            project=project,
            machine=machine,
            namespace=namespace,
            sources={"hosts": {host: {k: v for k, v in evidence.items() if k != "bridges"}}},
        )

    if _standalone_local_topology(resolver):
        from .bridge_observations import local_machine

        local_started = time.monotonic()
        local_report = await inventory(
            request,
            local_only=local_machine(resolver) is not None,
            include_retained_managed=True,
        )
        strict = bool(local_report.get("complete_strict", local_report.get("complete")))
        if local_report.get("source_freshness_version") == 1:
            local_key = str(local_report.get("host") or "__local__")
            round_.started[local_key] = local_started
            round_.observe_answer(local_key)
            local_fresh, local_strict_fresh = round_.refresh_host(local_key, local_report)
            strict = bool(strict and local_fresh and local_strict_fresh is not False)
        return resolve_uuid_observations(
            session_uuid,
            [(local_report.get("host"), True, local_report)],
            complete_strict=strict,
            project=project,
            machine=machine,
            namespace=namespace,
            sources={"local": local_report.get("sources", {})},
            allow_local_active_fallback=True,
        )

    routes, unavailable = declared_bridge_routes(request.app.state, [])
    remote_routes = [route for route in routes if not is_local_route(resolver, route)]

    local_started = time.monotonic()
    local_task = asyncio.create_task(
        inventory(request, local_only=True, include_retained_managed=True)
    )
    remote_task = (
        asyncio.create_task(
            _observe_hosts(
                request,
                remote_routes,
                deadline=FLEET_TIMEOUT,
                coverage=round_,
                include_retained_managed=True,
            )
        )
        if remote_routes
        else None
    )
    local_report = await local_task
    remote_observed = await remote_task if remote_task is not None else {}

    local_strict = bool(local_report.get("complete_strict", local_report.get("complete")))
    if local_report.get("source_freshness_version") == 1:
        local_key = str(local_report.get("host") or "__local__")
        round_.started[local_key] = local_started
        round_.observe_answer(local_key)
        local_fresh, local_strict_fresh = round_.refresh_host(local_key, local_report)
        local_strict = bool(local_strict and local_fresh and local_strict_fresh is not False)
    remote_strict = not unavailable
    observations: list[tuple[str | None, bool, dict[str, Any]]] = [
        (local_report.get("host"), True, local_report),
    ]
    sources_hosts: dict[str, Any] = {
        name: value for name, value in unavailable.items()
    }
    remote_missing_retained = False
    remote_raw_evidence: dict[str, dict[str, Any]] = {}
    for remote_host in remote_routes:
        evidence = remote_observed.get(remote_host, {})
        sources_hosts[remote_host] = {
            k: v for k, v in evidence.items() if k != "bridges"
        }
        if evidence.get("availability") != "available":
            remote_strict = False
            if (
                isinstance(evidence.get("peer_mismatch"), dict)
                or evidence.get("reason") in ("unsupported_operation", "unsupported_version")
            ):
                remote_missing_retained = True
            continue
        observations.append((remote_host, False, evidence))
        retained_ok = (
            evidence.get("retained_complete") is True
            or (
                type(evidence.get("identity_version")) is int
                and evidence["identity_version"] >= 3
            )
        )
        if not retained_ok:
            remote_missing_retained = True
        host_ok = (
            evidence.get("complete") is True
            and evidence.get("identity_complete") is True
            and retained_ok
            and evidence.get("complete_strict") is not False
        )
        if host_ok:
            raw_copy = {
                **evidence,
                "sources": {
                    name: (
                        {
                            **val,
                            **(
                                {"sources": {k: dict(v) if isinstance(v, dict) else v for k, v in val["sources"].items()}}
                                if isinstance(val.get("sources"), dict)
                                else {}
                            ),
                        }
                        if isinstance(val, dict)
                        else val
                    )
                    for name, val in (evidence.get("sources") or {}).items()
                },
            }
            remote_raw_evidence[remote_host] = raw_copy
            fresh, strict_fresh = round_.refresh_host(remote_host, evidence)
            host_ok = bool(fresh and strict_fresh is not False)
        remote_strict = remote_strict and host_ok

    if (
        remote_routes
        and not (local_strict and remote_strict)
        and not remote_missing_retained
        and local_report.get("source_freshness_version") == 1
        and any(
            isinstance(row, dict) and row_matches_uuid(row, session_uuid)
            for row in local_report.get("bridges", [])
        )
        and not any(
            isinstance(row, dict)
            and row_matches_uuid(row, session_uuid)
            and _active_local_owner_confirmed(row, session_uuid, local_report.get("sources"))
            for row in local_report.get("bridges", [])
        )
    ):
        refreshed_started = time.monotonic()
        fresh_local_report = await inventory(
            request, local_only=True, include_retained_managed=True,
        )
        refreshed_strict = bool(
            fresh_local_report.get("complete_strict", fresh_local_report.get("complete"))
        )
        if fresh_local_report.get("source_freshness_version") == 1:
            local_key = str(fresh_local_report.get("host") or "__local__")
            round_.started[local_key] = refreshed_started
            round_.observe_answer(local_key)
            local_fresh, local_strict_fresh = round_.refresh_host(local_key, fresh_local_report)
            refreshed_strict = bool(
                refreshed_strict and local_fresh and local_strict_fresh is not False
            )
        local_strict = refreshed_strict
        local_report = fresh_local_report
        observations[0] = (local_report.get("host"), True, local_report)
        if remote_strict:
            for remote_host, raw_ev in remote_raw_evidence.items():
                rechecked = {**raw_ev, "sources": dict(raw_ev.get("sources") or {})}
                fresh, strict_fresh = round_.refresh_host(remote_host, rechecked)
                sources_hosts[remote_host] = {
                    k: v for k, v in rechecked.items() if k != "bridges"
                }
                remote_strict = remote_strict and bool(fresh and strict_fresh is not False)

    sources: dict[str, Any] = {
        "local": local_report.get("sources", {}),
        "hosts": sources_hosts,
    }

    return resolve_uuid_observations(
        session_uuid,
        observations,
        complete_strict=local_strict and remote_strict,
        project=project,
        machine=machine,
        namespace=namespace,
        sources=sources,
        allow_local_active_fallback=not remote_missing_retained,
    )
