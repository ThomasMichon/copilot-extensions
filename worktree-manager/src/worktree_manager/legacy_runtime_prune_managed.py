"""Dispatch managed-runtime debris and legacy cell pruning for Worktree Manager."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import uuid
from pathlib import Path

from .footprint_migration_copy import classify, indirect, write_json_private
from .legacy_runtime_prune_io import (
    _is_contained_ordinary,
    _is_file_locked,
    _iter_scandir_bounded,
    _latest_mtime,
    _remove_if_empty_dir,
    _RunState,
    _safe_remove_tree,
    _try_hold_file_lock,
)

FAILED_MIN_AGE_SECONDS = 86400.0

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SCOPED_LOCK_RE = re.compile(r"^\.materialize-([0-9a-f]{16})\.lock$")
_OBSERVED_LEDGER = ".sweep-observed.json"
_OBSERVED_KEY_RE = re.compile(r"^\.(?:deleting|staging|failed)/[0-9a-f]{32}$")
_SWEEP_LOCK_NAME = ".sweep.lock"
_SWEEPING_DIR = ".sweeping"


def _drain_detached_dir(
    base: Path,
    detached_dir: Path,
    state: _RunState,
    *,
    allow_posix_venv_links: bool = False,
) -> None:
    if state.exhausted() or not os.path.lexists(detached_dir):
        return
    if not _is_contained_ordinary(base, detached_dir) or classify(detached_dir) != "directory":
        state.skip(detached_dir, "indirect-path")
        return
    try:
        for entry in _iter_scandir_bounded(detached_dir, state):
            if state.exhausted():
                return
            if not _HEX32_RE.fullmatch(entry.name):
                continue
            _safe_remove_tree(
                base,
                Path(entry.path),
                state,
                allow_posix_venv_links=allow_posix_venv_links,
            )
    except OSError as exc:
        state.error(detached_dir, exc)


def _any_scoped_materialize_lock_held(mr_root: Path, state: _RunState) -> bool:
    try:
        for entry in _iter_scandir_bounded(mr_root, state):
            if _SCOPED_LOCK_RE.fullmatch(entry.name) and _is_file_locked(Path(entry.path)):
                return True
        if state.budget_exhausted:
            return True
    except OSError:
        return True
    return False


def _legacy_managed_runtime_has_live_leases(mr_root: Path, state: _RunState) -> bool:
    """Fail-closed lease check matching ``ManagedRuntimeRetention._stale()`` semantics."""
    leases_dir = mr_root / ".retention" / "leases"
    kind = classify(leases_dir)
    if kind == "missing":
        return False
    if kind != "directory":
        return True
    local_domain: str | None = None
    domain_resolved = False
    try:
        for entry in _iter_scandir_bounded(leases_dir, state):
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
            if not domain_resolved:
                local_domain = state.domain_source()
                domain_resolved = True
            domain = holder.get("domain")
            if not local_domain or not isinstance(domain, str) or domain != local_domain:
                return True
            pid = holder.get("pid")
            if type(pid) is not int or pid <= 0:
                return True
            try:
                if state.process_alive(pid) or state.group_exists(pid):
                    return True
            except OSError:
                return True
        if state.budget_exhausted:
            return True
    except OSError:
        return True
    return False


def _read_observed_ledger(mr_root: Path) -> dict[str, float]:
    path = mr_root / _OBSERVED_LEDGER
    if not _is_contained_ordinary(mr_root, path):
        return {}
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
        return {}
    parsed: dict[str, float] = {}
    for key, value in raw["entries"].items():
        if (
            isinstance(key, str)
            and _OBSERVED_KEY_RE.fullmatch(key)
            and not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
            and value > 0
        ):
            parsed[key] = float(value)
    return parsed


def _write_observed_ledger(mr_root: Path, entries: dict[str, float]) -> None:
    path = mr_root / _OBSERVED_LEDGER
    if not _is_contained_ordinary(mr_root, path):
        return
    try:
        write_json_private(path, {"schema_version": 1, "entries": entries})
    except OSError:
        return


def _prune_legacy_managed_cells(mr_root: Path, state: _RunState) -> None:
    """Detach and remove legacy unreferenced cells under Dispatch's real lock ordering."""
    for layout in ("c", "cells"):
        if state.exhausted():
            return
        layout_dir = mr_root / layout
        if not os.path.lexists(layout_dir):
            continue
        if not _is_contained_ordinary(mr_root, layout_dir) or classify(layout_dir) != "directory":
            state.skip(layout_dir, "indirect-path")
            continue
        owners: list[str] = []
        try:
            for entry in _iter_scandir_bounded(layout_dir, state):
                if _HEX16_RE.fullmatch(entry.name):
                    owners.append(entry.name)
        except OSError as exc:
            state.error(layout_dir, exc)
            continue
        if state.budget_exhausted:
            return
        for owner_name in sorted(owners):
            if state.exhausted():
                return
            owner_dir = layout_dir / owner_name
            if indirect(owner_dir) or classify(owner_dir) != "directory":
                state.skip(owner_dir, "indirect-path")
                continue
            cells: list[str] = []
            try:
                for entry in _iter_scandir_bounded(owner_dir, state):
                    if _HEX40_RE.fullmatch(entry.name):
                        cells.append(entry.name)
            except OSError as exc:
                state.error(owner_dir, exc)
                continue
            if state.budget_exhausted:
                return
            for cell_name in sorted(cells):
                if state.exhausted():
                    return
                cell_dir = owner_dir / cell_name
                if indirect(cell_dir):
                    state.skip(cell_dir, "indirect-path")
                    continue
                latest = _latest_mtime(cell_dir, state)
                if latest is None or state.now - latest < state.min_age_seconds:
                    continue
                # Match ManagedRuntimeRetention.cleanup(): never nest per-owner and root locks.
                scope_lock = mr_root / f".materialize-{owner_name}.lock"
                with _try_hold_file_lock(scope_lock, create=True) as scope_ok:
                    if not scope_ok:
                        state.skip(cell_dir, "active-materialize-lock")
                        break
                    if _legacy_managed_runtime_has_live_leases(mr_root, state):
                        if not state.budget_exhausted:
                            state.skip(mr_root, "live-managed-lease")
                        return
                detached: Path | None = None
                with _try_hold_file_lock(mr_root / ".materialize.lock", create=True) as root_ok:
                    if not root_ok:
                        state.skip(cell_dir, "active-materialize-lock")
                        return
                    if state.expired():
                        return
                    if _any_scoped_materialize_lock_held(mr_root, state):
                        if not state.budget_exhausted:
                            state.skip(cell_dir, "active-materialize-lock")
                        return
                    if _legacy_managed_runtime_has_live_leases(mr_root, state):
                        if not state.budget_exhausted:
                            state.skip(mr_root, "live-managed-lease")
                        return
                    if not _is_contained_ordinary(mr_root, cell_dir) or classify(cell_dir) != "directory":
                        continue
                    latest_locked = _latest_mtime(cell_dir, state)
                    if latest_locked is None or state.now - latest_locked < state.min_age_seconds:
                        continue
                    sweeping = mr_root / _SWEEPING_DIR
                    if not os.path.lexists(sweeping):
                        sweeping.mkdir(exist_ok=True)
                    if not _is_contained_ordinary(mr_root, sweeping):
                        state.skip(sweeping, "indirect-path")
                        return
                    target = sweeping / uuid.uuid4().hex
                    try:
                        os.replace(cell_dir, target)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        state.error(cell_dir, exc)
                        continue
                    detached = target
                if detached is not None:
                    _safe_remove_tree(mr_root, detached, state, record_as=cell_dir)
            _remove_if_empty_dir(mr_root, owner_dir)


