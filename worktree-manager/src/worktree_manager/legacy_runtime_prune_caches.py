"""Bounded pruning for Worktree Manager source and prepared-runtime caches."""

from __future__ import annotations

import os
import re
import uuid
from contextlib import ExitStack
from pathlib import Path

from .footprint_migration_copy import classify, indirect
from .legacy_runtime_prune_io import (
    _any_lock_held,
    _is_contained_ordinary,
    _iter_scandir_bounded,
    _latest_mtime,
    _remove_if_empty_dir,
    _RunState,
    _safe_remove_file,
    _safe_remove_tree,
    _try_hold_file_lock,
)
from .legacy_runtime_prune_managed import _drain_detached_dir

PREPARATION_MIN_AGE_SECONDS = 7200.0  # exceeds runtime_source_update.SUITE_PREPARATION_MAX_S (6000s)

_ACQUIRE_PREFIXES = (".acquire-", ".a-")
_PRUNE_LOCK_NAME = ".prune.lock"
_PRUNING_DIR = ".pruning"
_TOOLCHAIN_CACHE_DIR = ".toolchain-cache"
_REGISTRY_WHEEL_CACHE_DIR = ".registry-wheel-cache"


def _is_lease_infrastructure(name: str) -> bool:
    folded = name.casefold()
    return folded.endswith("-leases") or folded.endswith(".lock") or folded.endswith(".lock.owner")


def _prune_aged_children(
    base: Path,
    directory: Path,
    state: _RunState,
    *,
    keep_newest: int = 0,
    only_prefixes: tuple[str, ...] | None = None,
    mtime_depth: int = 1,
    min_age_seconds: float | None = None,
    lease_dir: Path | None = None,
    pruning_dir: Path | None = None,
) -> None:
    if state.exhausted() or not os.path.lexists(directory):
        return
    # Validate the scan directory relative to state.home so root-level sweeps
    # (where base == directory) still work, while every deletion target remains
    # strictly contained below ``directory``.
    if not _is_contained_ordinary(state.home, directory) or classify(directory) != "directory":
        state.skip(directory, "indirect-path")
        return
    effective_min_age = state.min_age_seconds if min_age_seconds is None else min_age_seconds
    dated: list[tuple[float, Path]] = []
    try:
        for entry in _iter_scandir_bounded(directory, state):
            if entry.name in (
                _PRUNING_DIR, _PRUNE_LOCK_NAME, _TOOLCHAIN_CACHE_DIR, _REGISTRY_WHEEL_CACHE_DIR,
            ) or _is_lease_infrastructure(entry.name):
                continue
            if only_prefixes is not None and not entry.name.startswith(only_prefixes):
                continue
            child = Path(entry.path)
            if indirect(child):
                state.skip(child, "indirect-path")
                continue
            latest = _latest_mtime(child, state, depth=mtime_depth)
            if state.budget_exhausted:
                return
            if latest is None:
                continue
            dated.append((latest, child))
    except OSError as exc:
        state.error(directory, exc)
        return
    if state.budget_exhausted:
        return
    dated.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for index, (latest, child) in enumerate(dated):
        if state.exhausted():
            return
        if index < keep_newest or state.now - latest < effective_min_age:
            continue
        if lease_dir is not None and pruning_dir is not None and classify(child) == "directory":
            detached = _detach_under_construction_leases(
                base, child, lease_dir, pruning_dir, state, effective_min_age, mtime_depth
            )
            if detached is not None:
                _safe_remove_tree(base, detached, state, record_as=child)
            continue
        if classify(child) == "directory":
            _safe_remove_tree(directory, child, state)
        else:
            _safe_remove_file(directory, child, state)


