"""Bounded, fail-closed automatic sweep for abandoned managed-runtime debris."""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .managed_runtime import (
    ManagedRuntimeError,
    _assert_safe_descendant,
    _ensure_safe_root,
    _reject_link,
    _RootLock,
)
from .single_instance import is_locked

DELETING_MIN_AGE_SECONDS = 3600.0
STAGING_MIN_AGE_SECONDS = 3600.0
FAILED_MIN_AGE_SECONDS = 86400.0
MAX_SWEEP_ENTRIES = 16
SWEEP_BUDGET_SECONDS = 10.0

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SCOPED_LOCK_RE = re.compile(r"^\.materialize-([0-9a-f]{16})\.lock$")

_log = logging.getLogger("agent-dispatch.companion")


def _entry_latest_mtime(path: Path) -> float | None:
    """Latest mtime of ``path`` and its direct children without following links."""
    try:
        _reject_link(path, description="managed retention debris")
        info = path.lstat()
    except FileNotFoundError:
        return None
    latest = info.st_mtime
    if stat.S_ISDIR(info.st_mode):
        try:
            with os.scandir(path) as listing:
                for child in listing:
                    try:
                        child_path = Path(child.path)
                        _reject_link(child_path, description="managed retention debris child")
                        child_mtime = child_path.lstat().st_mtime
                    except FileNotFoundError:
                        continue
                    if child_mtime > latest:
                        latest = child_mtime
        except FileNotFoundError:
            return None
    return latest


def _materialize_locks(root: Path, *, include_root_lock: bool) -> list[Path]:
    locks: list[Path] = []
    try:
        with os.scandir(root) as listing:
            for entry in listing:
                name = entry.name
                if name == ".materialize.lock":
                    if include_root_lock:
                        locks.append(Path(entry.path))
                elif _SCOPED_LOCK_RE.fullmatch(name):
                    locks.append(Path(entry.path))
    except FileNotFoundError:
        return []
    return sorted(locks)


def _any_materialize_lock_held(root: Path, *, include_root_lock: bool) -> bool:
    for lock_path in _materialize_locks(root, include_root_lock=include_root_lock):
        _reject_link(lock_path, description="managed runtime lock")
        try:
            if is_locked(lock_path):
                return True
        except OSError:
            return True
    return False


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


