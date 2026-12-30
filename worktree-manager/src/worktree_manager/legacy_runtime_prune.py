"""Bounded, fail-closed automatic pruning of disposable legacy runtime artifacts.

Runs as a non-fatal post-update maintenance step in ``worktree-manager update``
and stays aligned with ``footprint_migration_state``'s disposable runtime
definitions. Never follows symlinks or Windows reparse points/junctions, never
unlinks persistent lock files or lease directories, never touches durable user
state or protected SSH carriers, and never removes active, leased, or
rollback-required generations.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .footprint_follow import _selector as read_footprint_selector
from .footprint_migration_copy import classify, indirect
from .footprint_migration_processes import Enumerator
from .footprint_migration_state import (
    APPLICATIONS,
    SHARED_ROOTS,
    SSH_CARRIERS,
    suite_root,
)
from .legacy_runtime_prune_caches import (
    PREPARATION_MIN_AGE_SECONDS,
    _prune_manager_caches,
)
from .legacy_runtime_prune_io import (
    VENDORED_TOOL_FILES,
    PruneSummary,
    _any_lock_held,
    _default_group_exists,
    _default_process_alive,
    _default_process_domain,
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
from .legacy_runtime_prune_managed import (
    FAILED_MIN_AGE_SECONDS,
    _drain_detached_dir,
    _prune_managed_runtime_root,
)
from .legacy_runtime_prune_launchers import (
    _is_candidate_in_use,
    _launcher_fingerprint,
    _prune_unused_tool_dir,
    _revalidate_launcher_fingerprint,
)
from .legacy_runtime_prune_slots import _prune_retired_version_slots
from .runtime_identity import running_payload_dir, runtime_scripts
from .self_install_runtime import load_runtime_installer

__all__ = [
    "DEFAULT_BUDGET_SECONDS",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_MIN_AGE_SECONDS",
    "FAILED_MIN_AGE_SECONDS",
    "LEGACY_VENV_PREFIXES",
    "PREPARATION_MIN_AGE_SECONDS",
    "PruneSummary",
    "VENDORED_TOOL_FILES",
    "prune_disposable_legacy_runtimes",
]

LEGACY_VENV_PREFIXES = (".venv.legacy-", "venv.legacy-", "current.legacy-")
DEFAULT_MAX_ENTRIES = 32
DEFAULT_BUDGET_SECONDS = 15.0
DEFAULT_MIN_AGE_SECONDS = 3600.0

_VERSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_PRUNE_LOCK_NAME = ".prune.lock"
_PRUNING_DIR = ".pruning"
_SNAPSHOT_PRUNE_LOCK_NAME = ".snapshot-prune.lock"
_SNAPSHOT_PRUNING_DIR = ".snapshot-pruning"


def _load_versioned_runtime() -> Any | None:
    try:
        scripts = runtime_scripts(Path(__file__).resolve().parent, running_payload_dir)
        return load_runtime_installer(scripts).runtime
    except (OSError, RuntimeError, ValueError, ImportError):
        return None


def _protected_snapshot_names(app_root: Path, state: _RunState) -> set[str] | None:
    """Return casefolded snapshot names still referenced by ``app_root``, or ``None``."""
    protected: set[str] = set()
    versions_dir = app_root / "versions"
    kind = classify(versions_dir)
    if kind in ("indirect", "other"):
        return None
    if kind == "directory":
        try:
            for entry in _iter_scandir_bounded(versions_dir, state):
                protected.add(entry.name.casefold())
            if state.budget_exhausted:
                return None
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
    if not os.path.lexists(snapshots_dir):
        return
    if not _is_contained_ordinary(state.home, snapshots_dir):
        state.skip(snapshots_dir, "indirect-path")
        return
    if classify(snapshots_dir) != "directory":
        return
    runtime = _load_versioned_runtime()
    if runtime is None:
        state.skip(snapshots_dir, "runtime-custody-unavailable")
        return
    pruning_dir = app_root / _SNAPSHOT_PRUNING_DIR
    with _try_hold_file_lock(app_root / _SNAPSHOT_PRUNE_LOCK_NAME, create=True) as owns_prune:
        if not owns_prune:
            state.skip(snapshots_dir, "active-prune-lock")
            return
        _drain_detached_dir(app_root, pruning_dir, state)
        if state.exhausted():
            return
        protected = _protected_snapshot_names(app_root, state)
        if protected is None:
            if not state.budget_exhausted:
                state.skip(snapshots_dir, "unverifiable-selectors")
            return
        candidates: list[str] = []
        try:
            for entry in _iter_scandir_bounded(snapshots_dir, state):
                name = entry.name
                if name.startswith(".") or name.casefold() in protected:
                    continue
                if not _VERSION_NAME_RE.fullmatch(name) or name.endswith("."):
                    continue
                candidate = snapshots_dir / name
                if indirect(candidate):
                    state.skip(candidate, "indirect-path")
                    continue
                if classify(candidate) != "directory":
                    continue
                latest = _latest_mtime(candidate, state)
                if latest is None or state.now - latest < state.min_age_seconds:
                    continue
                candidates.append(name)
        except OSError as exc:
            state.error(snapshots_dir, exc)
            return
        if state.budget_exhausted:
            return
        for name in sorted(candidates):
            if state.exhausted():
                return
            candidate = snapshots_dir / name
            snapshot_needles = (f"snapshots/{name}", f"snapshots\\{name}")
            fp_paths = (
                candidate,
                app_root / "versions",
                app_root / "current-version",
                app_root / "last-known-good",
                app_root / "payload-dir",
                app_root / "dev-claim.json",
            )
            before_fp = _stat_fingerprint(fp_paths)
            before_launchers = _launcher_fingerprint(app_root, state.home, state)
            if before_fp is None or before_launchers is None:
                if not state.budget_exhausted:
                    state.skip(candidate, "unverifiable-fingerprint")
                continue
            pre_protected = _protected_snapshot_names(app_root, state)
            if pre_protected is None or name.casefold() in pre_protected:
                continue
            pre_latest = _latest_mtime(candidate, state)
            if pre_latest is None or state.now - pre_latest < state.min_age_seconds:
                continue
            in_use = _is_candidate_in_use(app_root, candidate, snapshot_needles, state)
            if in_use is not None:
                if not state.budget_exhausted:
                    state.skip(candidate, in_use)
                continue
            detached: Path | None = None
            # Acquire construction, retention, selector-publication, and redirect-publication
            # ownership only for O(1) metadata revalidation and atomic detach.
            with ExitStack() as held:
                try:
                    install_ok = held.enter_context(
                        _try_hold_file_lock(app_root / ".install.lock", create=False)
                    )
                    if not install_ok:
                        state.skip(candidate, "active-install-lock")
                        continue
                    held.enter_context(runtime.construction_lease(snapshots_dir, name, timeout=0))
                    admitted = held.enter_context(runtime._cleanup_lease(app_root, name))
                    if not admitted:
                        state.skip(candidate, "active-runtime-lease")
                        continue
                    held.enter_context(
                        runtime._kernel_lease(
                            app_root, "redirects", kind="publication", shared=False, timeout=0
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
                _safe_remove_tree(app_root, detached, state, record_as=candidate)
        _remove_if_empty_dir(app_root, pruning_dir)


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
    names: list[str] = []
    try:
        for entry in _iter_scandir_bounded(app_root, state):
            folded = entry.name.casefold()
            if any(
                folded.startswith(prefix) and len(folded) > len(prefix)
                for prefix in LEGACY_VENV_PREFIXES
            ):
                names.append(entry.name)
    except OSError as exc:
        state.error(app_root, exc)
        return
    if state.budget_exhausted:
        return
    for name in sorted(names):
        if state.exhausted():
            return
        candidate = app_root / name
        if indirect(candidate):
            state.skip(candidate, "indirect-path")
            continue
        if classify(candidate) != "directory":
            continue
        latest = _latest_mtime(candidate, state)
        if latest is None or state.now - latest < state.min_age_seconds:
            continue
        before_launchers = _launcher_fingerprint(app_root, state.home, state)
        if before_launchers is None:
            if not state.budget_exhausted:
                state.skip(candidate, "unverifiable-fingerprint")
            continue
        in_use = _is_candidate_in_use(app_root, candidate, (candidate.name,), state)
        if in_use is not None:
            if not state.budget_exhausted:
                state.skip(candidate, in_use)
            continue
        with _try_hold_file_lock(app_root / ".install.lock", create=False) as install_ok:
            if not install_ok:
                state.skip(candidate, "active-install-lock")
                continue
            if not _revalidate_launcher_fingerprint(before_launchers, state):
                if not state.budget_exhausted:
                    state.skip(candidate, "state-changed-before-lock")
                continue
            _safe_remove_tree(app_root, candidate, state, allow_posix_venv_links=True)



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
        try:
            if pid <= 0 or state.process_alive(pid) or state.group_exists(pid):
                return True
        except OSError:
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
            if type(recorded_pid) is not int or recorded_pid <= 0:
                return True
            try:
                if state.process_alive(recorded_pid) or state.group_exists(recorded_pid):
                    return True
            except OSError:
                return True
    return False


class _DeadlineExceeded(RuntimeError):
    """Internal signal raised when a versioned_runtime callback exceeds the sweep deadline."""


def _protected_engine_versions(
    engine_root: Path, runtime: Any, state: _RunState
) -> set[str] | None:
    """Protect selectors, durable references, dev claims, live procs, and resolver fallback.

    Delegates to ``versioned_runtime._gc_protected_versions`` (which reads
    ``runtime-references.json`` and fails closed on invalid or transaction-pending
    references) and additionally preserves ``dev`` and the newest complete slot
    that the canonical resolver would select when selectors are unusable.
    """
    if _any_lock_held(engine_root / ".reference-transaction-leases", state):
        return None

    def check_deadline() -> None:
        if state.expired():
            raise _DeadlineExceeded()

    try:
        # Legacy agent-index/engine uses ``.venv`` as its compatibility link; also
        # check the default ``current`` link name in case one is present.
        canonical = runtime._gc_protected_versions(
            engine_root, None, True, ".venv", check=check_deadline
        )
        protected: set[str] = {str(v).casefold() for v in canonical}
        current_default = runtime.current_version(engine_root, runtime.CURRENT_LINK)
        if current_default:
            protected.add(str(current_default).casefold())
        protected.add("dev")
        versions = runtime.list_versions(engine_root, check=check_deadline)
        for candidate in reversed(versions):
            check_deadline()
            if (
                runtime.is_complete(engine_root, candidate)
                and runtime.slot_python(engine_root, candidate) is not None
            ):
                protected.add(str(candidate).casefold())
                break
        # Also keep explicit plain-text selectors even if their slot is absent/incomplete.
        for marker in ("current-version", "last-known-good"):
            value = _read_selector_text(engine_root / marker)
            if value:
                protected.add(value.casefold())
    except _DeadlineExceeded:
        return None
    except (OSError, ValueError, RuntimeError, _IndirectPathError):
        return None
    return protected


def _prune_legacy_index_engine(engine_root: Path, state: _RunState) -> None:
    """Prune retired legacy index-engine slots while preserving rollback and fallback slots."""
    if not os.path.lexists(engine_root):
        return
    if not _is_contained_ordinary(state.home, engine_root):
        state.skip(engine_root, "indirect-path")
        return
    if classify(engine_root) != "directory":
        return
    if _index_engine_has_live_process(engine_root, state):
        state.skip(engine_root, "live-engine-process")
        return
    runtime = _load_versioned_runtime()
    if runtime is None:
        state.skip(engine_root, "runtime-custody-unavailable")
        return
    versions_dir = engine_root / "versions"
    protected = _protected_engine_versions(engine_root, runtime, state)
    if protected is None:
        if not state.budget_exhausted:
            state.skip(engine_root, "unverifiable-selectors")
        return
    try:
        current = _read_selector_text(engine_root / "current-version")
    except (OSError, ValueError, _IndirectPathError):
        state.skip(engine_root, "unverifiable-selectors")
        return
    # Remove pre-versioned .venv / venv only once versions/<current> exists and no live
    # foreground engine process or launcher references it.
    has_current_slot = bool(
        current
        and _VERSION_NAME_RE.fullmatch(current)
        and classify(versions_dir / current) == "directory"
    )
    if has_current_slot:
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
            latest = _latest_mtime(legacy_venv, state)
            if latest is None or state.now - latest < state.min_age_seconds:
                continue
            launcher_root = engine_root.parent if engine_root.name == "engine" else engine_root
            before_launchers = _launcher_fingerprint(launcher_root, state.home, state)
            if before_launchers is None:
                if not state.budget_exhausted:
                    state.skip(legacy_venv, "unverifiable-fingerprint")
                continue
            legacy_needles = (
                f"{engine_root.name}/{legacy_name}",
                f"{engine_root.name}\\{legacy_name}",
            )
            in_use = _is_candidate_in_use(
                launcher_root,
                legacy_venv,
                legacy_needles,
                state,
                preversioned_venv_name=legacy_name,
            )
            if in_use is not None:
                if not state.budget_exhausted:
                    state.skip(legacy_venv, in_use)
                continue
            with ExitStack() as held:
                parent_ok = held.enter_context(
                    _try_hold_file_lock(launcher_root / ".install.lock", create=False)
                )
                if not parent_ok:
                    state.skip(legacy_venv, "active-install-lock")
                    continue
                if launcher_root != engine_root:
                    child_ok = held.enter_context(
                        _try_hold_file_lock(engine_root / ".install.lock", create=False)
                    )
                    if not child_ok:
                        state.skip(legacy_venv, "active-install-lock")
                        continue
                if not _revalidate_launcher_fingerprint(before_launchers, state):
                    if not state.budget_exhausted:
                        state.skip(legacy_venv, "state-changed-before-lock")
                    continue
                _safe_remove_tree(engine_root, legacy_venv, state, allow_posix_venv_links=True)
    if state.exhausted() or classify(versions_dir) != "directory":
        return
    # Keep the pruning lock and detach queue OUTSIDE ``versions/`` so
    # versioned_runtime.list_versions() / gc() / toss_incomplete() never see them as slots.
    pruning_dir = engine_root / _PRUNING_DIR
    with _try_hold_file_lock(engine_root / _PRUNE_LOCK_NAME, create=True) as owns_prune:
        if not owns_prune:
            state.skip(versions_dir, "active-prune-lock")
            return
        _drain_detached_dir(engine_root, pruning_dir, state, allow_posix_venv_links=True)
        if state.exhausted():
            return
        candidates: list[str] = []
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
                candidates.append(name)
        except OSError as exc:
            state.error(versions_dir, exc)
            return
        if state.budget_exhausted:
            return
        for name in sorted(candidates):
            if state.exhausted():
                return
            candidate = versions_dir / name
            # Collect protection evidence outside publication locks, then revalidate via
            # O(1) stat fingerprints while holding .install.lock and _cleanup_lease.
            launcher_root = engine_root.parent if engine_root.name == "engine" else engine_root
            fp_paths = (
                candidate,
                versions_dir,
                engine_root / "current-version",
                engine_root / "last-known-good",
                engine_root / ".venv",
                engine_root / "current",
                engine_root / "runtime-references.json",
                engine_root / "dev-claim.json",
                engine_root / "engine.pid",
                engine_root / "running-version.json",
                engine_root / ".reference-transaction-leases",
            )
            before_fp = _stat_fingerprint(fp_paths)
            before_launchers = _launcher_fingerprint(launcher_root, state.home, state)
            if before_fp is None or before_launchers is None:
                if not state.budget_exhausted:
                    state.skip(candidate, "unverifiable-fingerprint")
                continue
            if _index_engine_has_live_process(engine_root, state):
                state.skip(engine_root, "live-engine-process")
                return
            pre_protected = _protected_engine_versions(engine_root, runtime, state)
            if pre_protected is None or name.casefold() in pre_protected:
                continue
            in_use = _is_candidate_in_use(
                launcher_root,
                candidate,
                (f"versions/{name}", f"versions\\{name}"),
                state,
            )
            if in_use is not None:
                if not state.budget_exhausted:
                    state.skip(candidate, in_use)
                continue
            detached: Path | None = None
            with ExitStack() as held:
                try:
                    parent_ok = held.enter_context(
                        _try_hold_file_lock(launcher_root / ".install.lock", create=False)
                    )
                    if not parent_ok:
                        state.skip(candidate, "active-install-lock")
                        continue
                    if launcher_root != engine_root:
                        install_ok = held.enter_context(
                            _try_hold_file_lock(engine_root / ".install.lock", create=False)
                        )
                        if not install_ok:
                            state.skip(candidate, "active-install-lock")
                            continue
                    admitted = held.enter_context(runtime._cleanup_lease(engine_root, name))
                    if not admitted:
                        state.skip(candidate, "active-runtime-lease")
                        continue
                except (runtime.ConstructionTimeout, runtime.RetentionTimeout):
                    state.skip(candidate, "active-runtime-lease")
                    continue
                except OSError as exc:
                    state.error(candidate, exc)
                    continue
                if state.expired():
                    return
                if not _is_contained_ordinary(engine_root, candidate) or classify(candidate) != "directory":
                    continue
                if _any_lock_held(engine_root / ".reference-transaction-leases", state):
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
                if not _is_contained_ordinary(engine_root, pruning_dir):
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
                    engine_root,
                    detached,
                    state,
                    allow_posix_venv_links=True,
                    record_as=candidate,
                )
        _remove_if_empty_dir(engine_root, pruning_dir)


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
    group_exists: Callable[[int], bool] | None = None,
    domain_source: Callable[[], str | None] | None = None,
    process_enumerator: Enumerator | None = None,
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
        group_exists=group_exists if group_exists is not None else _default_group_exists,
        domain_source=domain_source if domain_source is not None else _default_process_domain,
        process_enumerator=process_enumerator,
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
        _prune_legacy_index_engine(home / ".agent-index" / "engine", state)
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
        if not state.exhausted() and app_root != home / ".agent-index" / "engine":
            _prune_retired_version_slots(
                app_root, state, load_runtime=_load_versioned_runtime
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
