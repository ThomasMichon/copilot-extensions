"""Read repo/user plugin-activation settings from JSON and YAML config files."""

from __future__ import annotations

import collections
import copy
from dataclasses import dataclass, field
import importlib
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any

from dropin_registry import Finding, ScanAuthority
from plugin_resolve import RepoPluginSettings, split_source

from ._findings import _combine_authority, _finding
from .state import PluginStateError, read_json_object_with_stat

yaml: Any = importlib.import_module("yaml")
_FastSafeLoader: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_CACHE_MAX = 64
_JSON_CACHE_MAX = 64
_YAML_SETTLE_NS = 1_000_000_000
_yaml_cache_lock = threading.Lock()
_yaml_cache: collections.OrderedDict[
    str, tuple[tuple[int, int, int, int, int], dict[object, Any]]
] = collections.OrderedDict()
_json_cache_lock = threading.Lock()
_json_cache: collections.OrderedDict[
    tuple[str, bool], tuple[tuple[int, int, int, int, int], dict[str, Any]]
] = collections.OrderedDict()


def _cache_enabled() -> bool:
    """Use stat-keyed caching only on POSIX where ``st_ctime_ns`` tracks inode changes."""
    return os.name != "nt"


def _is_settled(st: os.stat_result, now_ns: int) -> bool:
    """Require both mtime and ctime to be outside the coarse-timestamp settle window."""
    return (now_ns - max(st.st_mtime_ns, st.st_ctime_ns)) >= _YAML_SETTLE_NS


