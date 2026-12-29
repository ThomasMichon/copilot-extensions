"""Automatic paired knowledge-overlay reconciliation for launch, worker, and update flows."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from . import config as cfg
from . import installer, knowledge_plugins, repos, state_root, tracking
from ._promoted_overlay_discovery import is_local_admitted_record
from .promoted_footprint_ledger import PromotedFootprintOverlayError, _normalize_key
from .promoted_footprint_overlay import (
    _SETTINGS_REL,
    _assert_untracked,
    _check_ordinary_checkout_settings,
)

_MANAGED_REPO_CLASSES = frozenset({"worktree", "knowledge"})


def _is_bare_git_repo(path: Path) -> bool:
    return (
        (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and not os.path.lexists(path / ".git")
    )


def _assert_safe_automatic_target(checkout: Path) -> None:
    """Refuse bare repos, missing dirs, symlinked settings paths, and tracked overlays."""
    if not checkout.is_dir():
        raise knowledge_plugins.KnowledgePluginError(
            f"checkout directory does not exist: {checkout}"
        )
    if _is_bare_git_repo(checkout):
        raise knowledge_plugins.KnowledgePluginError(
            f"refusing to write settings overlay into bare repository: {checkout}"
        )
    settings_path = checkout / _SETTINGS_REL
    _check_ordinary_checkout_settings(checkout, settings_path)
    _assert_untracked(checkout)


def _discover_tracked_repo_names() -> list[str]:
    names: list[str] = []
    seen: set[str] = set()

    def _add(name: str | None) -> None:
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            names.append(name)

    try:
        projects = installer.read_projects_registry(strict=False).get("projects", {})
        if isinstance(projects, dict):
            for project_name in projects:
                _add(project_name)
    except Exception:
        pass
    try:
        for entry in repos.list_repos(strict=False):
            if entry.repo_class in _MANAGED_REPO_CLASSES:
                _add(entry.name)
    except Exception:
        pass
    return names


def _resolve_harness_target(
    record: tracking.WorktreeRecord,
    config: cfg.Config,
) -> tuple[Path | None, cfg.Config | None]:
    """Return ``(harness_path, harness_config)`` if ``record`` targets an admitted local harness."""
    if record.pair_role == "knowledge":
        sibling = tracking.find_paired_record(record)
        if sibling is None or not sibling.worktree_path or not sibling.repo:
            return None, None
        try:
            harness_config = cfg.load_config(
                cfg.project_dir(sibling.repo) / "config.yaml",
                project=sibling.repo,
            )
        except (OSError, RuntimeError, ValueError):
            return None, None
        if not is_local_admitted_record(sibling, harness_config):
            return None, None
        return Path(sibling.worktree_path).resolve(), harness_config

    harness_path = Path(record.worktree_path).resolve()
    return harness_path, config


def _find_admitted_record_for_checkout(
    checkout: Path,
) -> tuple[tracking.WorktreeRecord, cfg.Config] | None:
    """Resolve the deepest locally admitted non-terminal record matching ``checkout``."""
    try:
        target_key = _normalize_key(checkout)
    except OSError:
        return None
    best: tuple[int, tracking.WorktreeRecord, cfg.Config] | None = None
    for repo_name in _discover_tracked_repo_names():
        try:
            project_config = cfg.load_config(
                cfg.project_dir(repo_name) / "config.yaml",
                project=repo_name,
            )
            records = tracking.list_records(
                cfg.tracking_dir(repo_name), copy_records=False,
            )
        except Exception:
            continue
        for record in records:
            if not is_local_admitted_record(record, project_config):
                continue
            try:
                rec_key = _normalize_key(Path(record.worktree_path))
            except OSError:
                continue
            if target_key == rec_key or target_key.startswith(rec_key + os.sep):
                rank = len(rec_key)
                if best is None or rank > best[0]:
                    best = (rank, record, project_config)
    return (best[1], best[2]) if best is not None else None


def compose_for_record_best_effort(
    record: tracking.WorktreeRecord,
    config: cfg.Config,
    *,
    lock_timeout: float = 2.0,
    log_stderr: bool = True,
) -> dict[str, Any]:
    """Re-compose or retire the paired knowledge overlay for one admitted worktree record."""
    if not record.worktree_path or not is_local_admitted_record(record, config):
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(record.worktree_path or ""),
        }
    harness_path, harness_config = _resolve_harness_target(record, config)
    if harness_path is None:
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(record.worktree_path),
        }
    # Only touch checkouts that are currently paired or carry a managed marker to retire.
    settings_path = harness_path / _SETTINGS_REL
    if not record.is_paired and not settings_path.is_file():
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(harness_path),
        }
    try:
        _assert_safe_automatic_target(harness_path)
        compose_record = record if record.pair_role != "knowledge" else tracking.find_paired_record(record)
        if compose_record is None:
            return {
                "action": "no-op",
                "paired": False,
                "changed": False,
                "checkout": str(harness_path),
            }
        return knowledge_plugins.compose_from_pair(
            cwd=compose_record.worktree_path,
            config=harness_config,
            record=compose_record,
            timeout=lock_timeout,
        )
    except (
        knowledge_plugins.KnowledgePluginError,
        PromotedFootprintOverlayError,
        OSError,
        RuntimeError,
        ValueError,
        TimeoutError,
    ) as exc:
        if log_stderr:
            print(
                f"[knowledge-overlay] skipped repair for {harness_path}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        return {
            "action": "error",
            "paired": bool(record.is_paired),
            "changed": False,
            "checkout": str(harness_path),
            "harness_path": str(harness_path),
            "error": str(exc),
        }


def refresh_for_checkout_best_effort(
    checkout: str | Path,
    *,
    lock_timeout: float = 2.0,
    log_stderr: bool = True,
) -> dict[str, Any]:
    """Re-compose a single checkout's paired knowledge overlay without ambient project state."""
    root = Path(checkout)
    if not root.is_dir() or _is_bare_git_repo(root):
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(root),
        }
    found = _find_admitted_record_for_checkout(root)
    if found is None:
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(root),
        }
    record, project_config = found
    return compose_for_record_best_effort(
        record,
        project_config,
        lock_timeout=lock_timeout,
        log_stderr=log_stderr,
    )


