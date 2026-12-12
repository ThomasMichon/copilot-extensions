"""Filesystem checks shared by installed- and marketplace-root resolution."""

from __future__ import annotations

import collections
import os
import stat
import threading
import time
from pathlib import Path

from dropin_registry import ScanAuthority
from plugin_resolve import PLUGIN_MANIFEST_RELS

from ._config_io import _load_json_object_with_stat

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_MANIFEST_CACHE_MAX = 256
_MANIFEST_SETTLE_NS = 1_000_000_000
_manifest_cache_lock = threading.Lock()
_manifest_cache: collections.OrderedDict[
    str, tuple[tuple[int, int, int, int, int], str]
] = collections.OrderedDict()


def _cache_enabled() -> bool:
    """Use stat-keyed caching only on POSIX where ``st_ctime_ns`` tracks inode changes."""
    return os.name != "nt"


def _is_settled(info: os.stat_result, now_ns: int) -> bool:
    """Require both mtime and ctime to be outside the coarse-timestamp settle window."""
    return (now_ns - max(info.st_mtime_ns, info.st_ctime_ns)) >= _MANIFEST_SETTLE_NS


def _manifest_stat_key(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_ino, info.st_dev, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(info, "st_reparse_tag", 0)
    )


def _regular_directory(path: Path) -> tuple[Path | None, str | None]:
    try:
        info = path.lstat()
        canonical = path.resolve(strict=True)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, str(exc)
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or _is_reparse(info)
    ):
        return None, "path must be a non-reparse directory"
    return canonical, None


def _manifest_name(root: Path) -> tuple[str | None, str | None, bool]:
    for rel in PLUGIN_MANIFEST_RELS:
        path = root.joinpath(*rel)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return None, str(exc), True
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or _is_reparse(info)
        ):
            return None, "plugin manifest must be a regular non-reparse file", False
        use_cache = _cache_enabled()
        cache_key = str(path)
        stat_key = _manifest_stat_key(info)
        now_ns = time.time_ns()
        if use_cache and _is_settled(info, now_ns):
            with _manifest_cache_lock:
                cached = _manifest_cache.get(cache_key)
                if cached is not None and cached[0] == stat_key:
                    _manifest_cache.move_to_end(cache_key)
                    return cached[1], None, False
        authority, data, findings, handle_stat = _load_json_object_with_stat(path)
        if authority is ScanAuthority.INDETERMINATE:
            with _manifest_cache_lock:
                _manifest_cache.pop(cache_key, None)
            indeterminate = findings[0].reason == "entry-indeterminate"
            return None, findings[0].detail or findings[0].reason, indeterminate
        name = data.get("name")
        if isinstance(name, str) and name.strip():
            stripped = name.strip()
            if (
                use_cache
                and handle_stat is not None
                and _manifest_stat_key(handle_stat) == stat_key
                and _is_settled(handle_stat, time.time_ns())
            ):
                with _manifest_cache_lock:
                    _manifest_cache[cache_key] = (stat_key, stripped)
                    _manifest_cache.move_to_end(cache_key)
                    while len(_manifest_cache) > _MANIFEST_CACHE_MAX:
                        _manifest_cache.popitem(last=False)
            return stripped, None, False
        with _manifest_cache_lock:
            _manifest_cache.pop(cache_key, None)
        return None, "plugin manifest requires a non-empty name", False
    return None, "plugin manifest is missing", False


def _valid_source_part(value: str) -> bool:
    return bool(
        value
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and "@" not in value
    )
