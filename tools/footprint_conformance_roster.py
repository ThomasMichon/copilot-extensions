"""Roster and selection for ``footprint_conformance``: which applications exist, which a
change touches, and which composed applications a run needs.

Lanes, policy and the isolation design: ``tools/footprint_conformance.md``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
from pathlib import Path
import shutil
from typing import Any

import application_roster
from application_roster import (
    SOURCE_SCHEMA as SOURCE_SCHEMA,
    Source as Source,
    _table,
    application_closure as application_closure,
    component_name as component_name,
)

REPO = Path(__file__).resolve().parents[1]
RUNNERS = {"windows": "windows-latest", "linux": "ubuntu-latest"}
# Warm shards per runner family (docs/patterns/github-actions-workflows.md, job consolidation).
SHARDS = {"windows": 4, "linux": 2}
FALLBACK_APP = "worktree-manager"
SHARED_PREFIXES = ("libs/", "tools/", "install/", "bundle/", "schemas/", ".github/")


def discover(repo: Path = REPO) -> dict[str, Source]:
    return application_roster.discover(repo)


def select_footprint(footprint: Path, apps: Sequence[str], destination: Path) -> tuple[Path, list[str]]:
    """Project a prepared footprint onto the selected applications and their IPC dependencies.

    Composition includes first-party dependencies only so they resolve to first-party
    projects. They are not under test, and some applications share one install root by
    design, which the Manager refuses to plan together. The projection copies the
    producer's prepared applications unchanged; it never builds or rewrites them.
    """
    record = json.loads((footprint / "footprint.json").read_text(encoding="utf-8"))
    rows = [row for row in _table(record).get("apps") or [] if isinstance(row, dict)]
    by_name = {row["name"]: row for row in rows if isinstance(row.get("name"), str)}
    missing = [app for app in apps if app not in by_name]
    if missing:
        raise ValueError(f"footprint {footprint} has no application(s) {missing}")
    keep: set[str] = set()
    pending = list(apps)
    while pending:
        name = pending.pop()
        if name in keep or name not in by_name:
            continue  # the Manager's plan rejects an undeclared dependency itself
        keep.add(name)
        pending.extend(dep for dep in by_name[name].get("dependencies") or [] if isinstance(dep, str))
    selected = [row for row in rows if row.get("name") in keep]
    names = [row["name"] for row in selected]
    if keep == set(by_name):
        return footprint, names
    destination.mkdir(parents=True)
    (destination / "apps").mkdir()
    for name in names:
        shutil.copytree(footprint / "apps" / name, destination / "apps" / name, symlinks=True)
    (destination / "footprint.json").write_text(
        json.dumps({**record, "apps": selected}, sort_keys=True, indent=2) + "\n", encoding="utf-8",
    )
    return destination, names


def changed_apps(paths: Iterable[str], sources: Mapping[str, Source]) -> list[str]:
    """Applications whose sources changed; shared tooling alone falls back to the Manager."""
    prefixes = sorted(
        ((source.directory + "/", source.app) for source in sources.values()),
        key=lambda item: -len(item[0]),
    )
    apps: set[str] = set()
    shared = False
    for raw in paths:
        path = raw.strip().replace("\\", "/").removeprefix("./")
        if not path or path.endswith(".md") or "/tests/" in f"/{path}":
            continue
        if path.startswith("apps/"):
            name = path.split("/")[1]
            if name in sources:
                apps.add(name)
            continue
        owner = next((app for prefix, app in prefixes if path.startswith(prefix)), None)
        if owner is not None:
            apps.add(owner)
        elif "/" not in path or path.startswith(SHARED_PREFIXES):
            shared = True
    if shared and not apps:
        apps.add(FALLBACK_APP)
    return sorted(apps)


def shards(apps: Sequence[str], count: int) -> list[str]:
    """Deal ``apps`` round-robin into at most ``count`` warm runner shards (space-separated)."""
    return [" ".join(apps[index::count]) for index in range(min(count, len(apps)))]


def matrix(apps: Sequence[str], systems: Sequence[str], limit: int = 0) -> dict[str, Any]:
    """Select apps per runner and group them into a few warm shards per runner family.

    Each shard is one job that runs every app in its own process, profile and work root.
    """
    ordered = sorted(dict.fromkeys(apps))
    chosen = ordered[:limit] if limit > 0 else ordered
    selected = [system for system in RUNNERS if system in systems and chosen]
    return {
        "apps": chosen,
        "systems": selected,
        "shards": {system: shards(chosen, SHARDS[system]) for system in selected},
        "truncated": ordered[len(chosen):],
    }