def _yaml_stat_key(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_ino, st.st_dev, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _safe_deepcopy_json(data: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return copy.deepcopy(data)
    except RecursionError:
        return None


@dataclass
class _SettingsLoad:
    settings: RepoPluginSettings = field(default_factory=RepoPluginSettings)
    authority: ScanAuthority = ScanAuthority.ABSENT
    findings: list[Finding] = field(default_factory=list)
    enabled_origins: dict[str, Path] = field(default_factory=dict)
    marketplace_origins: dict[str, Path] = field(default_factory=dict)


def _load_json_object_with_stat(
    path: Path,
    *,
    max_bytes: int | None = None,
    allow_utf8_bom: bool = False,
) -> tuple[ScanAuthority, dict[str, Any], list[Finding], os.stat_result | None]:
    cache_key = (os.path.normcase(os.path.abspath(str(path))), allow_utf8_bom)
    use_cache = _cache_enabled()
    stat_key: tuple[int, int, int, int, int] | None = None
    now_ns = time.time_ns() if use_cache else 0
    if use_cache:
        try:
            st_pre = path.stat()
        except FileNotFoundError:
            with _json_cache_lock:
                _json_cache.pop(cache_key, None)
            return ScanAuthority.ABSENT, {}, [], None
        except OSError:
            st_pre = None
        if (
            st_pre is not None and stat.S_ISREG(st_pre.st_mode)
            and (max_bytes is None or st_pre.st_size <= max_bytes)
        ):
            stat_key = _yaml_stat_key(st_pre)
            if _is_settled(st_pre, now_ns):
                cached_val: dict[str, Any] | None = None
                with _json_cache_lock:
                    cached = _json_cache.get(cache_key)
                    if cached is not None and cached[0] == stat_key:
                        _json_cache.move_to_end(cache_key)
                        cached_val = cached[1]
                if cached_val is not None:
                    copied = _safe_deepcopy_json(cached_val)
                    if copied is not None:
                        return ScanAuthority.COMPLETE, copied, [], st_pre
                    with _json_cache_lock:
                        _json_cache.pop(cache_key, None)
    elif not path.exists():
        return ScanAuthority.ABSENT, {}, [], None
    try:
        _, data, st = (
            read_json_object_with_stat(path) if max_bytes is None and not allow_utf8_bom
            else read_json_object_with_stat(
                path, max_bytes=max_bytes, allow_utf8_bom=allow_utf8_bom,
            )
        )
    except PluginStateError as exc:
        if use_cache:
            with _json_cache_lock:
                _json_cache.pop(cache_key, None)
        if isinstance(exc.__cause__, FileNotFoundError):
            return ScanAuthority.ABSENT, {}, [], None
        reason = (
            "entry-indeterminate"
            if isinstance(exc.__cause__, (OSError, UnicodeError))
            else "invalid-entry"
        )
        return (
            ScanAuthority.INDETERMINATE,
            {},
            [
                _finding(
                    path,
                    reason,
                    status="indeterminate",
                    detail=str(exc),
                )
            ],
            None,
        )
    if (
        use_cache
        and stat_key is not None
        and st is not None
        and stat.S_ISREG(st.st_mode)
        and _yaml_stat_key(st) == stat_key
        and _is_settled(st, now_ns)
    ):
        stored = _safe_deepcopy_json(data)
        with _json_cache_lock:
            if stored is not None:
                _json_cache[cache_key] = (stat_key, stored)
                _json_cache.move_to_end(cache_key)
                while len(_json_cache) > _JSON_CACHE_MAX:
                    _json_cache.popitem(last=False)
            else:
                _json_cache.pop(cache_key, None)
    elif use_cache:
        with _json_cache_lock:
            _json_cache.pop(cache_key, None)
    return ScanAuthority.COMPLETE, data, [], st


def _load_json_object(
    path: Path, *, max_bytes: int | None = None, allow_utf8_bom: bool = False,
) -> tuple[ScanAuthority, dict[str, Any], list[Finding]]:
    authority, data, findings, _st = _load_json_object_with_stat(
        path, max_bytes=max_bytes, allow_utf8_bom=allow_utf8_bom,
    )
    return authority, data, findings


def _read_settings(
    base: Path,
    rels: tuple[tuple[str, ...], ...],
    *,
    plugin_names: tuple[str, ...] | None = None,
    max_bytes: int | None = None,
) -> _SettingsLoad:
    enabled: dict[str, bool] = {}
    marketplaces: dict[str, dict[str, Any]] = {}
    enabled_origins: dict[str, Path] = {}
    marketplace_origins: dict[str, Path] = {}
    findings: list[Finding] = []
    authorities: list[ScanAuthority] = []
    selected_names = frozenset(plugin_names) if plugin_names is not None else None

    for rel in rels:
        path = base.joinpath(*rel)
        authority, data, read_findings = _load_json_object(
            path, max_bytes=max_bytes, allow_utf8_bom=True,
        )
        authorities.append(authority)
        findings.extend(read_findings)
        if authority is not ScanAuthority.COMPLETE:
            continue

        raw_enabled = data.get("enabledPlugins")
        if raw_enabled is not None and not isinstance(raw_enabled, dict):
            authorities.append(ScanAuthority.INDETERMINATE)
            findings.append(
                _finding(
                    path,
                    "invalid-entry",
                    status="indeterminate",
                    detail="enabledPlugins must be an object",
                )
            )
        elif isinstance(raw_enabled, dict):
            for source, value in raw_enabled.items():
                if (
                    selected_names is not None
                    and isinstance(source, str)
                    and split_source(source)[0] not in selected_names
                ):
                    continue
                if not isinstance(source, str) or not isinstance(value, bool):
                    authorities.append(ScanAuthority.INDETERMINATE)
                    findings.append(
                        _finding(
                            path,
                            "invalid-entry",
                            status="indeterminate",
                            target=str(source),
                            detail="enabledPlugins entries require string keys and booleans",
                        )
                    )
                    continue
                enabled[source] = value
                enabled_origins[source] = path

        raw_marketplaces = data.get("extraKnownMarketplaces")
        if raw_marketplaces is not None and not isinstance(raw_marketplaces, dict):
            authorities.append(ScanAuthority.INDETERMINATE)
            findings.append(
                _finding(
                    path,
                    "invalid-entry",
                    status="indeterminate",
                    detail="extraKnownMarketplaces must be an object",
                )
            )
        elif isinstance(raw_marketplaces, dict):
            for marketplace, definition in raw_marketplaces.items():
                if not isinstance(marketplace, str) or not isinstance(definition, dict):
                    authorities.append(ScanAuthority.INDETERMINATE)
                    findings.append(
                        _finding(
                            path,
                            "invalid-entry",
                            status="indeterminate",
                            target=str(marketplace),
                            detail="marketplace entries require string keys and objects",
                        )
                    )
                    continue
                marketplaces[marketplace] = definition
                marketplace_origins[marketplace] = path

    authority = (
        _combine_authority(*authorities)
        if authorities
        else ScanAuthority.ABSENT
    )
    return _SettingsLoad(
        settings=RepoPluginSettings(enabled=enabled, marketplaces=marketplaces),
        authority=authority,
        findings=findings,
        enabled_origins=enabled_origins,
        marketplace_origins=marketplace_origins,
    )


def _user_settings(
    copilot_home: Path, *, plugin_names: tuple[str, ...] | None = None, max_bytes: int | None = None,
) -> _SettingsLoad:
    return _read_settings(
        copilot_home,
        (("settings.json",), ("settings.local.json",)),
        plugin_names=plugin_names,
        max_bytes=max_bytes,
    )


def _load_yaml_object(path: Path) -> tuple[ScanAuthority, dict[object, Any], list[Finding]]:
    cache_key = str(path)
    st: os.stat_result | None = None
    try:
        st = path.stat()
    except FileNotFoundError:
        with _yaml_cache_lock:
            _yaml_cache.pop(cache_key, None)
        return ScanAuthority.ABSENT, {}, []
    except OSError as exc:
        return (
            ScanAuthority.INDETERMINATE,
            {},
            [
                _finding(
                    path,
                    "registry-indeterminate",
                    status="indeterminate",
                    detail=str(exc),
                )
            ],
        )
    use_cache = _cache_enabled()
    stat_key = _yaml_stat_key(st)
    now_ns = time.time_ns()
    if use_cache and _is_settled(st, now_ns):
        with _yaml_cache_lock:
            cached = _yaml_cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                _yaml_cache.move_to_end(cache_key)
                return ScanAuthority.COMPLETE, copy.deepcopy(cached[1]), []
    try:
        with path.open("r", encoding="utf-8") as handle:
            st_read = os.fstat(handle.fileno())
            text = handle.read()
    except FileNotFoundError:
        with _yaml_cache_lock:
            _yaml_cache.pop(cache_key, None)
        return ScanAuthority.ABSENT, {}, []
    except (OSError, UnicodeDecodeError) as exc:
        with _yaml_cache_lock:
            _yaml_cache.pop(cache_key, None)
        return (
            ScanAuthority.INDETERMINATE,
            {},
            [
                _finding(
                    path,
                    "registry-indeterminate",
                    status="indeterminate",
                    detail=str(exc),
                )
            ],
        )
    try:
        data = yaml.load(text, Loader=_FastSafeLoader)
    except yaml.YAMLError as exc:
        with _yaml_cache_lock:
            _yaml_cache.pop(cache_key, None)
        return (
            ScanAuthority.INDETERMINATE,
            {},
            [
                _finding(
                    path,
                    "invalid-entry",
                    status="indeterminate",
                    detail=str(exc),
                )
            ],
        )
    if not isinstance(data, dict):
        with _yaml_cache_lock:
            _yaml_cache.pop(cache_key, None)
        return (
            ScanAuthority.INDETERMINATE,
            {},
            [
                _finding(
                    path,
                    "invalid-entry",
                    status="indeterminate",
                    detail="registry document must be a mapping",
                )
            ],
        )
    read_key = _yaml_stat_key(st_read)
    if use_cache and read_key == stat_key and _is_settled(st_read, now_ns):
        with _yaml_cache_lock:
            _yaml_cache[cache_key] = (read_key, copy.deepcopy(data))
            _yaml_cache.move_to_end(cache_key)
            while len(_yaml_cache) > _YAML_CACHE_MAX:
                _yaml_cache.popitem(last=False)
    return ScanAuthority.COMPLETE, data, []
