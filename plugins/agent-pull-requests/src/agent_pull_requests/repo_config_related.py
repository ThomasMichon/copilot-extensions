"""Approved control-plane ``related.yaml`` PR binding discovery with TTL + mtime caching."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_RELATED_CANDIDATES = (
    Path(".copilot-extensions") / "agent-worktrees" / "related.yaml",
    Path(".agent-worktrees") / "related.yaml",
)
_RELATED_INVENTORY_TTL_S = 60.0

_RELATED_CACHE_LOCK = threading.Lock()
_RELATED_INVENTORY_CACHE: dict[
    tuple[Any, ...],
    tuple[float, tuple[tuple[str, int, int], ...], dict[str, dict[str, Any]]],
] = {}


def clear_related_inventory_cache() -> None:
    """Clear the cached control-plane ``related.yaml`` inventory."""
    with _RELATED_CACHE_LOCK:
        _RELATED_INVENTORY_CACHE.clear()


def _stat_path(path: Path) -> tuple[str, int, int]:
    key = str(path)
    try:
        st = path.stat()
        return (key, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (key, -1, -1)


def _snapshot_paths(paths: list[Path]) -> tuple[tuple[str, int, int], ...]:
    seen: set[str] = set()
    entries: list[tuple[str, int, int]] = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        entries.append(_stat_path(path))
    return tuple(entries)


def _fingerprint_matches(expected: tuple[tuple[str, int, int], ...]) -> bool:
    for path_str, exp_mtime, exp_size in expected:
        _, cur_mtime, cur_size = _stat_path(Path(path_str))
        if cur_mtime != exp_mtime or cur_size != exp_size:
            return False
    return True


def _load_related_pr_from_root(
    root: Path,
    *,
    load_yaml: Callable[[Path], dict[str, Any]],
    watched: list[Path] | None = None,
) -> dict[str, dict[str, Any]]:
    for rel in _RELATED_CANDIDATES:
        candidate = root / rel
        if watched is not None:
            watched.append(candidate)
        if not candidate.is_file():
            continue
        data = load_yaml(candidate)
        related = data.get("related")
        if not isinstance(related, dict):
            continue
        out: dict[str, dict[str, Any]] = {}
        for name, entry in related.items():
            if isinstance(name, str) and isinstance(entry, dict) and isinstance(entry.get("pr"), dict):
                # Committed related.yaml carries endpoint/policy metadata, never arbitrary shell token commands.
                sanitized = {
                    k: v for k, v in entry["pr"].items()
                    if k not in {"token_command", "token_env"}
                }
                # Preserve explicitly declared empty `pr: {}` blocks so higher overlays clear inherited defaults.
                out[name] = sanitized
        return out
    return {}


def _resolve_knowledge_root(
    raw_knowledge: object,
    *,
    registered_entries: list[tuple[str, dict[str, Any]]],
    platform: str,
    platform_anchor_from_meta: Callable[..., Path | None],
) -> Path | None:
    if not isinstance(raw_knowledge, str) or not raw_knowledge.strip():
        return None
    token = raw_knowledge.strip()
    for name, meta in registered_entries:
        if name.casefold() == token.casefold():
            anchor = platform_anchor_from_meta(meta, platform=platform)
            return anchor if anchor is not None and anchor.is_dir() else None
    direct = Path(token).expanduser()
    if direct.is_absolute() and direct.is_dir():
        return direct
    return None


def _git_common_dir(checkout: Path) -> Path | None:
    dot_git = checkout / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if text.startswith("gitdir:"):
            raw_dir = Path(text.split(":", 1)[1].strip())
            resolved = raw_dir if raw_dir.is_absolute() else (checkout / raw_dir).resolve()
            commondir = resolved / "commondir"
            if commondir.is_file():
                try:
                    common = Path(commondir.read_text(encoding="utf-8").strip())
                    return (common if common.is_absolute() else (resolved / common)).resolve()
                except (OSError, UnicodeError):
                    return resolved
            return resolved
    return None


def _record_project_config_paths(proj_dir: Path | None, watched: list[Path]) -> None:
    if proj_dir is None:
        return
    watched.append(proj_dir / "config.yaml")
    dropin_dir = proj_dir / "config.d"
    watched.append(dropin_dir)
    if dropin_dir.is_dir():
        try:
            for item in sorted(dropin_dir.iterdir()):
                if item.is_file() and item.suffix.lower() in {".yaml", ".yml"}:
                    watched.append(item)
        except OSError:
            pass


def _load_one_control_plane_related_pr(
    cp_project: str,
    root: Path,
    *,
    registered_entries: list[tuple[str, dict[str, Any]]],
    home: Path,
    worktrees_home: Path,
    mode: str,
    platform: str,
    watched: list[Path],
) -> dict[str, dict[str, Any]]:
    from . import repo_config as rc

    merged = _load_related_pr_from_root(root, load_yaml=rc._load_yaml, watched=watched)
    proj_dir = rc._project_config_dir(cp_project, home=home, worktrees_home=worktrees_home, mode=mode)
    _record_project_config_paths(proj_dir, watched)
    proj_cfg = rc._load_project_config(proj_dir) if proj_dir is not None else {}
    knowledge_root = _resolve_knowledge_root(
        proj_cfg.get("knowledge_repo") or proj_cfg.get("state_root"),
        registered_entries=registered_entries,
        platform=platform,
        platform_anchor_from_meta=rc._platform_anchor_from_meta,
    )
    if knowledge_root is not None:
        overlay = _load_related_pr_from_root(knowledge_root, load_yaml=rc._load_yaml, watched=watched)
        for name, pr_block in overlay.items():
            # Explicit pr blocks (including pr: {}) replace inherited lower related pr blocks wholesale.
            for existing_key in [k for k in merged if k.casefold() == name.casefold()]:
                del merged[existing_key]
            if pr_block:
                merged[name] = pr_block
    return {name: block for name, block in merged.items() if block}


def load_control_plane_related_pr(
    checkout: Path | None,
    *,
    checkout_slug: str | None,
    checkout_proto: str | None,
    checkout_api: str,
    home: Path,
    worktrees_home: Path,
    mode: str,
    gitea_hosts: frozenset[str],
    platform: str,
    cache_ttl_s: float = _RELATED_INVENTORY_TTL_S,
) -> dict[str, dict[str, Any]]:
    """Read checkout-free ``related.<name>.pr`` bindings only from approved registered control planes."""
    from . import repo_config as rc
    from .repo_config_matching import _github_default_api, _resolve_entry_identity, api_bases_match

    norm_checkout_api = rc._validate_api_base(checkout_api) if checkout_api else ""
    checkout_resolved = checkout.resolve() if checkout is not None and checkout.is_dir() else None
    cache_key = (
        str(checkout_resolved) if checkout_resolved is not None else "",
        (checkout_slug or "").casefold(),
        checkout_proto or "",
        norm_checkout_api,
        str(home),
        str(worktrees_home),
        mode,
        platform,
        tuple(sorted(gitea_hosts)),
    )
    now = time.monotonic()
    with _RELATED_CACHE_LOCK:
        cached = _RELATED_INVENTORY_CACHE.get(cache_key)
    if cached is not None and cached[0] > now and _fingerprint_matches(cached[1]):
        return {k: dict(v) for k, v in cached[2].items()}

    watched: list[Path] = [
        worktrees_home / "repos.yaml",
        worktrees_home / "projects.yaml",
    ]
    registered_entries = rc._iter_registered_repos(worktrees_home)
    if not registered_entries:
        result: dict[str, dict[str, Any]] = {}
        with _RELATED_CACHE_LOCK:
            _RELATED_INVENTORY_CACHE[cache_key] = (
                time.monotonic() + cache_ttl_s, _snapshot_paths(watched), result,
            )
        return {}

    checkout_git_common = _git_common_dir(checkout_resolved) if checkout_resolved is not None else None
    path_matched: list[str] = []
    anchors_by_project: list[tuple[str, Path]] = []
    seen_cp: set[str] = set()
    for name, meta in registered_entries:
        if name.casefold() in seen_cp:
            continue
        seen_cp.add(name.casefold())
        proj_dir = rc._project_config_dir(name, home=home, worktrees_home=worktrees_home, mode=mode)
        _record_project_config_paths(proj_dir, watched)
        ident = _resolve_entry_identity(
            name,
            meta,
            repo=checkout_slug or "",
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map={},
        )
        if ident.anchor is not None and ident.anchor.is_dir():
            anchor_resolved = ident.anchor.resolve()
            anchors_by_project.append((name, anchor_resolved))
            if checkout_resolved is not None and checkout_slug:
                slug_ok = (
                    (ident.explicit_repo and ident.explicit_repo.casefold() == checkout_slug.casefold())
                    or (ident.remote_slug and ident.remote_slug.casefold() == checkout_slug.casefold())
                )
                if not slug_ok:
                    continue
                if checkout_proto is not None and ident.entry_proto is not None and ident.entry_proto != checkout_proto:
                    continue
                eff_checkout_api = _github_default_api(checkout_proto, norm_checkout_api)
                eff_entry_api = _github_default_api(ident.entry_proto, ident.entry_api)
                if eff_checkout_api and eff_entry_api and not api_bases_match(
                    ident.entry_proto or checkout_proto, eff_entry_api, eff_checkout_api,
                ):
                    continue
                if checkout_resolved == anchor_resolved or (
                    checkout_git_common is not None and _git_common_dir(anchor_resolved) == checkout_git_common
                ):
                    path_matched.append(name)

    if len(path_matched) == 1 and checkout_resolved is not None:
        result = _load_one_control_plane_related_pr(
            path_matched[0],
            checkout_resolved,
            registered_entries=registered_entries,
            home=home,
            worktrees_home=worktrees_home,
            mode=mode,
            platform=platform,
            watched=watched,
        )
    elif len(path_matched) > 1:
        result = {}
    else:
        # Outside any registered control-plane checkout (e.g. background daemon polling), recover
        # approved related.yaml bindings solely from registered control-plane anchors without
        # trusting CWD, keeping all definitions for any conflicting name owner-qualified.
        aggregated: dict[str, dict[str, Any]] = {}
        owners: dict[str, str] = {}
        conflicted: set[str] = set()
        for cp_name, anchor_dir in anchors_by_project:
            cp_map = _load_one_control_plane_related_pr(
                cp_name,
                anchor_dir,
                registered_entries=registered_entries,
                home=home,
                worktrees_home=worktrees_home,
                mode=mode,
                platform=platform,
                watched=watched,
            )
            for rel_name, pr_block in cp_map.items():
                rel_cf = rel_name.casefold()
                if rel_cf in conflicted:
                    aggregated[f"{cp_name}:{rel_name}"] = pr_block
                    continue
                existing_key = next((k for k in aggregated if k.casefold() == rel_cf), None)
                if existing_key is None:
                    aggregated[rel_name] = pr_block
                    owners[rel_cf] = cp_name
                elif aggregated[existing_key] != pr_block:
                    conflicted.add(rel_cf)
                    prev_owner = owners.pop(rel_cf, "")
                    prev_block = aggregated.pop(existing_key)
                    if prev_owner:
                        aggregated[f"{prev_owner}:{existing_key}"] = prev_block
                    aggregated[f"{cp_name}:{rel_name}"] = pr_block
        result = aggregated

    with _RELATED_CACHE_LOCK:
        _RELATED_INVENTORY_CACHE[cache_key] = (
            time.monotonic() + cache_ttl_s,
            _snapshot_paths(watched),
            {k: dict(v) for k, v in result.items()},
        )
    return result


def lookup_related_pr(related_pr_map: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    direct = related_pr_map.get(name)
    if direct is not None:
        return direct
    name_cf = name.casefold()
    for key, val in related_pr_map.items():
        if key.casefold() == name_cf:
            return val
    return {}
