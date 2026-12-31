"""Load a plugin **marketplace** manifest and resolve a plugin's on-disk source
directory, across the Copilot-native and Claude conventions.

A marketplace directory carries a ``marketplace.json`` (at ``.github/plugin/``,
the root, ``.plugin/``, or ``.claude-plugin/`` -- native-first) listing plugins,
each with a ``source``. For a **relative-path** source (``"./my-plugin"`` /
``"my-plugin"``, resolved against the *marketplace root*, optionally under
``metadata.pluginRoot``) this module returns the plugin's directory when it holds
a plugin manifest. Object sources (github/url/git-subdir/npm) are remote and not
resolved to a local dir here.

Every function fails safe: missing / malformed manifests yield ``None`` / empty.
"""

from __future__ import annotations

import collections
import copy
import json
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .conventions import (
    MARKETPLACE_MANIFEST_RELS,
    PLUGIN_MANIFEST_RELS,
    first_existing,
)

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_CACHE_MAX = 128
_SETTLE_NS = 1_000_000_000
_StatKey = tuple[int, int, int, int, int]
_cache_lock = threading.Lock()
_json_cache: collections.OrderedDict[str, tuple[_StatKey, dict[str, Any]]] = collections.OrderedDict()
_manifest_name_cache: collections.OrderedDict[str, tuple[_StatKey, str | None]] = collections.OrderedDict()


def _cache_enabled() -> bool:
    """Use stat-keyed caching only on POSIX where ``st_ctime_ns`` tracks inode changes."""
    return os.name != "nt"


