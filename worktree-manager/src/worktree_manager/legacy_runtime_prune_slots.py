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
_PRUNE_LOCK_NAME = ".prune.lock"
_PRUNING_DIR = ".pruning"


class _DeadlineExceeded(RuntimeError):
    """Internal signal raised when a versioned_runtime callback exceeds the sweep deadline."""


def _running_version_protected(app_root: Path, state: _RunState) -> set[str] | None:
    """Return casefolded version names held by live ``running-version.json`` entries, or ``None``."""
    running = app_root / "running-version.json"
    if not os.path.lexists(running):
        return set()
    if indirect(running):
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
                protected.add(version.casefold())
        except OSError:
            return None
    return protected


def _protected_app_versions(
    app_root: Path, runtime: Any, state: _RunState,
) -> set[str] | None:
    """Collect every version slot that MUST survive 2-slot auto-retention; fail closed -> ``None``."""
    if _any_lock_held(app_root / ".reference-transaction-leases", state):
        return None
    running_protected = _running_version_protected(app_root, state)
    if running_protected is None:
        return None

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
        protected: set[str] = {str(v).casefold() for v in canonical}
        protected.update(running_protected)
        protected.add("dev")
        current = _read_selector_text(app_root / "current-version")
        if not current or not _VERSION_NAME_RE.fullmatch(current):
            return None
        if classify(app_root / "versions" / current) != "directory":
            return None
        if not runtime.is_complete(app_root, current):
            return None
        protected.add(current.casefold())
        lkg = _read_selector_text(app_root / "last-known-good")
        if lkg:
            protected.add(lkg.casefold())
        dev_claim = app_root / "dev-claim.json"
        if os.path.lexists(dev_claim):
            if indirect(dev_claim):
                return None
            claim_data = json.loads(dev_claim.read_text(encoding="utf-8"))
            if not isinstance(claim_data, dict):
                return None
            for field in ("previous_version", "selected_generation"):
                value = claim_data.get(field)
                if isinstance(value, str) and value:
                    protected.add(value.casefold())
        versions = runtime.list_versions(app_root, check=check_deadline)
        for candidate in reversed(versions):
            check_deadline()
            if (
                runtime.is_complete(app_root, candidate)
                and runtime.slot_python(app_root, candidate) is not None
            ):
                protected.add(str(candidate).casefold())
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
        protected = _protected_app_versions(app_root, runtime, state)
        if protected is None:
            if not state.budget_exhausted:
                state.skip(versions_dir, "unverifiable-selectors")
            return
        candidates: list[tuple[float, str]] = []
        try:
            for entry in _iter_scandir_bounded(versions_dir, state):
                name = entry.name
                if name.startswith(".") or name.casefold() in protected:
                    continue
                if not _VERSION_NAME_RE.fullmatch(name) or name.endswith("."):
                    continue
                candidate = versions_dir / name
                if indirect(candidate):
                    state.skip(candidate, "indirect-path")
                    continue
                if classify(candidate) != "directory":
                    continue
                latest = _latest_mtime(candidate, state)
                if latest is None or state.now - latest < state.min_age_seconds:
                    continue
                candidates.append((latest, name))
        except OSError as exc:
            state.error(versions_dir, exc)
            return
        if state.budget_exhausted or not candidates:
            return
        # Ensure ``versions/.construction-leases`` exists before capturing O(1)
        # ``versions_dir`` stat fingerprints so the first ``construction_lease``
        # acquisition does not mutate ``versions_dir`` mtime under lock.
        leases_dir = versions_dir / ".construction-leases"
        if not os.path.lexists(leases_dir):
            try:
                leases_dir.mkdir(exist_ok=True)
            except OSError as exc:
                state.error(versions_dir, exc)
                return
        elif not _is_contained_ordinary(app_root, leases_dir) or classify(leases_dir) != "directory":
            state.skip(versions_dir, "indirect-path")
            return
        for _mtime, name in sorted(candidates):
            if state.exhausted():
                return
            candidate = versions_dir / name
            fp_paths = (
                candidate,
                versions_dir,
                app_root / "current-version",
                app_root / "last-known-good",
                app_root / "current",
                app_root / "runtime-references.json",
                app_root / "dev-claim.json",
                app_root / "running-version.json",
                app_root / ".reference-transaction-leases",
            )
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
            pre_protected = _protected_app_versions(app_root, runtime, state)
            if pre_protected is None or name.casefold() in pre_protected:
                continue
            in_use = _is_candidate_in_use(
                app_root,
                candidate,
                (f"versions/{name}", f"versions\\{name}"),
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
                    held.enter_context(runtime.construction_lease(versions_dir, name, timeout=0))
                    admitted = held.enter_context(runtime._cleanup_lease(app_root, name))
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
