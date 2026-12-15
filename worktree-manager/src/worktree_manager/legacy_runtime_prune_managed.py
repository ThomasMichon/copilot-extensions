"""Dispatch managed-runtime debris and legacy cell pruning for Worktree Manager."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
_MAX_OBSERVED_ENTRIES = 4096
_MAX_METADATA_BYTES = 4 * 1024 * 1024
_MAX_FINGERPRINT_PATHS = 256

_RECEIPT_NAME = ".agent-dispatch-managed-runtime.json"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_SCOPED_LOCK_RE = re.compile(r"^\.materialize-([0-9a-f]{16})\.lock$")
_OBSERVED_LEDGER = ".sweep-observed.json"
_OBSERVED_KEY_RE = re.compile(r"^\.(?:deleting|staging|failed)/[0-9a-f]{32}$")
_SWEEP_LOCK_NAME = ".sweep.lock"
_SWEEPING_DIR = ".sweeping"

_StatTuple = tuple[int, int, int, int]


@dataclass(frozen=True)
class _ProtectionSnapshot:
    """Unlocked retention evidence plus bounded stat fingerprints for O(1) lock revalidation."""

    protected: set[str]
    fingerprints: tuple[tuple[Path, _StatTuple | None], ...]
    scoped_locks: tuple[Path, ...]


def _cell_key(path: Path | str) -> str:
    raw = str(path)
    if raw.startswith(("\\\\?\\UNC\\", "//?/UNC/")):
        raw = "\\\\" + raw[8:]
    elif raw.startswith(("\\\\?\\", "//?/")):
        raw = raw[4:]
    return os.path.normcase(os.path.abspath(raw))


def _stat_signature(path: Path) -> _StatTuple | None:
    if indirect(path):
        raise OSError(f"indirect metadata path: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _fingerprints_unchanged(
    snapshot: _ProtectionSnapshot,
    state: _RunState,
    *,
    exclude_lock: Path | None = None,
) -> bool:
    """Deadline-aware O(1) revalidation under locks without directory walks."""
    excluded = _cell_key(exclude_lock) if exclude_lock is not None else None
    for idx, (path, expected) in enumerate(snapshot.fingerprints):
        if idx % 16 == 0 and state.expired():
            return False
        try:
            if _stat_signature(path) != expected:
                return False
        except OSError:
            return False
    for idx, lock_path in enumerate(snapshot.scoped_locks):
        if idx % 16 == 0 and state.expired():
            return False
        if excluded is not None and _cell_key(lock_path) == excluded:
            continue
        if _is_file_locked(lock_path):
            return False
    return not state.expired()


def _read_bounded_json_dict(path: Path) -> dict[str, Any] | None:
    if indirect(path):
        return None
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > _MAX_METADATA_BYTES
        ):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_reference_cells(reference: object) -> set[str] | None:
    if not isinstance(reference, dict):
        return None
    items = reference.get("cells")
    if not isinstance(items, list) or not items:
        return None
    cells: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            return None
        cell = item.get("cell")
        if not isinstance(cell, str) or not cell:
            return None
        cells.add(_cell_key(cell))
    return cells


def _extract_snapshot_cells(snapshot: object) -> set[str] | None:
    if not isinstance(snapshot, dict):
        return None
    runtimes = snapshot.get("runtimes")
    if not isinstance(runtimes, list) or not runtimes:
        return None
    cells: set[str] = set()
    for runtime in runtimes:
        if not isinstance(runtime, dict):
            return None
        cell = runtime.get("cell")
        if not isinstance(cell, str) or not cell:
            return None
        cells.add(_cell_key(cell))
    return cells


def _record_fingerprint(
    tracked: dict[str, tuple[Path, _StatTuple | None]], path: Path
) -> bool:
    key = _cell_key(path)
    if key in tracked:
        return True
    if len(tracked) >= _MAX_FINGERPRINT_PATHS:
        return False
    try:
        sig = _stat_signature(path)
    except OSError:
        return False
    tracked[key] = (path, sig)
    return True


def _collect_receipt_dir_cells(
    receipt_dir: Path,
    state: _RunState,
    *,
    include_launch_receipts: bool,
    tracked: dict[str, tuple[Path, _StatTuple | None]],
) -> set[str] | None:
    """Protect cells pinned by transition-group (all domains) and launch (local domain) receipts."""
    if not receipt_dir.is_absolute():
        return None
    if not _record_fingerprint(tracked, receipt_dir):
        return None
    kind = classify(receipt_dir)
    if kind == "missing":
        return set()
    if kind != "directory":
        return None
    protected: set[str] = set()
    try:
        for entry in _iter_scandir_bounded(receipt_dir, state):
            name = entry.name
            if not name.endswith(".json"):
                continue
            path = Path(entry.path)
            if indirect(path) or not entry.is_file(follow_symlinks=False):
                return None
            is_transition_group = name.endswith(".managed-transition-group.json")
            if not is_transition_group and not include_launch_receipts:
                continue
            if not _record_fingerprint(tracked, path):
                return None
            if is_transition_group:
                record = _read_bounded_json_dict(path)
                if record is None:
                    return None
                for field in ("selected", "rollback", "pending"):
                    value = record.get(field)
                    if value is None and field != "selected":
                        continue
                    if not isinstance(value, dict):
                        return None
                    for raw_snapshot in value.values():
                        cells = _extract_snapshot_cells(raw_snapshot)
                        if cells is None:
                            return None
                        protected.update(cells)
                continue
            if name.endswith(".managed-launch.json"):
                record = _read_bounded_json_dict(path)
                if record is None:
                    return None
                cells = _extract_snapshot_cells(record.get("managed_snapshot"))
                if cells is None:
                    return None
                protected.update(cells)
                continue
            record = _read_bounded_json_dict(path)
            if record is None:
                return None
            if "managed_snapshot" in record:
                cells = _extract_snapshot_cells(record.get("managed_snapshot"))
                if cells is None:
                    return None
                protected.update(cells)
        if state.budget_exhausted:
            return None
    except OSError:
        return None
    return protected


def _collect_protection_snapshot(
    mr_root: Path, state: _RunState
) -> _ProtectionSnapshot | None:
    """Scan retention records and receipts OUTSIDE ``.materialize.lock``; fail closed.

    Matches Dispatch's ``ManagedRuntimeRetention._still_unreferenced()``:
    - Protects every ``selected`` and ``rollback`` cell in ``.retention/selections``.
    - Protects cells of live, foreign-domain, or surviving-process-group leases.
    - Collects transition-group receipt directories across ALL domains (so cross-domain
      transition snapshots survive reboots), while domain-gating launch/process receipts.
    - Captures stat fingerprints of every visited directory and metadata file so the
      brief ``.materialize.lock`` hold revalidates in O(1) without directory walks.
    """
    tracked: dict[str, tuple[Path, _StatTuple | None]] = {}
    retention_dir = mr_root / ".retention"
    if not _record_fingerprint(tracked, retention_dir):
        return None

    scoped_locks: list[Path] = []
    try:
        for entry in _iter_scandir_bounded(mr_root, state):
            if _SCOPED_LOCK_RE.fullmatch(entry.name):
                if len(scoped_locks) >= _MAX_FINGERPRINT_PATHS:
                    return None
                scoped_locks.append(Path(entry.path))
        if state.budget_exhausted:
            return None
    except OSError:
        return None

    kind = classify(retention_dir)
    if kind == "missing":
        return _ProtectionSnapshot(
            protected=set(),
            fingerprints=tuple(tracked.values()),
            scoped_locks=tuple(sorted(scoped_locks)),
        )
    if kind != "directory":
        return None
    try:
        for entry in _iter_scandir_bounded(retention_dir, state):
            if entry.name not in ("leases", "selections") or classify(Path(entry.path)) != "directory":
                return None
        if state.budget_exhausted:
            return None
    except OSError:
        return None

    protected: set[str] = set()
    all_receipt_dirs: set[Path] = set()
    local_receipt_dirs: set[Path] = set()
    local_domain: str | None = None
    domain_resolved = False

    def get_local_domain() -> str | None:
        nonlocal local_domain, domain_resolved
        if not domain_resolved:
            local_domain = state.domain_source()
            domain_resolved = True
        return local_domain

    # 1. Durable selections (selected + rollback pins).
    selections_dir = retention_dir / "selections"
    if not _record_fingerprint(tracked, selections_dir):
        return None
    if classify(selections_dir) == "directory":
        try:
            for entry in _iter_scandir_bounded(selections_dir, state):
                path = Path(entry.path)
                if not _record_fingerprint(tracked, path):
                    return None
                record = _read_bounded_json_dict(path)
                if record is None:
                    return None
                scope = record.get("scope")
                if not isinstance(scope, dict):
                    return None
                selected_cells = _extract_reference_cells(record.get("selected"))
                if selected_cells is None:
                    return None
                protected.update(selected_cells)
                rollback = record.get("rollback")
                if rollback is not None:
                    rollback_cells = _extract_reference_cells(rollback)
                    if rollback_cells is None:
                        return None
                    protected.update(rollback_cells)
                receipt_dir = scope.get("receipt_dir")
                if not isinstance(receipt_dir, str) or not receipt_dir.strip():
                    return None
                receipt_path = Path(receipt_dir)
                all_receipt_dirs.add(receipt_path)
                if scope.get("domain") == get_local_domain():
                    local_receipt_dirs.add(receipt_path)
            if state.budget_exhausted:
                return None
        except OSError:
            return None

    # 2. Active, foreign-domain, or surviving-process-group leases.
    leases_dir = retention_dir / "leases"
    if not _record_fingerprint(tracked, leases_dir):
        return None
    if classify(leases_dir) == "directory":
        try:
            for entry in _iter_scandir_bounded(leases_dir, state):
                path = Path(entry.path)
                if not _record_fingerprint(tracked, path):
                    return None
                record = _read_bounded_json_dict(path)
                if record is None:
                    return None
                scope = record.get("scope")
                holder = record.get("holder")
                if not isinstance(scope, dict) or not isinstance(holder, dict):
                    return None
                domain = holder.get("domain")
                pid = holder.get("pid")
                if not isinstance(domain, str) or not domain or type(pid) is not int or pid <= 0:
                    return None
                receipt_dir = scope.get("receipt_dir")
                if not isinstance(receipt_dir, str) or not receipt_dir.strip():
                    return None
                lease_receipt_path = Path(receipt_dir)
                all_receipt_dirs.add(lease_receipt_path)
                current_domain = get_local_domain()
                foreign = not current_domain or domain != current_domain
                if foreign:
                    lease_cells = _extract_reference_cells(record.get("reference"))
                    if lease_cells is None:
                        return None
                    protected.update(lease_cells)
                else:
                    try:
                        live = state.process_alive(pid) or state.group_exists(pid)
                    except OSError:
                        return None
                    if live:
                        lease_cells = _extract_reference_cells(record.get("reference"))
                        if lease_cells is None:
                            return None
                        protected.update(lease_cells)
                    local_receipt_dirs.add(lease_receipt_path)
            if state.budget_exhausted:
                return None
        except OSError:
            return None

    # 3. Transition-group receipts (all domains) and launch/process receipts (local domain).
    for receipt_path in sorted(all_receipt_dirs):
        if state.expired():
            return None
        dir_cells = _collect_receipt_dir_cells(
            receipt_path,
            state,
            include_launch_receipts=(receipt_path in local_receipt_dirs),
            tracked=tracked,
        )
        if dir_cells is None:
            return None
        protected.update(dir_cells)

    return _ProtectionSnapshot(
        protected=protected,
        fingerprints=tuple(tracked.values()),
        scoped_locks=tuple(sorted(scoped_locks)),
    )


def _cell_is_reclaimable_schema(cell_dir: Path) -> bool:
    """Preserve schema_version == 1 legacy cells and unreadable/missing receipts."""
    receipt = _read_bounded_json_dict(cell_dir / _RECEIPT_NAME)
    if receipt is None:
        return False
    schema = receipt.get("schema_version")
    return type(schema) is int and schema == 2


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
    """Detach and remove unreferenced legacy cells without walking directories under locks."""
    snapshot = _collect_protection_snapshot(mr_root, state)
    if snapshot is None:
        if not state.budget_exhausted:
            state.skip(mr_root, "unverifiable-retention-metadata")
        return
    sweeping = mr_root / _SWEEPING_DIR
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
                if _cell_key(cell_dir) in snapshot.protected:
                    state.skip(cell_dir, "protected-managed-cell")
                    continue
                if not _cell_is_reclaimable_schema(cell_dir):
                    state.skip(cell_dir, "unreclaimable-cell-receipt")
                    continue
                latest = _latest_mtime(cell_dir, state)
                if latest is None or state.now - latest < state.min_age_seconds:
                    continue
                try:
                    cell_sig = _stat_signature(cell_dir)
                    receipt_sig = _stat_signature(cell_dir / _RECEIPT_NAME)
                except OSError:
                    continue
                if cell_sig is None or receipt_sig is None:
                    continue
                # Hold both per-owner and root locks nonblockingly through detach so no
                # Dispatch caller that passed _legacy_lock_handshake() can acquire the
                # owner lock and start reading ``cell_dir`` concurrently with os.replace().
                # Because both acquisitions are strictly nonblocking, no lock-order
                # deadlock is possible; tree deletion still runs outside both locks.
                scope_lock = mr_root / f".materialize-{owner_name}.lock"
                detached: Path | None = None
                if not os.path.lexists(sweeping):
                    sweeping.mkdir(exist_ok=True)
                if not _is_contained_ordinary(mr_root, sweeping):
                    state.skip(sweeping, "indirect-path")
                    return
                with _try_hold_file_lock(scope_lock, create=True) as scope_ok:
                    if not scope_ok:
                        state.skip(cell_dir, "active-materialize-lock")
                        break
                    with _try_hold_file_lock(
                        mr_root / ".materialize.lock", create=True
                    ) as root_ok:
                        if not root_ok:
                            state.skip(cell_dir, "active-materialize-lock")
                            return
                        if state.expired():
                            return
                        if not _fingerprints_unchanged(
                            snapshot, state, exclude_lock=scope_lock
                        ):
                            state.skip(mr_root, "retention-metadata-changed")
                            return
                        try:
                            if (
                                _stat_signature(cell_dir) != cell_sig
                                or _stat_signature(cell_dir / _RECEIPT_NAME) != receipt_sig
                            ):
                                continue
                        except OSError:
                            continue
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
    """Sweep aged managed-runtime debris and (on new footprint) detached unreferenced cells."""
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
                scan_complete = True
                # Reserve half of the remaining budget for reclaiming discovered debris and
                # stop scanning once enough aged candidates fill this pass's entry cap.
                scan_start = state.monotonic()
                scan_deadline = scan_start + max(0.0, (state.deadline - scan_start) * 0.5)
                remaining_slots = max(1, state.max_entries - len(state.removed))
                try:
                    with os.scandir(bucket) as listing:
                        scanned = 0
                        for entry in listing:
                            if scanned > 0 and scanned % 64 == 0 and state.monotonic() >= scan_deadline:
                                scan_complete = False
                                break
                            scanned += 1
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
                                if len(observed) < _MAX_OBSERVED_ENTRIES:
                                    observed[key] = state.now
                                    observed_dirty = True
                                continue
                            if state.now - entered_at >= min_age:
                                eligible.append(candidate)
                                if len(eligible) >= remaining_slots:
                                    scan_complete = False
                                    break
                except OSError as exc:
                    state.error(bucket, exc)
                    continue
                if scan_complete:
                    prefix = f"{bucket_name}/"
                    for stale_key in [
                        k for k in observed if k.startswith(prefix) and k not in seen_keys
                    ]:
                        del observed[stale_key]
                        observed_dirty = True
                if not eligible or state.exhausted():
                    continue
                sweeping = mr_root / _SWEEPING_DIR
                for candidate in sorted(eligible):
                    if state.exhausted():
                        return
                    key = f"{bucket_name}/{candidate.name}"
                    if not os.path.lexists(sweeping):
                        sweeping.mkdir(exist_ok=True)
                    if not _is_contained_ordinary(mr_root, sweeping):
                        state.skip(sweeping, "indirect-path")
                        return
                    scoped_before: tuple[Path, ...] = ()
                    if needs_no_scoped:
                        found_locks: list[Path] = []
                        try:
                            for entry in _iter_scandir_bounded(mr_root, state):
                                if _SCOPED_LOCK_RE.fullmatch(entry.name):
                                    if len(found_locks) >= _MAX_FINGERPRINT_PATHS:
                                        state.skip(candidate, "scoped-lock-cap-exceeded")
                                        found_locks = []
                                        break
                                    found_locks.append(Path(entry.path))
                            else:
                                scoped_before = tuple(found_locks)
                        except OSError:
                            continue
                        if state.budget_exhausted:
                            return
                        if len(found_locks) == 0 and any(
                            s.get("path") == str(candidate)
                            and s.get("reason") == "scoped-lock-cap-exceeded"
                            for s in state.skipped[-1:]
                        ):
                            continue
                    detached: Path | None = None
                    with _try_hold_file_lock(mr_root / ".materialize.lock", create=True) as held:
                        if not held:
                            state.skip(candidate, "active-materialize-lock")
                            return
                        if state.expired():
                            return
                        if needs_no_scoped:
                            busy = False
                            for lock_idx, lock_path in enumerate(scoped_before):
                                if lock_idx % 16 == 0 and state.expired():
                                    return
                                if _is_file_locked(lock_path):
                                    busy = True
                                    break
                            if state.expired():
                                return
                            if busy:
                                state.skip(candidate, "active-materialize-lock")
                                break
                        if not _is_contained_ordinary(mr_root, candidate) or classify(candidate) != "directory":
                            observed.pop(key, None)
                            observed_dirty = True
                            continue
                        entered_at = observed.get(key)
                        if entered_at is None or state.now - entered_at < min_age:
                            continue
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
