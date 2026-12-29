"""Fail-closed ``agent-bridge doctor --fix`` remediation for stale schema-v1 drop-ins."""

from __future__ import annotations

import json
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dropin_registry import ScanAuthority
from plugin_activation import ActivationReport, resolve_active_plugins

from ._plugin_provider_discovery import (
    BRIDGE_PROVIDER_REL,
    COLD_STORE_PROVIDER_REL,
    is_plugin_template_entry,
    resolve_selected_active_plugins,
)
from .cold_store_sources import (
    ColdStoreRegistryReport,
    clear_cold_store_discovery_cache,
    cold_store_providers_dir,
    scan_cold_store_registry,
)
from .install_paths import normalized_path
from .provider_sources import (
    ProviderRegistryReport,
    clear_provider_discovery_cache,
    providers_dir,
    scan_provider_registry,
)

_MAX_DROPIN_BYTES = 65536


@dataclass(frozen=True)
class RemediationResult:
    """Post-remediation scan reports and exact drop-in paths removed."""

    providers_removed: tuple[str, ...]
    cold_store_removed: tuple[str, ...]
    provider_report: ProviderRegistryReport
    cold_store_report: ColdStoreRegistryReport


def _is_safe_dropin_file(path: Path, registry_root: Path) -> bool:
    """True only for an ordinary, non-symlink ``.json`` file directly inside ``registry_root``."""
    if path.suffix != ".json":
        return False
    if normalized_path(path.parent) != normalized_path(registry_root):
        return False
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        return False
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return info.st_size <= _MAX_DROPIN_BYTES


def _read_schema_v1_dropin(path: Path, target_field: str) -> tuple[str, str] | None:
    """Return ``(plugin, target)`` for a valid schema-v1 drop-in, else ``None``."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    schema_version = raw.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        return None
    plugin = raw.get("plugin")
    plugin_root = raw.get("plugin_root")
    target = raw.get(target_field)
    if (
        not isinstance(plugin, str)
        or "@" not in plugin
        or not plugin.strip()
        or not isinstance(plugin_root, str)
        or not plugin_root.strip()
        or not isinstance(target, str)
        or not target.strip()
    ):
        return None
    normalized_target = target.strip().rstrip(":") if target_field == "namespace" else target.strip()
    if not normalized_target:
        return None
    return plugin.strip(), normalized_target


def _collect_stale_dropins(
    report: ProviderRegistryReport | ColdStoreRegistryReport,
    *,
    registry_root: Path,
    relative_manifest: str,
    target_field: str,
) -> tuple[Path, ...]:
    if report.snapshot.authority not in {ScanAuthority.COMPLETE, ScanAuthority.ABSENT}:
        return ()

    active_plugin_targets: set[tuple[str, str]] = set()
    for entry_key, manifest in report.entries.items():
        if manifest.plugin and is_plugin_template_entry(entry_key, relative_manifest):
            target = getattr(manifest, target_field, None)
            if isinstance(target, str) and target:
                active_plugin_targets.add((manifest.plugin, target))

    candidates: dict[str, Path] = {}

    # 1. Definitively inactive schema-v1 drop-ins whose plugin_root no longer matches
    # any authoritative live root of the attributed plugin (e.g. post-migration
    # legacy installed-plugins drop-ins).
    for finding in report.findings:
        if finding.status != "inactive" or finding.reason != "identity-mismatch":
            continue
        path = Path(finding.entry)
        if _is_safe_dropin_file(path, registry_root) and (
            _read_schema_v1_dropin(path, target_field) is not None
        ):
            candidates[normalized_path(path)] = path

    # 2. Schema-v1 drop-ins inside registry_root superseded by an active on-demand
    # plugin template for the exact same plugin + namespace/capability (e.g. legacy
    # drop-ins shadowing main-marketplace templates and causing duplicate findings).
    if active_plugin_targets:
        try:
            children = sorted(registry_root.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for path in children:
            if not _is_safe_dropin_file(path, registry_root):
                continue
            parsed = _read_schema_v1_dropin(path, target_field)
            if parsed is not None and parsed in active_plugin_targets:
                candidates[normalized_path(path)] = path

    return tuple(candidates[key] for key in sorted(candidates))


def _unlink_candidates(paths: tuple[Path, ...]) -> tuple[str, ...]:
    removed: list[str] = []
    for path in paths:
        try:
            path.unlink()
            removed.append(str(path))
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return tuple(removed)


def prune_stale_provider_dropins(
    *,
    providers_root: Path | None = None,
    cold_store_root: Path | None = None,
    activation_resolver: Callable[..., ActivationReport] | None = None,
) -> RemediationResult:
    """Safely prune verified stale schema-v1 drop-ins and return fresh doctor reports."""
    prov_dir = providers_root if providers_root is not None else providers_dir()
    cold_dir = cold_store_root if cold_store_root is not None else cold_store_providers_dir()

    activation = resolve_selected_active_plugins(
        activation_resolver if activation_resolver is not None else resolve_active_plugins
    )
    provider_report = scan_provider_registry(
        directory=providers_root,
        activation_report=activation,
        include_plugins=True,
        use_cache=False,
    )
    cold_report = scan_cold_store_registry(
        directory=cold_store_root,
        activation_report=activation,
        include_plugins=True,
        use_cache=False,
    )

    if activation.authority is not ScanAuthority.COMPLETE:
        return RemediationResult(
            providers_removed=(),
            cold_store_removed=(),
            provider_report=provider_report,
            cold_store_report=cold_report,
        )

    prov_candidates = _collect_stale_dropins(
        provider_report,
        registry_root=prov_dir,
        relative_manifest=BRIDGE_PROVIDER_REL,
        target_field="namespace",
    )
    cold_candidates = _collect_stale_dropins(
        cold_report,
        registry_root=cold_dir,
        relative_manifest=COLD_STORE_PROVIDER_REL,
        target_field="capability",
    )

    prov_removed = _unlink_candidates(prov_candidates)
    cold_removed = _unlink_candidates(cold_candidates)

    if prov_removed or cold_removed:
        clear_provider_discovery_cache()
        clear_cold_store_discovery_cache()
        provider_report = scan_provider_registry(
            directory=providers_root,
            activation_report=activation,
            include_plugins=True,
            use_cache=False,
        )
        cold_report = scan_cold_store_registry(
            directory=cold_store_root,
            activation_report=activation,
            include_plugins=True,
            use_cache=False,
        )

    return RemediationResult(
        providers_removed=prov_removed,
        cold_store_removed=cold_removed,
        provider_report=provider_report,
        cold_store_report=cold_report,
    )
