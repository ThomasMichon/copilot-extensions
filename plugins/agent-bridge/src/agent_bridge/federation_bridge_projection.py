"""Projected fleet Bridge inventory over pushed spoke snapshots."""

from __future__ import annotations

import copy
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, model_validator

from .bridge_fleet_coverage import _REQUIRED_SNAPSHOTS, _age_source
from .bridge_fleet_inventory import _report, validate_report
from .federation_wire import (
    BRIDGE_INVENTORY_SNAPSHOTS,
    supports_bridge_inventory_snapshots,
)

if TYPE_CHECKING:
    from .federation_store_models import SpokeRecord

_VOLATILE_SOURCE_KEYS = frozenset({"age_seconds", "last_attempt_at", "last_success_at"})
_VOLATILE_REPORT_KEYS = frozenset({"freshness_sample_offset_s"})


@dataclass
class BridgeInventoryState:
    """Retained per-spoke bridge inventory observation on the Hub."""

    revision: int = 0
    report: dict[str, Any] | None = None
    sample_elapsed_s: float = 0.0
    received_mono: float | None = None
    received_at: float | None = None
    last_valid_at: float | None = None
    error_reason: str | None = None
    expired_sources: set[str] = field(default_factory=set)


class BridgeInventoryPublication(BaseModel):
    """Typed spoke-to-hub bridge inventory upload, lease renewal, or invalidation."""

    model_config = {"extra": "forbid"}

    revision: int = Field(ge=1)
    sample_elapsed_s: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    report: dict[str, Any] | None = None
    lease_renew: bool = False
    source_ages: dict[str, float] | None = None
    source_timestamps: dict[str, dict[str, str | float | int | None]] | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_mode(self) -> BridgeInventoryPublication:
        if self.report is not None and self.lease_renew:
            raise ValueError("BridgeInventoryPublication cannot set both report and lease_renew")
        if self.source_ages is not None:
            for name, age in self.source_ages.items():
                if not isinstance(name, str) or not name:
                    raise ValueError("source_ages keys must be non-empty strings")
                age_f = _safe_finite_float(age)
                if age_f is None or not (0.0 <= age_f <= sys.float_info.max):
                    raise ValueError("source_ages values must be finite non-negative numbers")
        if self.source_timestamps is not None:
            allowed_ts = {"last_attempt_at", "last_success_at"}
            for name, fields in self.source_timestamps.items():
                if not isinstance(name, str) or not name or not isinstance(fields, dict):
                    raise ValueError("source_timestamps entries must map source name to dict")
                for field_name, field_val in fields.items():
                    if field_name not in allowed_ts:
                        raise ValueError(f"unsupported source_timestamps field: {field_name}")
                    if isinstance(field_val, bool):
                        raise ValueError("source_timestamps value cannot be bool")
                    if (
                        isinstance(field_val, (int, float))
                        and _safe_finite_float(field_val) is None
                    ):
                        raise ValueError("source_timestamps numeric value must be finite")
        return self


def _safe_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except OverflowError:
        return None
    return parsed if math.isfinite(parsed) else None


