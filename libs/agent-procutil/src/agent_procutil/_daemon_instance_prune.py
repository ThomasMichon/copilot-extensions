"""Bounded, fail-safe auto-pruning of finished daemon instance records and orphan locks."""

from __future__ import annotations

from contextlib import AbstractContextManager
import errno
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .daemon_instances import DaemonInstanceReceipt, InstanceCleanupResult

if TYPE_CHECKING:
    from ._daemon_instance_store import _CustodyLock


class _PruneStore(Protocol):
    @property
    def _ID(self) -> re.Pattern[str]: ...
    @property
    def _cursor_guard(self) -> _CustodyLock: ...
    def _monotonic_clock(self) -> float: ...
    def _wall_clock(self) -> float: ...
    def registry_root(self) -> Path: ...
    def _root(self, path: Path) -> Path: ...
    def _runtime_scope_key(self, runtime_root: str | os.PathLike[str]) -> bytes: ...
    def _inventory_exists(self, root: Path) -> bool: ...
    def _file_lock(
        self, path: Path, *, guard: _CustodyLock, nonblocking: bool,
    ) -> AbstractContextManager[None]: ...
    def _read(self, path: Path) -> dict[str, str]: ...
    def _plain(self, path: Path) -> os.stat_result: ...
    def _expire(self, record: dict[str, str], now: float) -> bool: ...
    def cleanup(
        self, receipt: DaemonInstanceReceipt, *, stop_timeout: float, terminate: bool,
        runtime_root: str | os.PathLike[str] | None, _caller_pid: int | None = None,
        _collection: bool = False, deadline: float | None = None,
    ) -> InstanceCleanupResult: ...

DEFAULT_MAX_RETAINED_FINISHED = 256
DEFAULT_FINISHED_TTL_SECONDS = 3600.0
DEFAULT_ORPHAN_LOCK_GRACE_SECONDS = 300.0
DEFAULT_PRUNE_BATCH_LIMIT = 256
DEFAULT_PRUNE_MAX_SECONDS = 2.0


@dataclass(frozen=True)
class InstancePruneResult:
    """Summary of one bounded daemon-instance prune pass."""

    inspected: int = 0
    settled: int = 0
    locks_removed: int = 0
    corrupt_skipped: int = 0
    live_skipped: int = 0
    held_skipped: int = 0
    hit_limit: bool = False
    contended: bool = False


def _validate_nonnegative_seconds(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"daemon {label} must be finite and non-negative")
    return float(value)


