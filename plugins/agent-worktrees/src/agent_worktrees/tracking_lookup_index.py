"""Persistent, stat-validated lookup index for cold tracking CWD and session queries.

Short-lived ``agent-worktrees`` CLI invocations start with a cold in-process
``record_cache``; scanning hundreds of ``worktrees/*.yaml`` files (mostly
``archived``/``finalized`` tombstones) through ``yaml.safe_load`` on every
``find_worktree_id_by_cwd`` or ``find_worktree_id_by_session`` call grows
linearly with lifetime worktree count.

This module maintains a derived sibling index file next to the tracking
directory (``<tracking_dir.parent>/.<tracking_dir.name>-lookup-index.json``),
keeping ``worktrees/`` strictly pure ``*.yaml`` files and leaving every
tombstone and lineage record untouched in place. Every cached entry is
validated against the live ``(st_mtime_ns, st_size, st_ctime_ns, st_ino)``
tuple from ``record_cache.list_yaml_entries`` (zero extra stat syscalls on
Windows NTFS regular files), so unchanged tombstones are never opened or
YAML-parsed, while any added, modified, or removed YAML record is refreshed
immediately with zero staleness window.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from . import locks, record_cache

_INDEX_VERSION = 1
_MAX_INDEX_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class LookupEntry:
    """Minimal stat-validated projection needed by CWD and session lookups."""

    stamp: tuple[int, int, int, int]
    worktree_id: str
    worktree_path: str
    sessions: tuple[str, ...]


_mem_lock = threading.Lock()
# Maps resolved index_path str -> (idx_mtime_ns, idx_size, {filename: LookupEntry})
_mem_cache: dict[str, tuple[int, int, dict[str, LookupEntry]]] = {}


def clear_memory_cache() -> None:
    """Drop in-process cached index snapshots (called by ``record_cache.clear()``)."""
    with _mem_lock:
        _mem_cache.clear()


def index_path_for(tracking_path: Path) -> Path:
    """Return the sibling index path outside ``tracking_path``."""
    try:
        resolved = tracking_path.resolve()
    except OSError:
        resolved = tracking_path.absolute()
    return resolved.parent / f".{resolved.name}-lookup-index.json"


def _stat_stamp(path: Path, stat_result: os.stat_result | None) -> tuple[int, int, int, int] | None:
    st = stat_result
    if st is None:
        try:
            st = path.stat()
        except OSError:
            return None
    return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns), int(st.st_ino))


def _parse_disk_entries(raw: bytes) -> dict[str, LookupEntry] | None:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != _INDEX_VERSION:
        return None
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, dict):
        return None
    parsed: dict[str, LookupEntry] = {}
    for name, item in raw_entries.items():
        if not isinstance(name, str) or not isinstance(item, list) or len(item) != 7:
            return None
        mtime_ns, size, ctime_ns, ino, wt_id, wt_path, sess = item
        if (
            type(mtime_ns) is not int
            or type(size) is not int
            or type(ctime_ns) is not int
            or type(ino) is not int
            or not isinstance(wt_id, str)
            or not wt_id
            or not isinstance(wt_path, str)
            or not isinstance(sess, list)
            or any(not isinstance(s, str) or not s for s in sess)
        ):
            return None
        parsed[name] = LookupEntry(
            stamp=(mtime_ns, size, ctime_ns, ino),
            worktree_id=wt_id,
            worktree_path=wt_path,
            sessions=tuple(sess),
        )
    return parsed


def _load_index(idx_path: Path) -> tuple[dict[str, LookupEntry], bool]:
    """Load index entries from memory/disk. Returns ``(entries, existed_on_disk)``."""
    try:
        lst = idx_path.lstat()
    except FileNotFoundError:
        return {}, False
    except OSError:
        return {}, False
    if idx_path.is_symlink() or lst.st_size > _MAX_INDEX_BYTES:
        return {}, True
    key = str(idx_path)
    idx_stamp = (int(lst.st_mtime_ns), int(lst.st_size))
    with _mem_lock:
        cached = _mem_cache.get(key)
        if cached is not None and (cached[0], cached[1]) == idx_stamp:
            return cached[2], True
    try:
        raw = idx_path.read_bytes()
    except OSError:
        return {}, True
    if len(raw) > _MAX_INDEX_BYTES:
        return {}, True
    parsed = _parse_disk_entries(raw)
    if parsed is None:
        return {}, True
    with _mem_lock:
        _mem_cache[key] = (idx_stamp[0], idx_stamp[1], parsed)
    return parsed, True


def _save_index(idx_path: Path, entries: dict[str, LookupEntry]) -> None:
    """Atomically persist derived lookup entries (best-effort; never fails reads)."""
    try:
        if idx_path.is_symlink():
            return
        parent = idx_path.parent
        if not parent.is_dir():
            return
        serialized = {
            "version": _INDEX_VERSION,
            "entries": {
                name: [
                    entry.stamp[0],
                    entry.stamp[1],
                    entry.stamp[2],
                    entry.stamp[3],
                    entry.worktree_id,
                    entry.worktree_path,
                    list(entry.sessions),
                ]
                for name, entry in entries.items()
            },
        }
        body = json.dumps(serialized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=idx_path.name + ".", suffix=".tmp", dir=str(parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
            locks._replace_lock_file(Path(tmp), idx_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return
        try:
            st = idx_path.lstat()
        except OSError:
            return
        with _mem_lock:
            _mem_cache[str(idx_path)] = (int(st.st_mtime_ns), int(st.st_size), dict(entries))
    except OSError:
        return


def iter_lookup_entries(tracking_path: Path) -> list[LookupEntry]:
    """Return stat-validated lookup entries in sorted YAML filename order."""
    from . import tracking

    if not tracking_path.exists():
        return []
    yaml_entries = record_cache.list_yaml_entries(tracking_path)
    idx_path = index_path_for(tracking_path)
    stored, existed = _load_index(idx_path)

    fresh: dict[str, LookupEntry] = {}
    ordered: list[LookupEntry] = []
    dirty = False
    reporting_context: Any = None

    for yaml_file, stat_result in yaml_entries:
        stamp = _stat_stamp(yaml_file, stat_result)
        if stamp is None:
            continue
        name = yaml_file.name
        hit = stored.get(name)
        if hit is not None and hit.stamp == stamp:
            fresh[name] = hit
            ordered.append(hit)
            continue
        try:
            rec = tracking.load_record(
                yaml_file,
                copy_result=False,
                reporting_context=reporting_context,
                stat_result=stat_result,
            )
            reporting_context = rec._reporting_context
        except Exception:
            continue
        entry = LookupEntry(
            stamp=stamp,
            worktree_id=rec.worktree_id,
            worktree_path=rec.worktree_path or "",
            sessions=tuple(s.session_id for s in (rec.sessions or ()) if s.session_id),
        )
        fresh[name] = entry
        ordered.append(entry)
        dirty = True

    if len(fresh) != len(stored):
        dirty = True
    if dirty and (fresh or existed):
        _save_index(idx_path, fresh)
    return ordered


def find_worktree_id_by_cwd_records(records: Any, cwd: str) -> str | None:
    """Resolve deepest matching worktree_id for ``cwd`` over an iterable of ``WorktreeRecord``s."""
    norm = os.path.normcase(os.path.normpath(cwd)).rstrip("/\\")
    best_id: str | None = None
    best_len = -1
    for rec in records:
        wp = rec.worktree_path
        if not wp:
            continue
        wnorm = os.path.normcase(os.path.normpath(wp)).rstrip("/\\")
        if norm == wnorm or norm.startswith(wnorm + os.sep):
            if len(wnorm) > best_len:
                best_len = len(wnorm)
                best_id = rec.worktree_id
    return best_id


def find_worktree_id_by_cwd(tracking_path: Path, cwd: str) -> str | None:
    """Resolve deepest matching worktree_id for ``cwd`` using the stat-validated index."""
    return find_worktree_id_by_cwd_records(iter_lookup_entries(tracking_path), cwd)


def find_worktree_id_by_session(tracking_path: Path, session_id: str) -> str | None:
    """Resolve unique worktree_id owning ``session_id`` using the stat-validated index."""
    matches = {
        entry.worktree_id
        for entry in iter_lookup_entries(tracking_path)
        if session_id in entry.sessions
    }
    return next(iter(matches)) if len(matches) == 1 else None