def _detach_under_construction_leases(
    base: Path,
    candidate: Path,
    lease_dir: Path,
    pruning_dir: Path,
    state: _RunState,
    min_age_seconds: float,
    mtime_depth: int,
) -> Path | None:
    """Hold all existing persistent construction locks while revalidating and detaching."""
    lock_paths: list[Path] = []
    kind = classify(lease_dir)
    if kind == "directory":
        try:
            for entry in _iter_scandir_bounded(lease_dir, state):
                if entry.name.endswith(".lock"):
                    lock_paths.append(Path(entry.path))
        except OSError:
            state.skip(candidate, "active-construction-lease")
            return None
        if state.budget_exhausted:
            return None
    elif kind != "missing":
        state.skip(candidate, "active-construction-lease")
        return None
    with ExitStack() as held:
        for lock_path in sorted(lock_paths):
            ok = held.enter_context(_try_hold_file_lock(lock_path, create=False))
            if not ok:
                state.skip(candidate, "active-construction-lease")
                return None
        if state.expired():
            return None
        if not _is_contained_ordinary(base, candidate) or classify(candidate) != "directory":
            return None
        latest = _latest_mtime(candidate, state, depth=mtime_depth)
        if latest is None or state.now - latest < min_age_seconds:
            return None
        if not os.path.lexists(pruning_dir):
            pruning_dir.mkdir(exist_ok=True)
        if not _is_contained_ordinary(base, pruning_dir):
            state.skip(pruning_dir, "indirect-path")
            return None
        target = pruning_dir / uuid.uuid4().hex
        try:
            os.replace(candidate, target)
        except FileNotFoundError:
            return None
        except OSError as exc:
            state.error(candidate, exc)
            return None
        return target


def _prune_active_runtime_sources(source_root: Path, state: _RunState) -> None:
    if state.exhausted() or not os.path.lexists(source_root):
        return
    if not _is_contained_ordinary(state.home, source_root):
        state.skip(source_root, "indirect-path")
        return
    if classify(source_root) != "directory":
        return
    lease_dir = source_root / ".construction-leases"
    if _any_lock_held(lease_dir, state):
        if not state.budget_exhausted:
            state.skip(source_root, "active-construction-lease")
        return
    with _try_hold_file_lock(source_root / _PRUNE_LOCK_NAME, create=True) as owns_prune:
        if not owns_prune:
            state.skip(source_root, "active-prune-lock")
            return
        pruning_dir = source_root / _PRUNING_DIR
        _drain_detached_dir(source_root, pruning_dir, state)
        if state.exhausted():
            return
        prep_min_age = max(state.min_age_seconds, PREPARATION_MIN_AGE_SECONDS)
        _prune_aged_children(
            source_root,
            source_root / "applications",
            state,
            keep_newest=1,
            min_age_seconds=prep_min_age,
            lease_dir=lease_dir,
            pruning_dir=pruning_dir,
        )
        prepared_dir = source_root / "prepared"
        if (
            not state.exhausted()
            and os.path.lexists(prepared_dir)
            and _is_contained_ordinary(state.home, prepared_dir)
            and classify(prepared_dir) == "directory"
        ):
            plugin_dirs: list[Path] = []
            try:
                for entry in _iter_scandir_bounded(prepared_dir, state):
                    if entry.name.startswith("."):
                        continue
                    plugin_path = Path(entry.path)
                    if not indirect(plugin_path) and classify(plugin_path) == "directory":
                        plugin_dirs.append(plugin_path)
            except OSError as exc:
                state.error(prepared_dir, exc)
            for plugin_dir in sorted(plugin_dirs):
                if state.exhausted():
                    break
                plugin_leases = plugin_dir / ".construction-leases"
                if _any_lock_held(plugin_leases, state):
                    if not state.budget_exhausted:
                        state.skip(plugin_dir, "active-construction-lease")
                    continue
                _prune_aged_children(
                    source_root,
                    plugin_dir,
                    state,
                    keep_newest=1,
                    min_age_seconds=prep_min_age,
                    lease_dir=plugin_leases,
                    pruning_dir=pruning_dir,
                )
        _prune_aged_children(
            source_root,
            source_root / "released",
            state,
            keep_newest=0,
            min_age_seconds=prep_min_age,
            lease_dir=lease_dir,
            pruning_dir=pruning_dir,
        )
        if state.exhausted():
            return
        _prune_aged_children(
            source_root,
            source_root,
            state,
            keep_newest=0,
            only_prefixes=_ACQUIRE_PREFIXES,
            lease_dir=lease_dir,
            pruning_dir=pruning_dir,
        )
        digests: list[str] = []
        try:
            for entry in _iter_scandir_bounded(source_root, state):
                if re.fullmatch(r"[0-9a-f]{8}|[0-9a-f]{64}", entry.name):
                    digests.append(entry.name)
        except OSError:
            return
        if state.budget_exhausted:
            return
        for name in sorted(digests):
            if state.exhausted():
                return
            _prune_aged_children(
                source_root,
                source_root / name,
                state,
                keep_newest=0,
                only_prefixes=_ACQUIRE_PREFIXES,
                lease_dir=lease_dir,
                pruning_dir=pruning_dir,
            )


