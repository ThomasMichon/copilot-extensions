"""Filesystem-only repository membership for exact record metadata reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from . import config as cfg, repos


class RepositoryUnconfigured(ValueError):
    """No anchor exists for a standalone metadata reader."""


def _mapping(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    value = yaml.safe_load(text)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Expected a configuration mapping: {path}")
    return value


def metadata_project(
    explicit: str | None, *, cwd: Path | None = None, absolute_only: bool = False,
    require_unique: bool = False,
) -> str | None:
    """Resolve the metadata project from an explicit name or Git marker files."""
    if explicit:
        return explicit
    from .invocation_project import _safe_cwd
    from .configuration_identity import registered_project_for_anchor as _reverse_lookup_project

    def lookup(anchor: Path) -> str | None:
        if require_unique:
            from .project_anchor_lookup import unique_project_for_anchors

            return unique_project_for_anchors(anchor, absolute_only=absolute_only)
        if absolute_only:
            return _reverse_lookup_project(anchor, absolute_only=True)
        return _reverse_lookup_project(anchor)

    cwd = cwd if cwd is not None else _safe_cwd()
    if cwd is None:
        return None
    for root in (cwd, *cwd.parents):
        if (root / "HEAD").is_file() and (root / "objects").is_dir():
            registered = lookup(root)
            if registered:
                return registered
        marker = root / ".git"
        if marker.is_dir():
            return lookup(root)
        if marker.is_file():
            text = marker.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir: "):
                raise ValueError("Invalid Git worktree marker")
            git_dir = (root / text.removeprefix("gitdir: ")).resolve()
            common_file = git_dir / "commondir"
            try:
                common_text = common_file.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                return lookup(root)
            if not common_text:
                raise ValueError("Empty Git common-directory marker")
            common = (git_dir / common_text).resolve()
            if require_unique:
                from .project_anchor_lookup import unique_project_for_anchors

                return unique_project_for_anchors(common, common.parent, absolute_only=absolute_only)
            return lookup(common) or lookup(common.parent)
    return None


def configured_repository_paths(
    project: str, *, require_project_absolute: bool = False,
) -> dict[str, Path]:
    """Read declared anchors without loading repository policy or Git."""
    from .config_dropins import read_operator_config_fragments

    root = cfg.project_dir(project)
    machine = cfg._deep_merge(
        read_operator_config_fragments(root / "config.d"),
        _mapping(root / "config.yaml"),
    )
    global_defaults = _mapping(cfg.global_config_path())
    platform = machine.get("platform") or global_defaults.get("platform") or cfg.detect_platform()
    if not isinstance(platform, str):
        raise ValueError("Configured platform must be a string")
    declared = machine.get("repos")
    if declared is None:
        declared = {}
    if not isinstance(declared, dict):
        raise ValueError("Project repositories must be a mapping")
    registry = repos.read_registry(strict=True)
    names = {project, *declared}
    configured = {}
    for name in names:
        entry = declared.get(name, {})
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ValueError("Project repository entries must be named mappings")
        anchor = entry.get("anchor")
        if anchor is not None and (not isinstance(anchor, str) or not anchor):
            raise ValueError(f"Invalid repository anchor for {name!r}")
        registered = registry.repos.get(name)
        path = anchor or (registered.local_path(platform) if registered is not None else None)
        if path:
            declared_path = Path(path)
            if require_project_absolute and name == project:
                declared_path = declared_path.expanduser()
                if not declared_path.is_absolute():
                    raise ValueError(f"Repository anchor must be absolute for hosting inspection: {name!r}")
            configured[name] = declared_path.resolve()
    if project not in configured:
        raise RepositoryUnconfigured(f"No repository configured for active project {project!r}")
    return configured


def configured_repositories(project: str) -> frozenset[str]:
    """Read declared membership without loading repository policy or Git."""
    return frozenset(configured_repository_paths(project))


def configured_registry_anchor(project: str, anchor: Path) -> Path:
    """Prefer the selected checkout, then an explicitly bound knowledge registry."""
    if any((anchor / name).is_file() for name in (".agent-worktrees/machines.yaml", "machines.yaml")):
        return anchor
    from .config_dropins import read_operator_config_fragments
    from .config_sources import knowledge_binding_value

    root = cfg.project_dir(project)
    machine = cfg._deep_merge(
        read_operator_config_fragments(root / "config.d"), _mapping(root / "config.yaml"),
    )
    binding = knowledge_binding_value(machine, _mapping(cfg.global_config_path()))
    if not binding:
        return anchor
    if not cfg._PROJECT_NAME_RE.fullmatch(binding):
        raise ValueError("Knowledge registry binding must name a registered repository")
    entry = repos.read_registry(strict=True).repos.get(binding)
    path = entry.local_path(cfg.detect_platform()) if entry is not None else None
    if not path:
        raise ValueError("Knowledge registry binding has no local checkout")
    return Path(path).expanduser().resolve()
