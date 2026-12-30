"""Bounded, fail-closed 2-slot auto-retention for application ``versions/`` directories.

After verified cutover, prunes retired unreferenced version slots beyond
``current-version`` and ``last-known-good`` while preserving ``dev``, active
``dev-claim.json`` references, durable ``runtime-references.json`` entries,
Tier-3 newest-complete fallback slots, active construction/retention/publication
leases, live processes, and launcher references.
"""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .footprint_migration_copy import classify, indirect
from .legacy_runtime_prune_io import (
    _any_lock_held,
    _IndirectPathError,
    _is_contained_ordinary,
    _iter_scandir_bounded,
    _latest_mtime,
    _read_selector_text,
    _remove_if_empty_dir,
    _RunState,
    _safe_remove_tree,
    _stat_fingerprint,
    _try_hold_file_lock,
)
from .legacy_runtime_prune_launchers import (
    _is_candidate_in_use,
    _launcher_fingerprint,
    _revalidate_launcher_fingerprint,
)
from .legacy_runtime_prune_managed import _drain_detached_dir

_VERSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_SHORT_SLOT_RE = re.compile(r"^~s-[0-9a-f]{24}$")
_PRUNE_LOCK_NAME = ".prune.lock"
_PRUNING_DIR = ".pruning"


def _resolve_logical_slot_dir(app_root: Path, version: str, runtime: Any) -> Path | None:
    """Resolve ``version`` to its validated physical directory (ordinary or ``~s-*`` short slot)."""
    try:
        slot = runtime._read_version_dir(app_root, version)
    except (OSError, ValueError, RuntimeError):
        return None
    if not isinstance(slot, Path) or indirect(slot) or classify(slot) != "directory":
        return None
    return slot


def _read_short_slot_logical_version(candidate: Path, runtime: Any) -> str | None:
    """Return the validated logical version bound to a ``~s-*`` physical slot, or ``None``."""
    try:
        reader = runtime._runtime_component("_short_runtime_slot")
        logical = reader.short_runtime_version_for_selection(candidate.absolute())
    except (OSError, ValueError, RuntimeError, AttributeError):
        return None
    return logical if isinstance(logical, str) and logical else None


class _DeadlineExceeded(RuntimeError):
    """Internal signal raised when a versioned_runtime callback exceeds the sweep deadline."""


