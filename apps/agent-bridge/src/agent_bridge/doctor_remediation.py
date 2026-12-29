"""Fail-closed ``agent-bridge doctor --fix`` remediation for stale schema-v1 drop-ins."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dropin_registry import EntryStatus, ScanAuthority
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
    ProviderManifest,
    ProviderRegistryReport,
    _is_own_standalone_fallback,
    clear_provider_discovery_cache,
    providers_dir,
    scan_provider_registry,
)

_MAX_DROPIN_BYTES = 65536


@dataclass(frozen=True)
class _DropinCandidate:
    path: Path
    dev: int
    ino: int
    size: int
    mtime_ns: int
    content_sha256: str
    plugin: str
    target: str


@dataclass(frozen=True)
class RemediationResult:
    """Post-remediation scan reports and exact drop-in paths removed or planned."""

    providers_removed: tuple[str, ...]
    cold_store_removed: tuple[str, ...]
    provider_report: ProviderRegistryReport
    cold_store_report: ColdStoreRegistryReport
    providers_would_remove: tuple[str, ...] = ()
    cold_store_would_remove: tuple[str, ...] = ()
    providers_failed: tuple[tuple[str, str], ...] = ()
    cold_store_failed: tuple[tuple[str, str], ...] = ()
    dry_run: bool = False


def _stat_safe_dropin(path: Path, registry_root: Path) -> tuple[int, int, int, int] | None:
    """Return ``(st_dev, st_ino, st_size, st_mtime_ns)`` for an ordinary drop-in file."""
    if path.suffix != ".json":
        return None
    if normalized_path(path.parent) != normalized_path(registry_root):
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        return None
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    if info.st_size > _MAX_DROPIN_BYTES:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_schema_v1_dropin(
    path: Path, registry_root: Path, target_field: str,
) -> tuple[_DropinCandidate, str] | None:
    """Return ``(candidate, recorded_plugin_root)`` for a validated schema-v1 drop-in."""
    stamp = _stat_safe_dropin(path, registry_root)
    if stamp is None:
        return None
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return None
    if len(raw_bytes) > _MAX_DROPIN_BYTES:
        return None
    after = _stat_safe_dropin(path, registry_root)
    if after != stamp:
        return None
    try:
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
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
    dev, ino, size, mtime_ns = stamp
    candidate = _DropinCandidate(
        path=path,
        dev=dev,
        ino=ino,
        size=size,
        mtime_ns=mtime_ns,
        content_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        plugin=plugin.strip(),
        target=normalized_target,
    )
    return candidate, plugin_root.strip()


def _has_active_differing_live_roots(
    activation: ActivationReport, plugin: str, recorded_root: str,
) -> bool:
    """True only when ``plugin`` is active with nonempty live roots none of which match ``recorded_root``."""
    decision = activation.decisions.get(plugin)
    if decision is None or decision.value is None:
        return False
    if decision.status not in {EntryStatus.ACTIVE, EntryStatus.ACTIVE_WITH_ADVISORY}:
        return False
    live_roots = decision.value.live_roots
    if not live_roots:
        return False
    try:
        recorded_norm = normalized_path(Path(recorded_root).expanduser().resolve(strict=False))
    except OSError:
        recorded_norm = normalized_path(Path(recorded_root).expanduser())
    live_norms = {normalized_path(selected.root.resolve(strict=False)) for selected in live_roots}
    return recorded_norm not in live_norms


def _collect_stale_dropins(
    report: ProviderRegistryReport | ColdStoreRegistryReport,
    *,
    activation: ActivationReport,
    registry_root: Path,
    relative_manifest: str,
    target_field: str,
) -> tuple[_DropinCandidate, ...]:
    if report.snapshot.authority not in {ScanAuthority.COMPLETE, ScanAuthority.ABSENT}:
        return ()

    # Build the set of (plugin, target) pairs where an active on-demand plugin
    # template exists AND no foreign plugin or non-standalone unattributed entry
    # also claims that same target (so removing a superseded drop-in can never
    # hand ownership of the target to a foreign provider).
    target_claimants: dict[str, list[object]] = {}
    for manifest in report.entries.values():
        target = getattr(manifest, target_field, None)
        if isinstance(target, str) and target:
            target_claimants.setdefault(target, []).append(manifest)

    active_plugin_targets: set[tuple[str, str]] = set()
    for entry_key, manifest in report.entries.items():
        if not (manifest.plugin and is_plugin_template_entry(entry_key, relative_manifest)):
            continue
        target = getattr(manifest, target_field, None)
        if not (isinstance(target, str) and target):
            continue
        has_foreign = any(
            getattr(other_manifest, "plugin", None) != manifest.plugin
            and not (
                target_field == "namespace"
                and isinstance(other_manifest, ProviderManifest)
                and isinstance(manifest, ProviderManifest)
                and _is_own_standalone_fallback(other_manifest, manifest, registry_root)
            )
            for other_manifest in target_claimants.get(target, ())
        )
        if not has_foreign:
            active_plugin_targets.add((manifest.plugin, target))

    candidates: dict[str, _DropinCandidate] = {}

    # 1. Inactive schema-v1 drop-ins with `identity-mismatch` ONLY when the
    # attributed plugin is actively enabled with nonempty authoritative live
    # roots that all differ from the drop-in's recorded root. Inactive/damaged
    # plugin drop-ins are preserved for repair.
    for finding in report.findings:
        if finding.status != "inactive" or finding.reason != "identity-mismatch":
            continue
        if is_plugin_template_entry(finding.entry, relative_manifest):
            continue
        parsed = _read_schema_v1_dropin(Path(finding.entry), registry_root, target_field)
        if parsed is None:
            continue
        candidate, recorded_root = parsed
        if _has_active_differing_live_roots(activation, candidate.plugin, recorded_root):
            candidates[normalized_path(candidate.path)] = candidate

    # 2. Schema-v1 drop-ins inside registry_root superseded by an active on-demand
    # plugin template for the exact same plugin + namespace/capability.
    if active_plugin_targets:
        try:
            children = sorted(registry_root.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for path in children:
            if is_plugin_template_entry(str(path), relative_manifest):
                continue
            parsed = _read_schema_v1_dropin(path, registry_root, target_field)
            if parsed is None:
                continue
            candidate, _recorded_root = parsed
            if (candidate.plugin, candidate.target) in active_plugin_targets:
                candidates[normalized_path(candidate.path)] = candidate

    return tuple(candidates[key] for key in sorted(candidates))


def _matches_candidate(
    candidate: _DropinCandidate, registry_root: Path, target_field: str,
) -> bool:
    """Re-verify file identity and content immediately before unlinking."""
    current = _read_schema_v1_dropin(candidate.path, registry_root, target_field)
    if current is None:
        return False
    observed, _recorded_root = current
    return (
        observed.dev == candidate.dev
        and observed.ino == candidate.ino
        and observed.size == candidate.size
        and observed.mtime_ns == candidate.mtime_ns
        and observed.content_sha256 == candidate.content_sha256
        and observed.plugin == candidate.plugin
        and observed.target == candidate.target
    )


def _unlink_candidates(
    candidates: tuple[_DropinCandidate, ...],
    *,
    registry_root: Path,
    target_field: str,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    for candidate in candidates:
        if not _matches_candidate(candidate, registry_root, target_field):
            continue
        try:
            candidate.path.unlink()
            removed.append(str(candidate.path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed.append((str(candidate.path), str(exc)))
    return tuple(removed), tuple(failed)


def prune_stale_provider_dropins(
    *,
    providers_root: Path | None = None,
    cold_store_root: Path | None = None,
    activation_resolver: Callable[..., ActivationReport] | None = None,
    dry_run: bool = False,
    before_unlink: Callable[[], None] | None = None,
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
        include_plugins=None,
        use_cache=False,
    )
    cold_report = scan_cold_store_registry(
        directory=cold_store_root,
        activation_report=activation,
        include_plugins=None,
        use_cache=False,
    )

    if activation.authority is not ScanAuthority.COMPLETE:
        return RemediationResult(
            providers_removed=(),
            cold_store_removed=(),
            provider_report=provider_report,
            cold_store_report=cold_report,
            dry_run=dry_run,
        )

    prov_candidates = _collect_stale_dropins(
        provider_report,
        activation=activation,
        registry_root=prov_dir,
        relative_manifest=BRIDGE_PROVIDER_REL,
        target_field="namespace",
    )
    cold_candidates = _collect_stale_dropins(
        cold_report,
        activation=activation,
        registry_root=cold_dir,
        relative_manifest=COLD_STORE_PROVIDER_REL,
        target_field="capability",
    )

    prov_planned = tuple(str(c.path) for c in prov_candidates)
    cold_planned = tuple(str(c.path) for c in cold_candidates)

    if dry_run:
        return RemediationResult(
            providers_removed=(),
            cold_store_removed=(),
            provider_report=provider_report,
            cold_store_report=cold_report,
            providers_would_remove=prov_planned,
            cold_store_would_remove=cold_planned,
            dry_run=True,
        )

    if before_unlink is not None:
        before_unlink()

    prov_removed, prov_failed = _unlink_candidates(
        prov_candidates, registry_root=prov_dir, target_field="namespace",
    )
    cold_removed, cold_failed = _unlink_candidates(
        cold_candidates, registry_root=cold_dir, target_field="capability",
    )

    if prov_candidates or cold_candidates:
        clear_provider_discovery_cache()
        clear_cold_store_discovery_cache()
        provider_report = scan_provider_registry(
            directory=providers_root,
            activation_report=activation,
            include_plugins=None,
            use_cache=False,
        )
        cold_report = scan_cold_store_registry(
            directory=cold_store_root,
            activation_report=activation,
            include_plugins=None,
            use_cache=False,
        )

    return RemediationResult(
        providers_removed=prov_removed,
        cold_store_removed=cold_removed,
        provider_report=provider_report,
        cold_store_report=cold_report,
        providers_would_remove=prov_planned,
        cold_store_would_remove=cold_planned,
        providers_failed=prov_failed,
        cold_store_failed=cold_failed,
        dry_run=False,
    )
