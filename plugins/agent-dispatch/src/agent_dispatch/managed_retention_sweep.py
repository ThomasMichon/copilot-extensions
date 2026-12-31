"""Bounded, fail-closed automatic sweep for abandoned managed-runtime debris."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from plugin_activation import write_json_object_atomic

from .managed_runtime import (
    ManagedRuntimeError,
    ManagedRuntimeLockTimeout,
    _assert_safe_descendant,
    _ensure_safe_root,
    _reject_link,
    _RootLock,
    _safe_directory,
)
from .single_instance import SingleInstance, is_locked

DELETING_MIN_AGE_SECONDS = 3600.0
STAGING_MIN_AGE_SECONDS = 3600.0
FAILED_MIN_AGE_SECONDS = 86400.0
MAX_SWEEP_ENTRIES = 16
SWEEP_BUDGET_SECONDS = 10.0
_ROOT_LOCK_MAX_WAIT_SECONDS = 0.25
_SCAN_CHECK_INTERVAL = 64
_MAX_OBSERVED_ENTRIES = 4096

_OBSERVED_LEDGER = ".sweep-observed.json"
_SWEEP_LOCK_NAME = ".sweep.lock"
_SWEEPING_DIR = ".sweeping"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SCOPED_LOCK_RE = re.compile(r"^\.materialize-([0-9a-f]{16})\.lock$")
_OBSERVED_KEY_RE = re.compile(r"^\.(?:deleting|staging|failed)/[0-9a-f]{32}$")

_log = logging.getLogger("agent-dispatch.companion")


def _unlink_file(path: Path) -> None:
    _reject_link(path, description="managed retention debris file")
    try:
        os.unlink(path)
    except PermissionError:
        if sys.platform != "win32":
            raise
        _reject_link(path, description="managed retention debris file")
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(path)


def _rmdir_dir(path: Path) -> None:
    _reject_link(path, description="managed retention debris directory")
    try:
        os.rmdir(path)
    except PermissionError:
        if sys.platform != "win32":
            raise
        _reject_link(path, description="managed retention debris directory")
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.rmdir(path)


def _discover_scoped_locks(
    root: Path, *, monotonic: Callable[[], float], deadline: float
) -> tuple[Path, ...] | None:
    """Discover existing ``.materialize-<scope>.lock`` files outside ``_RootLock(root)``.

    Returns ``None`` on deadline expiry or filesystem error so callers fail closed.
    """
    locks: list[Path] = []
    try:
        with os.scandir(root) as listing:
            checked = 0
            for entry in listing:
                if checked % _SCAN_CHECK_INTERVAL == 0 and monotonic() >= deadline:
                    return None
                checked += 1
                if not _SCOPED_LOCK_RE.fullmatch(entry.name):
                    continue
                lock_path = Path(entry.path)
                _reject_link(lock_path, description="managed runtime lock")
                locks.append(lock_path)
    except FileNotFoundError:
        return ()
    except OSError:
        return None
    return tuple(sorted(locks))


def _any_lock_path_held(
    locks: tuple[Path, ...],
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> bool:
    """Deadline-aware O(k) lock probe over pre-discovered lock paths; fails closed on expiry."""
    for idx, lock_path in enumerate(locks):
        if idx % 16 == 0 and monotonic() >= deadline:
            return True
        _reject_link(lock_path, description="managed runtime lock")
        try:
            if is_locked(lock_path):
                return True
        except OSError:
            return True
    return monotonic() >= deadline


def _read_observed_ledger(root: Path) -> dict[str, float]:
    path = root / _OBSERVED_LEDGER
    _assert_safe_descendant(root, path, description="managed debris observation ledger")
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
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return {}
    parsed: dict[str, float] = {}
    for key, value in entries.items():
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


def _write_observed_ledger(root: Path, entries: dict[str, float]) -> None:
    path = root / _OBSERVED_LEDGER
    _assert_safe_descendant(root, path, description="managed debris observation ledger")
    try:
        write_json_object_atomic(path, {"schema_version": 1, "entries": entries})
    except OSError as exc:
        _log.warning("unable to persist managed debris observation ledger %s: %s", path, exc)


def _remove_tree_bounded(
    target: Path,
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> bool:
    """Remove ``target`` bottom-up without following links, stopping cleanly at ``deadline``."""
    _reject_link(target, description="managed retention debris")
    try:
        orig_stat = target.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISDIR(orig_stat.st_mode):
        raise ManagedRuntimeError("managed retention debris target is not a directory")
    if monotonic() >= deadline:
        return False
    stack: list[tuple[Path, bool]] = [(target, False)]
    steps = 0
    while stack:
        current, expanded = stack.pop()
        if steps and steps % _SCAN_CHECK_INTERVAL == 0 and monotonic() >= deadline:
            return False
        if expanded:
            _rmdir_dir(current)
            steps += 1
            continue
        _reject_link(current, description="managed retention debris")
        stack.append((current, True))
        with os.scandir(current) as listing:
            for child in listing:
                if steps % _SCAN_CHECK_INTERVAL == 0 and monotonic() >= deadline:
                    return False
                child_path = Path(child.path)
                _reject_link(child_path, description="managed retention debris descendant")
                mode = child_path.lstat().st_mode
                if stat.S_ISDIR(mode):
                    stack.append((child_path, False))
                    steps += 1
                elif stat.S_ISREG(mode):
                    _unlink_file(child_path)
                    steps += 1
                else:
                    raise ManagedRuntimeError("managed retention debris contains a special file")
    return True


def _has_any_bucket_entries(
    root: Path, *, monotonic: Callable[[], float], deadline: float
) -> bool:
    for name in (_SWEEPING_DIR, ".deleting", ".staging", ".failed"):
        if monotonic() >= deadline:
            return False
        bucket = root / name
        try:
            _reject_link(bucket, description=f"managed {name} directory")
            info = bucket.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        try:
            with os.scandir(bucket) as listing:
                if next(listing, None) is not None:
                    return True
        except OSError:
            continue
    return False


def _drain_sweeping(
    root: Path,
    *,
    monotonic: Callable[[], float],
    deadline: float,
    max_entries: int,
    swept: list[Path],
) -> None:
    """Drain already-detached debris outside ``_RootLock(root)``."""
    sweeping = root / _SWEEPING_DIR
    try:
        _reject_link(sweeping, description="managed sweeping directory")
        info = sweeping.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    try:
        with os.scandir(sweeping) as listing:
            scanned = 0
            for entry in listing:
                if len(swept) >= max_entries or monotonic() >= deadline:
                    return
                if scanned % _SCAN_CHECK_INTERVAL == 0 and monotonic() >= deadline:
                    return
                scanned += 1
                if not _HEX32_RE.fullmatch(entry.name):
                    continue
                candidate = Path(entry.path)
                _assert_safe_descendant(root, candidate, description="managed sweeping debris")
                try:
                    completed = _remove_tree_bounded(
                        candidate, monotonic=monotonic, deadline=deadline
                    )
                except OSError as exc:
                    _log.warning("unable to drain claimed managed debris %s: %s", candidate, exc)
                    continue
                if completed:
                    swept.append(candidate)
                else:
                    return
    except OSError as exc:
        _log.warning("unable to scan managed sweeping directory %s: %s", sweeping, exc)


def _bounded_root_lock(
    root: Path, *, monotonic: Callable[[], float], deadline: float
) -> _RootLock:
    remaining = max(0.0, deadline - monotonic())
    return _RootLock(
        root,
        clock=monotonic,
        timeout=min(_ROOT_LOCK_MAX_WAIT_SECONDS, remaining),
    )


def _sweep_bucket(
    root: Path,
    bucket_name: str,
    *,
    min_age_seconds: float,
    require_no_scoped_locks: bool,
    now: float,
    monotonic: Callable[[], float],
    deadline: float,
    max_entries: int,
    observed: dict[str, float],
    observed_dirty: list[bool],
    swept: list[Path],
) -> None:
    if len(swept) >= max_entries or monotonic() >= deadline:
        return
    bucket = root / bucket_name
    try:
        _reject_link(bucket, description=f"managed {bucket_name} directory")
        info = bucket.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return

    candidates: list[Path] = []
    seen_keys: set[str] = set()
    scan_complete = True
    # Reserve half of the remaining sweep budget for reclaiming discovered debris and
    # stop scanning once enough aged candidates have been collected for this pass.
    scan_start = monotonic()
    remaining_budget = max(0.0, deadline - scan_start)
    scan_deadline = scan_start + (remaining_budget * 0.5)
    remaining_slots = max(1, max_entries - len(swept))
    try:
        with os.scandir(bucket) as listing:
            scanned = 0
            for entry in listing:
                if scanned > 0 and scanned % _SCAN_CHECK_INTERVAL == 0 and monotonic() >= scan_deadline:
                    scan_complete = False
                    break
                scanned += 1
                if not _HEX32_RE.fullmatch(entry.name):
                    continue
                candidate = Path(entry.path)
                _reject_link(candidate, description=f"managed {bucket_name} debris")
                key = f"{bucket_name}/{entry.name}"
                seen_keys.add(key)
                entered_at = observed.get(key)
                if entered_at is None:
                    # Unknown residence age: admit up to the bounded ledger capacity and retain.
                    if len(observed) < _MAX_OBSERVED_ENTRIES:
                        observed[key] = now
                        observed_dirty[0] = True
                    continue
                if now - entered_at < min_age_seconds:
                    continue
                candidates.append(candidate)
                if len(candidates) >= remaining_slots:
                    scan_complete = False
                    break
    except OSError as exc:
        _log.warning("unable to scan managed %s directory %s: %s", bucket_name, bucket, exc)
        return

    if scan_complete:
        prefix = f"{bucket_name}/"
        for stale_key in [k for k in observed if k.startswith(prefix) and k not in seen_keys]:
            del observed[stale_key]
            observed_dirty[0] = True

    if not candidates or monotonic() >= deadline:
        return

    # Discover scoped locks AFTER scanning .staging/ and OUTSIDE _RootLock(root).
    # materialize() always acquires its persistent .materialize-<scope>.lock BEFORE
    # creating a .staging/<uuid> directory, and scoped locks are never unlinked, so
    # every candidate's owner lock is already present in ``scoped_locks``.
    scoped_locks: tuple[Path, ...] = ()
    if require_no_scoped_locks:
        discovered = _discover_scoped_locks(root, monotonic=monotonic, deadline=deadline)
        if discovered is None:
            return
        scoped_locks = discovered
        if is_locked(root / ".materialize.lock") or _any_lock_path_held(
            scoped_locks, monotonic=monotonic, deadline=deadline
        ):
            return

    for candidate in sorted(candidates):
        if len(swept) >= max_entries or monotonic() >= deadline:
            return
        key = f"{bucket_name}/{candidate.name}"
        claimed: Path | None = None
        try:
            with _bounded_root_lock(root, monotonic=monotonic, deadline=deadline):
                if monotonic() >= deadline:
                    return
                if require_no_scoped_locks and _any_lock_path_held(
                    scoped_locks, monotonic=monotonic, deadline=deadline
                ):
                    return
                _assert_safe_descendant(
                    root, candidate, description=f"managed {bucket_name} debris"
                )
                try:
                    cand_info = candidate.lstat()
                except FileNotFoundError:
                    observed.pop(key, None)
                    observed_dirty[0] = True
                    continue
                if not stat.S_ISDIR(cand_info.st_mode):
                    continue
                entered_at = observed.get(key)
                if entered_at is None or now - entered_at < min_age_seconds:
                    continue
                sweeping_parent = _safe_directory(root, _SWEEPING_DIR)
                target = sweeping_parent / uuid.uuid4().hex
                _assert_safe_descendant(root, target, description="managed sweeping target")
                try:
                    os.replace(candidate, target)
                except FileNotFoundError:
                    observed.pop(key, None)
                    observed_dirty[0] = True
                    continue
                except OSError as exc:
                    _log.warning(
                        "unable to claim aged managed %s debris %s: %s",
                        bucket_name,
                        candidate,
                        exc,
                    )
                    continue
                claimed = target
                observed.pop(key, None)
                observed_dirty[0] = True
        except ManagedRuntimeLockTimeout:
            return

        # Remove detached debris completely outside _RootLock(root).
        if claimed is not None:
            try:
                completed = _remove_tree_bounded(
                    claimed, monotonic=monotonic, deadline=deadline
                )
            except OSError as exc:
                _log.warning(
                    "unable to sweep aged managed %s debris %s: %s",
                    bucket_name,
                    candidate,
                    exc,
                )
                continue
            if completed:
                swept.append(candidate)
            else:
                return


def sweep_managed_debris(
    root: Path,
    *,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    deleting_min_age: float = DELETING_MIN_AGE_SECONDS,
    staging_min_age: float = STAGING_MIN_AGE_SECONDS,
    failed_min_age: float = FAILED_MIN_AGE_SECONDS,
    max_entries: int = MAX_SWEEP_ENTRIES,
    budget_seconds: float = SWEEP_BUDGET_SECONDS,
) -> tuple[Path, ...]:
    """Reclaim aged, abandoned ``.deleting``, ``.staging``, and ``.failed`` debris.

    Scoped ``.materialize-*.lock`` files remain persistent and are never unlinked.
    Residence age is tracked by bucket-entry observation time in ``.sweep-observed.json``,
    so newly renamed backdated cells are conservatively retained until they age out.
    """
    if not root.exists():
        _reject_link(root, description="managed retention root")
        return ()
    safe_root = _ensure_safe_root(root)
    now = clock()
    if not isinstance(now, (int, float)) or not 0 < now < float("inf"):
        raise ManagedRuntimeError("managed retention clock is invalid")
    deadline = monotonic() + max(0.0, budget_seconds)
    if monotonic() >= deadline:
        return ()
    if not _has_any_bucket_entries(safe_root, monotonic=monotonic, deadline=deadline):
        return ()

    sweep_lock_path = safe_root / _SWEEP_LOCK_NAME
    _assert_safe_descendant(safe_root, sweep_lock_path, description="managed sweep lock")
    sweep_lock = SingleInstance(sweep_lock_path)
    if not sweep_lock.acquire():
        return ()
    try:
        swept: list[Path] = []
        _drain_sweeping(
            safe_root,
            monotonic=monotonic,
            deadline=deadline,
            max_entries=max_entries,
            swept=swept,
        )
        observed = _read_observed_ledger(safe_root)
        observed_dirty = [False]
        try:
            _sweep_bucket(
                safe_root,
                ".deleting",
                min_age_seconds=deleting_min_age,
                require_no_scoped_locks=False,
                now=now,
                monotonic=monotonic,
                deadline=deadline,
                max_entries=max_entries,
                observed=observed,
                observed_dirty=observed_dirty,
                swept=swept,
            )
            _sweep_bucket(
                safe_root,
                ".staging",
                min_age_seconds=staging_min_age,
                require_no_scoped_locks=True,
                now=now,
                monotonic=monotonic,
                deadline=deadline,
                max_entries=max_entries,
                observed=observed,
                observed_dirty=observed_dirty,
                swept=swept,
            )
            _sweep_bucket(
                safe_root,
                ".failed",
                min_age_seconds=failed_min_age,
                require_no_scoped_locks=False,
                now=now,
                monotonic=monotonic,
                deadline=deadline,
                max_entries=max_entries,
                observed=observed,
                observed_dirty=observed_dirty,
                swept=swept,
            )
        finally:
            if observed_dirty[0]:
                _write_observed_ledger(safe_root, observed)
        return tuple(swept)
    finally:
        sweep_lock.release()
