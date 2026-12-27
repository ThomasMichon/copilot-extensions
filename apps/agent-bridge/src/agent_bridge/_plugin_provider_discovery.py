"""Cached, on-demand plugin-root discovery for agent-bridge providers.

Eliminates per-session ``register-bridge-provider`` /
``register-cold-store-provider`` ``sessionStart`` drop-in hooks by walking
active plugin roots resolved via :mod:`plugin_activation` directly on demand,
bounded by a thread-safe TTL + mtime fingerprint cache.
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar

from dropin_registry import EntryStatus, Finding, ScanAuthority
from plugin_activation import ActivationReport

from .remote_acp_sources import owned_path

BRIDGE_PROVIDER_REL = "references/bridge-provider.json"
COLD_STORE_PROVIDER_REL = "references/cold-store-provider.json"
DEFAULT_CACHE_TTL_S = 30.0
DISCOVERY_CACHE_TTL_ENV = "AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S"

_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "COPILOT_HOME",
    "AGENT_HOME",
    "AGENT_WORKTREES_HOME",
    "AGENT_BRIDGE_INSTALL_DIR",
    "AGENT_BRIDGE_CONFIG_DIR",
    "AGENT_BRIDGE_PROVIDERS_DIR",
    "AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR",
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


def selected_worktrees_registry_dir() -> Path:
    """The Worktrees registry root shared by activation discovery and cache invalidation."""
    from agent_procutil.footprint import registry_root

    from .install_paths import normalized_path, worktrees_registry_dir

    wt_home = os.environ.get("AGENT_WORKTREES_HOME", "").strip()
    if wt_home:
        return Path(wt_home).expanduser()
    agent_home = os.environ.get("AGENT_HOME", "").strip()
    if agent_home:
        agent_home_path = Path(agent_home).expanduser()
        if normalized_path(agent_home_path) != normalized_path(Path.home()):
            return registry_root(home=agent_home_path, respect_env=False, strict=True)
    return worktrees_registry_dir()


def resolve_selected_active_plugins(
    resolver: Callable[..., ActivationReport],
) -> ActivationReport:
    """Invoke ``resolver`` against the same selected registry root watched by the cache."""
    if "worktrees_home" in inspect.signature(resolver).parameters:
        return resolver(worktrees_home=selected_worktrees_registry_dir())
    return resolver()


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
    reg_dir = selected_worktrees_registry_dir()
    paths.append(reg_dir / "repos.yaml")
    paths.append(reg_dir / "projects.yaml")
    profile = Path(os.environ.get("AGENT_HOME") or Path.home()).expanduser()
    paths.append(profile / ".copilot-extensions" / "install-footprint")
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


class DiscoveryCache(Generic[T]):
    """Thread-safe TTL + mtime-invalidated discovery report cache."""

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
        current_fp = build_fingerprint(registry_dir, entry.watched_extra)
        if current_fp != entry.fingerprint:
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


@dataclass(frozen=True)
class PluginDiscoverySweep:
    """Cached raw active-plugin sweep independent of caller ``previous`` reconciliation."""

    activation: ActivationReport
    templates: tuple[DiscoveredPluginTemplate, ...]
    findings: tuple[Finding, ...]


def is_plugin_template_entry(entry_key: str, relative_manifest: str) -> bool:
    """Return True when ``entry_key`` identifies a direct active-plugin manifest."""
    normalized = entry_key.replace("\\", "/")
    rel = relative_manifest.replace("\\", "/")
    return normalized.endswith("/" + rel) or normalized == rel


@dataclass(frozen=True)
class DiscoveredPluginTemplate:
    """One validated provider template discovered directly inside an active plugin root."""

    source_path: Path
    plugin: str
    plugin_root: Path
    data: dict[str, Any]
    advisories: tuple[Finding, ...]


def _resolve_plugin_name(root: Path, fallback: str) -> str:
    try:
        manifest_path = owned_path(root, "plugin.json")
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            name = raw.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return fallback


def _resolve_payload_shim(root: Path, plugin_name: str) -> Path:
    rel = f"bin/{plugin_name}.cmd" if os.name == "nt" else f"bin/{plugin_name}"
    shim = owned_path(root, rel)
    info = shim.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("provider shim is not a regular file")
    if os.name != "nt" and not os.access(shim, os.X_OK):
        raise ValueError("provider shim is not executable")
    return shim


def walk_active_plugin_manifests(
    activation: ActivationReport,
    *,
    relative_manifest: str,
    registry: str,
) -> tuple[list[DiscoveredPluginTemplate], list[Finding], list[Path]]:
    """Discover declarative provider templates directly from active plugin roots."""
    if activation.authority is ScanAuthority.INDETERMINATE:
        return [], [], []
    templates: list[DiscoveredPluginTemplate] = []
    findings: list[Finding] = []
    watched: list[Path] = []

    for source, active in sorted(activation.active.items()):
        decision = activation.decisions.get(source)
        primary_root: Path | None = None
        try:
            primary_root = active.root.resolve(strict=True)
        except OSError:
            primary_root = None

        ordered_roots = sorted(
            active.live_roots,
            key=lambda sel: (
                0
                if primary_root is not None and sel.root.resolve() == primary_root
                else 1,
                str(sel.root),
            ),
        )
        for selected in ordered_roots:
            try:
                template_path = owned_path(selected.root, relative_manifest)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(selected.root / relative_manifest),
                        status="inactive",
                        reason="target-unusable",
                        target=str(selected.root / relative_manifest),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the provider plugin.",
                        detail=str(exc),
                    )
                )
                continue

            watched.append(template_path)
            watched.append(selected.root / "plugin.json")
            try:
                raw = json.loads(template_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="inactive",
                        reason="invalid-entry",
                        target=str(template_path),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the provider template.",
                        detail=str(exc),
                    )
                )
                continue

            if not isinstance(raw, dict):
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="inactive",
                        reason="invalid-entry",
                        target=str(template_path),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the provider template.",
                        detail="provider template root must be a JSON object",
                    )
                )
                continue

            declared_plugin = raw.get("plugin")
            if declared_plugin is not None and declared_plugin != source:
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="inactive",
                        reason="identity-mismatch",
                        target=str(declared_plugin),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the provider template.",
                        detail=f"template declares plugin {declared_plugin!r}, expected {source!r}",
                    )
                )
                continue

            plugin_name = _resolve_plugin_name(selected.root, active.name)
            try:
                shim = _resolve_payload_shim(selected.root, plugin_name)
            except FileNotFoundError:
                shim_rel = (
                    f"bin/{plugin_name}.cmd" if os.name == "nt" else f"bin/{plugin_name}"
                )
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="inactive",
                        reason="missing-target",
                        target=str(selected.root / shim_rel),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and reinstall the provider plugin.",
                    )
                )
                continue
            except (OSError, ValueError) as exc:
                findings.append(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="inactive",
                        reason="target-unusable",
                        target=str(selected.root / "bin"),
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the provider shim.",
                        detail=str(exc),
                    )
                )
                continue

            watched.append(shim)
            canonical_root = selected.root.resolve(strict=True)
            enriched = dict(raw)
            if "schema_version" not in enriched:
                enriched["schema_version"] = 1
            enriched["plugin"] = source
            enriched["plugin_root"] = str(canonical_root)
            enriched["command"] = [str(shim)]

            advisories: tuple[Finding, ...] = ()
            if decision is not None and decision.status is EntryStatus.ACTIVE_WITH_ADVISORY:
                advisories = tuple(
                    Finding(
                        registry=registry,
                        entry=str(template_path),
                        status="advisory",
                        reason=finding.reason,
                        target=finding.target,
                        owner=source,
                        remedy="Run `agent-bridge doctor` and repair the plugin source.",
                        detail=finding.detail,
                    )
                    for finding in decision.findings
                )
            templates.append(
                DiscoveredPluginTemplate(
                    source_path=template_path,
                    plugin=source,
                    plugin_root=canonical_root,
                    data=enriched,
                    advisories=advisories,
                )
            )
            break
    return templates, findings, watched