def _iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _strip_volatile_source(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if key in _VOLATILE_SOURCE_KEYS:
            continue
        if key == "sources" and isinstance(item, dict):
            cleaned[key] = {k: _strip_volatile_source(v) for k, v in item.items()}
        else:
            cleaned[key] = item
    return cleaned


def normalize_semantic_report(report: dict[str, Any]) -> dict[str, Any]:
    """Return a comparison view stripping only allowlisted timing jitter fields.

    All semantic inventory fields — bridges, turn_state, active, activity_reason,
    disposition, status, live, hosting, route, source health/state/freshness/
    completeness/budget_s/in_flight/diagnostic, and completeness flags — remain
    strictly intact so any genuine change triggers an immediate full upsert.
    """
    normalized: dict[str, Any] = {}
    for key, value in report.items():
        if key in _VOLATILE_REPORT_KEYS:
            continue
        if key == "sources" and isinstance(value, dict):
            normalized[key] = {name: _strip_volatile_source(src) for name, src in value.items()}
        else:
            normalized[key] = value
    return normalized


def extract_source_ages(report: dict[str, Any]) -> dict[str, float]:
    """Extract per-source age_seconds (including worktrees child sources) for lease renewal."""
    ages: dict[str, float] = {}
    sources = report.get("sources")
    if not isinstance(sources, dict):
        return ages
    for name, src in sources.items():
        if not isinstance(src, dict):
            continue
        age_f = _safe_finite_float(src.get("age_seconds"))
        if age_f is not None and 0.0 <= age_f <= sys.float_info.max:
            ages[name] = age_f
        if name == "worktrees" and isinstance(children := src.get("sources"), dict):
            for child_name, child_src in children.items():
                if not isinstance(child_src, dict):
                    continue
                child_age_f = _safe_finite_float(child_src.get("age_seconds"))
                if child_age_f is not None and 0.0 <= child_age_f <= sys.float_info.max:
                    ages[f"worktrees.{child_name}"] = child_age_f
    return ages


def extract_source_timestamps(
    report: dict[str, Any],
) -> dict[str, dict[str, str | float | int | None]]:
    """Extract per-source last_attempt_at / last_success_at values for compact renewals."""
    ts_fields = ("last_attempt_at", "last_success_at")
    extracted: dict[str, dict[str, str | float | int | None]] = {}
    sources = report.get("sources")
    if not isinstance(sources, dict):
        return extracted

    def _capture(key: str, src: dict[str, Any]) -> None:
        fields: dict[str, str | float | int | None] = {}
        for field_name in ts_fields:
            if field_name in src:
                val = src[field_name]
                if val is None or (
                    isinstance(val, (str, int, float)) and not isinstance(val, bool)
                ):
                    fields[field_name] = val
        if fields:
            extracted[key] = fields

    for name, src in sources.items():
        if not isinstance(src, dict):
            continue
        _capture(name, src)
        if name == "worktrees" and isinstance(children := src.get("sources"), dict):
            for child_name, child_src in children.items():
                if isinstance(child_src, dict):
                    _capture(f"worktrees.{child_name}", child_src)
    return extracted


def apply_source_ages(
    report: dict[str, Any],
    source_ages: dict[str, float],
    source_timestamps: dict[str, dict[str, str | float | int | None]] | None = None,
) -> dict[str, Any]:
    """Return a copied report with updated base source ages and timestamps from a fresh sample."""
    updated = copy.deepcopy(report)
    sources = updated.get("sources")
    if not isinstance(sources, dict):
        return updated

    def _lookup(key: str) -> dict[str, Any] | None:
        if key.startswith("worktrees."):
            child_name = key.partition(".")[2]
            worktrees = sources.get("worktrees")
            if isinstance(worktrees, dict) and isinstance(
                children := worktrees.get("sources"), dict
            ):
                child_src = children.get(child_name)
                return child_src if isinstance(child_src, dict) else None
            return None
        src = sources.get(key)
        return src if isinstance(src, dict) else None

    for key, age in source_ages.items():
        target = _lookup(key)
        if target is not None:
            target["age_seconds"] = float(age)
    if source_timestamps:
        for key, fields in source_timestamps.items():
            target = _lookup(key)
            if target is not None:
                for field_name, field_val in fields.items():
                    if field_name in ("last_attempt_at", "last_success_at"):
                        target[field_name] = field_val
    return updated


def _age_pushed_source(src: Any, elapsed_s: float) -> bool:
    """Compare freshness using unclamped ages and saturate only serialized sums."""
    if not isinstance(src, dict):
        return False
    raw_age = _safe_finite_float(src.get("age_seconds"))
    budget = _safe_finite_float(src.get("budget_s"))
    if (
        raw_age is None
        or budget is None
        or not (0.0 <= raw_age <= sys.float_info.max)
        or not (0.0 < budget <= sys.float_info.max)
    ):
        return False
    safe_elapsed = (
        max(0.0, float(elapsed_s)) if math.isfinite(elapsed_s) else sys.float_info.max
    )
    if not math.isfinite(raw_age + safe_elapsed):
        # Overflow-free exact comparison when raw_age + safe_elapsed overflows float64.
        exceeded = (
            raw_age >= budget
            or safe_elapsed >= budget
            or raw_age >= budget - safe_elapsed
        )
        src["age_seconds"] = sys.float_info.max
        if exceeded:
            src["state"] = (
                "refreshing_exceeded" if src.get("in_flight") is True else "exceeded"
            )
            if "freshness" in src:
                src["freshness"] = "stale"
        return src.get("state") == "within_budget" and src.get("health") == "healthy"
    return _age_source(src, safe_elapsed)


def _age_pushed_sources(evidence: dict[str, Any], elapsed_s: float) -> tuple[bool, bool | None]:
    """Age pushed source evidence by spoke sample + hub residence elapsed seconds."""
    sources = evidence.get("sources")
    if (
        type(evidence.get("source_freshness_version")) is not int
        or evidence["source_freshness_version"] != 1
        or not isinstance(sources, dict)
    ):
        evidence["freshness_coverage"] = "unconfirmed"
        return False, None
    aged_sources: dict[str, Any] = {
        name: dict(value) if isinstance(value, dict) else value
        for name, value in sources.items()
    }
    evidence["sources"] = aged_sources
    checks = [
        _age_pushed_source(aged_sources.get(name), elapsed_s) for name in _REQUIRED_SNAPSHOTS
    ]
    advisory_current = True
    worktrees = aged_sources.get("worktrees")
    if isinstance(worktrees, dict) and isinstance(children := worktrees.get("sources"), dict):
        checks.append(
            worktrees.get("completeness") == "complete"
            and worktrees.get("freshness") == "fresh"
        )
        aged_children: dict[str, Any] = {
            name: dict(value) if isinstance(value, dict) else value
            for name, value in children.items()
        }
        worktrees["sources"] = aged_children
        for child in aged_children.values():
            fresh = _age_pushed_source(child, elapsed_s)
            if not isinstance(child, dict) or child.get("authoritative") is not False:
                checks.append(fresh)
                if not fresh:
                    worktrees["freshness"] = "stale"
                    if (
                        worktrees.get("completeness") == "complete"
                        and not worktrees.get("diagnostic")
                    ):
                        worktrees["diagnostic"] = "local_cache_stale"
                        worktrees["legacy_diagnostic"] = "local_cache_incomplete"
            elif not fresh and child.get("legacy_counted") is not False:
                advisory_current = False
    else:
        checks.append(False)
    complete = all(checks)
    evidence["freshness_coverage"] = "within_budget" if complete else "incomplete"
    return complete, complete and advisory_current


def validate_bridge_inventory_report(report: Any) -> dict[str, Any]:
    """Validate a pushed bridge inventory report including fields consumed by fleet merge."""
    validated = validate_report(report)
    for row in validated["bridges"]:
        for list_field in ("sources", "observed_session_ids", "identity_aliases"):
            if list_field in row:
                val = row[list_field]
                if not (isinstance(val, list) and all(isinstance(item, str) for item in val)):
                    raise ValueError(f"invalid_{list_field}_field")
        disp = row.get("disposition")
        if disp is not None and not isinstance(disp, dict):
            raise ValueError("invalid_disposition_field")
    try:
        json.dumps(validated, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("non_finite_or_unserializable_bridge_inventory") from exc
    return validated


def _normalize_spoke_observation(
    spoke: SpokeRecord,
    *,
    now_mono: float,
) -> tuple[dict[str, Any], float]:
    """Normalize and monotonically age one connected spoke's retained bridge inventory."""
    state = spoke.bridge_inventory
    if state.report is None or state.received_mono is None:
        raise ValueError("spoke has no retained bridge inventory observation")
    residence_s = max(0.0, now_mono - state.received_mono)
    elapsed_s = max(0.0, state.sample_elapsed_s) + residence_s
    result = copy.deepcopy(state.report)
    validate_bridge_inventory_report(result)
    normalized: dict[str, Any] = {
        **result,
        "availability": "available",
        "transport": "federation_hub",
        "spoke_id": spoke.spoke_id,
        "spoke_status": spoke.status,
        "observed_at": _iso_utc(state.received_at),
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


def expired_bridge_inventory_sources(state: BridgeInventoryState, now_mono: float) -> set[str]:
    """Return source keys whose freshness budget has expired as of *now_mono*."""
    report = state.report
    if report is None or state.received_mono is None:
        return set()
    if report.get("source_freshness_version") != 1:
        return set()
    sources = report.get("sources")
    if not isinstance(sources, dict):
        return set()
    elapsed_s = max(0.0, state.sample_elapsed_s) + max(0.0, now_mono - state.received_mono)

    def _exceeded(src: object) -> bool:
        if not isinstance(src, dict):
            return False
        age_f = _safe_finite_float(src.get("age_seconds"))
        budget_f = _safe_finite_float(src.get("budget_s"))
        if age_f is not None and budget_f is not None and budget_f > 0.0:
            return age_f + elapsed_s >= budget_f
        return False

    expired: set[str] = set()
    for name in _REQUIRED_SNAPSHOTS:
        if _exceeded(sources.get(name)):
            expired.add(name)
    worktrees = sources.get("worktrees")
    if isinstance(worktrees, dict) and isinstance(children := worktrees.get("sources"), dict):
        for child_name, child in children.items():
            if _exceeded(child):
                expired.add(f"worktrees.{child_name}")
    return expired


def spoke_route_host(spoke: SpokeRecord) -> str:
    """Resolve the authoritative execution route key for a spoke."""
    if isinstance(spoke.route_host, str) and spoke.route_host.strip():
        return spoke.route_host.strip()
    return spoke.spoke_id


def project_hub_bridges_report(
    spokes: list[SpokeRecord],
    *,
    hub_id: str,
    hub_epoch: str,
    cursor: int,
    now_mono: float,
    now_wall: float,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    status: str | None = None,
    live: bool = False,
    active: bool = False,
    excluded_hosts: tuple[str, ...] | list[str] = (),
    exclude_spoke_id: str | None = None,
    expected_hosts: tuple[str, ...] | list[str] = (),
    only_hosts: tuple[str, ...] | list[str] | None = None,
    report_coverage: bool = True,
) -> dict[str, Any]:
    """Build a canonical fleet Bridge inventory report from pushed Hub spoke state."""
    scope: dict[str, Any] = {
        "project": project,
        "machine": machine,
        "namespace": namespace,
        "status": status,
        "live": live,
    }
    if active:
        scope["active"] = True

    only_set = (
        {item.strip().casefold() for item in only_hosts if item and item.strip()}
        if only_hosts
        else None
    )
    spoke_id_to_route_cf: dict[str, str] = {
        spoke.spoke_id.casefold(): spoke_route_host(spoke).casefold()
        for spoke in spokes
    }
    selected_routes_cf = (
        {spoke_id_to_route_cf.get(item, item) for item in only_set}
        if only_set is not None
        else None
    )
    excluded_set = {item.strip().casefold() for item in excluded_hosts if item and item.strip()}
    excluded_list: list[str] = []
    excluded_spoke_routes_cf: set[str] = set()

    # Group spokes by casefolded route_host to detect duplicate/ambiguous route claims.
    by_route_cf: dict[str, list[SpokeRecord]] = {}
    canonical_route: dict[str, str] = {}
    for spoke in sorted(spokes, key=lambda s: s.spoke_id):
        route_key = spoke_route_host(spoke)
        route_cf = route_key.casefold()
        if selected_routes_cf is not None and route_cf not in selected_routes_cf:
            continue
        if (
            (exclude_spoke_id is not None and spoke.spoke_id == exclude_spoke_id)
            or route_cf in excluded_set
            or spoke.spoke_id.casefold() in excluded_set
        ):
            excluded_spoke_routes_cf.add(route_cf)
            canonical_route.setdefault(route_cf, route_key)
            continue
        canonical_route.setdefault(route_cf, route_key)
        by_route_cf.setdefault(route_cf, []).append(spoke)

    # A route is reported excluded only when no unexcluded claimant remains for it.
    effective_excluded_cf = excluded_set | (excluded_spoke_routes_cf - set(by_route_cf))
    for route_cf in sorted(excluded_spoke_routes_cf - set(by_route_cf)):
        excluded_list.append(canonical_route[route_cf])

    reached: dict[str, dict[str, Any]] = {}
    reached_elapsed: dict[str, float] = {}
    unreachable: dict[str, dict[str, Any]] = {}
    ambiguous_routes: set[str] = set()
    max_spoke_age_s: float | None = None

    for route_cf, group in sorted(by_route_cf.items()):
        host_key = canonical_route[route_cf]
        connected = [s for s in group if s.status == "connected"]
        if len(connected) > 1:
            ambiguous_routes.add(host_key)
            reached[host_key] = {
                "availability": "unavailable",
                "transport": "federation_hub",
                "reason": "ambiguous_spoke_route",
                "conflicting_spokes": [s.spoke_id for s in connected],
                "complete": False,
                "bridges": [],
            }
            continue
        if len(connected) == 1:
            spoke = connected[0]
            state = spoke.bridge_inventory
            if state.report is not None and state.received_mono is not None:
                try:
                    obs, elapsed_s = _normalize_spoke_observation(spoke, now_mono=now_mono)
                except (ValueError, TypeError, KeyError):
                    reached[host_key] = {
                        "availability": "unavailable",
                        "transport": "federation_hub",
                        "spoke_id": spoke.spoke_id,
                        "spoke_status": spoke.status,
                        "reason": "invalid_bridge_inventory",
                        "last_seen": _iso_utc(state.last_valid_at or spoke.last_heartbeat_at),
                        "complete": False,
                        "bridges": [],
                    }
                else:
                    reached[host_key] = obs
                    reached_elapsed[host_key] = elapsed_s
                    max_spoke_age_s = (
                        elapsed_s if max_spoke_age_s is None else max(max_spoke_age_s, elapsed_s)
                    )
            else:
                capable = supports_bridge_inventory_snapshots(spoke.capabilities)
                entry: dict[str, Any] = {
                    "availability": "unavailable",
                    "transport": "federation_hub",
                    "spoke_id": spoke.spoke_id,
                    "spoke_status": spoke.status,
                    "reason": (
                        (state.error_reason or "bridge_inventory_pending")
                        if capable
                        else "bridge_inventory_unsupported"
                    ),
                    "last_seen": _iso_utc(state.last_valid_at or spoke.last_heartbeat_at),
                    "complete": False,
                    "bridges": [],
                }
                if not capable:
                    entry["peer_mismatch"] = {
                        "kind": "capability",
                        "missing_capabilities": [BRIDGE_INVENTORY_SNAPSHOTS],
                    }
                reached[host_key] = entry
            continue

        # No connected spoke for this route; report latest non-connected spoke truthfully.
        latest = max(group, key=lambda s: s.last_heartbeat_at)
        last_seen_ts = latest.bridge_inventory.last_valid_at or latest.last_heartbeat_at
        unreachable[host_key] = {
            "reason": f"spoke_{latest.status}",
            "last_seen": _iso_utc(last_seen_ts),
            "spoke_id": latest.spoke_id,
        }

    expected_clean = [h.strip() for h in expected_hosts if h and h.strip()]
    coverage_scope = "expected_hosts" if expected_clean else "enrolled_spokes"
    for host in expected_clean:
        host_cf = host.casefold()
        resolved_cf = spoke_id_to_route_cf.get(host_cf, host_cf)
        if host_cf in effective_excluded_cf or resolved_cf in effective_excluded_cf:
            if host not in excluded_list and canonical_route.get(resolved_cf) not in excluded_list:
                excluded_list.append(canonical_route.get(resolved_cf, host))
            continue
        if resolved_cf not in by_route_cf:
            unreachable.setdefault(
                host,
                {
                    "reason": "spoke_not_enrolled",
                    "last_seen": None,
                },
            )

    suitable = {
        host: (
            {**result, "complete": result.get("complete_authoritative") is True}
            if result.get("availability") == "available"
            and result.get("source_freshness_version") == 1
            else result
        )
        for host, result in reached.items()
    }
    strict_base = (
        bool(reached)
        and not unreachable
        and not excluded_list
        and not ambiguous_routes
        and all(
            result.get("availability") == "available"
            and result.get("complete") is True
            and result.get("identity_complete") is True
            and result.get("complete_strict") is not False
            for result in reached.values()
        )
    )
    report = _report(suitable, strict_complete=strict_base, scope_by_host=True, **scope)
    strict = bool(report.pop("complete_strict"))

    current_hosts = 0
    for host, evidence in report["sources"]["hosts"].items():
        if evidence.get("availability") != "available":
            evidence["complete"] = False
            strict = False
            continue
        elapsed_s = reached_elapsed.get(host, 0.0)
        fresh, strict_fresh = _age_pushed_sources(evidence, elapsed_s)
        strict = strict and strict_fresh is not False
        evidence["complete"] = (
            fresh
            and evidence.get("complete") is True
            and evidence.get("identity_complete") is True
            and (not scope.get("active") or evidence.get("activity_complete") is True)
        )
        current_hosts += int(evidence["complete"])

    strict_final = strict and bool(reached) and current_hosts == len(reached)
    if not report_coverage:
        for host_key, info in unreachable.items():
            report["sources"]["hosts"][host_key] = {
                "availability": "unavailable",
                "transport": "federation_hub",
                "reason": info.get("reason") or "inventory_unavailable",
                **({"spoke_id": info["spoke_id"]} if info.get("spoke_id") else {}),
                **({"last_seen": info["last_seen"]} if info.get("last_seen") is not None else {}),
                "complete": False,
            }
        report["activity_complete"] = (
            bool(reached) and not unreachable and report["activity_complete"]
        )
        report["complete"] = strict_final
        report["federation_feed"] = {
            "version": 1,
            "mode": "hub",
            "hub_id": hub_id,
            "hub_epoch": hub_epoch,
            "cursor": cursor,
            "coverage_scope": coverage_scope,
            "published_at": _iso_utc(now_wall),
            "max_spoke_age_s": max_spoke_age_s,
        }
        return report

    report["activity_complete"] = bool(reached) and report["activity_complete"]
    report["complete_strict"] = strict_final
    report["complete"] = bool(reached) and report["complete"] and current_hosts == len(reached)
    report["unreachable_hosts"] = unreachable
    if excluded_list:
        report["excluded_hosts"] = sorted(set(excluded_list))
    report["fleet_summary"] = {
        "version": 1,
        "reachable_count": len(reached),
        "complete_count": current_hosts,
        "unreachable_count": len(unreachable),
        "excluded_count": len(set(excluded_list)),
        "discovery_complete": not ambiguous_routes,
    }
    report["federation_feed"] = {
        "version": 1,
        "mode": "hub",
        "hub_id": hub_id,
        "hub_epoch": hub_epoch,
        "cursor": cursor,
        "coverage_scope": coverage_scope,
        "published_at": _iso_utc(now_wall),
        "max_spoke_age_s": max_spoke_age_s,
    }
    return report


__all__ = [
    "BridgeInventoryPublication",
    "BridgeInventoryState",
    "apply_source_ages",
    "expired_bridge_inventory_sources",
    "extract_source_ages",
    "extract_source_timestamps",
    "normalize_semantic_report",
    "project_hub_bridges_report",
    "spoke_route_host",
    "validate_bridge_inventory_report",
]
