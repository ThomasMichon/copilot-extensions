"""Bounded read-only evidence for disposition histories reconciliation cannot merge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import footprint_convergence as convergence
from . import footprint_migration_state as states
from . import footprint_reconciliation_records as records

_HISTORY_SUFFIX = ".history.jsonl"


def _is_worktrees_app(home: Path, entry: dict[str, Any], roots: list[Any]) -> bool:
    old = str(home / ".agent-worktrees")
    new = str(states.suite_root(home) / "apps" / "agent-worktrees")
    return (
        entry.get("app") == "agent-worktrees" and entry.get("rootKind") == "app"
        and entry.get("sourceRoot") == old and entry.get("targetRoot") == new
        and any(
            isinstance(root, dict) and root.get("kind") == "app"
            and root.get("app") == "agent-worktrees" and root.get("legacy") == old
            and root.get("new") == new for root in roots
        )
    )


def _state(pair: records.Pair) -> str:
    try:
        legacy, selected = records.read(pair.legacy), records.read(pair.selected)
    except (OSError, ValueError):
        return "unavailable"
    state = records.pair_state(pair, legacy, selected)
    if state == "legacy-unchanged" and (
        selected is None or selected.digest != pair.selected_baseline
    ):
        return "selected-only"
    return state


def inspect(
    home: Path, journal: dict[str, Any], roots: list[Any],
) -> dict[str, Any] | None:
    """Report exact journaled history pairs, without expanding the write set."""
    projects = convergence._late_projects(roots)
    findings: dict[Path, dict[str, str]] = {}
    partial = False
    for entry in journal["entries"]:
        if not isinstance(entry, dict) or entry.get("kind") != "file":
            continue
        pair = convergence._late_pair_paths(home, entry, projects)
        if pair is None:
            continue
        legacy, selected, rel = pair
        if (
            len(rel.parts) != 2 or rel.parts[0] != "worktrees"
            or not rel.name.endswith(_HISTORY_SUFFIX) or not rel.name.removesuffix(_HISTORY_SUFFIX)
        ):
            continue
        if entry.get("rootKind") != "project" and not _is_worktrees_app(home, entry, roots):
            continue
        if legacy in findings:
            findings[legacy]["state"] = "unavailable"
            continue
        if len(findings) == convergence._LATE_PAIR_LIMIT:
            partial = True
            break
        before, after = entry.get("sha256Before"), entry.get("sha256After")
        state = (
            _state(records.Pair(legacy, selected, before, after))
            if isinstance(before, str) and convergence._DIGEST.fullmatch(before)
            and isinstance(after, str) and convergence._DIGEST.fullmatch(after)
            else "unavailable"
        )
        findings[legacy] = {"legacy": str(legacy), "selected": str(selected), "state": state}
    if not findings:
        return None
    return {
        "mode": "report-only", "partial": partial,
        "findings": [findings[path] for path in sorted(findings)],
    }