def _prune_managed_runtime_root(
    mr_root: Path,
    state: _RunState,
    *,
    prune_unreferenced_legacy_cells: bool,
) -> None:
    """Sweep aged managed-runtime debris and (on new footprint) detached legacy cells.

    Persistent ``.materialize-*.lock`` files are never unlinked. Every claim
    revalidates eligibility under Dispatch's locks and detaches into ``.sweeping/``
    before removing the tree outside the shared lock.
    """
    if not os.path.lexists(mr_root):
        return
    if not _is_contained_ordinary(state.home, mr_root):
        state.skip(mr_root, "indirect-path")
        return
    if classify(mr_root) != "directory":
        return
    with _try_hold_file_lock(mr_root / _SWEEP_LOCK_NAME, create=True) as owns_sweep:
        if not owns_sweep:
            state.skip(mr_root, "active-sweep-lock")
            return
        _drain_detached_dir(mr_root, mr_root / _SWEEPING_DIR, state)
        if state.exhausted():
            return
        observed = _read_observed_ledger(mr_root)
        observed_dirty = False
        try:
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
                if needs_no_scoped and _any_scoped_materialize_lock_held(mr_root, state):
                    if not state.budget_exhausted:
                        state.skip(bucket, "active-materialize-lock")
                    continue
                eligible: list[Path] = []
                seen_keys: set[str] = set()
                try:
                    for entry in _iter_scandir_bounded(bucket, state):
                        if not _HEX32_RE.fullmatch(entry.name):
                            continue
                        candidate = Path(entry.path)
                        if indirect(candidate):
                            state.skip(candidate, "indirect-path")
                            continue
                        key = f"{bucket_name}/{entry.name}"
                        seen_keys.add(key)
                        entered_at = observed.get(key)
                        if entered_at is None:
                            observed[key] = state.now
                            observed_dirty = True
                            continue
                        if state.now - entered_at >= min_age:
                            eligible.append(candidate)
                except OSError as exc:
                    state.error(bucket, exc)
                    continue
                if not state.budget_exhausted:
                    prefix = f"{bucket_name}/"
                    for stale_key in [
                        k for k in observed if k.startswith(prefix) and k not in seen_keys
                    ]:
                        del observed[stale_key]
                        observed_dirty = True
                if state.budget_exhausted:
                    return
                for candidate in sorted(eligible):
                    if state.exhausted():
                        return
                    key = f"{bucket_name}/{candidate.name}"
                    detached: Path | None = None
                    with _try_hold_file_lock(mr_root / ".materialize.lock", create=True) as held:
                        if not held:
                            state.skip(candidate, "active-materialize-lock")
                            return
                        if state.expired():
                            return
                        if needs_no_scoped and _any_scoped_materialize_lock_held(mr_root, state):
                            if not state.budget_exhausted:
                                state.skip(candidate, "active-materialize-lock")
                            break
                        if not _is_contained_ordinary(mr_root, candidate) or classify(candidate) != "directory":
                            observed.pop(key, None)
                            observed_dirty = True
                            continue
                        entered_at = observed.get(key)
                        if entered_at is None or state.now - entered_at < min_age:
                            continue
                        sweeping = mr_root / _SWEEPING_DIR
                        if not os.path.lexists(sweeping):
                            sweeping.mkdir(exist_ok=True)
                        if not _is_contained_ordinary(mr_root, sweeping):
                            state.skip(sweeping, "indirect-path")
                            return
                        target = sweeping / uuid.uuid4().hex
                        try:
                            os.replace(candidate, target)
                        except FileNotFoundError:
                            observed.pop(key, None)
                            observed_dirty = True
                            continue
                        except OSError as exc:
                            state.error(candidate, exc)
                            continue
                        detached = target
                        observed.pop(key, None)
                        observed_dirty = True
                    if detached is not None:
                        _safe_remove_tree(mr_root, detached, state, record_as=candidate)

            if prune_unreferenced_legacy_cells and not state.exhausted():
                _prune_legacy_managed_cells(mr_root, state)
        finally:
            if observed_dirty:
                _write_observed_ledger(mr_root, observed)
