"""Resolve checkout anchors against the configured project and repository owners."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .repos import ReposRegistry


def project_for_anchor(
    anchor: Path, *, read_projects: Callable[[], dict[str, Any]],
    read_repos: Callable[[], ReposRegistry], platform: Callable[[], str],
    normalize: Callable[[str], str], absolute_only: bool = False, require_unique: bool = False,
) -> str | None:
    """Resolve registered membership without importing a command dispatcher."""
    target = normalize(str(anchor))
    try:
        projects: dict[str, Any] = read_projects().get("projects", {})
    except Exception:
        if require_unique:
            raise
        projects = {}
    matches: set[str] = set()
    for name, entry in projects.items():
        path = entry.get("anchor") if isinstance(entry, dict) else None
        if path and absolute_only and not Path(path).is_absolute():
            raise ValueError("resident project discovery requires an absolute registered anchor")
        if path and normalize(str(Path(path))) == target:
            if not require_unique:
                return name
            matches.add(name)
    try:
        registry = read_repos()
        selected_platform = platform()
        for name, entry in registry.repos.items():
            path = entry.local_path(selected_platform)
            if path and absolute_only and not Path(path).is_absolute():
                raise ValueError("resident project discovery requires an absolute registered path")
            registered = normalize(str(Path(path))) if path else None
            adoption = projects.get(name)
            legacy = adoption.get("anchor") if isinstance(adoption, dict) else None
            if require_unique and registered and legacy and (
                registered == target or name in matches
            ) and registered != normalize(str(Path(legacy))):
                return None
            if registered == target:
                if not require_unique:
                    return name
                matches.add(name)
    except Exception:
        if require_unique:
            raise
    return next(iter(matches)) if len(matches) == 1 else None
