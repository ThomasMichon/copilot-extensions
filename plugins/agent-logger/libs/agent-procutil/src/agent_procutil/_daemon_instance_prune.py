"""Bounded, fail-safe auto-pruning of finished daemon instance records and orphan locks."""

from __future__ import annotations

from contextlib import AbstractContextManager
import errno
import hashlib
import heapq
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ._daemon_instance_io import read_cursor, write_cursor
from ._daemon_instance_owner import open_private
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


DEFAULT_MAX_RETAINED_FINISHED = 128
DEFAULT_FINISHED_TTL_SECONDS = 3600.0
DEFAULT_ORPHAN_LOCK_GRACE_SECONDS = 300.0
DEFAULT_PRUNE_BATCH_LIMIT = 256
DEFAULT_PRUNE_MAX_SECONDS = 2.0
_PRUNE_CURSOR_HEADER = b"copilot-daemon-prune-v1\n"
_RETAINED_HEADER = b"copilot-daemon-retained-v1\n"
_SCAN_DEADLINE_CHECK_STRIDE = 256
_MAX_RETAINED_STATE_BYTES = 131_072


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
    dry_run: bool = False
    would_settle: tuple[str, ...] = ()
    would_remove_locks: tuple[str, ...] = ()
    would_remove_artifacts: tuple[str, ...] = ()


class _MaxString:
    """Invert string ordering so Python's min-heap acts as a max-heap."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: _MaxString) -> bool:
        return self.value > other.value


class _BoundedSmallest:
    """Keep the lexicographically smallest *limit* strings in O(limit) memory."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._heap: list[_MaxString] = []
        self.overflowed = False

    def offer(self, value: str) -> None:
        if self._limit <= 0:
            self.overflowed = True
            return
        item = _MaxString(value)
        if len(self._heap) < self._limit:
            heapq.heappush(self._heap, item)
            return
        self.overflowed = True
        if value < self._heap[0].value:
            heapq.heapreplace(self._heap, item)

    def sorted_values(self) -> list[str]:
        return sorted(item.value for item in self._heap)


def _validate_nonnegative_seconds(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"daemon {label} must be finite and non-negative")
    return float(value)


def _prune_cursor_path(
    store: _PruneStore, root: Path, kind: str, runtime_root: str | os.PathLike[str] | None = None,
) -> Path:
    if runtime_root is None:
        return root / f".prune.{kind}.cursor"
    scope = store._runtime_scope_key(runtime_root)
    return root / f".prune.{kind}.{hashlib.sha256(scope).hexdigest()}.cursor"


def _read_prune_cursor(
    store: _PruneStore, root: Path, kind: str, runtime_root: str | os.PathLike[str] | None = None,
) -> str:
    try:
        return read_cursor(
            _prune_cursor_path(store, root, kind, runtime_root),
            plain=store._plain, header=_PRUNE_CURSOR_HEADER, identity=store._ID,
        )
    except (OSError, ValueError):
        return ""


def _write_prune_cursor(
    store: _PruneStore, root: Path, kind: str, key: str,
    runtime_root: str | os.PathLike[str] | None = None, *, deadline: float | None = None,
) -> None:
    try:
        if deadline is None:
            write_cursor(
                _prune_cursor_path(store, root, kind, runtime_root), key,
                plain=store._plain, header=_PRUNE_CURSOR_HEADER, open_private=open_private,
            )
        else:
            write_cursor(
                _prune_cursor_path(store, root, kind, runtime_root), key,
                plain=store._plain, header=_PRUNE_CURSOR_HEADER, open_private=open_private,
                remaining=lambda: max(0.0, deadline - store._monotonic_clock()),
            )
    except (OSError, ValueError):
        pass


def _retained_state_path(
    store: _PruneStore, root: Path, runtime_root: str | os.PathLike[str] | None = None,
) -> Path:
    if runtime_root is None:
        return root / ".prune.retained"
    scope = store._runtime_scope_key(runtime_root)
    return root / f".prune.retained.{hashlib.sha256(scope).hexdigest()}"


