"""Resolve checkout anchors against the configured project and repository owners."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from yaml import YAMLError


def attribution_project(cwd: Path) -> str | None:
    """A missing producer must not block publication with optional attribution."""
    from .record_config import metadata_project

    try:
        return metadata_project(None, cwd=cwd, require_unique=True)
    except (OSError, TypeError, ValueError, RuntimeError, YAMLError):
        return None


def unique_project_for_anchors(*anchors: Path, absolute_only: bool = False) -> str | None:
    """Return no match only for absence, never ambiguity or conflicting ownership."""
    from . import config as cfg, git_ops, registry_paths, repos
    from .projects_registry import read_projects_registry

    normalize = git_ops._normalize_wt_path
    targets = {normalize(str(anchor)) for anchor in anchors}
    projects: dict[str, Any] = read_projects_registry(
        registry_paths.registry_path("projects.yaml", legacy_root=cfg.install_dir()), strict=True,
    ).get("projects", {})
    matches: set[str] = set()
    for name, entry in projects.items():
        path = entry.get("anchor") if isinstance(entry, dict) else None
        if path and absolute_only and not Path(path).is_absolute():
            raise ValueError("resident project discovery requires an absolute registered anchor")
        if path and normalize(str(Path(path))) in targets:
            matches.add(name)
    selected_platform = cfg.detect_platform()
    for name, entry in repos.read_registry(strict=True).repos.items():
        path = entry.local_path(selected_platform)
        if path and absolute_only and not Path(path).is_absolute():
            raise ValueError("resident project discovery requires an absolute registered path")
        registered = normalize(str(Path(path))) if path else None
        adoption = projects.get(name)
        legacy = adoption.get("anchor") if isinstance(adoption, dict) else None
        if registered and legacy and (registered in targets or name in matches) and (
            registered != normalize(str(Path(legacy)))
        ):
            raise ValueError("Project and repository registrations disagree on the source anchor")
        if registered in targets:
            matches.add(name)
    if len(matches) > 1:
        raise ValueError("Multiple registrations own the source anchor")
    return next(iter(matches), None)