def _stat_key(st: os.stat_result) -> _StatKey:
    return (st.st_ino, st.st_dev, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _is_settled(st: os.stat_result, now_ns: int) -> bool:
    return (now_ns - max(st.st_mtime_ns, st.st_ctime_ns)) >= _SETTLE_NS


def clear_caches() -> None:
    """Clear bounded in-process marketplace/manifest caches (primarily for tests)."""
    with _cache_lock:
        _json_cache.clear()
        _manifest_name_cache.clear()


def _safe_deepcopy_dict(data: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return copy.deepcopy(data)
    except RecursionError:
        return None


@dataclass(frozen=True)
class MarketplacePlugin:
    """One entry in a marketplace's ``plugins`` array."""

    name: str
    source: object
    """The raw ``source`` value -- a relative-path ``str`` or an object mapping."""


@dataclass(frozen=True)
class Marketplace:
    """A parsed marketplace manifest + the directory it was loaded from."""

    root: Path
    """The marketplace root directory (sources resolve relative to this)."""
    name: str
    plugin_root: str = ""
    """``metadata.pluginRoot`` -- a base dir prefixed to relative plugin sources."""
    plugins: dict[str, MarketplacePlugin] = field(default_factory=dict)
    duplicates: frozenset[str] = frozenset()
    """Plugin names declared more than once; never resolvable."""


def _load_json(path: Path) -> dict[str, Any] | None:
    cache_key = os.path.normcase(os.path.abspath(str(path)))
    use_cache = _cache_enabled()
    stat_key: _StatKey | None = None
    now_ns = time.time_ns() if use_cache else 0
    if use_cache:
        try:
            st = path.stat()
        except OSError:
            with _cache_lock:
                _json_cache.pop(cache_key, None)
            return None
        if not stat.S_ISREG(st.st_mode):
            with _cache_lock:
                _json_cache.pop(cache_key, None)
            return None
        stat_key = _stat_key(st)
        if _is_settled(st, now_ns):
            cached_val: dict[str, Any] | None = None
            with _cache_lock:
                cached = _json_cache.get(cache_key)
                if cached is not None and cached[0] == stat_key:
                    _json_cache.move_to_end(cache_key)
                    cached_val = cached[1]
            if cached_val is not None:
                copied = _safe_deepcopy_dict(cached_val)
                if copied is not None:
                    return copied
                with _cache_lock:
                    _json_cache.pop(cache_key, None)
    try:
        if not use_cache and not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as handle:
            st_read = os.fstat(handle.fileno())
            text = handle.read()
        data = json.loads(text)
    except Exception:
        if use_cache:
            with _cache_lock:
                _json_cache.pop(cache_key, None)
        return None
    if not isinstance(data, dict):
        if use_cache:
            with _cache_lock:
                _json_cache.pop(cache_key, None)
        return None
    if (
        use_cache
        and stat.S_ISREG(st_read.st_mode)
        and _stat_key(st_read) == stat_key
        and _is_settled(st_read, now_ns)
    ):
        stored = _safe_deepcopy_dict(data)
        with _cache_lock:
            if stored is not None:
                _json_cache[cache_key] = (stat_key, stored)
                _json_cache.move_to_end(cache_key)
                while len(_json_cache) > _CACHE_MAX:
                    _json_cache.popitem(last=False)
            else:
                _json_cache.pop(cache_key, None)
    elif use_cache:
        with _cache_lock:
            _json_cache.pop(cache_key, None)
    return data


def marketplace_manifest_path(marketplace_dir: str | Path) -> Path | None:
    """The marketplace manifest path within ``marketplace_dir`` (native-first)."""
    return first_existing(Path(marketplace_dir), MARKETPLACE_MANIFEST_RELS)


def load_marketplace(marketplace_dir: str | Path) -> Marketplace | None:
    """Load + parse a marketplace manifest from ``marketplace_dir``.

    Returns ``None`` when no manifest is found or it is malformed. The manifest
    may live at any recognized location; ``root`` is always ``marketplace_dir``
    (plugin sources resolve relative to the root, **not** the manifest's
    subdirectory -- matching both docs).
    """
    root = Path(marketplace_dir)
    manifest_path = marketplace_manifest_path(root)
    if manifest_path is None:
        return None
    data = _load_json(manifest_path)
    if data is None:
        return None
    raw_name = data.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    name = raw_name.strip()
    meta = data.get("metadata")
    plugin_root = ""
    if isinstance(meta, dict):
        pr = meta.get("pluginRoot")
        if isinstance(pr, str):
            plugin_root = pr.strip()
    plugins: dict[str, MarketplacePlugin] = {}
    duplicates: set[str] = set()
    raw = data.get("plugins")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            raw_plugin_name = item.get("name")
            if not isinstance(raw_plugin_name, str) or not raw_plugin_name.strip():
                continue
            pname = raw_plugin_name.strip()
            if pname in plugins:
                duplicates.add(pname)
                continue
            plugins[pname] = MarketplacePlugin(name=pname, source=item.get("source"))
    return Marketplace(
        root=root,
        name=name,
        plugin_root=plugin_root,
        plugins=plugins,
        duplicates=frozenset(duplicates),
    )


def _relative_source_dir(mp: Marketplace, source: str) -> Path | None:
    """Resolve a relative-path plugin ``source`` to a dir under the marketplace.

    Honors ``metadata.pluginRoot`` as a prefix. A leading ``./`` is optional. An
    absolute source is rejected (relative-only per both specs)."""
    s = source.strip()
    if not s:
        return None
    p = Path(s)
    if p.is_absolute():
        return None
    plugin_root = Path(mp.plugin_root) if mp.plugin_root else Path()
    if plugin_root.is_absolute():
        return None
    try:
        root = mp.root.resolve(strict=True)
        candidate = (root / plugin_root / p).resolve(strict=True)
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(info, "st_reparse_tag", 0)
    )


def _plugin_manifest_name(plugin_dir: Path) -> str | None:
    use_cache = _cache_enabled()
    for rel in PLUGIN_MANIFEST_RELS:
        path = plugin_dir.joinpath(*rel)
        cache_key = os.path.normcase(os.path.abspath(str(path))) if use_cache else ""
        try:
            info = path.lstat()
        except OSError:
            if use_cache:
                with _cache_lock:
                    _manifest_name_cache.pop(cache_key, None)
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or _is_reparse(info)
        ):
            if use_cache:
                with _cache_lock:
                    _manifest_name_cache.pop(cache_key, None)
            return None
        stat_key = _stat_key(info) if use_cache else None
        now_ns = time.time_ns() if use_cache else 0
        if use_cache and stat_key is not None and _is_settled(info, now_ns):
            with _cache_lock:
                cached = _manifest_name_cache.get(cache_key)
                if cached is not None and cached[0] == stat_key:
                    _manifest_name_cache.move_to_end(cache_key)
                    return cached[1]
        try:
            with path.open("r", encoding="utf-8") as handle:
                st_read = os.fstat(handle.fileno())
                text = handle.read()
            data = json.loads(text)
        except Exception:
            if use_cache:
                with _cache_lock:
                    _manifest_name_cache.pop(cache_key, None)
            return None
        if not isinstance(data, dict):
            if use_cache:
                with _cache_lock:
                    _manifest_name_cache.pop(cache_key, None)
            return None
        manifest_name = data.get("name")
        result = manifest_name.strip() if isinstance(manifest_name, str) else None
        if (
            use_cache
            and stat_key is not None
            and stat.S_ISREG(st_read.st_mode)
            and _stat_key(st_read) == stat_key
            and _is_settled(st_read, now_ns)
        ):
            with _cache_lock:
                _manifest_name_cache[cache_key] = (stat_key, result)
                _manifest_name_cache.move_to_end(cache_key)
                while len(_manifest_name_cache) > _CACHE_MAX:
                    _manifest_name_cache.popitem(last=False)
        elif use_cache:
            with _cache_lock:
                _manifest_name_cache.pop(cache_key, None)
        return result
    return None


def plugin_dir(mp: Marketplace, name: str) -> Path | None:
    """The local source directory for plugin ``name`` in marketplace ``mp``.

    Only **relative-path** sources resolve to a local dir (and only when the dir
    holds a plugin manifest). Object sources (github/url/git-subdir/npm) are remote
    -> ``None``. Unknown plugin -> ``None``.
    """
    if name in mp.duplicates:
        return None
    entry = mp.plugins.get(name)
    if entry is None or not isinstance(entry.source, str):
        return None
    d = _relative_source_dir(mp, entry.source)
    if d is not None and _plugin_manifest_name(d) == name:
        return d
    return None