def _is_ordinary_regular_file(path: Path) -> bool:
    """True iff ``path`` exists and is a non-link regular file (never a FIFO/device/dir)."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return stat.S_ISREG(info.st_mode)


def _slot_has_python(slot: Path, runtime: Any) -> bool:
    """True when ``slot`` (ordinary or ``~s-*``) contains a runnable venv interpreter."""
    subpaths: tuple[str, ...] = getattr(
        runtime, "SLOT_PYTHON_SUBPATHS", ("bin/python", "Scripts/python.exe"),
    )
    for rel in subpaths:
        for base in (slot / ".venv", slot):
            if base != slot and (indirect(base) or classify(base) != "directory"):
                continue
            candidate = base / rel
            if indirect(candidate.parent) or classify(candidate.parent) != "directory":
                continue
            try:
                # POSIX venv interpreters are commonly symlinks to the base Python binary,
                # while intermediate ``.venv`` and ``bin``/``Scripts`` dirs must stay ordinary.
                if candidate.is_file():
                    return True
            except OSError:
                continue
    return False


def _running_version_protected(app_root: Path, state: _RunState) -> set[str] | None:
    """Return raw version names held by live ``running-version.json`` entries, or ``None``."""
    running = app_root / "running-version.json"
    if not os.path.lexists(running):
        return set()
    if not _is_ordinary_regular_file(running):
        return None
    try:
        data: Any = json.loads(running.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = data if isinstance(data, list) else [data]
    protected: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            return None
        pid = item.get("pid")
        version = item.get("version")
        if type(pid) is not int or pid <= 0 or not isinstance(version, str) or not version:
            return None
        try:
            if state.process_alive(pid) or state.group_exists(pid):
                protected.add(version)
        except OSError:
            return None
    return protected


def _add_protected(protected: set[str], value: str, norm_version: Callable[[str], str]) -> None:
    protected.add(value.casefold())
    try:
        protected.add(norm_version(value).casefold())
    except (ValueError, TypeError):
        pass


def _is_protected_slot(
    phys_name: str, logical_name: str, protected: set[str], norm_version: Callable[[str], str],
) -> bool:
    if phys_name.casefold() in protected or logical_name.casefold() in protected:
        return True
    try:
        return norm_version(logical_name).casefold() in protected
    except (ValueError, TypeError):
        return False


def _protected_app_versions(
    app_root: Path, runtime: Any, state: _RunState,
) -> set[str] | None:
    """Collect every version slot that MUST survive 2-slot auto-retention; fail closed -> ``None``."""
    if _any_lock_held(app_root / ".reference-transaction-leases", state):
        return None
    # Validate selectors and metadata files as ordinary regular files BEFORE calling
    # ``runtime._gc_protected_versions()`` so a FIFO or non-regular file cannot block.
    for meta_name in ("runtime-references.json", "dev-claim.json", "running-version.json"):
        meta_path = app_root / meta_name
        if os.path.lexists(meta_path) and not _is_ordinary_regular_file(meta_path):
            return None
    try:
        current = _read_selector_text(app_root / "current-version")
        lkg = _read_selector_text(app_root / "last-known-good")
    except (OSError, ValueError, _IndirectPathError):
        return None
    if not current or not _VERSION_NAME_RE.fullmatch(current):
        return None
    try:
        current_slot = _resolve_logical_slot_dir(app_root, current, runtime)
        if current_slot is None or not runtime._complete_at(current_slot, current):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    running_protected = _running_version_protected(app_root, state)
    if running_protected is None:
        return None

    norm_version: Callable[[str], str] = getattr(runtime, "_norm_version", lambda v: v)

    def check_deadline() -> None:
        if state.expired():
            raise _DeadlineExceeded()

    try:
        # Process liveness is enforced via ``_running_version_protected()`` plus
        # ``_is_candidate_in_use()`` (backed by ``state.processes()``'s single
        # sweep-wide census), avoiding O(R*P) per-candidate PID re-enumeration.
        canonical = runtime._gc_protected_versions(
            app_root, None, False, runtime.CURRENT_LINK, check=check_deadline,
        )
        protected: set[str] = set()
        for value in canonical:
            _add_protected(protected, str(value), norm_version)
        for value in running_protected:
            _add_protected(protected, value, norm_version)
        protected.add("dev")
        _add_protected(protected, current, norm_version)
        if lkg:
            _add_protected(protected, lkg, norm_version)
        dev_claim = app_root / "dev-claim.json"
        if os.path.lexists(dev_claim):
            claim_data = json.loads(dev_claim.read_text(encoding="utf-8"))
            if not isinstance(claim_data, dict):
                return None
            for field in ("previous_version", "selected_generation"):
                value = claim_data.get(field)
                if isinstance(value, str) and value:
                    _add_protected(protected, value, norm_version)
        versions = runtime.list_versions(app_root, check=check_deadline, _read_short=True)
        for candidate in reversed(versions):
            check_deadline()
            cand_slot = _resolve_logical_slot_dir(app_root, candidate, runtime)
            if (
                cand_slot is not None
                and runtime._complete_at(cand_slot, candidate)
                and _slot_has_python(cand_slot, runtime)
            ):
                _add_protected(protected, str(candidate), norm_version)
                break
    except _DeadlineExceeded:
        return None
    except (OSError, ValueError, RuntimeError, _IndirectPathError):
        return None
    return protected


def _prune_retired_version_slots(
    app_root: Path,
    state: _RunState,
    *,
    load_runtime: Callable[[], Any | None],
) -> None:
    """Prune retired unreferenced slots beyond ``current-version`` + ``last-known-good``."""
    versions_dir = app_root / "versions"
    if not os.path.lexists(versions_dir):
        return
    if not _is_contained_ordinary(state.home, versions_dir):
        state.skip(versions_dir, "indirect-path")
        return
    if classify(versions_dir) != "directory":
        return
    runtime = load_runtime()
    if runtime is None:
        state.skip(versions_dir, "runtime-custody-unavailable")
        return
    pruning_dir = app_root / _PRUNING_DIR
    with _try_hold_file_lock(app_root / _PRUNE_LOCK_NAME, create=True) as owns_prune:
        if not owns_prune:
            state.skip(versions_dir, "active-prune-lock")
            return
        _drain_detached_dir(app_root, pruning_dir, state, allow_posix_venv_links=True)
        if state.exhausted():
            return
        shared_fp_paths = (
            versions_dir,
            app_root / "current-version",
            app_root / "last-known-good",
            app_root / "current",
            app_root / "runtime-references.json",
            app_root / "dev-claim.json",
            app_root / "running-version.json",
            app_root / ".reference-transaction-leases",
        )
        initial_shared_fp = _stat_fingerprint(shared_fp_paths)
        protected = _protected_app_versions(app_root, runtime, state)
        if protected is None or initial_shared_fp is None:
            if not state.budget_exhausted:
                state.skip(versions_dir, "unverifiable-selectors")
            return
        cached_shared_fp = initial_shared_fp
        norm_version: Callable[[str], str] = getattr(runtime, "_norm_version", lambda v: v)
        candidates: list[tuple[float, str, str]] = []
        try:
            for entry in _iter_scandir_bounded(versions_dir, state):
                phys_name = entry.name
                if phys_name.startswith("."):
                    continue
                candidate = versions_dir / phys_name
                if _SHORT_SLOT_RE.fullmatch(phys_name.casefold()):
                    if indirect(candidate):
                        state.skip(candidate, "indirect-path")
                        continue
                    if classify(candidate) != "directory":
                        continue
                    logical_name = _read_short_slot_logical_version(candidate, runtime)
                    if logical_name is None:
                        state.skip(candidate, "unverifiable-short-slot")
                        continue
                elif _VERSION_NAME_RE.fullmatch(phys_name) and not phys_name.endswith("."):
                    logical_name = phys_name
                else:
                    continue
                if _is_protected_slot(phys_name, logical_name, protected, norm_version):
                    continue
                if indirect(candidate):
                    state.skip(candidate, "indirect-path")
                    continue
                if classify(candidate) != "directory":
                    continue
                latest = _latest_mtime(candidate, state)
                if latest is None or state.now - latest < state.min_age_seconds:
                    continue
                candidates.append((latest, phys_name, logical_name))
        except OSError as exc:
            state.error(versions_dir, exc)
            return
        if state.budget_exhausted or not candidates:
            return
        for _mtime, phys_name, logical_name in sorted(candidates):
            if state.exhausted():
                return
            candidate = versions_dir / phys_name
            fp_paths = (candidate, *shared_fp_paths)
            before_fp = _stat_fingerprint(fp_paths)
            before_launchers = _launcher_fingerprint(app_root, state.home, state)
            if before_fp is None or before_launchers is None:
                if not state.budget_exhausted:
                    state.skip(candidate, "unverifiable-fingerprint")
                continue
            # Recheck age AFTER capturing before_fp so a slot refreshed before
            # the fingerprint cannot bypass ``min_age_seconds``.
            pre_latest = _latest_mtime(candidate, state)
            if pre_latest is None or state.now - pre_latest < state.min_age_seconds:
                continue
            # Only recompute the protected set when selectors/versions/metadata changed.
            current_shared_fp = before_fp[1:]
            if current_shared_fp != cached_shared_fp:
                refreshed = _protected_app_versions(app_root, runtime, state)
                if refreshed is None:
                    continue
                protected = refreshed
                cached_shared_fp = current_shared_fp
            if _is_protected_slot(phys_name, logical_name, protected, norm_version):
                continue
            needles = (
                (f"versions/{phys_name}", f"versions\\{phys_name}")
                if phys_name == logical_name
                else (
                    f"versions/{phys_name}",
                    f"versions\\{phys_name}",
                    f"versions/{logical_name}",
                    f"versions\\{logical_name}",
                )
            )
            in_use = _is_candidate_in_use(
                app_root,
                candidate,
                needles,
                state,
                exact_component=True,
            )
            if in_use is not None:
                if not state.budget_exhausted:
                    state.skip(candidate, in_use)
                continue
            detached: Path | None = None
            with ExitStack() as held:
                try:
                    install_ok = held.enter_context(
                        _try_hold_file_lock(app_root / ".install.lock", create=False)
                    )
                    if not install_ok:
                        state.skip(candidate, "active-install-lock")
                        continue
                    admitted = held.enter_context(runtime._cleanup_lease(app_root, logical_name))
                    if not admitted:
                        state.skip(candidate, "active-runtime-lease")
                        continue
                    held.enter_context(
                        runtime._kernel_lease(
                            app_root, "redirects", kind="publication", shared=False, timeout=0,
                        )
                    )
                except (runtime.ConstructionTimeout, runtime.RetentionTimeout):
                    state.skip(candidate, "active-runtime-lease")
                    continue
                except OSError as exc:
                    state.error(candidate, exc)
                    continue
                if state.expired():
                    return
                if not _is_contained_ordinary(app_root, candidate) or classify(candidate) != "directory":
                    continue
                if _any_lock_held(app_root / ".reference-transaction-leases", state):
                    state.skip(candidate, "active-reference-transaction")
                    continue
                after_fp = _stat_fingerprint(fp_paths)
                if (
                    after_fp is None
                    or after_fp != before_fp
                    or not _revalidate_launcher_fingerprint(before_launchers, state)
                ):
                    if not state.budget_exhausted:
                        state.skip(candidate, "state-changed-before-lock")
                    continue
                if not os.path.lexists(pruning_dir):
                    pruning_dir.mkdir(exist_ok=True)
                if not _is_contained_ordinary(app_root, pruning_dir):
                    state.skip(pruning_dir, "indirect-path")
                    return
                target = pruning_dir / uuid.uuid4().hex
                try:
                    os.replace(candidate, target)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    state.error(candidate, exc)
                    continue
                detached = target
            if detached is not None:
                _safe_remove_tree(
                    app_root,
                    detached,
                    state,
                    allow_posix_venv_links=True,
                    record_as=candidate,
                )
        _remove_if_empty_dir(app_root, pruning_dir)