def _try_unlink_orphan_lock(
    store: _PruneStore, lock_path: Path, instance_path: Path, settled_path: Path,
) -> bool:
    """Remove an aged, uncontended orphan ``<id>.lock`` once its instance is gone."""
    try:
        before = store._plain(lock_path)
    except OSError:
        return False
    if instance_path.exists() or settled_path.exists():
        return False
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags)
    except OSError:
        return False
    unlinked = False
    locked = False
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            return False
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 1 << 30, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            locked = True
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        if instance_path.exists() or settled_path.exists():
            return False
        if sys.platform != "win32":
            if os.path.samestat(before, store._plain(lock_path)):
                lock_path.unlink()
                unlinked = True
    except OSError:
        return False
    finally:
        if locked and sys.platform == "win32":
            try:
                import msvcrt

                os.lseek(fd, 1 << 30, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass
    if sys.platform == "win32":
        if instance_path.exists() or settled_path.exists():
            return False
        try:
            if os.path.samestat(before, store._plain(lock_path)):
                lock_path.unlink()
                unlinked = True
        except OSError:
            return False
    return unlinked


def prune_orphan_locks(
    store: _PruneStore,
    registry: Path,
    *,
    present_instances: set[str],
    present_settled: set[str],
    orphan_locks: list[tuple[int, str, Path]],
    grace_seconds: float,
    limit: int,
    deadline: float,
) -> tuple[int, bool]:
    """Remove aged, uncontended ``<32hex>.lock`` files whose instance no longer exists."""
    removed = 0
    hit_limit = False
    now = store._wall_clock()
    orphan_locks.sort()
    eligible_seen = 0
    for mtime_ns, stem, lock_path in orphan_locks:
        if now - (mtime_ns / 1e9) < grace_seconds:
            break
        if eligible_seen >= limit:
            hit_limit = True
            break
        if deadline - store._monotonic_clock() <= 0:
            hit_limit = True
            break
        eligible_seen += 1
        if stem in present_instances or stem in present_settled:
            continue
        if _try_unlink_orphan_lock(
            store,
            lock_path,
            registry / f"{stem}.instance",
            registry / f"{stem}.settled",
        ):
            removed += 1
    return removed, hit_limit


def _scan_registry(
    store: _PruneStore, registry: Path,
) -> tuple[list[tuple[int, str, Path]], set[str], set[str], list[tuple[int, str, Path]], int]:
    instances: list[tuple[int, str, Path]] = []
    present_instances: set[str] = set()
    present_settled: set[str] = set()
    all_locks: list[tuple[int, str, Path]] = []
    corrupt_names = 0
    with os.scandir(registry) as entries:
        for entry in entries:
            name = entry.name
            if name.endswith(".instance"):
                stem = name[:-9]
                present_instances.add(stem)
                if not store._ID.fullmatch(stem):
                    corrupt_names += 1
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    corrupt_names += 1
                    continue
                instances.append((info.st_mtime_ns, stem, registry / name))
            elif name.endswith(".settled"):
                present_settled.add(name[:-8])
            elif name.endswith(".lock") and not name.startswith("."):
                stem = name[:-5]
                if not store._ID.fullmatch(stem):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                all_locks.append((info.st_mtime_ns, stem, registry / name))
    orphan_locks = [
        item for item in all_locks
        if item[1] not in present_instances and item[1] not in present_settled
    ]
    return instances, present_instances, present_settled, orphan_locks, corrupt_names


def _record_age(record: dict[str, str], now: float, mtime_ns: int) -> float:
    for field in ("updated", "created"):
        raw = record.get(field)
        if raw:
            try:
                value = float(raw)
                if math.isfinite(value) and value > 0:
                    return max(0.0, now - value)
            except ValueError:
                pass
    return max(0.0, now - (mtime_ns / 1e9))


def prune_finished_instances(
    store: _PruneStore,
    root: str | os.PathLike[str] | None = None,
    *,
    max_retained_finished: int = DEFAULT_MAX_RETAINED_FINISHED,
    finished_ttl_seconds: float = DEFAULT_FINISHED_TTL_SECONDS,
    orphan_lock_grace_seconds: float = DEFAULT_ORPHAN_LOCK_GRACE_SECONDS,
    batch_limit: int = DEFAULT_PRUNE_BATCH_LIMIT,
    max_seconds: float = DEFAULT_PRUNE_MAX_SECONDS,
    runtime_root: str | os.PathLike[str] | None = None,
) -> InstancePruneResult:
    """Prune expired or excess finished instance records and aged orphan locks.

    Strictly preserves live PIDs, running records, protected records, and active
    locks. Individual unreadable/corrupt records are skipped without aborting
    the pass. Work is bounded by ``batch_limit`` and ``max_seconds``.
    """
    started = store._monotonic_clock()
    if type(max_retained_finished) is not int or max_retained_finished < 0:
        raise ValueError("daemon max_retained_finished must be a non-negative integer")
    if type(batch_limit) is not int or not 1 <= batch_limit <= 4096:
        raise ValueError("daemon prune batch_limit must be between 1 and 4096")
    finished_ttl = _validate_nonnegative_seconds(finished_ttl_seconds, "finished_ttl_seconds")
    lock_grace = _validate_nonnegative_seconds(
        orphan_lock_grace_seconds, "orphan_lock_grace_seconds",
    )
    if (
        isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds) or max_seconds <= 0
    ):
        raise ValueError("daemon prune max_seconds must be finite and positive")

    scope_key: bytes | None = None
    if runtime_root is not None:
        runtime_path = Path(runtime_root)
        scope_key = store._runtime_scope_key(runtime_path)
        if (
            not runtime_path.is_absolute()
            or store._runtime_scope_key(runtime_path.resolve()) != scope_key
        ):
            raise ValueError("daemon prune runtime scope must be absolute and unredirected")

    registry = Path(root) if root is not None else store.registry_root()
    if not store._inventory_exists(registry):
        return InstancePruneResult()
    store._root(registry)

    deadline = started + float(max_seconds)
    try:
        lock_cm = store._file_lock(
            registry / ".reconcile.lock", guard=store._cursor_guard, nonblocking=True,
        )
    except OSError:
        return InstancePruneResult(contended=True)

    try:
        with lock_cm:
            instances, present_instances, present_settled, orphan_locks, corrupt_skipped = (
                _scan_registry(store, registry)
            )
            instances.sort()
            now = store._wall_clock()
            inspected = 0
            settled = 0
            live_skipped = 0
            held_skipped = 0
            hit_limit = False
            remaining_non_live = len(instances)

            for mtime_ns, stem, path in instances:
                if inspected >= batch_limit:
                    hit_limit = True
                    break
                remaining = deadline - store._monotonic_clock()
                if remaining <= 0:
                    hit_limit = True
                    break
                inspected += 1
                try:
                    record = store._read(path)
                except FileNotFoundError:
                    remaining_non_live = max(0, remaining_non_live - 1)
                    present_instances.discard(stem)
                    continue
                except (OSError, ValueError, UnicodeError):
                    corrupt_skipped += 1
                    remaining_non_live = max(0, remaining_non_live - 1)
                    continue

                if scope_key is not None and (
                    store._runtime_scope_key(record["runtime_root"]) != scope_key
                ):
                    remaining_non_live = max(0, remaining_non_live - 1)
                    continue

                if record.get("protected", "0") != "0" or record.get("spawn_failure"):
                    held_skipped += 1
                    remaining_non_live = max(0, remaining_non_live - 1)
                    continue

                purpose = record.get("purpose", "")
                lifecycle = record.get("lifecycle") or "resident"
                state = record.get("state", "")
                production = purpose == "production"
                finished_resident = production and lifecycle == "resident" and state == "finished"
                finite_production = production and lifecycle == "finite-worker"
                expired_disposable = False
                if not production:
                    try:
                        expired_disposable = store._expire(record, now)
                    except (ValueError, KeyError):
                        corrupt_skipped += 1
                        remaining_non_live = max(0, remaining_non_live - 1)
                        continue

                if not (finished_resident or finite_production or expired_disposable):
                    live_skipped += 1
                    remaining_non_live = max(0, remaining_non_live - 1)
                    continue

                age = _record_age(record, now, mtime_ns)
                over_cap = remaining_non_live > max_retained_finished
                if not expired_disposable and age < finished_ttl and not over_cap:
                    continue

                outcome = store.cleanup(
                    DaemonInstanceReceipt(stem, registry),
                    stop_timeout=min(1.0, remaining),
                    terminate=False,
                    runtime_root=runtime_root,
                    _collection=True,
                    deadline=deadline,
                )
                if outcome.status == "settled":
                    settled += 1
                    present_instances.discard(stem)
                    remaining_non_live = max(0, remaining_non_live - 1)
                elif outcome.status == "live":
                    live_skipped += 1
                    remaining_non_live = max(0, remaining_non_live - 1)
                elif outcome.status == "missing":
                    present_instances.discard(stem)
                    remaining_non_live = max(0, remaining_non_live - 1)
                else:
                    held_skipped += 1
                    remaining_non_live = max(0, remaining_non_live - 1)

            locks_removed, locks_hit_limit = prune_orphan_locks(
                store,
                registry,
                present_instances=present_instances,
                present_settled=present_settled,
                orphan_locks=orphan_locks,
                grace_seconds=lock_grace,
                limit=batch_limit,
                deadline=deadline,
            )
            return InstancePruneResult(
                inspected=inspected,
                settled=settled,
                locks_removed=locks_removed,
                corrupt_skipped=corrupt_skipped,
                live_skipped=live_skipped,
                held_skipped=held_skipped,
                hit_limit=hit_limit or locks_hit_limit,
                contended=False,
            )
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN) or isinstance(error, BlockingIOError):
            return InstancePruneResult(contended=True)
        raise
