"""Single-scandir session directory inspection and stat-validated caches."""

from __future__ import annotations

import collections
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import yaml

_T = TypeVar("_T")

_YamlSafeLoader: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_PLACEHOLDER = ("", "|-", "|", ">-", ">", "null", "Untitled")

# Bounded LRU cap and racy-mtime guard (1 s) so rapidly overwritten files never
# serve stale entries on coarse-mtime filesystems.
MAX_ENTRIES = 8192
MAX_EMPTY_LOCK_DIRS = 16384
_RACY_WINDOW_NS = 1_000_000_000

_FileId = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class WorkspaceMetadata:
    """Immutable read-only fields extracted from ``workspace.yaml``."""

    has_mapping: bool
    cwd: str
    updated_at: str
    display_text: str
    started_at_raw: str = ""
    raw_summary: str = ""


@dataclass(frozen=True)
class SessionDirListing:
    """Facts gathered in one ``os.scandir`` pass over a session directory."""

    detached: bool
    has_workspace: bool
    workspace_stat: os.stat_result | None
    has_events: bool
    events_stat: os.stat_result | None
    has_substatus: bool
    substatus_stat: os.stat_result | None
    has_sidecar: bool
    sidecar_stat: os.stat_result | None
    has_session_db: bool
    has_context: bool
    lock_files: tuple[Path, ...]


_lock = threading.Lock()
_workspace_cache: collections.OrderedDict[str, tuple[_FileId, WorkspaceMetadata]] = (
    collections.OrderedDict()
)
_messages_cache: collections.OrderedDict[
    str, tuple[tuple[_FileId | None, _FileId | None, _FileId | None], tuple[int, str | None]]
] = collections.OrderedDict()
_empty_lock_dirs: collections.OrderedDict[str, _FileId] = collections.OrderedDict()
_empty_bridge_lock_dirs: collections.OrderedDict[str, _FileId] = collections.OrderedDict()
_bridge_lock_cache: collections.OrderedDict[
    str, tuple[_FileId, Callable[[Path], dict[str, Any] | None], dict[str, Any] | None]
] = collections.OrderedDict()
_context_cache: collections.OrderedDict[str, tuple[_FileId, int | None]] = (
    collections.OrderedDict()
)
_substatus_cache: collections.OrderedDict[
    str, tuple[_FileId, tuple[str, str, bool, str | None, str] | None]
] = collections.OrderedDict()
_rest_cache: collections.OrderedDict[str, tuple[_FileId, str | None]] = (
    collections.OrderedDict()
)


def clear() -> None:
    """Drop all cached session metadata (intended for tests)."""
    with _lock:
        _workspace_cache.clear()
        _messages_cache.clear()
        _empty_lock_dirs.clear()
        _empty_bridge_lock_dirs.clear()
        _bridge_lock_cache.clear()
        _context_cache.clear()
        _substatus_cache.clear()
        _rest_cache.clear()