def _prune_legacy_cache_tree_preserving_leases(
    base: Path, directory: Path, state: _RunState
) -> None:
    """Reclaim disposable legacy cache contents while holding construction leases on detach."""
    if state.exhausted() or not os.path.lexists(directory):
        return
    if not _is_contained_ordinary(base, directory) or classify(directory) != "directory":
        state.skip(directory, "indirect-path")
        return
    lease_dir = directory / ".construction-leases"
    if _any_lock_held(lease_dir, state):
        if not state.budget_exhausted:
            state.skip(directory, "active-construction-lease")
        return
    children: list[Path] = []
    try:
        for entry in _iter_scandir_bounded(directory, state):
            if entry.name in (_PRUNING_DIR, _PRUNE_LOCK_NAME) or _is_lease_infrastructure(
                entry.name
            ):
                continue
            children.append(Path(entry.path))
    except OSError as exc:
        state.error(directory, exc)
        return
    if state.budget_exhausted:
        return
    has_pending = os.path.lexists(directory / _PRUNING_DIR)
    if not children and not has_pending:
        _remove_if_empty_dir(base, directory)
        return
    pruning_dir = directory / _PRUNING_DIR
    with _try_hold_file_lock(directory / _PRUNE_LOCK_NAME, create=True) as owns_prune:
        if not owns_prune:
            state.skip(directory, "active-prune-lock")
            return
        _drain_detached_dir(directory, pruning_dir, state)
        for child in sorted(children):
            if state.exhausted():
                return
            if indirect(child):
                state.skip(child, "indirect-path")
                continue
            if classify(child) == "directory" and (
                child.name in ("runtime-sources", "s", "prepared")
                or directory.name == "prepared"
            ):
                # Preserve nested persistent .construction-leases (including under
                # prepared/<plugin>/.construction-leases) while draining contents.
                _prune_legacy_cache_tree_preserving_leases(base, child, state)
                _remove_if_empty_dir(base, child)
                continue
            latest = _latest_mtime(child, state, depth=2)
            if state.budget_exhausted or latest is None:
                continue
            if state.now - latest < state.min_age_seconds:
                continue
            if classify(child) == "directory":
                if os.path.lexists(child / ".construction-leases"):
                    _prune_legacy_cache_tree_preserving_leases(base, child, state)
                    _remove_if_empty_dir(base, child)
                else:
                    detached = _detach_under_construction_leases(
                        directory, child, lease_dir, pruning_dir, state, state.min_age_seconds, 2
                    )
                    if detached is not None:
                        _safe_remove_tree(directory, detached, state, record_as=child)
            else:
                _safe_remove_file(base, child, state)
        _remove_if_empty_dir(directory, pruning_dir)
    _remove_if_empty_dir(base, directory)


def _prune_manager_caches(
    manager_root: Path,
    state: _RunState,
    *,
    reclaim_entire_legacy_cache: bool,
) -> None:
    if not os.path.lexists(manager_root) or classify(manager_root) != "directory":
        return
    if reclaim_entire_legacy_cache:
        for cache_name in ("runtime-sources", "manager-source"):
            if state.exhausted():
                return
            _prune_legacy_cache_tree_preserving_leases(
                manager_root, manager_root / cache_name, state
            )
        return
    _prune_active_runtime_sources(manager_root / "runtime-sources", state)
    _prune_active_runtime_sources(manager_root / "manager-source" / "runtime-sources", state)
    compact_dir = manager_root / "manager-source" / "s"
    if (
        not state.exhausted()
        and os.path.lexists(compact_dir)
        and _is_contained_ordinary(state.home, compact_dir)
        and not _any_lock_held(compact_dir / ".construction-leases", state)
    ):
        _prune_aged_children(
            compact_dir, compact_dir, state, keep_newest=0, only_prefixes=_ACQUIRE_PREFIXES
        )
