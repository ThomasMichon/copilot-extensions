"""Automatic paired knowledge-overlay reconciliation for launch, worker, and update flows."""

from __future__ import annotations

import contextvars
import os
import stat
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from . import config as cfg
from . import installer, knowledge_overlay, knowledge_plugins, output, repos, state_root, tracking
from ._promoted_overlay_discovery import is_local_admitted_record, load_config_cached, snapshot_reuse

_DEFAULT_LOAD_CONFIG_CACHED = load_config_cached
from .promoted_footprint_ledger import PromotedFootprintOverlayError, _normalize_key
from .promoted_footprint_overlay import (
    _SETTINGS_REL,
    _assert_untracked,
    _check_ordinary_checkout_settings,
)

_MANAGED_REPO_CLASSES = frozenset({"worktree", "knowledge"})


def _lexical_path_key(raw: str | os.PathLike[str]) -> str:
    """Normalize a path lexically without touching the filesystem."""
    norm = os.path.normcase(os.path.normpath(os.fspath(raw)))
    if norm in ("/", "\\") or (len(norm) == 3 and norm[1:] == ":\\"):
        return norm
    return norm.rstrip("/\\")


def _key_matches_root(target: str, root: str) -> bool:
    if not root:
        return False
    if target == root:
        return True
    prefix = root if root.endswith(os.sep) else root + os.sep
    return target.startswith(prefix)


def _has_knowledge_overlay_marker(settings_path: Path) -> bool:
    """Return True if ``settings_path`` may carry a managed knowledge-overlay marker (fail closed)."""
    try:
        info = settings_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
            return True
        text = settings_path.read_text(encoding="utf-8", errors="replace")
        return knowledge_overlay._OVERLAY_KEY in text or "\\u" in text
    except FileNotFoundError:
        return False
    except OSError:
        return True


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
) -> tuple[Path | None, tracking.WorktreeRecord | None, cfg.Config | None]:
    """Return ``(harness_path, harness_record, harness_config)`` for an admitted local pair."""
    if record.pair_role == "knowledge":
        resolution = state_root.resolve_pair(None, record=record)
        if (
            resolution.error
            or not resolution.paired
            or resolution.sibling is None
            or resolution.sibling.role != "harness"
        ):
            return None, None, None
        sibling = tracking.find_paired_record(record)
        if sibling is None or not sibling.worktree_path or not sibling.repo:
            return None, None, None
        try:
            harness_config = cfg.load_config(
                cfg.project_dir(sibling.repo) / "config.yaml",
                project=sibling.repo,
            )
        except (OSError, RuntimeError, ValueError):
            return None, None, None
        if not is_local_admitted_record(sibling, harness_config):
            return None, None, None
        return Path(sibling.worktree_path).resolve(), sibling, harness_config

    harness_path = Path(record.worktree_path).resolve()
    return harness_path, record, config


