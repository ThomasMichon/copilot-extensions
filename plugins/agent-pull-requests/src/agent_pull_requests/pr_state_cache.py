"""Service-backed and disk-persistent PR state cache with incremental refresh support.

Caches data learned about a pull request across repeated reads and separate
caller processes while partitioning strictly between:

- **Immutable revision artifacts** (``diff`` keyed by ``(head_sha, base_sha, paths)``
  and ``file`` blobs keyed by ``(commit_sha, path, line/byte bounds)``), which
  can be reused safely across processes as long as the revision SHA matches.
- **Mutable PR facets** (``status``, ``checks``, ``threads``), cached with
  observed revision metadata (``head_sha``, ``iteration_id``, ``updated_at``)
  and bounded TTL, invalidated immediately on local PR writes or snapshot
  transitions, and annotated with incremental deltas on refresh.

Never stores credentials, tokens, or authorization headers.
"""

from __future__ import annotations

import atexit
import copy
import hashlib
import json
import math
import os
import sys
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .dynamic_subscriptions import _normalize_api_base
from .watch_private import require_private, write_private
from .watch_storage import StateCommitUncertain, state_dir

PR_CACHE_DISABLE_ENV = "AGENT_PULL_REQUESTS_DISABLE_PR_CACHE"
PR_CACHE_TTL_ENV = "AGENT_PULL_REQUESTS_PR_CACHE_TTL_S"
DEFAULT_MUTABLE_TTL_S = 30.0
DEFAULT_IMMUTABLE_TTL_S = 86_400.0
MAX_MEM_ENTRIES = 128
PRUNE_EVERY_N_WRITES = 32
PRUNE_CANDIDATES_PER_PASS = 256
PRUNE_RAW_SCAN_PER_PASS = 4096
LOCK_ACQUIRE_TIMEOUT_S = 5.0
MUTABLE_FACETS: frozenset[str] = frozenset({"status", "checks", "threads"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_STORE_LOCK = threading.Lock()
_STORES_BY_ROOT: dict[str, PRStateCache] = {}
_KEY_LOCKS_MUTEX = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


def is_pr_cache_disabled() -> bool:
    raw = os.environ.get(PR_CACHE_DISABLE_ENV, "").strip().lower()
    return raw in _TRUTHY


def default_mutable_ttl_s() -> float:
    raw = os.environ.get(PR_CACHE_TTL_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MUTABLE_TTL_S


@dataclass(frozen=True)
class PRCacheKey:
    """Canonical identity of a pull request across protocol and endpoint."""

    protocol: str
    api_base: str
    repo: str
    number: int

    def normalized(self) -> PRCacheKey:
        return PRCacheKey(
            protocol=self.protocol.strip().lower(),
            api_base=_normalize_api_base(self.api_base),
            repo=self.repo.strip().casefold(),
            number=int(self.number),
        )

    def digest(self) -> str:
        norm = self.normalized()
        raw = json.dumps(
            [norm.protocol, norm.api_base, norm.repo, norm.number],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]


def _subkey_digest(parts: tuple[str, ...]) -> str:
    raw = json.dumps(list(parts), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _is_unsafe_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if path.parent.is_symlink():
            return True
    except OSError:
        return True
    return False


def _normalize_anchor_pos(raw: Any) -> Any:
    if isinstance(raw, dict):
        return {
            str(k): v
            for k, v in sorted(raw.items())
            if isinstance(v, (str, int, float, bool)) or v is None
        }
    if isinstance(raw, (str, int, float, bool)) or raw is None:
        return raw
    return str(raw)


def _close_scandir_holder(holder: list[Any]) -> None:
    it = holder[0]
    holder[0] = None
    if it is not None:
        with suppress(OSError):
            it.close()


def _close_all_stores() -> None:
    with _STORE_LOCK:
        stores = list(_STORES_BY_ROOT.values())
    for store in stores:
        store.close()


atexit.register(_close_all_stores)


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    key = str(lock_path)
    with _KEY_LOCKS_MUTEX:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _lock_fd_nonblocking(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        with suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    with suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


def _thread_fingerprint(thread: dict[str, Any]) -> str:
    comments = [c for c in (thread.get("comments") or []) if isinstance(c, dict)]
    comment_sigs: list[list[Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
        comment_sigs.append([
            str(comment.get("id") or ""),
            str(comment.get("author") or ""),
            str(comment.get("updated_at") or comment.get("created_at") or ""),
            body_digest,
        ])
    normalized = {
        "status": str(thread.get("status") or ("resolved" if thread.get("is_resolved") else "active")),
        "is_resolved": bool(thread.get("is_resolved", False)),
        "is_outdated": bool(thread.get("is_outdated", False)),
        "path": str(thread.get("path") or ""),
        "line": thread.get("line"),
        "start_line": thread.get("start_line"),
        "end_line": thread.get("end_line"),
        "original_line": thread.get("original_line"),
        "original_start_line": thread.get("original_start_line"),
        "right_file_start": _normalize_anchor_pos(thread.get("right_file_start")),
        "right_file_end": _normalize_anchor_pos(thread.get("right_file_end")),
        "left_file_start": _normalize_anchor_pos(thread.get("left_file_start")),
        "left_file_end": _normalize_anchor_pos(thread.get("left_file_end")),
        "side": str(thread.get("side") or ""),
        "comments": comment_sigs,
    }
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_threads_delta(
    previous_payload: dict[str, Any] | None,
    fresh_payload: dict[str, Any],
) -> dict[str, Any]:
    """Compute which threads were added or updated since ``previous_payload``."""
    fresh_threads = [t for t in (fresh_payload.get("threads") or []) if isinstance(t, dict)]
    if not isinstance(previous_payload, dict):
        return {
            "incremental": False,
            "new_thread_ids": [str(t.get("id") or "") for t in fresh_threads if t.get("id")],
            "updated_thread_ids": [],
            "unchanged_thread_count": 0,
            "total_threads": len(fresh_threads),
        }
    prev_map: dict[str, str] = {}
    for item in previous_payload.get("threads") or []:
        if isinstance(item, dict) and item.get("id"):
            prev_map[str(item["id"])] = _thread_fingerprint(item)
    new_ids: list[str] = []
    updated_ids: list[str] = []
    unchanged = 0
    for item in fresh_threads:
        tid = str(item.get("id") or "")
        if not tid:
            continue
        fp = _thread_fingerprint(item)
        if tid not in prev_map:
            new_ids.append(tid)
        elif prev_map[tid] != fp:
            updated_ids.append(tid)
        else:
            unchanged += 1
    return {
        "incremental": True,
        "new_thread_ids": new_ids,
        "updated_thread_ids": updated_ids,
        "unchanged_thread_count": unchanged,
        "total_threads": len(fresh_threads),
    }


def merge_threads_incremental(
    previous_payload: dict[str, Any],
    delta_threads: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge incrementally fetched ``delta_threads`` into ``previous_payload`` by thread ID."""
    merged = copy.deepcopy(previous_payload)
    existing = [t for t in (merged.get("threads") or []) if isinstance(t, dict)]
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in existing:
        tid = str(item.get("id") or "")
        if tid:
            by_id[tid] = item
            order.append(tid)
    new_ids: list[str] = []
    updated_ids: list[str] = []
    for item in delta_threads:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        tid = str(item["id"])
        if tid not in by_id:
            new_ids.append(tid)
            order.append(tid)
        elif _thread_fingerprint(by_id[tid]) != _thread_fingerprint(item):
            updated_ids.append(tid)
        by_id[tid] = copy.deepcopy(item)
    merged["threads"] = [by_id[tid] for tid in order if tid in by_id]
    merged["incremental_delta"] = {
        "incremental": True,
        "new_thread_ids": new_ids,
        "updated_thread_ids": updated_ids,
        "unchanged_thread_count": max(0, len(merged["threads"]) - len(new_ids) - len(updated_ids)),
        "total_threads": len(merged["threads"]),
    }
    return merged


class PRStateCache:
    """Thread-safe in-memory + owner-private on-disk cache for PR facets and artifacts."""

    def __init__(
        self,
        state_root: Path | None = None,
        *,
        mutable_ttl_s: float | None = None,
        immutable_ttl_s: float = DEFAULT_IMMUTABLE_TTL_S,
    ) -> None:
        root = state_root if state_root is not None else state_dir()
        self._cache_dir = Path(root) / "pr-cache"
        self._mutable_ttl_s = mutable_ttl_s
        self._immutable_ttl_s = immutable_ttl_s
        self._lock = threading.Lock()
        self._prune_lock = threading.Lock()
        self._mem: OrderedDict[str, tuple[tuple[int, int] | None, dict[str, Any]]] = OrderedDict()
        self._writes_since_prune = 0
        self._prune_iter_holder: list[Any] = [None]
        self._prune_finalizer = weakref.finalize(self, _close_scandir_holder, self._prune_iter_holder)

    def close(self) -> None:
        """Close any active resumable directory-pruning iterator."""
        with self._prune_lock:
            _close_scandir_holder(self._prune_iter_holder)

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    def _effective_mutable_ttl(self, override: float | None) -> float:
        if override is not None:
            return max(0.0, float(override))
        if self._mutable_ttl_s is not None:
            return max(0.0, float(self._mutable_ttl_s))
        return default_mutable_ttl_s()

    def _record_path(self, key: PRCacheKey, category: str, subkey: str = "") -> Path:
        suffix = f"-{subkey}" if subkey else ""
        return self._cache_dir / f"{key.digest()}-{category}{suffix}.json"

    def _gen_path(self, key: PRCacheKey) -> Path:
        return self._cache_dir / f"{key.digest()}-gen.json"

    def _lock_path(self, key: PRCacheKey) -> Path:
        return self._cache_dir / f"{key.digest()}.lock"

    def _diff_hint_path(self, key: PRCacheKey) -> Path:
        return self._cache_dir / f"{key.digest()}-diff-latest.json"

    @contextmanager
    def _pr_lock(self, key: PRCacheKey) -> Iterator[bool]:
        """Short cross-process + in-process critical section for per-PR facet publish/invalidate."""
        lock_path = self._lock_path(key)
        if _is_unsafe_path(self._cache_dir) or _is_unsafe_path(lock_path):
            yield False
            return
        tlock = _thread_lock_for(lock_path)
        with tlock:
            fd: int | None = None
            acquired = False
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                if sys.platform != "win32" and os.name != "nt":
                    with suppress(OSError):
                        os.chmod(self._cache_dir, 0o700)
                if _is_unsafe_path(lock_path):
                    yield False
                    return
                flags = os.O_RDWR | os.O_CREAT
                if sys.platform != "win32" and os.name != "nt":
                    fd = os.open(lock_path, flags, 0o600)
                    with suppress(OSError):
                        os.fchmod(fd, 0o600)
                else:
                    fd = os.open(lock_path, flags)
                if os.fstat(fd).st_size == 0:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, b"1")
                deadline = time.monotonic() + LOCK_ACQUIRE_TIMEOUT_S
                while True:
                    try:
                        _lock_fd_nonblocking(fd)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.005)
                yield acquired
            except OSError:
                yield False
            finally:
                if fd is not None:
                    if acquired:
                        _unlock_fd(fd)
                    with suppress(OSError):
                        os.close(fd)

    def current_generation(self, key: PRCacheKey) -> int:
        """Return the shared cross-process invalidation generation for ``key``."""
        path = self._gen_path(key)
        if _is_unsafe_path(path) or not path.is_file():
            return 0
        try:
            require_private(path)
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, OSError, UnicodeDecodeError, ValueError):
            return 0
        if isinstance(loaded, dict) and type(loaded.get("generation")) is int and loaded["generation"] >= 0:
            return int(loaded["generation"])
        return 0

    def _bump_generation(self, key: PRCacheKey) -> int:
        path = self._gen_path(key)
        if _is_unsafe_path(path):
            return 0
        next_gen = self.current_generation(key) + 1
        try:
            write_private(path, {"version": 1, "generation": next_gen}, replace=True, create_parent=True)
        except (PermissionError, OSError, StateCommitUncertain):
            pass
        return next_gen

    def _remember_locked(self, mem_key: str, disk_sig: tuple[int, int] | None, record: dict[str, Any]) -> None:
        self._mem[mem_key] = (disk_sig, copy.deepcopy(record))
        self._mem.move_to_end(mem_key)
        while len(self._mem) > MAX_MEM_ENTRIES:
            self._mem.popitem(last=False)

    def _prune_expired_pass(self, *, now: float) -> int:
        if _is_unsafe_path(self._cache_dir) or not self._cache_dir.is_dir():
            return 0
        max_mut = max(self._effective_mutable_ttl(None), DEFAULT_MUTABLE_TTL_S) * 4.0
        removed = 0
        examined_candidates = 0
        scanned_raw = 0
        with self._prune_lock:
            it = self._prune_iter_holder[0]
            if it is None:
                try:
                    it = os.scandir(self._cache_dir)
                except OSError:
                    return 0
                self._prune_iter_holder[0] = it
            try:
                while (
                    scanned_raw < PRUNE_RAW_SCAN_PER_PASS
                    and examined_candidates < PRUNE_CANDIDATES_PER_PASS
                ):
                    try:
                        entry = next(it)
                    except StopIteration:
                        _close_scandir_holder(self._prune_iter_holder)
                        break
                    scanned_raw += 1
                    name = entry.name
                    if not name.endswith(".json") or name.endswith("-gen.json"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    examined_candidates += 1
                    age = now - st.st_mtime
                    is_artifact = (
                        "-diff-" in name or "-file-" in name or "-merge_base-" in name
                    )
                    limit = self._immutable_ttl_s if is_artifact else max_mut
                    if age > limit:
                        try:
                            Path(entry.path).unlink(missing_ok=True)
                            removed += 1
                        except OSError:
                            pass
            except OSError:
                _close_scandir_holder(self._prune_iter_holder)
        return removed

    def _maybe_prune_expired(self, *, now: float) -> None:
        with self._lock:
            self._writes_since_prune += 1
            if self._writes_since_prune < PRUNE_EVERY_N_WRITES:
                return
            self._writes_since_prune = 0
        self._prune_expired_pass(now=now)

    def _read_record(self, mem_key: str, path: Path) -> dict[str, Any] | None:
        if _is_unsafe_path(path):
            with self._lock:
                self._mem.pop(mem_key, None)
            return None
        try:
            st = path.stat()
            disk_sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            with self._lock:
                self._mem.pop(mem_key, None)
            return None
        except OSError:
            return None
        with self._lock:
            cached = self._mem.get(mem_key)
            if cached is not None and cached[0] == disk_sig:
                self._mem.move_to_end(mem_key)
                return copy.deepcopy(cached[1])
        try:
            require_private(path)
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(loaded, dict):
            return None
        with self._lock:
            self._remember_locked(mem_key, disk_sig, loaded)
        return loaded

    def _write_record(
        self,
        mem_key: str,
        path: Path,
        record: dict[str, Any],
        *,
        now: float | None = None,
        prune: bool = True,
    ) -> None:
        if _is_unsafe_path(path):
            return
        try:
            write_private(path, record, replace=True, create_parent=True)
        except (PermissionError, OSError, StateCommitUncertain):
            return
        # Evict any cached memory copy so the next _read_record pairs the exact
        # bytes on disk with their own stat() signature (avoiding writer races).
        with self._lock:
            self._mem.pop(mem_key, None)
        if prune:
            self._maybe_prune_expired(now=time.time() if now is None else now)

    # -- Mutable PR facets (status, checks, threads) -----------------------

    def get_facet(
        self,
        key: PRCacheKey,
        facet: str,
        *,
        expected_head_sha: str = "",
        max_age_s: float | None = None,
        allow_stale: bool = False,
        allow_unbound: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if is_pr_cache_disabled() or facet not in MUTABLE_FACETS:
            return None
        mem_key = f"{key.digest()}:{facet}"
        record = self._read_record(mem_key, self._record_path(key, facet))
        if record is None or not isinstance(record.get("payload"), dict):
            return None
        cur_gen = self.current_generation(key)
        rec_gen = record.get("generation")
        if (cur_gen > 0 and (type(rec_gen) is not int or rec_gen < cur_gen)) or (
            rec_gen is not None and (type(rec_gen) is not int or rec_gen < cur_gen)
        ):
            with self._lock:
                self._mem.pop(mem_key, None)
            return None
        cached_at = record.get("cached_at")
        if not isinstance(cached_at, (int, float)):
            return None
        cur = time.time() if now is None else now
        ttl = self._effective_mutable_ttl(max_age_s)
        if not allow_stale and (ttl <= 0.0 or (cur - float(cached_at)) > ttl):
            return None
        if expected_head_sha.strip():
            rec_head = str(record.get("head_sha") or "").strip()
            if rec_head:
                if rec_head.casefold() != expected_head_sha.strip().casefold():
                    return None
            elif not allow_unbound:
                return None
        return record

    def put_facet(
        self,
        key: PRCacheKey,
        facet: str,
        payload: dict[str, Any],
        *,
        head_sha: str = "",
        iteration_id: int | None = None,
        updated_at: str = "",
        expected_generation: int | None = None,
        now: float | None = None,
    ) -> bool:
        if is_pr_cache_disabled() or facet not in MUTABLE_FACETS or not isinstance(payload, dict):
            return False
        pre_gen = self.current_generation(key)
        if expected_generation is not None and pre_gen != expected_generation:
            return False
        cur = time.time() if now is None else now
        norm = key.normalized()
        mem_key = f"{key.digest()}:{facet}"
        with self._pr_lock(key) as locked:
            if not locked:
                return False
            cur_gen = self.current_generation(key)
            if expected_generation is not None and cur_gen != expected_generation:
                return False
            if cur_gen != pre_gen:
                return False
            record: dict[str, Any] = {
                "version": 1,
                "kind": "facet",
                "facet": facet,
                "generation": cur_gen,
                "protocol": norm.protocol,
                "api_base": norm.api_base,
                "repo": norm.repo,
                "number": norm.number,
                "head_sha": head_sha.strip(),
                "iteration_id": iteration_id,
                "updated_at": updated_at,
                "cached_at": cur,
                "payload": copy.deepcopy(payload),
            }
            self._write_record(mem_key, self._record_path(key, facet), record, now=cur, prune=False)
        self._maybe_prune_expired(now=cur)
        return True

    # -- Immutable revision artifacts (diff, file) -------------------------

    def get_diff(
        self,
        key: PRCacheKey,
        *,
        head_sha: str,
        base_sha: str = "",
        paths: tuple[str, ...] = (),
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if is_pr_cache_disabled() or not head_sha.strip():
            return None
        subkey = _subkey_digest((
            head_sha.strip().lower(),
            base_sha.strip().lower(),
            *sorted(p.strip().lstrip("/") for p in paths if p.strip()),
        ))
        mem_key = f"{key.digest()}:diff:{subkey}"
        record = self._read_record(mem_key, self._record_path(key, "diff", subkey))
        if record is None or not isinstance(record.get("payload"), dict):
            return None
        cached_at = record.get("cached_at")
        cur = time.time() if now is None else now
        if not isinstance(cached_at, (int, float)) or (cur - float(cached_at)) > self._immutable_ttl_s:
            return None
        return record

    def put_diff(
        self,
        key: PRCacheKey,
        payload: dict[str, Any],
        *,
        head_sha: str,
        base_sha: str = "",
        paths: tuple[str, ...] = (),
        now: float | None = None,
    ) -> None:
        if is_pr_cache_disabled() or not head_sha.strip() or not isinstance(payload, dict):
            return
        if payload.get("supported") is False or payload.get("error"):
            return
        cur = time.time() if now is None else now
        subkey = _subkey_digest((
            head_sha.strip().lower(),
            base_sha.strip().lower(),
            *sorted(p.strip().lstrip("/") for p in paths if p.strip()),
        ))
        record: dict[str, Any] = {
            "version": 1,
            "kind": "diff",
            "head_sha": head_sha.strip().lower(),
            "base_sha": base_sha.strip().lower(),
            "paths": list(paths),
            "cached_at": cur,
            "payload": copy.deepcopy(payload),
        }
        mem_key = f"{key.digest()}:diff:{subkey}"
        self._write_record(mem_key, self._record_path(key, "diff", subkey), record, now=cur)
        hint_path = self._diff_hint_path(key)
        if not _is_unsafe_path(hint_path):
            with suppress(PermissionError, OSError, StateCommitUncertain):
                write_private(
                    hint_path,
                    {
                        "version": 1,
                        "head_sha": head_sha.strip().lower(),
                        "base_sha": base_sha.strip().lower(),
                        "cached_at": cur,
                    },
                    replace=True,
                    create_parent=True,
                )

    def has_cached_diff(self, key: PRCacheKey, *, now: float | None = None) -> bool:
        """Return True when a non-expired immutable diff artifact exists for ``key``."""
        if is_pr_cache_disabled():
            return False
        cur = time.time() if now is None else now
        prefix = f"{key.digest()}:diff:"
        with self._lock:
            for mem_key, (_, rec) in self._mem.items():
                if mem_key.startswith(prefix):
                    cached_at = rec.get("cached_at")
                    if isinstance(cached_at, (int, float)) and (cur - float(cached_at)) <= self._immutable_ttl_s:
                        return True
        hint_path = self._diff_hint_path(key)
        if _is_unsafe_path(hint_path) or not hint_path.is_file():
            return False
        try:
            st = hint_path.stat(follow_symlinks=False)
        except OSError:
            return False
        return (cur - st.st_mtime) <= self._immutable_ttl_s

    def get_file(
        self,
        key: PRCacheKey,
        *,
        commit_sha: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_bytes: int = 0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if is_pr_cache_disabled() or not commit_sha.strip() or not path.strip():
            return None
        subkey = _subkey_digest((
            commit_sha.strip().lower(),
            path.strip().lstrip("/"),
            str(start_line or ""),
            str(end_line or ""),
            str(max_bytes),
        ))
        mem_key = f"{key.digest()}:file:{subkey}"
        record = self._read_record(mem_key, self._record_path(key, "file", subkey))
        if record is None or not isinstance(record.get("payload"), dict):
            return None
        cached_at = record.get("cached_at")
        cur = time.time() if now is None else now
        if not isinstance(cached_at, (int, float)) or (cur - float(cached_at)) > self._immutable_ttl_s:
            return None
        return record

    def put_file(
        self,
        key: PRCacheKey,
        payload: dict[str, Any],
        *,
        commit_sha: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        max_bytes: int = 0,
        now: float | None = None,
    ) -> None:
        if is_pr_cache_disabled() or not commit_sha.strip() or not path.strip() or not isinstance(payload, dict):
            return
        cur = time.time() if now is None else now
        subkey = _subkey_digest((
            commit_sha.strip().lower(),
            path.strip().lstrip("/"),
            str(start_line or ""),
            str(end_line or ""),
            str(max_bytes),
        ))
        record: dict[str, Any] = {
            "version": 1,
            "kind": "file",
            "commit_sha": commit_sha.strip().lower(),
            "path": path.strip().lstrip("/"),
            "cached_at": cur,
            "payload": copy.deepcopy(payload),
        }
        mem_key = f"{key.digest()}:file:{subkey}"
        self._write_record(mem_key, self._record_path(key, "file", subkey), record)

    def get_merge_base(
        self, key: PRCacheKey, *, head_sha: str, target_sha: str, now: float | None = None,
    ) -> str:
        if is_pr_cache_disabled() or not head_sha.strip() or not target_sha.strip():
            return ""
        subkey = _subkey_digest((head_sha.strip().lower(), target_sha.strip().lower()))
        record = self._read_record(
            f"{key.digest()}:merge_base:{subkey}", self._record_path(key, "merge_base", subkey),
        )
        if record is None:
            return ""
        cached_at = record.get("cached_at")
        cur = time.time() if now is None else now
        if not isinstance(cached_at, (int, float)) or (cur - float(cached_at)) > self._immutable_ttl_s:
            return ""
        return str(record.get("merge_base_sha") or "").strip()

    def put_merge_base(
        self,
        key: PRCacheKey,
        *,
        head_sha: str,
        target_sha: str,
        merge_base_sha: str,
        now: float | None = None,
    ) -> None:
        h, t, mb = head_sha.strip().lower(), target_sha.strip().lower(), merge_base_sha.strip().lower()
        if is_pr_cache_disabled() or not h or not t or not mb:
            return
        cur = time.time() if now is None else now
        subkey = _subkey_digest((h, t))
        record: dict[str, Any] = {
            "version": 1, "kind": "merge_base",
            "head_sha": h, "target_sha": t, "merge_base_sha": mb, "cached_at": cur,
        }
        self._write_record(
            f"{key.digest()}:merge_base:{subkey}", self._record_path(key, "merge_base", subkey), record, now=cur,
        )

    # -- Invalidation ------------------------------------------------------

    def invalidate(
        self,
        key: PRCacheKey,
        *,
        facets: tuple[str, ...] | None = None,
    ) -> int:
        """Invalidate mutable facets for ``key`` from memory and disk, bumping generation."""
        target_facets = facets if facets is not None else tuple(sorted(MUTABLE_FACETS))
        removed = 0
        with self._pr_lock(key) as locked:
            if not locked:
                return -1
            self._bump_generation(key)
            for facet in target_facets:
                if facet not in MUTABLE_FACETS:
                    continue
                mem_key = f"{key.digest()}:{facet}"
                with self._lock:
                    if self._mem.pop(mem_key, None) is not None:
                        removed += 1
                path = self._record_path(key, facet)
                if not _is_unsafe_path(path):
                    try:
                        if path.exists():
                            path.unlink(missing_ok=True)
                            removed += 1
                    except OSError:
                        pass
        return removed


def get_pr_state_cache(state_root: Path | None = None) -> PRStateCache:
    """Return the process-shared ``PRStateCache`` instance for ``state_root``."""
    root = Path(state_root) if state_root is not None else state_dir()
    key = str(root.resolve())
    with _STORE_LOCK:
        cache = _STORES_BY_ROOT.get(key)
        if cache is None:
            cache = PRStateCache(state_root=root)
            _STORES_BY_ROOT[key] = cache
        return cache


def handle_daemon_cache_request(
    kind: str,
    payload: dict[str, Any],
    *,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Execute ``pr_cache_get`` / ``pr_cache_put`` / ``pr_cache_invalidate`` inside ``WatchDaemon``."""
    repo = str(payload.get("repo") or "").strip()
    raw_num = payload.get("number")
    number = raw_num if type(raw_num) is int and raw_num >= 0 else 0
    protocol = str(payload.get("protocol") or "github").strip().lower()
    api_base = str(payload.get("api_base") or "")
    if not repo:
        return {"ok": False, "error": "repo is required for pr_cache request"}
    key = PRCacheKey(protocol=protocol, api_base=api_base, repo=repo, number=number)
    cache = get_pr_state_cache(state_root=state_root)

    if kind == "pr_cache_invalidate":
        raw_facets = payload.get("facets")
        facets = (
            tuple(str(f) for f in raw_facets if isinstance(f, str))
            if isinstance(raw_facets, list)
            else None
        )
        removed = cache.invalidate(key, facets=facets)
        if removed < 0:
            return {"ok": False, "error": "failed to acquire PR cache lock for invalidation", "removed": 0}
        return {"ok": True, "removed": removed}

    entry_kind = str(payload.get("entry_kind") or "").strip().lower()
    if kind == "pr_cache_get":
        gen = cache.current_generation(key)
        if entry_kind in MUTABLE_FACETS:
            raw_max_age = payload.get("max_age_s")
            max_age_s: float | None = None
            if isinstance(raw_max_age, (int, float)) and not isinstance(raw_max_age, bool):
                val = float(raw_max_age)
                if math.isfinite(val) and val >= 0.0:
                    max_age_s = val
            rec = cache.get_facet(
                key,
                entry_kind,
                expected_head_sha=str(payload.get("expected_head_sha") or ""),
                max_age_s=max_age_s,
                allow_stale=bool(payload.get("allow_stale", False)),
                allow_unbound=bool(payload.get("allow_unbound", False)),
            )
            return {"ok": True, "hit": rec is not None, "record": rec, "generation": gen}
        if entry_kind == "diff":
            paths = tuple(str(p) for p in (payload.get("paths") or ()) if isinstance(p, str))
            rec = cache.get_diff(
                key, head_sha=str(payload.get("head_sha") or ""),
                base_sha=str(payload.get("base_sha") or ""), paths=paths,
            )
            return {"ok": True, "hit": rec is not None, "record": rec, "generation": gen}
        if entry_kind == "file":
            rec = cache.get_file(
                key, commit_sha=str(payload.get("commit_sha") or ""),
                path=str(payload.get("path") or ""), start_line=payload.get("start_line"),
                end_line=payload.get("end_line"), max_bytes=int(payload.get("max_bytes") or 0),
            )
            return {"ok": True, "hit": rec is not None, "record": rec, "generation": gen}
        if entry_kind == "merge_base":
            mb = cache.get_merge_base(
                key, head_sha=str(payload.get("head_sha") or ""),
                target_sha=str(payload.get("target_sha") or ""),
            )
            return {"ok": True, "hit": bool(mb), "record": {"merge_base_sha": mb} if mb else None, "generation": gen}
        return {"ok": False, "error": f"unsupported entry_kind {entry_kind!r}"}

    if kind == "pr_cache_put":
        data = payload.get("data")
        if not isinstance(data, dict):
            return {"ok": False, "error": "data object is required for pr_cache_put"}
        if entry_kind in MUTABLE_FACETS:
            raw_exp_gen = payload.get("expected_generation")
            exp_gen = raw_exp_gen if type(raw_exp_gen) is int else None
            stored = cache.put_facet(
                key, entry_kind, data, head_sha=str(payload.get("head_sha") or ""),
                iteration_id=payload.get("iteration_id") if type(payload.get("iteration_id")) is int else None,
                updated_at=str(payload.get("updated_at") or ""), expected_generation=exp_gen,
            )
            return {"ok": True, "stored": stored}
        if entry_kind == "diff":
            paths = tuple(str(p) for p in (payload.get("paths") or ()) if isinstance(p, str))
            cache.put_diff(
                key, data, head_sha=str(payload.get("head_sha") or ""),
                base_sha=str(payload.get("base_sha") or ""), paths=paths,
            )
            return {"ok": True}
        if entry_kind == "file":
            cache.put_file(
                key, data, commit_sha=str(payload.get("commit_sha") or ""),
                path=str(payload.get("path") or ""), start_line=payload.get("start_line"),
                end_line=payload.get("end_line"), max_bytes=int(payload.get("max_bytes") or 0),
            )
            return {"ok": True}
        if entry_kind == "merge_base":
            cache.put_merge_base(
                key, head_sha=str(payload.get("head_sha") or ""),
                target_sha=str(payload.get("target_sha") or ""),
                merge_base_sha=str(data.get("merge_base_sha") or ""),
            )
            return {"ok": True}
        return {"ok": False, "error": f"unsupported entry_kind {entry_kind!r}"}

    return {"ok": False, "error": f"unsupported cache request kind {kind!r}"}


__all__ = [
    "DEFAULT_IMMUTABLE_TTL_S",
    "DEFAULT_MUTABLE_TTL_S",
    "MUTABLE_FACETS",
    "PRCacheKey",
    "PRStateCache",
    "PR_CACHE_DISABLE_ENV",
    "PR_CACHE_TTL_ENV",
    "compute_threads_delta",
    "default_mutable_ttl_s",
    "get_pr_state_cache",
    "handle_daemon_cache_request",
    "is_pr_cache_disabled",
    "merge_threads_incremental",
]
