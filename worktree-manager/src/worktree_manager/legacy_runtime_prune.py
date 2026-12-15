"""Bounded, fail-closed automatic pruning of disposable legacy runtime artifacts.

Runs as a non-fatal post-update maintenance step in ``worktree-manager update``
and stays aligned with ``footprint_migration_state``'s disposable runtime
definitions. Never follows symlinks or Windows reparse points/junctions, never
touches durable user state or protected SSH carriers, and never removes active,
leased, or rollback-required generations.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .footprint_follow import _selector as read_footprint_selector
from .footprint_migration_copy import classify, indirect
from .footprint_migration_state import (
    APPLICATIONS,
    SHARED_ROOTS,
    SSH_CARRIERS,
    suite_root,
)
from .legacy_runtime_prune_io import (
    PruneSummary,
    _any_lock_held,
    _default_process_alive,
    _default_process_domain,
    _IndirectPathError,
    _is_contained_ordinary,
    _is_file_locked,
    _latest_mtime,
    _read_selector_text,
    _remove_if_empty_dir,
    _RunState,
    _safe_remove_file,
    _safe_remove_tree,
    _unlink_ordinary_file,
)

__all__ = [
    "DEFAULT_BUDGET_SECONDS",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_MIN_AGE_SECONDS",
    "LEGACY_VENV_PREFIXES",
    "PruneSummary",
    "VENDORED_TOOL_FILES",
    "prune_disposable_legacy_runtimes",
]

LEGACY_VENV_PREFIXES = (".venv.legacy-", "venv.legacy-", "current.legacy-")
VENDORED_TOOL_FILES = frozenset({"uv", "uvx", "uv.exe", "uvx.exe"})
DEFAULT_MAX_ENTRIES = 32
DEFAULT_BUDGET_SECONDS = 15.0
DEFAULT_MIN_AGE_SECONDS = 3600.0
FAILED_MIN_AGE_SECONDS = 86400.0

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SCOPED_LOCK_RE = re.compile(r"^\.materialize-([0-9a-f]{16})\.lock$")
_VERSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_ACQUIRE_PREFIXES = (".acquire-", ".a-")
_COMPLETE_MARKER = ".install-complete.json"


def _protected_snapshot_names(app_root: Path) -> set[str] | None:
    """Return casefolded snapshot names still referenced by ``app_root``, or ``None``."""
    protected: set[str] = set()
    versions_dir = app_root / "versions"
    kind = classify(versions_dir)
    if kind in ("indirect", "other"):
        return None
    if kind == "directory":
        try:
            with os.scandir(versions_dir) as listing:
                for entry in listing:
                    protected.add(entry.name.casefold())
        except OSError:
            return None
    for marker in ("current-version", "last-known-good"):
        try:
            value = _read_selector_text(app_root / marker)
        except (OSError, ValueError, _IndirectPathError):
            return None
        if value:
            protected.add(value.casefold())
    try:
        payload_dir_raw = _read_selector_text(app_root / "payload-dir")
    except (OSError, ValueError, _IndirectPathError):
        return None
    if payload_dir_raw:
        try:
            rel = Path(payload_dir_raw).relative_to(app_root / "snapshots")
            if rel.parts:
                protected.add(rel.parts[0].casefold())
        except ValueError:
            pass
    dev_claim = app_root / "dev-claim.json"
    if os.path.lexists(dev_claim):
        if indirect(dev_claim):
            return None
        try:
            claim_data = json.loads(dev_claim.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        protected.add("dev")
        if isinstance(claim_data, dict):
            for field in ("previous_version", "selected_generation"):
                value = claim_data.get(field)
                if isinstance(value, str) and value:
                    protected.add(value.casefold())
    return protected


def _prune_orphaned_snapshots(app_root: Path, state: _RunState) -> None:
    snapshots_dir = app_root / "snapshots"
    if not _is_contained_ordinary(state.home, snapshots_dir):
        if os.path.lexists(snapshots_dir):
            state.skip(snapshots_dir, "indirect-path")
        return
    if classify(snapshots_dir) != "directory":
        return
    if (
        _is_file_locked(app_root / ".install.lock")
        or _any_lock_held(app_root / ".construction-leases")
        or _any_lock_held(app_root / ".retention-leases")
        or _any_lock_held(snapshots_dir / ".construction-leases")
    ):
        state.skip(snapshots_dir, "active-install-lock")
        return
    protected = _protected_snapshot_names(app_root)
    if protected is None:
        state.skip(snapshots_dir, "unverifiable-selectors")
        return
    try:
        with os.scandir(snapshots_dir) as listing:
            names = sorted(entry.name for entry in listing)
    except OSError as exc:
        state.error(snapshots_dir, exc)
        return
    for name in names:
        if state.exhausted():
            return
        if name.startswith(".") or name.casefold() in protected:
            continue
        candidate = snapshots_dir / name
        if indirect(candidate):
            state.skip(candidate, "indirect-path")
            continue
        if classify(candidate) != "directory":
            continue
        latest = _latest_mtime(candidate)
        if latest is None or state.now - latest < state.min_age_seconds:
            continue
        _safe_remove_tree(app_root, candidate, state)


def _prune_legacy_venvs(
    app_root: Path,
    state: _RunState,
    *,
    is_legacy_root: bool,
    selector: str | None,
) -> None:
    has_versions = classify(app_root / "versions") == "directory"
    if not has_versions and not (selector == "new" and is_legacy_root):
        return
    try:
        with os.scandir(app_root) as listing:
            names = sorted(entry.name for entry in listing)
    except OSError as exc:
        state.error(app_root, exc)
        return
    for name in names:
        if state.exhausted():
            return
        folded = name.casefold()
        if not any(
            folded.startswith(prefix) and len(folded) > len(prefix)
            for prefix in LEGACY_VENV_PREFIXES
        ):
            continue
        candidate = app_root / name
        if indirect(candidate):
            state.skip(candidate, "indirect-path")
            continue
        if classify(candidate) != "directory":
            continue
        latest = _latest_mtime(candidate)
        if latest is None or state.now - latest < state.min_age_seconds:
            continue
        _safe_remove_tree(app_root, candidate, state, allow_posix_venv_links=True)


def _has_external_uv(tool_dir: Path, state: _RunState) -> bool:
    raw = state.uv_on_path()
    if not raw:
        return False
    try:
        uv_path = Path(raw).resolve()
        tool_resolved = tool_dir.resolve()
    except OSError:
        return False
    if not uv_path.is_file():
        return False
    try:
        uv_path.relative_to(tool_resolved)
    except ValueError:
        return True
    return False


def _prune_unused_tool_dir(app_root: Path, state: _RunState) -> None:
    if state.exhausted():
        return
    tool_dir = app_root / "tool"
    if not os.path.lexists(tool_dir):
        return
    if not _is_contained_ordinary(state.home, tool_dir):
        state.skip(tool_dir, "indirect-path")
        return
    if classify(tool_dir) != "directory":
        return
    if _is_file_locked(app_root / ".install.lock"):
        state.skip(tool_dir, "active-install-lock")
        return
    if not _has_external_uv(tool_dir, state):
        state.skip(tool_dir, "no-external-uv")
        return
    latest = _latest_mtime(tool_dir)
    if latest is None or state.now - latest < state.min_age_seconds:
        return
    try:
        with os.scandir(tool_dir) as listing:
            entries = list(listing)
    except OSError as exc:
        state.error(tool_dir, exc)
        return
    for entry in entries:
        child = Path(entry.path)
        if indirect(child):
            state.skip(tool_dir, "indirect-path")
            return
        if not entry.is_file(follow_symlinks=False):
            state.skip(tool_dir, "unexpected-tool-content")
            return
        if entry.name.casefold() not in VENDORED_TOOL_FILES:
            state.skip(tool_dir, "unexpected-tool-content")
            return
    _safe_remove_tree(app_root, tool_dir, state)


def _any_scoped_materialize_lock_held(mr_root: Path) -> bool:
    try:
        with os.scandir(mr_root) as listing:
            entries = list(listing)
    except OSError:
        return True
    for entry in entries:
        if _SCOPED_LOCK_RE.fullmatch(entry.name) and _is_file_locked(Path(entry.path)):
            return True
    return False


def _legacy_managed_runtime_has_live_leases(mr_root: Path, state: _RunState) -> bool:
    """Fail-closed lease check for legacy ``~/.agent-dispatch/managed-runtimes``."""
    leases_dir = mr_root / ".retention" / "leases"
    kind = classify(leases_dir)
    if kind == "missing":
        return False
    if kind != "directory":
        return True
    try:
        with os.scandir(leases_dir) as listing:
            entries = list(listing)
    except OSError:
        return True
    if not entries:
        return False
    local_domain = state.domain_source()
    for entry in entries:
        path = Path(entry.path)
        if indirect(path) or not entry.is_file(follow_symlinks=False):
            return True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if not isinstance(data, dict):
            return True
        holder = data.get("holder")
        if not isinstance(holder, dict):
            return True
        domain = holder.get("domain")
        if not local_domain or not isinstance(domain, str) or domain != local_domain:
            return True
        pid = holder.get("pid")
        if type(pid) is not int or pid <= 0 or state.process_alive(pid):
            return True
    return False


def _prune_managed_runtime_root(
    mr_root: Path,
    state: _RunState,
    *,
    prune_unreferenced_legacy_cells: bool,
) -> None:
    if not os.path.lexists(mr_root):
        return
    if not _is_contained_ordinary(state.home, mr_root):
        state.skip(mr_root, "indirect-path")
        return
    if classify(mr_root) != "directory":
        return
    if _is_file_locked(mr_root / ".materialize.lock"):
        state.skip(mr_root, "active-materialize-lock")
        return
    scoped_locks_held = _any_scoped_materialize_lock_held(mr_root)
    for bucket_name, min_age, needs_no_scoped in (
        (".deleting", state.min_age_seconds, False),
        (".staging", state.min_age_seconds, True),
        (".failed", max(state.min_age_seconds, FAILED_MIN_AGE_SECONDS), False),
    ):
        if state.exhausted():
            return
        bucket = mr_root / bucket_name
        if not os.path.lexists(bucket):
            continue
        if not _is_contained_ordinary(mr_root, bucket) or classify(bucket) != "directory":
            state.skip(bucket, "indirect-path")
            continue
        if needs_no_scoped and scoped_locks_held:
            state.skip(bucket, "active-materialize-lock")
            continue
        try:
            with os.scandir(bucket) as listing:
                names = sorted(
                    entry.name for entry in listing if _HEX32_RE.fullmatch(entry.name)
                )
        except OSError as exc:
            state.error(bucket, exc)
            continue
        for name in names:
            if state.exhausted():
                return
            candidate = bucket / name
            if indirect(candidate):
                state.skip(candidate, "indirect-path")
                continue
            latest = _latest_mtime(candidate)
            if latest is None or state.now - latest < min_age:
                continue
            _safe_remove_tree(mr_root, candidate, state)

    if prune_unreferenced_legacy_cells and not state.exhausted():
        if scoped_locks_held:
            state.skip(mr_root, "active-materialize-lock")
        elif _legacy_managed_runtime_has_live_leases(mr_root, state):
            state.skip(mr_root, "live-managed-lease")
        else:
            for layout in ("c", "cells"):
                layout_dir = mr_root / layout
                if not os.path.lexists(layout_dir):
                    continue
                if not _is_contained_ordinary(mr_root, layout_dir) or classify(layout_dir) != "directory":
                    state.skip(layout_dir, "indirect-path")
                    continue
                try:
                    with os.scandir(layout_dir) as listing:
                        owners = sorted(
                            entry.name for entry in listing if _HEX16_RE.fullmatch(entry.name)
                        )
                except OSError as exc:
                    state.error(layout_dir, exc)
                    continue
                for owner_name in owners:
                    if state.exhausted():
                        return
                    owner_dir = layout_dir / owner_name
                    if indirect(owner_dir) or classify(owner_dir) != "directory":
                        state.skip(owner_dir, "indirect-path")
                        continue
                    try:
                        with os.scandir(owner_dir) as listing:
                            cells = sorted(
                                entry.name for entry in listing if _HEX40_RE.fullmatch(entry.name)
                            )
                    except OSError as exc:
                        state.error(owner_dir, exc)
                        continue
                    for cell_name in cells:
                        if state.exhausted():
                            return
                        cell_dir = owner_dir / cell_name
                        if indirect(cell_dir):
                            state.skip(cell_dir, "indirect-path")
                            continue
                        latest = _latest_mtime(cell_dir)
                        if latest is None or state.now - latest < state.min_age_seconds:
                            continue
                        _safe_remove_tree(mr_root, cell_dir, state)
                    _remove_if_empty_dir(mr_root, owner_dir)

    if state.exhausted():
        return
    try:
        with os.scandir(mr_root) as listing:
            lock_names = sorted(
                entry.name for entry in listing if _SCOPED_LOCK_RE.fullmatch(entry.name)
            )
    except OSError as exc:
        state.error(mr_root, exc)
        return
    for name in lock_names:
        if state.exhausted():
            return
        match = _SCOPED_LOCK_RE.fullmatch(name)
        if match is None:
            continue
        scope = match.group(1)
        if any(os.path.lexists(mr_root / layout / scope) for layout in ("c", "cells")):
            continue
        lock_path = mr_root / name
        latest = _latest_mtime(lock_path)
        if latest is None or state.now - latest < state.min_age_seconds:
            continue
        if _is_file_locked(lock_path):
            continue
        owner_path = lock_path.with_suffix(lock_path.suffix + ".owner")
        if os.path.lexists(owner_path) and _is_contained_ordinary(mr_root, owner_path):
            try:
                owner_info = owner_path.lstat()
                if stat.S_ISREG(owner_info.st_mode) and owner_info.st_nlink == 1:
                    _unlink_ordinary_file(owner_path)
            except OSError:
                pass
        _safe_remove_file(mr_root, lock_path, state)


def _prune_aged_children(
    base: Path,
    directory: Path,
    state: _RunState,
    *,
    keep_newest: int = 0,
    only_prefixes: tuple[str, ...] | None = None,
    mtime_depth: int = 1,
) -> None:
    if not os.path.lexists(directory):
        return
    if not _is_contained_ordinary(base, directory) or classify(directory) != "directory":
        state.skip(directory, "indirect-path")
        return
    try:
        with os.scandir(directory) as listing:
            entries = list(listing)
    except OSError as exc:
        state.error(directory, exc)
        return
    dated: list[tuple[float, Path]] = []
    for entry in entries:
        if only_prefixes is not None and not entry.name.startswith(only_prefixes):
            continue
        child = Path(entry.path)
        if indirect(child):
            state.skip(child, "indirect-path")
            continue
        latest = _latest_mtime(child, depth=mtime_depth)
        if latest is None:
            continue
        dated.append((latest, child))
    dated.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for index, (latest, child) in enumerate(dated):
        if state.exhausted():
            return
        if index < keep_newest or state.now - latest < state.min_age_seconds:
            continue
        if classify(child) == "directory":
            _safe_remove_tree(base, child, state)
        else:
            _safe_remove_file(base, child, state)


def _prune_active_runtime_sources(source_root: Path, state: _RunState) -> None:
    if not os.path.lexists(source_root):
        return
    if not _is_contained_ordinary(state.home, source_root):
        state.skip(source_root, "indirect-path")
        return
    if classify(source_root) != "directory":
        return
    _prune_aged_children(source_root, source_root / "applications", state, keep_newest=1)
    _prune_aged_children(source_root, source_root / "prepared", state, keep_newest=1)
    _prune_aged_children(source_root, source_root / "released", state, keep_newest=0)
    if state.exhausted():
        return
    if _any_lock_held(source_root / ".construction-leases"):
        state.skip(source_root, "active-construction-lease")
        return
    _prune_aged_children(
        source_root, source_root, state, keep_newest=0, only_prefixes=_ACQUIRE_PREFIXES
    )
    try:
        with os.scandir(source_root) as listing:
            children = sorted(entry.name for entry in listing)
    except OSError:
        return
    for name in children:
        if state.exhausted():
            return
        if not re.fullmatch(r"[0-9a-f]{8}|[0-9a-f]{64}", name):
            continue
        _prune_aged_children(
            source_root,
            source_root / name,
            state,
            keep_newest=0,
            only_prefixes=_ACQUIRE_PREFIXES,
        )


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
            cache_dir = manager_root / cache_name
            if not os.path.lexists(cache_dir):
                continue
            if not _is_contained_ordinary(state.home, cache_dir):
                state.skip(cache_dir, "indirect-path")
                continue
            if classify(cache_dir) != "directory":
                continue
            lease_dirs = (
                cache_dir / ".construction-leases",
                cache_dir / "runtime-sources" / ".construction-leases",
                cache_dir / "s" / ".construction-leases",
            )
            if any(_any_lock_held(lease_dir) for lease_dir in lease_dirs):
                state.skip(cache_dir, "active-construction-lease")
                continue
            _prune_aged_children(manager_root, cache_dir, state, keep_newest=0, mtime_depth=2)
            _remove_if_empty_dir(manager_root, cache_dir)
        return
    _prune_active_runtime_sources(manager_root / "runtime-sources", state)
    _prune_active_runtime_sources(manager_root / "manager-source" / "runtime-sources", state)
    compact_dir = manager_root / "manager-source" / "s"
    if (
        not state.exhausted()
        and os.path.lexists(compact_dir)
        and _is_contained_ordinary(state.home, compact_dir)
        and not _any_lock_held(compact_dir / ".construction-leases")
    ):
        _prune_aged_children(
            compact_dir, compact_dir, state, keep_newest=0, only_prefixes=_ACQUIRE_PREFIXES
        )


def _index_engine_has_live_process(engine_root: Path, state: _RunState) -> bool:
    """Fail-closed check for a running process recorded under ``engine_root``."""
    pid_file = engine_root / "engine.pid"
    if os.path.lexists(pid_file):
        if indirect(pid_file):
            return True
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return True
        if pid <= 0 or state.process_alive(pid):
            return True
    running = engine_root / "running-version.json"
    if os.path.lexists(running):
        if indirect(running):
            return True
        try:
            data: Any = json.loads(running.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        entries = data if isinstance(data, list) else [data]
        for item in entries:
            if not isinstance(item, dict):
                return True
            recorded_pid = item.get("pid")
            if type(recorded_pid) is not int or recorded_pid <= 0 or state.process_alive(recorded_pid):
                return True
    return False


def _new_index_engine_is_complete(home: Path) -> bool:
    sibling = suite_root(home) / "apps" / "agent-index-engine"
    if not _is_contained_ordinary(home, sibling) or classify(sibling) != "directory":
        return False
    try:
        selected = _read_selector_text(sibling / "current-version")
    except (OSError, ValueError, _IndirectPathError):
        return False
    if not selected or not _VERSION_NAME_RE.fullmatch(selected):
        return False
    slot = sibling / "versions" / selected
    if not _is_contained_ordinary(sibling, slot) or classify(slot) != "directory":
        return False
    marker = slot / _COMPLETE_MARKER
    return _is_contained_ordinary(slot, marker) and marker.is_file()


def _prune_legacy_index_engine(
    engine_root: Path,
    state: _RunState,
    *,
    selector: str | None,
) -> None:
    if not os.path.lexists(engine_root):
        return
    if not _is_contained_ordinary(state.home, engine_root):
        state.skip(engine_root, "indirect-path")
        return
    if classify(engine_root) != "directory":
        return
    if (
        _is_file_locked(engine_root / ".install.lock")
        or _any_lock_held(engine_root / ".construction-leases")
        or _any_lock_held(engine_root / ".retention-leases")
    ):
        state.skip(engine_root, "active-install-lock")
        return
    if _index_engine_has_live_process(engine_root, state):
        state.skip(engine_root, "live-engine-process")
        return
    superseded = selector == "new" and _new_index_engine_is_complete(state.home)
    versions_dir = engine_root / "versions"
    try:
        current = _read_selector_text(engine_root / "current-version")
        lkg = _read_selector_text(engine_root / "last-known-good")
    except (OSError, ValueError, _IndirectPathError):
        state.skip(engine_root, "unverifiable-selectors")
        return
    has_current_slot = bool(
        current
        and _VERSION_NAME_RE.fullmatch(current)
        and classify(versions_dir / current) == "directory"
    )
    if has_current_slot or superseded:
        for legacy_name in (".venv", "venv"):
            if state.exhausted():
                return
            legacy_venv = engine_root / legacy_name
            if not os.path.lexists(legacy_venv):
                continue
            if indirect(legacy_venv):
                state.skip(legacy_venv, "indirect-path")
                continue
            if classify(legacy_venv) != "directory":
                continue
            latest = _latest_mtime(legacy_venv)
            if latest is None or state.now - latest < state.min_age_seconds:
                continue
            _safe_remove_tree(engine_root, legacy_venv, state, allow_posix_venv_links=True)
    if state.exhausted() or classify(versions_dir) != "directory":
        return
    protected: set[str] = set()
    if not superseded:
        if current:
            protected.add(current.casefold())
        if lkg:
            protected.add(lkg.casefold())
        protected.add("dev")
        dev_claim = engine_root / "dev-claim.json"
        if os.path.lexists(dev_claim):
            if indirect(dev_claim):
                state.skip(versions_dir, "indirect-path")
                return
            try:
                claim_data = json.loads(dev_claim.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state.skip(versions_dir, "unverifiable-dev-claim")
                return
            if isinstance(claim_data, dict):
                for field in ("previous_version", "selected_generation"):
                    value = claim_data.get(field)
                    if isinstance(value, str) and value:
                        protected.add(value.casefold())
    try:
        with os.scandir(versions_dir) as listing:
            names = sorted(entry.name for entry in listing)
    except OSError as exc:
        state.error(versions_dir, exc)
        return
    for name in names:
        if state.exhausted():
            return
        if name.casefold() in protected:
            continue
        candidate = versions_dir / name
        if indirect(candidate):
            state.skip(candidate, "indirect-path")
            continue
        if classify(candidate) != "directory":
            continue
        latest = _latest_mtime(candidate)
        if latest is None or state.now - latest < state.min_age_seconds:
            continue
        _safe_remove_tree(engine_root, candidate, state, allow_posix_venv_links=True)


def _application_roots(home: Path) -> list[tuple[Path, bool]]:
    """Canonical ``(root_path, is_legacy)`` application roots, excluding SSH carriers."""
    roots: list[tuple[Path, bool]] = []
    apps_dir = suite_root(home) / "apps"
    seen: set[str] = set()
    for app in APPLICATIONS:
        if app in SSH_CARRIERS or app in SHARED_ROOTS:
            continue
        for candidate, is_legacy in ((home / f".{app}", True), (apps_dir / app, False)):
            key = os.path.normcase(str(candidate))
            if key not in seen:
                seen.add(key)
                roots.append((candidate, is_legacy))
    for extra, is_legacy in (
        (home / ".agent-index" / "engine", True),
        (apps_dir / "agent-index-engine", False),
    ):
        key = os.path.normcase(str(extra))
        if key not in seen:
            seen.add(key)
            roots.append((extra, is_legacy))
    return roots


def prune_disposable_legacy_runtimes(
    home: Path,
    *,
    selector: str | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    uv_on_path: Callable[[], str | None] | None = None,
    process_alive: Callable[[int], bool] | None = None,
    domain_source: Callable[[], str | None] | None = None,
) -> PruneSummary:
    """Safely prune disposable legacy runtime/installer artifacts within a bounded budget."""
    home = home.expanduser().absolute()
    if classify(home) != "directory":
        return PruneSummary(
            (), ({"path": str(home), "reason": "home-not-ordinary-directory"},), (), False
        )
    effective_selector = (
        selector if selector in ("new", "legacy") else read_footprint_selector(home)
    )
    state = _RunState(
        home=home,
        now=clock(),
        monotonic=monotonic,
        deadline=monotonic() + max(0.0, budget_seconds),
        max_entries=max(1, max_entries),
        min_age_seconds=max(0.0, min_age_seconds),
        uv_on_path=uv_on_path if uv_on_path is not None else (lambda: shutil.which("uv")),
        process_alive=process_alive if process_alive is not None else _default_process_alive,
        domain_source=domain_source if domain_source is not None else _default_process_domain,
        removed=[],
        skipped=[],
        errors=[],
    )
    apps_dir = suite_root(home) / "apps"

    _prune_manager_caches(
        home / ".worktree-manager",
        state,
        reclaim_entire_legacy_cache=(effective_selector == "new"),
    )
    if not state.exhausted():
        _prune_manager_caches(
            apps_dir / "worktree-manager",
            state,
            reclaim_entire_legacy_cache=False,
        )
    if not state.exhausted():
        _prune_managed_runtime_root(
            home / ".agent-dispatch" / "managed-runtimes",
            state,
            prune_unreferenced_legacy_cells=(effective_selector == "new"),
        )
    if not state.exhausted():
        _prune_managed_runtime_root(
            apps_dir / "agent-dispatch" / "mr",
            state,
            prune_unreferenced_legacy_cells=False,
        )
    if not state.exhausted():
        _prune_legacy_index_engine(
            home / ".agent-index" / "engine", state, selector=effective_selector
        )
    for app_root, is_legacy in _application_roots(home):
        if state.exhausted():
            break
        if not os.path.lexists(app_root):
            continue
        if not _is_contained_ordinary(home, app_root):
            state.skip(app_root, "indirect-path")
            continue
        if classify(app_root) != "directory":
            continue
        _prune_legacy_venvs(
            app_root, state, is_legacy_root=is_legacy, selector=effective_selector
        )
        if not state.exhausted():
            _prune_orphaned_snapshots(app_root, state)
        if not state.exhausted():
            _prune_unused_tool_dir(app_root, state)

    return PruneSummary(
        removed=tuple(state.removed),
        skipped=tuple(state.skipped),
        errors=tuple(state.errors),
        budget_exhausted=state.budget_exhausted,
    )