def _remove_tree_bounded(
    target: Path,
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> bool:
    """Remove ``target`` bottom-up without following links, stopping cleanly at ``deadline``.

    Returns ``True`` when ``target`` is completely removed, or ``False`` when the
    wall-clock budget expired mid-tree (preserving its original mtime so the next
    sweep continues draining it promptly).
    """
    _reject_link(target, description="managed retention debris")
    try:
        orig_stat = target.lstat()
        orig_times = (orig_stat.st_atime, orig_stat.st_mtime)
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
        if steps and steps % 256 == 0 and monotonic() >= deadline:
            try:
                os.utime(target, orig_times)
            except OSError:
                pass
            return False
        if expanded:
            _rmdir_dir(current)
            steps += 1
            continue
        _reject_link(current, description="managed retention debris")
        stack.append((current, True))
        with os.scandir(current) as listing:
            children = list(listing)
        for child in children:
            child_path = Path(child.path)
            _reject_link(child_path, description="managed retention debris descendant")
            mode = child_path.lstat().st_mode
            if stat.S_ISDIR(mode):
                stack.append((child_path, False))
            elif stat.S_ISREG(mode):
                _unlink_file(child_path)
                steps += 1
                if steps % 256 == 0 and monotonic() >= deadline:
                    try:
                        os.utime(target, orig_times)
                    except OSError:
                        pass
                    return False
            else:
                raise ManagedRuntimeError("managed retention debris contains a special file")
    return True


def _sweep_directory_bucket(
    root: Path,
    bucket_name: str,
    *,
    min_age_seconds: float,
    require_no_scoped_locks: bool,
    now: float,
    monotonic: Callable[[], float],
    deadline: float,
    max_entries: int,
    swept: list[Path],
) -> None:
    bucket = root / bucket_name
    try:
        _reject_link(bucket, description=f"managed {bucket_name} directory")
        info = bucket.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    if require_no_scoped_locks and _any_materialize_lock_held(root, include_root_lock=True):
        return
    try:
        with os.scandir(bucket) as listing:
            names = sorted(
                entry.name for entry in listing if _HEX32_RE.fullmatch(entry.name)
            )
    except OSError:
        return
    for name in names:
        if len(swept) >= max_entries or monotonic() >= deadline:
            return
        candidate = bucket / name
        latest = _entry_latest_mtime(candidate)
        if latest is None or now - latest < min_age_seconds:
            continue
        with _RootLock(root):
            if require_no_scoped_locks and _any_materialize_lock_held(
                root, include_root_lock=False
            ):
                return
            _assert_safe_descendant(root, candidate, description=f"managed {bucket_name} debris")
            latest_locked = _entry_latest_mtime(candidate)
            if latest_locked is None or now - latest_locked < min_age_seconds:
                continue
            if not candidate.is_dir():
                continue
            try:
                completed = _remove_tree_bounded(
                    candidate, monotonic=monotonic, deadline=deadline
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


def _sweep_stale_scoped_locks(
    root: Path,
    *,
    min_age_seconds: float,
    now: float,
    monotonic: Callable[[], float],
    deadline: float,
    max_entries: int,
    swept: list[Path],
) -> None:
    for lock_path in _materialize_locks(root, include_root_lock=False):
        if len(swept) >= max_entries or monotonic() >= deadline:
            return
        match = _SCOPED_LOCK_RE.fullmatch(lock_path.name)
        if match is None:
            continue
        scope = match.group(1)
        if any(os.path.lexists(root / layout / scope) for layout in ("c", "cells")):
            continue
        latest = _entry_latest_mtime(lock_path)
        if latest is None or now - latest < min_age_seconds:
            continue
        try:
            if is_locked(lock_path):
                continue
        except OSError:
            continue
        with _RootLock(root):
            if any(os.path.lexists(root / layout / scope) for layout in ("c", "cells")):
                continue
            _assert_safe_descendant(root, lock_path, description="managed scoped lock")
            try:
                info = lock_path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            if now - info.st_mtime < min_age_seconds:
                continue
            try:
                if is_locked(lock_path):
                    continue
            except OSError:
                continue
            owner_path = lock_path.with_suffix(lock_path.suffix + ".owner")
            if os.path.lexists(owner_path):
                _assert_safe_descendant(root, owner_path, description="managed scoped lock owner")
                try:
                    owner_info = owner_path.lstat()
                    if stat.S_ISREG(owner_info.st_mode) and owner_info.st_nlink == 1:
                        owner_path.unlink()
                except OSError:
                    pass
            try:
                lock_path.unlink()
            except OSError as exc:
                _log.warning("unable to sweep stale managed lock %s: %s", lock_path, exc)
                continue
            swept.append(lock_path)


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
    """Reclaim aged, abandoned ``.deleting``, ``.staging``, ``.failed`` and lock debris."""
    if not root.exists():
        _reject_link(root, description="managed retention root")
        return ()
    safe_root = _ensure_safe_root(root)
    now = clock()
    if not isinstance(now, (int, float)) or not 0 < now < float("inf"):
        raise ManagedRuntimeError("managed retention clock is invalid")
    deadline = monotonic() + max(0.0, budget_seconds)
    swept: list[Path] = []
    _sweep_directory_bucket(
        safe_root,
        ".deleting",
        min_age_seconds=deleting_min_age,
        require_no_scoped_locks=False,
        now=now,
        monotonic=monotonic,
        deadline=deadline,
        max_entries=max_entries,
        swept=swept,
    )
    _sweep_directory_bucket(
        safe_root,
        ".staging",
        min_age_seconds=staging_min_age,
        require_no_scoped_locks=True,
        now=now,
        monotonic=monotonic,
        deadline=deadline,
        max_entries=max_entries,
        swept=swept,
    )
    _sweep_directory_bucket(
        safe_root,
        ".failed",
        min_age_seconds=failed_min_age,
        require_no_scoped_locks=False,
        now=now,
        monotonic=monotonic,
        deadline=deadline,
        max_entries=max_entries,
        swept=swept,
    )
    _sweep_stale_scoped_locks(
        safe_root,
        min_age_seconds=staging_min_age,
        now=now,
        monotonic=monotonic,
        deadline=deadline,
        max_entries=max_entries,
        swept=swept,
    )
    return tuple(swept)
