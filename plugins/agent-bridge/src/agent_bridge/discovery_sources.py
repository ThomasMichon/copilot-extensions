"""Name the discovery sources that kept a fail-closed inventory incomplete."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

MAX_NAMED_SOURCES = 32
_TEXT_LIMIT = 128
_FIELDS = ("completeness", "availability", "freshness", "diagnostic")


def named_sources(selected: Iterable[tuple[Any, Any]]) -> dict[str, Any]:
    """Return bounded refusal evidence; it describes, never relaxes, the refusal."""
    rows = []
    for name, observation in selected:
        if not isinstance(name, str):
            continue
        value = observation if isinstance(observation, dict) else {}
        row = {"source": name[:_TEXT_LIMIT]}
        row.update(
            (field, value[field][:_TEXT_LIMIT]) for field in _FIELDS
            if isinstance(value.get(field), str)
        )
        rows.append(row)
    rows.sort(key=lambda row: row["source"])
    evidence: dict[str, Any] = {"incomplete_sources": rows[:MAX_NAMED_SOURCES]}
    if len(rows) > MAX_NAMED_SOURCES:
        evidence["incomplete_sources_omitted"] = len(rows) - MAX_NAMED_SOURCES
    return evidence


def incomplete_owner_sources(discovery: Any) -> dict[str, Any]:
    """Name each incomplete discovery owner, or the whole inventory if none explains it."""
    sources = discovery.get("sources") if isinstance(discovery, dict) else None
    selected = [
        (name, observation) for name, observation in sources.items()
        if not isinstance(observation, dict) or observation.get("completeness") != "complete"
    ] if isinstance(sources, dict) else []
    return named_sources(selected or [("worktrees", discovery)])
