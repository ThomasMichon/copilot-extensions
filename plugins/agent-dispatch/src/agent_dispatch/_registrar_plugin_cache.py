"""Cached, on-demand plugin-root registrar discovery for agent-dispatch.

Eliminates per-session ``register-dispatch-companion`` ``sessionStart`` drop-in
hooks by walking active plugin roots resolved via :mod:`plugin_activation` for
``references/agent-dispatch/registrar`` directories directly on demand, bounded
by a thread-safe TTL + mtime fingerprint cache.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

from dropin_registry import ScanAuthority
from plugin_activation import ActivationReport

REGISTRAR_REL = "references/agent-dispatch/registrar"
DEFAULT_CACHE_TTL_S = 30.0
DISCOVERY_CACHE_TTL_ENV = "AGENT_DISPATCH_DISCOVERY_CACHE_TTL_S"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "COPILOT_HOME",
    "AGENT_HOME",
    "AGENT_WORKTREES_HOME",
    "AGENT_DISPATCH_HOME",
    "AGENT_DISPATCH_REGISTRAR_DROPINS_DIR",
    "COPILOT_EXTENSIONS_CONTEXT",
    "COPILOT_EXTENSIONS_INSTALL_CONTEXT",
)

T = TypeVar("T")


def cache_ttl_seconds() -> float:
    raw = os.environ.get(DISCOVERY_CACHE_TTL_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_CACHE_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CACHE_TTL_S
    return max(0.0, value)


def _env_fingerprint() -> tuple[tuple[str, str | None], ...]:
    return tuple((key, os.environ.get(key)) for key in _ENV_KEYS)


def _stat_token(path: Path) -> tuple[str, bool, int, int]:
    try:
        info = path.stat()
    except OSError:
        return (str(path), False, 0, 0)
    return (str(path), True, info.st_mtime_ns, info.st_size)


def _base_watch_paths(registry_dir: Path) -> list[Path]:
    paths: list[Path] = [registry_dir]
    try:
        if registry_dir.is_dir():
            for child in sorted(registry_dir.iterdir()):
                if child.suffix == ".json":
                    paths.append(child)
    except OSError:
        pass
    copilot_home = Path(
        os.environ.get("COPILOT_HOME") or (Path.home() / ".copilot")
    ).expanduser()
    paths.append(copilot_home / "settings.json")
    paths.append(copilot_home / "installed-plugins")
    wt_home = os.environ.get("AGENT_WORKTREES_HOME")
    if wt_home:
        reg_dir = Path(wt_home).expanduser()
    elif os.environ.get("AGENT_HOME"):
        reg_dir = Path(os.environ["AGENT_HOME"]).expanduser() / ".agent-worktrees"
    else:
        reg_dir = Path.home() / ".agent-worktrees"
    paths.append(reg_dir / "repos.yaml")
    paths.append(reg_dir / "projects.yaml")
    return paths


def build_fingerprint(
    registry_dir: Path,
    extra_paths: Iterable[Path] = (),
) -> tuple[tuple[str, bool, int, int], ...]:
    seen: dict[str, Path] = {}
    for path in _base_watch_paths(registry_dir):
        seen[str(path)] = path
    for path in extra_paths:
        seen[str(path)] = path
    return tuple(_stat_token(seen[key]) for key in sorted(seen))


@dataclass(frozen=True)
class _CacheEntry(Generic[T]):
    stored_at: float
    env_key: tuple[tuple[str, str | None], ...]
    watched_extra: tuple[Path, ...]
    fingerprint: tuple[tuple[str, bool, int, int], ...]
    report: T


class RegistrarDiscoveryCache(Generic[T]):
    """Thread-safe TTL + mtime-invalidated registrar discovery cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, bool], _CacheEntry[T]] = {}

    def get(
        self,
        registry_dir: Path,
        *,
        walk_plugins: bool,
        ttl_seconds: float | None = None,
    ) -> T | None:
        ttl = cache_ttl_seconds() if ttl_seconds is None else max(0.0, ttl_seconds)
        if ttl <= 0.0:
            return None
        key = (str(registry_dir), walk_plugins)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return None
        if (time.monotonic() - entry.stored_at) >= ttl:
            return None
        if _env_fingerprint() != entry.env_key:
            return None
        if build_fingerprint(registry_dir, entry.watched_extra) != entry.fingerprint:
            return None
        return entry.report

    def put(
        self,
        registry_dir: Path,
        *,
        walk_plugins: bool,
        report: T,
        watched_extra: Sequence[Path] = (),
    ) -> None:
        extra = tuple(dict.fromkeys(watched_extra))
        entry = _CacheEntry(
            stored_at=time.monotonic(),
            env_key=_env_fingerprint(),
            watched_extra=extra,
            fingerprint=build_fingerprint(registry_dir, extra),
            report=report,
        )
        with self._lock:
            self._entries[(str(registry_dir), walk_plugins)] = entry

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(info, "st_reparse_tag", 0)
    )


@dataclass(frozen=True)
class RegistrarPluginSweep:
    """Cached raw active-plugin registrar root sweep independent of ``previous``."""

    activation: ActivationReport
    roots: tuple[tuple[str, Path, Path], ...]


def is_plugin_registrar_entry(entry_key: str) -> bool:
    """Return True when ``entry_key`` identifies a direct active-plugin registrar dir."""
    normalized = entry_key.replace("\\", "/")
    return normalized.endswith("/" + REGISTRAR_REL) or normalized == REGISTRAR_REL


def discover_plugin_registrar_roots(
    activation: ActivationReport,
) -> list[tuple[str, Path, Path]]:
    """Return at most one authoritative ``(plugin_source, canonical_root, registrar_dir)`` per source."""
    if activation.authority is ScanAuthority.INDETERMINATE:
        return []
    discovered: list[tuple[str, Path, Path]] = []
    for source, active in sorted(activation.active.items()):
        # Order authoritative primary root (`active.root`) ahead of secondary roots
        # so dual global + project-local installs never emit duplicate candidates.
        primary_root: Path | None = None
        try:
            primary_root = active.root.resolve(strict=True)
        except OSError:
            primary_root = None

        ordered_roots = sorted(
            active.live_roots,
            key=lambda sel: (
                0
                if primary_root is not None
                and sel.root.resolve() == primary_root
                else 1,
                str(sel.root),
            ),
        )
        for selected in ordered_roots:
            try:
                root_info = selected.root.lstat()
                if (
                    not stat.S_ISDIR(root_info.st_mode)
                    or stat.S_ISLNK(root_info.st_mode)
                    or _is_reparse(root_info)
                ):
                    continue
                canonical_root = selected.root.resolve(strict=True)
            except OSError:
                continue
            current = canonical_root
            missing_or_unsafe = False
            for part in ("references", "agent-dispatch", "registrar"):
                current = current / part
                try:
                    part_info = current.lstat()
                except OSError:
                    missing_or_unsafe = True
                    break
                if (
                    not stat.S_ISDIR(part_info.st_mode)
                    or stat.S_ISLNK(part_info.st_mode)
                    or _is_reparse(part_info)
                ):
                    missing_or_unsafe = True
                    break
            if missing_or_unsafe:
                continue
            try:
                canonical_target = current.resolve(strict=True)
                canonical_target.relative_to(canonical_root)
            except (OSError, ValueError):
                continue
            discovered.append((source, canonical_root, canonical_target))
            break
    return discovered
