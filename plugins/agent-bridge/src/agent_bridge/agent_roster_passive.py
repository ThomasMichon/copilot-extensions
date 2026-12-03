"""Project an existing namespace cache without discovery, refresh or admission."""

from __future__ import annotations

from collections.abc import Mapping
import time
from types import SimpleNamespace
from typing import Any

_FIELDS = (
    "name", "project", "projects", "global_scope", "machine_key", "provider",
    "supports_worktrees", "state",
)


def snapshot(
    providers: Mapping[str, object], entries: Mapping[str, Any], *,
    discovery_ok_at: float | None, discovery_ever_ok: bool,
    deadline: float, now: float,
) -> dict[str, Any]:
    rows = []
    sources = {}
    for prefix, provider in providers.items():
        entry = entries.get(prefix)
        current = entry is not None and entry.provider_ref is provider
        state = entry.state if current and entry is not None else "uninitialized"
        updated = entry.last_refreshed_monotonic if current and entry is not None else None
        age = None if updated is None else max(0.0, now - updated)
        fresh = state == "ok" and age is not None and age <= deadline
        sources[prefix] = {
            "complete": fresh, "freshness": "fresh" if fresh else (
                "unknown" if age is None else "stale"
            ),
            "state": state, "age_seconds": age,
        }
        if current and entry is not None and state != "uninitialized":
            for row in entry.rows:
                rows.append({
                    **{key: row[key] for key in _FIELDS if key in row},
                    "namespace": prefix, "observation": dict(sources[prefix]),
                })
    discovery_fresh = (
        discovery_ever_ok and discovery_ok_at is not None
        and 0 <= now - discovery_ok_at <= deadline
    )
    return {
        "rows": rows, "sources": sources, "complete": discovery_fresh and all(
            source["complete"] is True for source in sources.values()
        ),
        "discovery_fresh": discovery_fresh,
    }


def cached_snapshot(cache: Any) -> dict[str, Any]:
    """Read the roster owner's retained fields without its active read path."""
    if not all(hasattr(cache, name) for name in (
        "_entries", "_discovery_ok_at", "_discovery_ever_ok", "_freshness_deadline",
    )):
        return {
            "rows": [], "sources": {}, "complete": False,
            "discovery_fresh": False, "reason": "cache-unsupported",
        }
    note_demand = getattr(cache, "note_demand", None)
    if callable(note_demand):
        # A passive reader is still a consumer: keep the owner's refresh
        # cadence active without running a scan on this read path.
        note_demand()
    return snapshot(
        cache.resolver.namespace_resolvers, cache._entries,
        discovery_ok_at=cache._discovery_ok_at, discovery_ever_ok=cache._discovery_ever_ok,
        deadline=cache._freshness_deadline, now=time.monotonic(),
    )


def frozen_snapshot(
    providers: Mapping[str, object], payload: dict[str, Any], *, now: float,
) -> dict[str, Any]:
    """Project an owner-validated frozen roster without its active read facade."""
    entries = {
        prefix: SimpleNamespace(
            provider_ref=providers.get(prefix), state=entry["state"], rows=entry["rows"],
            last_refreshed_monotonic=entry["refreshed_at"],
        )
        for prefix, entry in payload["entries"].items()
    }
    return snapshot(
        providers, entries, discovery_ok_at=payload["discovery_at"], discovery_ever_ok=True,
        deadline=payload["freshness_seconds"], now=now,
    )