def _find_admitted_record_for_checkout(
    checkout: Path,
) -> tuple[tracking.WorktreeRecord, cfg.Config] | None:
    """Resolve the deepest locally admitted non-terminal record matching ``checkout``.

    Matches checkout paths lexically (like ``tracking.find_worktree_id_by_cwd``)
    so unrelated and remote records avoid ``Path.resolve()``, config loading,
    and record-admission checks.
    """
    target_keys: list[str] = [_lexical_path_key(os.path.abspath(os.fspath(checkout)))]
    try:
        resolved_key = _lexical_path_key(checkout.resolve())
    except OSError:
        resolved_key = ""
    if resolved_key and resolved_key not in target_keys:
        target_keys.append(resolved_key)

    matched: list[tuple[int, str, tracking.WorktreeRecord]] = []
    for repo_name in _discover_tracked_repo_names():
        try:
            records = tracking.list_records(
                cfg.tracking_dir(repo_name), copy_records=False,
            )
        except Exception:
            continue
        for record in records:
            if not record.worktree_path:
                continue
            rec_key = _lexical_path_key(record.worktree_path)
            if any(_key_matches_root(target_key, rec_key) for target_key in target_keys):
                matched.append((len(rec_key), repo_name, record))

    if not matched:
        return None

    matched.sort(key=lambda item: item[0], reverse=True)
    loaded_configs: dict[str, cfg.Config | None] = {}
    for _rank, repo_name, record in matched:
        if repo_name not in loaded_configs:
            try:
                loaded_configs[repo_name] = cfg.load_config(
                    cfg.project_dir(repo_name) / "config.yaml",
                    project=repo_name,
                )
            except Exception:
                loaded_configs[repo_name] = None
        project_config = loaded_configs[repo_name]
        if project_config is None:
            continue
        if is_local_admitted_record(record, project_config):
            return record, project_config
    return None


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
    harness_path, compose_record, harness_config = _resolve_harness_target(record, config)
    if harness_path is None or compose_record is None:
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(record.worktree_path),
        }
    # Only touch checkouts that are currently paired or carry a managed marker to retire.
    settings_path = harness_path / _SETTINGS_REL
    if not record.is_paired and not _has_knowledge_overlay_marker(settings_path):
        return {
            "action": "no-op",
            "paired": False,
            "changed": False,
            "checkout": str(harness_path),
        }
    try:
        _assert_safe_automatic_target(harness_path)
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
        required = knowledge_plugins.paired_redirect_failure(compose_record, harness_config, exc)
        error = str(required or exc)
        if log_stderr:
            print(
                f"[knowledge-overlay] skipped repair for {harness_path}: {error}",
                file=sys.stderr,
                flush=True,
            )
        return {
            "action": "error",
            "paired": bool(record.is_paired),
            "changed": False,
            "checkout": str(harness_path),
            "harness_path": str(harness_path),
            "error": error,
            **({"required_redirect_failed": True} if required is not None else {}),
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
    pending: list[tuple[Path, tracking.WorktreeRecord, cfg.Config]] = []
    seen_harnesses: set[str] = set()
    loaded_configs: dict[str, cfg.Config | None] = {}
    last_heartbeat = time.monotonic()

    def _maybe_heartbeat(label: str) -> None:
        nonlocal last_heartbeat
        now = time.monotonic()
        if now - last_heartbeat >= 15.0:
            output._human(f"Refreshing paired knowledge overlays ({label})...")
            last_heartbeat = now

    with snapshot_reuse():
        repo_names = _discover_tracked_repo_names()

        def _discover_repo(
            repo_name: str, *, emit_heartbeat: bool = False,
        ) -> list[tuple[str, Path, tracking.WorktreeRecord, cfg.Config]]:
            found: list[tuple[str, Path, tracking.WorktreeRecord, cfg.Config]] = []
            try:
                records = tracking.list_records(
                    cfg.tracking_dir(repo_name), copy_records=False,
                )
            except Exception:
                return found
            if not records:
                return found
            project_config: cfg.Config | None = None
            config_loaded = False
            local_seen: set[str] = set()
            for record in records:
                if emit_heartbeat:
                    _maybe_heartbeat(f"{len(found)} queued")
                if record.pair_role == "knowledge" or not record.worktree_path:
                    continue
                if record.status in {"finalizing", "complete", "completed", "finalized", "archived"}:
                    continue
                harness_path = Path(record.worktree_path).resolve()
                if not harness_path.is_dir() or _is_bare_git_repo(harness_path):
                    continue
                harness_key = _normalize_key(harness_path)
                if filter_keys is not None and harness_key not in filter_keys:
                    continue
                if harness_key in local_seen:
                    continue
                settings_path = harness_path / _SETTINGS_REL
                if not record.is_paired and not _has_knowledge_overlay_marker(settings_path):
                    continue
                if not config_loaded:
                    project_config = load_config_cached(repo_name, loaded_configs)
                    config_loaded = True
                if project_config is None:
                    continue
                if not is_local_admitted_record(record, project_config):
                    continue
                local_seen.add(harness_key)
                found.append((harness_key, harness_path, record, project_config))
            return found

        if not repo_names or load_config_cached is not _DEFAULT_LOAD_CONFIG_CACHED:
            repo_groups = [_discover_repo(rn, emit_heartbeat=True) for rn in repo_names]
        else:
            repo_groups = [[] for _ in repo_names]
            d_workers = min(4, len(repo_names))
            with ThreadPoolExecutor(max_workers=d_workers) as pool:
                d_flight: dict[Future[list[tuple[str, Path, tracking.WorktreeRecord, cfg.Config]]], int] = {}
                next_r = 0
                queued_so_far = 0
                while next_r < len(repo_names) or d_flight:
                    while next_r < len(repo_names) and len(d_flight) < d_workers * 2:
                        ctx = contextvars.copy_context()
                        d_flight[pool.submit(ctx.run, _discover_repo, repo_names[next_r])] = next_r
                        next_r += 1
                    rem = max(0.05, 15.0 - (time.monotonic() - last_heartbeat))
                    done_r, _ = wait(d_flight, timeout=rem, return_when=FIRST_COMPLETED)
                    for dfut in done_r:
                        ridx = d_flight.pop(dfut)
                        repo_groups[ridx] = dfut.result()
                        queued_so_far += len(repo_groups[ridx])
                    _maybe_heartbeat(f"{queued_so_far} queued")
        for group in repo_groups:
            for harness_key, harness_path, record, project_config in group:
                if harness_key not in seen_harnesses:
                    seen_harnesses.add(harness_key)
                    pending.append((harness_path, record, project_config))

        def _process_one(
            harness_path: Path, record: tracking.WorktreeRecord, project_config: cfg.Config,
        ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
            try:
                resolution = state_root.resolve_pair(project_config, record=record)
                if not resolution.paired and not knowledge_plugins._is_tracked_harness(
                    resolution, project_config,
                ):
                    return None, None
                _assert_safe_automatic_target(harness_path)
                compose_kwargs: dict[str, Any] = {
                    "cwd": record.worktree_path,
                    "config": project_config,
                    "record": record,
                    "timeout": lock_timeout,
                }
                if getattr(knowledge_plugins.compose_from_pair, "__module__", "").endswith(".knowledge_plugins"):
                    compose_kwargs["_resolution"] = resolution
                return knowledge_plugins.compose_from_pair(**compose_kwargs), None
            except (
                knowledge_plugins.KnowledgePluginError,
                PromotedFootprintOverlayError,
                OSError,
                RuntimeError,
                ValueError,
                TimeoutError,
            ) as exc:
                return None, {"checkout": str(harness_path), "error": str(exc)}

        checked = 0
        if len(pending) <= 1:
            for harness_path, record, project_config in pending:
                _maybe_heartbeat(f"{checked} checked")
                res_item, err_item = _process_one(harness_path, record, project_config)
                checked += 1
                _maybe_heartbeat(f"{checked} checked")
                if res_item is not None:
                    results.append(res_item)
                if err_item is not None:
                    errors.append(err_item)
        else:
            ordered: list[tuple[dict[str, Any] | None, dict[str, str] | None]] = [(None, None)] * len(pending)
            workers = min(4, len(pending))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                in_flight: dict[Future[tuple[dict[str, Any] | None, dict[str, str] | None]], int] = {}
                next_idx = 0
                while next_idx < len(pending) or in_flight:
                    while next_idx < len(pending) and len(in_flight) < workers * 2:
                        hp, rec, pcfg = pending[next_idx]
                        ctx = contextvars.copy_context()
                        fut = pool.submit(ctx.run, _process_one, hp, rec, pcfg)
                        in_flight[fut] = next_idx
                        next_idx += 1
                    remaining = max(0.05, 15.0 - (time.monotonic() - last_heartbeat))
                    done, _ = wait(in_flight, timeout=remaining, return_when=FIRST_COMPLETED)
                    for fut in done:
                        idx = in_flight.pop(fut)
                        ordered[idx] = fut.result()
                        checked += 1
                    _maybe_heartbeat(f"{checked} checked")
            for res_item, err_item in ordered:
                if res_item is not None:
                    results.append(res_item)
                if err_item is not None:
                    errors.append(err_item)

    return {
        "processed": len(results),
        "changed": sum(1 for item in results if item.get("changed")),
        "results": results,
        "errors": errors,
    }
