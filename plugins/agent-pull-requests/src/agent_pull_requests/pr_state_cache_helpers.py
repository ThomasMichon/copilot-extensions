"""Thread fingerprinting, delta merging, and low-level locking helpers for PR state cache."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import sys
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

_KEY_LOCKS_MUTEX = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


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


def _safe_cache_target(cache_dir: Path, rel_path: str) -> Path | None:
    if (
        not rel_path
        or rel_path.startswith("/")
        or "\\" in rel_path
        or not rel_path.endswith(".json")
        or rel_path.endswith("-gen.json")
    ):
        return None
    parts = rel_path.split("/")
    if any(seg in {"", ".", ".."} for seg in parts):
        return None
    if _is_unsafe_path(cache_dir):
        return None
    cur = cache_dir
    for seg in parts:
        cur = cur / seg
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    return cur


class _ExpiryIndex:
    """Owner-private SQLite-WAL expiry index for O(log N + K) pruning with zero dir scans."""

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = cache_dir
        self._db_path = cache_dir / "expiry-index.sqlite"
        self._initialized = False

    def _is_safe(self) -> bool:
        if _is_unsafe_path(self._cache_dir) or _is_unsafe_path(self._db_path):
            return False
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{self._db_path}{suffix}")
            try:
                if sidecar.is_symlink():
                    return False
            except OSError:
                return False
        return True

    def _harden_permissions(self) -> None:
        if sys.platform == "win32" or os.name == "nt":
            return
        with suppress(OSError):
            os.chmod(self._cache_dir, 0o700)
        for cand in (self._db_path, Path(f"{self._db_path}-wal"), Path(f"{self._db_path}-shm")):
            if cand.is_file():
                with suppress(OSError):
                    os.chmod(cand, 0o600)

    def _connect(self, *, create: bool) -> sqlite3.Connection | None:
        if not self._is_safe():
            return None
        exists = self._db_path.is_file()
        if not create and not exists:
            return None
        if create and not exists:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=1.0)
        try:
            conn.execute("PRAGMA busy_timeout=1000")
            if create and (not exists or not self._initialized):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS cache_entries ("
                    "rel_path TEXT PRIMARY KEY, expires_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cache_entries_expires "
                    "ON cache_entries (expires_at)"
                )
                conn.commit()
                self._harden_permissions()
                self._initialized = True
            return conn
        except sqlite3.Error:
            with suppress(sqlite3.Error):
                conn.close()
            return None

    def upsert_many(self, entries: list[tuple[str, float]]) -> None:
        if not entries:
            return
        try:
            conn = self._connect(create=True)
            if conn is None:
                return
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO cache_entries (rel_path, expires_at) VALUES (?, ?)",
                    [(rel, float(exp)) for rel, exp in entries],
                )
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass

    def upsert(self, rel_path: str, expires_at: float) -> None:
        self.upsert_many([(rel_path, expires_at)])

    def delete(self, rel_paths: list[str]) -> None:
        if not rel_paths:
            return
        try:
            conn = self._connect(create=False)
            if conn is None:
                return
            try:
                conn.executemany(
                    "DELETE FROM cache_entries WHERE rel_path = ?",
                    [(p,) for p in rel_paths],
                )
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass

    def pop_expired(self, *, now: float, limit: int) -> list[str]:
        """Claim up to ``limit`` expired relative paths (oldest first) for unlinking."""
        if limit < 1:
            return []
        try:
            conn = self._connect(create=False)
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    "SELECT rel_path FROM cache_entries "
                    "WHERE expires_at <= ? ORDER BY expires_at ASC LIMIT ?",
                    (float(now), int(limit)),
                ).fetchall()
                if not rows:
                    return []
                claimed: list[str] = []
                for (rel_path,) in rows:
                    if not isinstance(rel_path, str):
                        continue
                    cur = conn.execute(
                        "DELETE FROM cache_entries WHERE rel_path = ? AND expires_at <= ?",
                        (rel_path, float(now)),
                    )
                    if cur.rowcount == 1:
                        claimed.append(rel_path)
                conn.commit()
                return claimed
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return []


__all__ = [
    "_ExpiryIndex",
    "_close_scandir_holder",
    "_is_unsafe_path",
    "_lock_fd_nonblocking",
    "_normalize_anchor_pos",
    "_safe_cache_target",
    "_subkey_digest",
    "_thread_fingerprint",
    "_thread_lock_for",
    "_unlock_fd",
    "compute_threads_delta",
    "merge_threads_incremental",
]