def refresh_paired_overlays(
    *,
    checkouts: list[Path] | None = None,
    lock_timeout: float = 2.0,
) -> dict[str, Any]:
    """Re-compose paired knowledge overlays across locally admitted harness worktrees."""
    filter_keys: set[str] | None = None
    if checkouts is not None:
        filter_keys = {_normalize_key(Path(path).resolve()) for path in checkouts}

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen_harnesses: set[str] = set()

    for repo_name in _discover_tracked_repo_names():
        try:
            project_config = cfg.load_config(
                cfg.project_dir(repo_name) / "config.yaml",
                project=repo_name,
            )
            records = tracking.list_records(
                cfg.tracking_dir(repo_name), copy_records=False,
            )
        except Exception:
            continue
        for record in records:
            if record.pair_role == "knowledge":
                continue
            if not is_local_admitted_record(record, project_config):
                continue
            harness_path = Path(record.worktree_path).resolve()
            if not harness_path.is_dir() or _is_bare_git_repo(harness_path):
                continue
            harness_key = _normalize_key(harness_path)
            if filter_keys is not None and harness_key not in filter_keys:
                continue
            if harness_key in seen_harnesses:
                continue
            settings_path = harness_path / _SETTINGS_REL
            if not record.is_paired and not settings_path.is_file():
                continue
            seen_harnesses.add(harness_key)
            try:
                _assert_safe_automatic_target(harness_path)
                # Confirm pair state before writing to avoid touching unpaired ordinary worktrees.
                resolution = state_root.resolve_pair(project_config, record=record)
                if not resolution.paired and not knowledge_plugins._is_tracked_harness(
                    resolution, project_config,
                ):
                    continue
                summary = knowledge_plugins.compose_from_pair(
                    cwd=record.worktree_path,
                    config=project_config,
                    record=record,
                    timeout=lock_timeout,
                )
                results.append(summary)
            except (
                knowledge_plugins.KnowledgePluginError,
                PromotedFootprintOverlayError,
                OSError,
                RuntimeError,
                ValueError,
                TimeoutError,
            ) as exc:
                errors.append({"checkout": str(harness_path), "error": str(exc)})

    return {
        "processed": len(results),
        "changed": sum(1 for item in results if item.get("changed")),
        "results": results,
        "errors": errors,
    }
