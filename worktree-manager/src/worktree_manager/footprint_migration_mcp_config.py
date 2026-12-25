"""Statelessness and path-containment validation for ``agent-mcp`` bridge configs."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

CONFIG_EXTS = (".yaml", ".yml", ".json")


def expand_path(raw: str, home: Path) -> Path:
    if raw == "~":
        return home
    if raw.startswith(("~/", "~\\")):
        return home / raw[2:]
    return Path(raw)


def norm_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def resolve_real_path(path: Path) -> Path | None:
    """Resolve symlinks and Windows junctions safely; ``None`` on loop or OS error."""
    try:
        resolved = path.resolve(strict=False)
        real = Path(os.path.realpath(str(resolved)))
    except (OSError, RuntimeError, ValueError):
        return None
    return real


def contains(target: Path, root: Path) -> bool:
    norm_target = norm_path(target)
    norm_root = norm_path(root).rstrip("\\/")
    return norm_target == norm_root or norm_target.startswith(norm_root + os.sep)


def path_outside_migrated_roots(path: Path, roots: Sequence[Path]) -> bool:
    """True only when neither ``path`` nor its symlink/junction target is under any root."""
    real_target = resolve_real_path(path)
    if real_target is None:
        return False
    for root in roots:
        if contains(path, root) or contains(real_target, root):
            return False
        real_root = resolve_real_path(root)
        if real_root is None:
            return False
        if contains(path, real_root) or contains(real_target, real_root):
            return False
    return True


def overlay_id(data: Mapping[str, Any], path: Path) -> str:
    explicit = data.get("id")
    if explicit:
        return str(explicit)
    stem = path.stem
    return stem[: -len(".mcp")] if stem.endswith(".mcp") else stem


def select_repository_bridge(path: Path) -> Path:
    """Match ``agent_mcp.repository_bridges.select_repository_bridge`` canonical precedence."""
    if path.suffix.casefold() not in CONFIG_EXTS or path.parent.name != "agents":
        return path
    if path.parent.parent.name == ".github":
        canonical = (
            path.parent.parent.parent / ".copilot-extensions" / "agent-mcp" / "agents" / path.name
        )
        if os.path.lexists(canonical):
            return canonical
    return path


def decorators_are_stateless(
    raw: Any,
    home: Path,
    migrated_roots: Sequence[Path],
    link_deps: list[tuple[Path, str]],
) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, list):
        return False
    for entry in raw:
        if not isinstance(entry, dict):
            return False
        if str(entry.get("type", "")).strip().lower() != "storage":
            continue
        backend = str(entry.get("backend", "file")).strip().lower()
        if backend == "http":
            continue
        raw_dir = entry.get("dir")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            return False
        expanded = expand_path(raw_dir.strip(), home)
        real = resolve_real_path(expanded)
        if real is None or not expanded.is_absolute() or not path_outside_migrated_roots(
            expanded, migrated_roots,
        ):
            return False
        link_deps.append((expanded, norm_path(real)))
    return True


def default_cache_dirs_are_stateless(
    mcp_homes: Sequence[Path], migrated_roots: Sequence[Path], link_deps: list[tuple[Path, str]],
) -> bool:
    """Validate default ``token-cache`` and ``catalog-cache`` dirs against link redirection."""
    for mcp_home in mcp_homes:
        for cache_name in ("token-cache", "catalog-cache"):
            cache_dir = mcp_home / cache_name
            real = resolve_real_path(cache_dir)
            if real is None:
                return False
            link_deps.append((cache_dir, norm_path(real)))
            if path_outside_migrated_roots(cache_dir, migrated_roots):
                continue
            if cache_name not in {part.casefold() for part in real.parts}:
                return False
    return True


def catalog_cache_path_is_stateless(
    server: Any, source_path: Path, profile_home: Path,
    migrated_roots: Sequence[Path], link_deps: list[tuple[Path, str]],
) -> bool:
    if not isinstance(server, dict):
        return True
    cache = server.get("catalog_cache")
    if cache is None or isinstance(cache, bool):
        return True
    if not isinstance(cache, dict):
        return False
    raw_path = cache.get("path")
    if raw_path is None or raw_path == "":
        return True
    if not isinstance(raw_path, str):
        return False
    expanded = expand_path(raw_path.strip(), profile_home)
    if not expanded.is_absolute():
        expanded = source_path.parent / expanded
    real = resolve_real_path(expanded)
    if real is None:
        return False
    link_deps.append((expanded, norm_path(real)))
    if path_outside_migrated_roots(expanded, migrated_roots):
        return True
    return (
        "catalog-cache" in {part.casefold() for part in Path(os.path.abspath(str(expanded))).parts}
        and "catalog-cache" in {part.casefold() for part in real.parts}
    )


def mapping_is_stateless(
    data: Mapping[str, Any],
    source_path: Path,
    profile_home: Path,
    migrated_roots: Sequence[Path],
    link_deps: list[tuple[Path, str]],
) -> bool:
    if not decorators_are_stateless(data.get("decorators"), profile_home, migrated_roots, link_deps):
        return False
    if not catalog_cache_path_is_stateless(
        data.get("server"), source_path, profile_home, migrated_roots, link_deps,
    ):
        return False
    routing = data.get("routing")
    if isinstance(routing, dict) and isinstance(routing.get("targets"), dict):
        for target_cfg in routing["targets"].values():
            if not isinstance(target_cfg, dict):
                return False
            if not decorators_are_stateless(
                target_cfg.get("decorators"), profile_home, migrated_roots, link_deps,
            ):
                return False
            if not catalog_cache_path_is_stateless(
                target_cfg.get("server"), source_path, profile_home, migrated_roots, link_deps,
            ):
                return False
    return True
