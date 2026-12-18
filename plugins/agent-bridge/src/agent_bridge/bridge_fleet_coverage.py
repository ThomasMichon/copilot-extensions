"""Versioned fleet coverage over the inventory owner's existing observations."""

from __future__ import annotations

from collections import OrderedDict
import sys
import time
from typing import Any, cast

from .routes.worktree_refresh import utc_now

_MAX_SEEN_ROUTES = 256
_TOPOLOGY_REASONS = frozenset({
    "declared_topology_incomplete", "declared_topology_unavailable", "malformed_machine",
})
_REQUIRED_SNAPSHOTS = ("managed", "session_host", "standalone_session_host", "extension")


class CoverageRound:
    def __init__(self, state: Any) -> None:
        seen = getattr(state, "_fleet_last_seen", None)
        if not isinstance(seen, OrderedDict):
            seen = OrderedDict()
            state._fleet_last_seen = seen
        self.seen: OrderedDict[str, str] = seen
        self.started: dict[str, float] = {}
        self.answered: set[str] = set()

    def observe_answer(self, host: str) -> None:
        self.answered.add(host)
        self.seen[host] = utc_now()
        self.seen.move_to_end(host)
        if len(self.seen) > _MAX_SEEN_ROUTES:
            self.seen.popitem(last=False)

    def partition(
        self, observations: dict[str, dict[str, Any]],
    ) -> tuple[
        dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str], dict[str, Any],
    ]:
        reached, unreachable, excluded, topology = {}, {}, [], {}
        for host, result in observations.items():
            reason = result.get("reason")
            if host in self.answered or result.get("availability") == "available":
                reached[host] = result
            elif reason == "excluded":
                excluded.append(host)
            elif isinstance(reason, str) and reason in _TOPOLOGY_REASONS:
                topology[host] = result
            else:
                unreachable[host] = {
                    "reason": reason or "inventory_unavailable",
                    "last_seen": self.seen.get(host),
                }
        return reached, unreachable, sorted(excluded), topology

    def refresh_host(self, host: str, evidence: dict[str, Any]) -> tuple[bool, bool | None]:
        sources = evidence.get("sources")
        if type(evidence.get("source_freshness_version")) is not int or (
            evidence["source_freshness_version"] != 1 or not isinstance(sources, dict)
        ):
            evidence["freshness_coverage"] = "unconfirmed"
            return False, None
        now = time.monotonic()
        elapsed = max(0.0, now - self.started.get(host, now))
        offset = evidence.get("freshness_sample_offset_s")
        if type(offset) in (int, float) and 0 <= cast(float, offset) <= elapsed:
            elapsed -= cast(float, offset)
        sources = evidence["sources"] = {
            name: dict(value) if isinstance(value, dict) else value
            for name, value in sources.items()
        }
        checks = [_age_source(sources.get(name), elapsed) for name in _REQUIRED_SNAPSHOTS]
        advisory_current = True
        worktrees = sources.get("worktrees")
        if isinstance(worktrees, dict) and isinstance(children := worktrees.get("sources"), dict):
            checks.append(
                worktrees.get("completeness") == "complete"
                and worktrees.get("freshness") == "fresh"
            )
            children = worktrees["sources"] = {
                name: dict(value) if isinstance(value, dict) else value
                for name, value in children.items()
            }
            for source in children.values():
                fresh = _age_source(source, elapsed)
                if not isinstance(source, dict) or source.get("authoritative") is not False:
                    checks.append(fresh)
                    if not fresh:
                        worktrees["freshness"] = "stale"
                        if worktrees.get("completeness") == "complete" and not worktrees.get("diagnostic"):
                            worktrees["diagnostic"] = "local_cache_stale"
                            worktrees["legacy_diagnostic"] = "local_cache_incomplete"
                elif not fresh and source.get("legacy_counted") is not False:
                    advisory_current = False
        else:
            checks.append(False)
        complete = all(checks)
        evidence["freshness_coverage"] = "within_budget" if complete else "incomplete"
        return complete, complete and advisory_current


def _age_source(source: object, elapsed: float) -> bool:
    if not isinstance(source, dict):
        return False
    age, budget = source.get("age_seconds"), source.get("budget_s")
    if type(age) not in (int, float) or type(budget) not in (int, float):
        return False
    age_s, budget_s = cast(float, age), cast(float, budget)
    if not 0 <= age_s <= sys.float_info.max or not 0 < budget_s <= sys.float_info.max:
        return False
    source["age_seconds"] = age_s + elapsed
    if source["age_seconds"] >= budget_s:
        source["state"] = "refreshing_exceeded" if source.get("in_flight") is True else "exceeded"
        if "freshness" in source:
            source["freshness"] = "stale"
    return source.get("state") == "within_budget" and source.get("health") == "healthy"