def _read_retained_state(
    store: _PruneStore, root: Path, runtime_root: str | os.PathLike[str] | None = None,
) -> dict[str, float]:
    path = _retained_state_path(store, root, runtime_root)
    try:
        info = store._plain(path)
    except OSError:
        return {}
    if info.st_size > _MAX_RETAINED_STATE_BYTES:
        return {}
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    if not raw.startswith(_RETAINED_HEADER):
        return {}
    retained: dict[str, float] = {}
    for line in raw[len(_RETAINED_HEADER):].splitlines():
        parts = line.split(b"\t")
        if len(parts) != 2:
            continue
        try:
            stem = parts[0].decode("ascii")
            ts = float(parts[1].decode("ascii"))
        except (UnicodeError, ValueError):
            continue
        if store._ID.fullmatch(stem) and math.isfinite(ts) and ts > 0:
            retained[stem] = ts
    return retained


def _write_retained_state(
    store: _PruneStore, root: Path, entries: dict[str, float],
    runtime_root: str | os.PathLike[str] | None = None, *, deadline: float | None = None,
) -> None:
    import uuid
    from ._daemon_instance_io import _replace_snapshot

    path = _retained_state_path(store, root, runtime_root)
    if not entries:
        try:
            store._plain(path)
            path.unlink()
        except OSError:
            pass
        return
    body = _RETAINED_HEADER + b"".join(
        f"{stem}\t{ts:.6f}\n".encode("ascii") for stem, ts in sorted(entries.items())
    )
    if len(body) > _MAX_RETAINED_STATE_BYTES:
        return
    pending = path.parent / f".prune.retained.{uuid.uuid4().hex}.pending"
    try:
        fd = open_private(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(path):
            store._plain(path)
        remaining_fn = (
            None if deadline is None
            else (lambda: max(0.0, deadline - store._monotonic_clock()))
        )
        _replace_snapshot(pending, path, remaining=remaining_fn)
    except OSError:
        pass
    finally:
        try:
            pending.unlink(missing_ok=True)
        except OSError:
            pass


def _select_bounded_stems(
    store: _PruneStore,
    registry: Path,
    *,
    suffix: str,
    cursor: str,
    limit: int,
    deadline: float,
    count_noncanonical: bool = False,
) -> tuple[list[str], int, bool]:
    """Select up to *limit* canonical stems past *cursor* (with wrap) in O(limit) memory.

    Performs zero ``stat()`` calls during directory enumeration and periodically
    checks *deadline* so oversized registries never stall past the time budget.
    """
    after = _BoundedSmallest(limit)
    before = _BoundedSmallest(limit)
    noncanonical = 0
    total_canonical = 0
    truncated = False
    suffix_len = len(suffix)
    seen = 0
    with os.scandir(registry) as entries:
        for entry in entries:
            seen += 1
            if seen % _SCAN_DEADLINE_CHECK_STRIDE == 0 and deadline - store._monotonic_clock() <= 0:
                truncated = True
                break
            name = entry.name
            if not name.endswith(suffix) or name.startswith("."):
                continue
            stem = name[:-suffix_len]
            if not store._ID.fullmatch(stem):
                if count_noncanonical:
                    noncanonical += 1
                continue
            total_canonical += 1
            if stem > cursor:
                after.offer(stem)
            else:
                before.offer(stem)
    selected = after.sorted_values()
    if len(selected) < limit:
        need = limit - len(selected)
        selected.extend(before.sorted_values()[:need])
    hit_limit = truncated or total_canonical > limit
    return selected, noncanonical, hit_limit


def has_canonical_lock(store: _PruneStore, registry: Path) -> bool:
    """True when *registry* contains at least one canonical ``<32hex>.lock`` file."""
    with os.scandir(registry) as entries:
        for entry in entries:
            name = entry.name
            if name.endswith(".lock") and not name.startswith(".") and store._ID.fullmatch(name[:-5]):
                return True
    return False


def _try_unlink_orphan_lock(
    store: _PruneStore, lock_path: Path, instance_path: Path, settled_path: Path,
    *, dry_run: bool = False,
) -> bool:
    """Remove (or probe for ``dry_run``) an aged, uncontended orphan ``<id>.lock``."""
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
        if dry_run:
            return os.path.samestat(before, store._plain(lock_path))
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
    if not dry_run and sys.platform == "win32":
        if instance_path.exists() or settled_path.exists():
            return False
        try:
            if os.path.samestat(before, store._plain(lock_path)):
                lock_path.unlink()
                unlinked = True
        except OSError:
            return False
    return unlinked


def prune_orphan_locks_bounded(
    store: _PruneStore,
    registry: Path,
    *,
    grace_seconds: float,
    limit: int,
    deadline: float,
    dry_run: bool = False,
    persist_cursor: bool = True,
) -> tuple[int, bool, tuple[str, ...]]:
    """Bounded, cursor-resumable removal of aged orphan ``<32hex>.lock`` files."""
    now_mono = store._monotonic_clock()
    remaining_budget = deadline - now_mono
    if remaining_budget <= 0:
        return 0, True, ()
    # Reserve half of the remaining lock budget for processing so scan exhaustion
    # still settles discovered candidates and advances the lock cursor.
    scan_deadline = now_mono + remaining_budget * 0.5
    cursor = _read_prune_cursor(store, registry, "locks") if persist_cursor else ""
    stems, _, scan_hit_limit = _select_bounded_stems(
        store, registry, suffix=".lock", cursor=cursor, limit=limit, deadline=scan_deadline,
    )
    if not stems:
        return 0, scan_hit_limit, ()
    now = store._wall_clock()
    removed = 0
    would_remove: list[str] = []
    hit_limit = scan_hit_limit
    visited: str | None = None
    try:
        for stem in stems:
            if deadline - store._monotonic_clock() <= 0:
                hit_limit = True
                break
            visited = stem
            instance_path = registry / f"{stem}.instance"
            settled_path = registry / f"{stem}.settled"
            if instance_path.exists() or settled_path.exists():
                continue
            lock_path = registry / f"{stem}.lock"
            try:
                info = store._plain(lock_path)
            except OSError:
                continue
            if now - (info.st_mtime_ns / 1e9) < grace_seconds:
                continue
            if dry_run:
                if _try_unlink_orphan_lock(
                    store, lock_path, instance_path, settled_path, dry_run=True,
                ):
                    would_remove.append(lock_path.name)
            elif _try_unlink_orphan_lock(store, lock_path, instance_path, settled_path):
                removed += 1
    finally:
        if persist_cursor and not dry_run and visited is not None and visited != cursor:
            _write_prune_cursor(store, registry, "locks", visited, deadline=deadline)
    return removed, hit_limit, tuple(would_remove)


def _record_updated(record: dict[str, str], mtime_ns: int) -> float:
    for field in ("updated", "created"):
        raw = record.get(field)
        if raw:
            try:
                value = float(raw)
                if math.isfinite(value) and value > 0:
                    return value
            except ValueError:
                pass
    return mtime_ns / 1e9


def _declared_disposable_artifacts(record: dict[str, str]) -> list[str]:
    if record.get("purpose") == "production":
        return []
    try:
        count = int(record.get("artifact_count", "0"))
    except ValueError:
        return []
    if not 0 <= count <= 64:
        return []
    return [
        record[f"artifact_{index}_path"]
        for index in range(count)
        if f"artifact_{index}_path" in record
    ]


def _preview_record_status(store: _PruneStore, record: dict[str, str]) -> str:
    """Read-only status classification for cap accounting and dry-run previews."""
    from ._daemon_instance_identity import identity_state as default_identity_state

    probe = getattr(store, "identity_state", default_identity_state)
    if "pid" not in record or "birth" not in record:
        return "held"
    try:
        pid = int(record["pid"])
    except ValueError:
        return "held"
    state = probe(pid, record["birth"])
    if state == "matching":
        return "live"
    if state != "dead":
        return "held"
    supervisor_pid = record.get("supervisor_pid")
    if supervisor_pid:
        supervisor_birth = record.get("supervisor_birth")
        if not supervisor_birth:
            return "held"
        try:
            sup_state = probe(int(supervisor_pid), supervisor_birth)
        except ValueError:
            return "held"
        if sup_state == "matching":
            return "live"
        if sup_state != "dead":
            return "held"
    return "settled"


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
    dry_run: bool = False,
) -> InstancePruneResult:
    """Prune expired or excess finished instance records and aged orphan locks.

    Strictly preserves live PIDs, running records, protected records, and active
    locks. Discovery and candidate storage are O(batch_limit), cursor-resumable
    across passes, and bounded by *max_seconds*. Cap eviction considers only
    eligible finished records independently of traversal order. When
    ``dry_run=True``, no files or cursors are mutated and the preview lists
    affected instance IDs, lock names, and disposable artifact paths.
    """
    started = store._monotonic_clock()
    if type(max_retained_finished) is not int or max_retained_finished < 0:
        raise ValueError("daemon max_retained_finished must be a non-negative integer")
    if type(batch_limit) is not int or not 1 <= batch_limit <= 4096:
        raise ValueError("daemon prune batch_limit must be between 1 and 4096")
    if type(dry_run) is not bool:
        raise ValueError("daemon prune dry_run must be boolean")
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
        return InstancePruneResult(dry_run=dry_run)
    store._root(registry)

    deadline = started + float(max_seconds)

    def run_pass() -> InstancePruneResult:
        # Partition pass time into discovery (35%), classification reads (35%),
        # and reserved cleanup/settlement (30%) so scan or read exhaustion never
        # starves cleanup of already-queued candidates.
        total_budget = float(max_seconds)
        scan_deadline = started + total_budget * 0.35
        classify_deadline = started + total_budget * 0.70
        cursor = _read_prune_cursor(store, registry, "instances", runtime_root)
        stems, corrupt_skipped, scan_hit_limit = _select_bounded_stems(
            store, registry, suffix=".instance", cursor=cursor,
            limit=batch_limit, deadline=scan_deadline, count_noncanonical=True,
        )
        now = store._wall_clock()
        inspected = 0
        settled = 0
        live_skipped = 0
        held_skipped = 0
        hit_limit = scan_hit_limit
        visited: str | None = None

        expired_targets: list[tuple[str, dict[str, str]]] = []
        batch_recent_records: dict[str, dict[str, str]] = {}
        retained_map: dict[str, float] = {}
        for prev_stem, prev_ts in _read_retained_state(store, registry, runtime_root).items():
            if (registry / f"{prev_stem}.instance").exists():
                retained_map[prev_stem] = prev_ts

        for stem in stems:
            if classify_deadline - store._monotonic_clock() <= 0:
                hit_limit = True
                break
            inspected += 1
            visited = stem
            path = registry / f"{stem}.instance"
            try:
                info = store._plain(path)
                record = store._read(path)
            except FileNotFoundError:
                retained_map.pop(stem, None)
                continue
            except (OSError, ValueError, UnicodeError):
                corrupt_skipped += 1
                retained_map.pop(stem, None)
                continue

            if scope_key is not None:
                try:
                    raw_scope = record["runtime_root"]
                    record_scope = store._runtime_scope_key(raw_scope)
                except (KeyError, ValueError, OSError):
                    corrupt_skipped += 1
                    retained_map.pop(stem, None)
                    continue
                if record_scope != scope_key:
                    continue

            if record.get("protected", "0") != "0" or record.get("spawn_failure"):
                held_skipped += 1
                retained_map.pop(stem, None)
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
                    retained_map.pop(stem, None)
                    continue

            if not (finished_resident or finite_production or expired_disposable):
                live_skipped += 1
                retained_map.pop(stem, None)
                continue

            # Exclude live and indeterminate records BEFORE cap accounting so
            # running finite-workers or still-exiting residents never inflate
            # finished-record eviction.
            status = _preview_record_status(store, record)
            if status == "live":
                live_skipped += 1
                retained_map.pop(stem, None)
                continue
            if status != "settled":
                held_skipped += 1
                retained_map.pop(stem, None)
                continue

            updated_ts = _record_updated(record, info.st_mtime_ns)
            age = max(0.0, now - updated_ts)
            if expired_disposable or age >= finished_ttl:
                retained_map.pop(stem, None)
                expired_targets.append((stem, record))
            else:
                retained_map[stem] = updated_ts
                batch_recent_records[stem] = record

        # Cap eviction considers ONLY confirmed-dead eligible finished records
        # across bounded passes, independent of traversal order and unaffected
        # by live, protected, corrupt, or out-of-scope records.
        excess_targets: list[tuple[str, dict[str, str]]] = []
        reread_deferred = False
        if len(retained_map) > max_retained_finished:
            ordered_retained = sorted(retained_map.items(), key=lambda item: (item[1], item[0]))
            excess_count = len(ordered_retained) - max_retained_finished
            for stem, _ts in ordered_retained[:excess_count]:
                cached_record = batch_recent_records.get(stem)
                if cached_record is None:
                    if classify_deadline - store._monotonic_clock() <= 0:
                        hit_limit = True
                        reread_deferred = True
                        break
                    try:
                        cached_record = store._read(registry / f"{stem}.instance")
                    except (OSError, ValueError, UnicodeError):
                        retained_map.pop(stem, None)
                        continue
                    if _preview_record_status(store, cached_record) != "settled":
                        retained_map.pop(stem, None)
                        continue
                excess_targets.append((stem, cached_record))

        would_settle: list[str] = []
        would_remove_artifacts: list[str] = []
        cleanup_exhausted = False
        try:
            for stem, record in (*expired_targets, *excess_targets):
                remaining = deadline - store._monotonic_clock()
                if remaining <= 0:
                    hit_limit = True
                    cleanup_exhausted = True
                    break
                if dry_run:
                    would_settle.append(stem)
                    would_remove_artifacts.extend(_declared_disposable_artifacts(record))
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
                    retained_map.pop(stem, None)
                elif outcome.status == "missing":
                    retained_map.pop(stem, None)
                elif outcome.status == "live":
                    live_skipped += 1
                    retained_map.pop(stem, None)
                elif outcome.status == "held":
                    held_skipped += 1
                    retained_map.pop(stem, None)
        finally:
            if not dry_run:
                if visited is not None and visited != cursor and not cleanup_exhausted:
                    _write_prune_cursor(
                        store, registry, "instances", visited, runtime_root, deadline=deadline,
                    )
                if max_retained_finished == 0 and not (reread_deferred or cleanup_exhausted):
                    retained_map.clear()
                else:
                    retained_bound = (
                        max_retained_finished + batch_limit
                        if (reread_deferred or cleanup_exhausted)
                        else max_retained_finished
                    )
                    if len(retained_map) > retained_bound:
                        # Keep oldest deferred excess entries so the next pass evicts them.
                        ordered = sorted(
                            retained_map.items(), key=lambda item: (item[1], item[0]),
                        )
                        retained_map = dict(
                            ordered[:retained_bound]
                            if (reread_deferred or cleanup_exhausted)
                            else ordered[-retained_bound:]
                        )
                _write_retained_state(
                    store, registry, retained_map, runtime_root, deadline=deadline,
                )

        locks_removed, locks_hit_limit, would_remove_locks = prune_orphan_locks_bounded(
            store,
            registry,
            grace_seconds=lock_grace,
            limit=batch_limit,
            deadline=deadline,
            dry_run=dry_run,
            persist_cursor=not dry_run,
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
            dry_run=dry_run,
            would_settle=tuple(would_settle),
            would_remove_locks=would_remove_locks,
            would_remove_artifacts=tuple(would_remove_artifacts),
        )

    if dry_run:
        return run_pass()

    try:
        with store._file_lock(
            registry / ".reconcile.lock", guard=store._cursor_guard, nonblocking=True,
        ):
            return run_pass()
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN) or isinstance(error, BlockingIOError):
            return InstancePruneResult(contended=True)
        raise