def _file_id(st: os.stat_result | None) -> _FileId | None:
    if st is None:
        return None
    # On Windows, DirEntry.stat() populates size/mtime/ctime from FindFirstFile
    # with st_ino=0, st_dev=0 while os.stat() fills them in; normalize to match
    # both without forcing an extra os.stat() syscall per session directory.
    if os.name == "nt":
        return (0, 0, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _stat_or_none(path: str | os.PathLike[str]) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:
        return None


def _is_settled(st: os.stat_result | None, now_ns: int) -> bool:
    if st is None:
        return True
    return now_ns - st.st_mtime_ns >= _RACY_WINDOW_NS


def _entry_exists(dirent: os.DirEntry[str], path: Path) -> bool:
    try:
        if not dirent.is_symlink():
            return True
    except OSError:
        return False
    return path.exists()


def _entry_stat(dirent: os.DirEntry[str]) -> os.stat_result | None:
    try:
        return dirent.stat(follow_symlinks=True)
    except OSError:
        return None


def scan_session_dir(entry: Path) -> SessionDirListing | None:
    """Inspect a session directory in one ``os.scandir`` pass.

    Returns ``None`` when *entry* does not exist or is not a directory.
    Propagates unexpected ``OSError`` (such as ``PermissionError``) so strict
    callers can surface unavailability.
    """
    try:
        with os.scandir(entry) as entries:
            items = list(entries)
    except (FileNotFoundError, NotADirectoryError):
        return None

    detached = False
    has_workspace = False
    workspace_stat: os.stat_result | None = None
    has_events = False
    events_stat: os.stat_result | None = None
    has_substatus = False
    substatus_stat: os.stat_result | None = None
    has_sidecar = False
    sidecar_stat: os.stat_result | None = None
    has_session_db = False
    has_context = False
    lock_files: list[Path] = []
    windows = os.name == "nt"

    for item in items:
        raw_name = item.name
        key = raw_name.lower() if windows else raw_name
        if key == ".detached":
            if _entry_exists(item, entry / raw_name):
                detached = True
        elif key == "workspace.yaml":
            st = _entry_stat(item)
            if st is not None:
                has_workspace = True
                workspace_stat = st
        elif key == "events.jsonl":
            st = _entry_stat(item)
            if st is not None:
                has_events = True
                events_stat = st
        elif key == "substatus.json":
            st = _entry_stat(item)
            if st is not None:
                has_substatus = True
                substatus_stat = st
        elif key == ".aw-turns.json":
            st = _entry_stat(item)
            if st is not None:
                has_sidecar = True
                sidecar_stat = st
        elif key == "session.db":
            if _entry_exists(item, entry / raw_name):
                has_session_db = True
        elif key == "context.json":
            if _entry_exists(item, entry / raw_name):
                has_context = True
        elif key.startswith("inuse.") and key.endswith(".lock"):
            lock_files.append(Path(item.path))

    return SessionDirListing(
        detached=detached,
        has_workspace=has_workspace,
        workspace_stat=workspace_stat,
        has_events=has_events,
        events_stat=events_stat,
        has_substatus=has_substatus,
        substatus_stat=substatus_stat,
        has_sidecar=has_sidecar,
        sidecar_stat=sidecar_stat,
        has_session_db=has_session_db,
        has_context=has_context,
        lock_files=tuple(lock_files),
    )


def _parse_workspace_yaml(ws_path: Path) -> tuple[WorkspaceMetadata, bool]:
    try:
        with open(ws_path, encoding="utf-8") as handle:
            ws_data = yaml.load(handle, Loader=_YamlSafeLoader)
    except Exception:
        return WorkspaceMetadata(has_mapping=False, cwd="", updated_at="", display_text=""), False
    if not ws_data or not isinstance(ws_data, dict):
        return WorkspaceMetadata(has_mapping=False, cwd="", updated_at="", display_text=""), False
    raw_cwd = ws_data.get("cwd", "")
    cwd = raw_cwd if isinstance(raw_cwd, str) else ""
    updated_at = str(ws_data.get("updated_at", ""))
    display_text = ""
    summary = ws_data.get("summary", "")
    if isinstance(summary, str) and summary.strip() and summary not in _PLACEHOLDER:
        display_text = summary.strip()
    if not display_text:
        name = ws_data.get("name", "")
        if isinstance(name, str) and name.strip() and name not in _PLACEHOLDER:
            display_text = name.strip()
    if len(display_text) > 60:
        display_text = display_text[:57] + "..."
    started_val = ws_data.get("created_at") or ws_data.get("updated_at")
    if started_val is None:
        started_at_raw = ""
    elif hasattr(started_val, "isoformat"):
        started_at_raw = str(started_val.isoformat())
    else:
        started_at_raw = str(started_val)
    raw_sum = ws_data.get("summary") or ws_data.get("name") or ""
    raw_summary = raw_sum.strip() if isinstance(raw_sum, str) else ""
    return (
        WorkspaceMetadata(
            has_mapping=True,
            cwd=cwd,
            updated_at=updated_at,
            display_text=display_text,
            started_at_raw=started_at_raw,
            raw_summary=raw_summary,
        ),
        True,
    )


def read_workspace_metadata(
    ws_path: Path, stat_result: os.stat_result | None = None,
) -> WorkspaceMetadata | None:
    """Read ``workspace.yaml`` fields, reusing settled unchanged mappings."""
    cache_key = os.path.normcase(str(ws_path))
    st = stat_result if stat_result is not None else _stat_or_none(ws_path)
    if st is None:
        with _lock:
            _workspace_cache.pop(cache_key, None)
        return None
    identity = _file_id(st)
    assert identity is not None
    now_ns = time.time_ns()
    if _is_settled(st, now_ns):
        with _lock:
            hit = _workspace_cache.get(cache_key)
            if hit is not None and hit[0] == identity:
                _workspace_cache.move_to_end(cache_key)
                return hit[1]
    meta, cacheable = _parse_workspace_yaml(ws_path)
    after = _stat_or_none(ws_path)
    after_id = _file_id(after)
    if cacheable and after_id == identity and _is_settled(after, time.time_ns()):
        with _lock:
            _workspace_cache[cache_key] = (identity, meta)
            _workspace_cache.move_to_end(cache_key)
            while len(_workspace_cache) > MAX_ENTRIES:
                _workspace_cache.popitem(last=False)
    else:
        with _lock:
            _workspace_cache.pop(cache_key, None)
    return meta


def read_session_cwd(entry: Path) -> str:
    """Read a session dir's recorded working directory (``workspace.yaml``)."""
    meta = read_workspace_metadata(entry / "workspace.yaml")
    return meta.cwd if meta is not None else ""


def read_messages_cached(
    entry: Path,
    loader: Callable[[Path], tuple[int, str | None, bool]],
    *,
    events_stat: os.stat_result | None = None,
    substatus_stat: os.stat_result | None = None,
    sidecar_stat: os.stat_result | None = None,
    stats_known: bool = False,
) -> tuple[int, str | None]:
    """Run ``loader(entry)``, reusing settled unchanged reads that succeeded."""
    cache_key = os.path.normcase(str(entry))
    ev_st = events_stat if stats_known else _stat_or_none(entry / "events.jsonl")
    sub_st = substatus_stat if stats_known else _stat_or_none(entry / "substatus.json")
    sc_st = sidecar_stat if stats_known else _stat_or_none(entry / ".aw-turns.json")
    stamp = (_file_id(ev_st), _file_id(sub_st), _file_id(sc_st))
    now_ns = time.time_ns()
    if _is_settled(ev_st, now_ns) and _is_settled(sub_st, now_ns) and _is_settled(sc_st, now_ns):
        with _lock:
            hit = _messages_cache.get(cache_key)
            if hit is not None and hit[0] == stamp:
                _messages_cache.move_to_end(cache_key)
                return hit[1]
    turns, last, ok = loader(entry)
    result = (turns, last)
    after_ev = _stat_or_none(entry / "events.jsonl")
    after_sub = _stat_or_none(entry / "substatus.json")
    after_sc = _stat_or_none(entry / ".aw-turns.json")
    after_stamp = (_file_id(after_ev), _file_id(after_sub), _file_id(after_sc))
    end_ns = time.time_ns()
    if (
        ok
        and after_stamp == stamp
        and _is_settled(after_ev, end_ns)
        and _is_settled(after_sub, end_ns)
        and _is_settled(after_sc, end_ns)
    ):
        with _lock:
            _messages_cache[cache_key] = (stamp, result)
            _messages_cache.move_to_end(cache_key)
            while len(_messages_cache) > MAX_ENTRIES:
                _messages_cache.popitem(last=False)
    else:
        with _lock:
            _messages_cache.pop(cache_key, None)
    return result


def read_lock_pids_cached_checked(
    entry: str | Path,
    loader: Callable[[Path], tuple[list[int], bool]],
    *,
    dir_stat: os.stat_result | None = None,
) -> tuple[list[int], bool]:
    """Read lock PIDs via ``loader`` and report whether the directory scan succeeded.

    Uses ``os.stat(entry)`` directly (never parent ``DirEntry.stat()``), because
    NTFS updates the directory's own ``$STANDARD_INFORMATION`` timestamp on child
    file create/unlink while leaving the parent's cached ``WIN32_FIND_DATA`` entry
    unchanged. Directories that hold any lock file or fail to scan are never cached.
    """
    entry_str = entry if isinstance(entry, str) else os.fspath(entry)
    cache_key = os.path.normcase(entry_str)
    st = dir_stat if dir_stat is not None else _stat_or_none(entry_str)
    if st is None:
        with _lock:
            _empty_lock_dirs.pop(cache_key, None)
        return [], False
    identity = _file_id(st)
    assert identity is not None
    if _is_settled(st, time.time_ns()):
        with _lock:
            if _empty_lock_dirs.get(cache_key) == identity:
                _empty_lock_dirs.move_to_end(cache_key)
                return [], True
    entry_path = entry if isinstance(entry, Path) else Path(entry_str)
    pids, ok = loader(entry_path)
    after = _stat_or_none(entry_str)
    after_id = _file_id(after)
    if ok and not pids and after_id == identity and _is_settled(after, time.time_ns()):
        with _lock:
            _empty_lock_dirs[cache_key] = identity
            _empty_lock_dirs.move_to_end(cache_key)
            while len(_empty_lock_dirs) > MAX_EMPTY_LOCK_DIRS:
                _empty_lock_dirs.popitem(last=False)
    else:
        with _lock:
            _empty_lock_dirs.pop(cache_key, None)
    return pids, ok


def read_bridge_lock_cached(
    entry: str | Path,
    reader: Callable[[Path], dict[str, Any] | None],
    *,
    dir_stat: os.stat_result | None = None,
) -> dict[str, Any] | None:
    """Read ``entry / 'bridge.lock'`` via ``reader``, caching settled absence and payloads.

    Uses direct ``os.stat(entry)`` (never parent ``DirEntry.stat()``) for the
    same NTFS timestamp reason as :func:`read_lock_pids_cached_checked`. Settled
    existing ``bridge.lock`` payloads are cached by file identity while callers
    always evaluate PID liveness fresh.
    """
    entry_str = entry if isinstance(entry, str) else os.fspath(entry)
    cache_key = os.path.normcase(entry_str)
    st = dir_stat if dir_stat is not None else _stat_or_none(entry_str)
    if st is None:
        with _lock:
            _empty_bridge_lock_dirs.pop(cache_key, None)
            _bridge_lock_cache.pop(cache_key, None)
        return None
    identity = _file_id(st)
    assert identity is not None
    now_ns = time.time_ns()
    if _is_settled(st, now_ns):
        with _lock:
            if _empty_bridge_lock_dirs.get(cache_key) == identity:
                _empty_bridge_lock_dirs.move_to_end(cache_key)
                return None
    lock_str = os.path.join(entry_str, "bridge.lock")
    try:
        lock_st = os.stat(lock_str)
    except (FileNotFoundError, NotADirectoryError):
        after = _stat_or_none(entry_str)
        after_id = _file_id(after)
        with _lock:
            _bridge_lock_cache.pop(cache_key, None)
            if after_id == identity and _is_settled(after, time.time_ns()):
                _empty_bridge_lock_dirs[cache_key] = identity
                _empty_bridge_lock_dirs.move_to_end(cache_key)
                while len(_empty_bridge_lock_dirs) > MAX_EMPTY_LOCK_DIRS:
                    _empty_bridge_lock_dirs.popitem(last=False)
            else:
                _empty_bridge_lock_dirs.pop(cache_key, None)
        return None
    except OSError:
        with _lock:
            _empty_bridge_lock_dirs.pop(cache_key, None)
            _bridge_lock_cache.pop(cache_key, None)
        return reader(Path(lock_str))
    lock_id = _file_id(lock_st)
    assert lock_id is not None
    if _is_settled(lock_st, now_ns):
        with _lock:
            _empty_bridge_lock_dirs.pop(cache_key, None)
            hit = _bridge_lock_cache.get(cache_key)
            if hit is not None and hit[0] == lock_id and hit[1] is reader:
                _bridge_lock_cache.move_to_end(cache_key)
                return dict(hit[2]) if hit[2] is not None else None
    else:
        with _lock:
            _empty_bridge_lock_dirs.pop(cache_key, None)
    data = reader(Path(lock_str))
    after_lock = _stat_or_none(lock_str)
    after_lock_id = _file_id(after_lock)
    if after_lock_id == lock_id and _is_settled(after_lock, time.time_ns()):
        stored = dict(data) if data is not None else None
        with _lock:
            _bridge_lock_cache[cache_key] = (lock_id, reader, stored)
            _bridge_lock_cache.move_to_end(cache_key)
            while len(_bridge_lock_cache) > MAX_ENTRIES:
                _bridge_lock_cache.popitem(last=False)
    else:
        with _lock:
            _bridge_lock_cache.pop(cache_key, None)
    return data


def read_lock_pids_cached(
    entry: Path,
    loader: Callable[[Path], tuple[list[int], bool]],
) -> list[int]:
    """Read lock PIDs via ``loader``, caching settled directories with no locks."""
    return read_lock_pids_cached_checked(entry, loader)[0]


# Bounded tail window (bytes) for coarse rest inference from events.jsonl.
_REST_TAIL_WINDOW = 65536


def _read_settled_file(
    path: Path,
    cache: collections.OrderedDict[str, tuple[_FileId, _T]],
    loader: Callable[[Path], tuple[_T, bool]],
    *,
    stat_result: os.stat_result | None = None,
) -> _T | None:
    """Run ``loader(path)``, reusing settled unchanged reads that succeeded."""
    cache_key = os.path.normcase(str(path))
    st = stat_result if stat_result is not None else _stat_or_none(path)
    if st is None:
        with _lock:
            cache.pop(cache_key, None)
        return None
    identity = _file_id(st)
    assert identity is not None
    if _is_settled(st, time.time_ns()):
        with _lock:
            hit = cache.get(cache_key)
            if hit is not None and hit[0] == identity:
                cache.move_to_end(cache_key)
                return hit[1]
    value, ok = loader(path)
    after = _stat_or_none(path)
    after_id = _file_id(after)
    if ok and after_id == identity and _is_settled(after, time.time_ns()):
        with _lock:
            cache[cache_key] = (identity, value)
            cache.move_to_end(cache_key)
            while len(cache) > MAX_ENTRIES:
                cache.popitem(last=False)
    else:
        with _lock:
            cache.pop(cache_key, None)
    return value


def _load_context_pct(f: Path) -> tuple[int | None, bool]:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None, False
    if not isinstance(data, dict):
        return None, True
    pct = data.get("utilizationPct")
    if isinstance(pct, bool):
        return None, True
    if isinstance(pct, (int, float)):
        return max(0, min(100, int(round(pct)))), True
    return None, True


def _read_context_pct(entry: Path) -> int | None:
    """Read context-window utilization percentage from ``context.json``."""
    return _read_settled_file(entry / "context.json", _context_cache, _load_context_pct)


def _load_substatus(f: Path) -> tuple[tuple[str, str, bool, str | None, str] | None, bool]:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None, False
    if not isinstance(data, dict):
        return None, True
    intent = data.get("intent")
    if not isinstance(intent, str) or not intent.strip():
        return None, True
    updated_at = data.get("updatedAt")
    updated_at = updated_at if isinstance(updated_at, str) else ""
    idle = bool(data.get("idle"))
    rest = data.get("rest")
    rest = rest if isinstance(rest, str) and rest.strip() else None
    if rest is None:
        rest = "idle" if idle else None
    rest_at = data.get("restAt")
    rest_at = rest_at if isinstance(rest_at, str) else ""
    return (intent.strip(), updated_at, idle, rest, rest_at), True


def _read_substatus(entry: Path) -> tuple[str, str, bool, str | None, str] | None:
    """Read live agent-intent and rest pulse from ``substatus.json``."""
    return _read_settled_file(entry / "substatus.json", _substatus_cache, _load_substatus)


def _load_rest_from_events(events: Path) -> tuple[str | None, bool]:
    try:
        size = events.stat().st_size
        if size <= 0:
            return None, True
        with open(events, "rb") as f:
            f.seek(max(0, size - _REST_TAIL_WINDOW))
            tail = f.read()
    except OSError:
        return None, False
    last: str | None = None
    for line in tail.split(b"\n"):
        if b'"assistant.turn_end"' in line:
            last = "idle"
        elif b'"assistant.turn_start"' in line:
            last = "busy"
    return last, True


def _infer_rest_from_events(entry: Path) -> str | None:
    """Coarse, extension-free at-rest inference from a bounded ``events.jsonl`` tail."""
    return _read_settled_file(entry / "events.jsonl", _rest_cache, _load_rest_from_events)
