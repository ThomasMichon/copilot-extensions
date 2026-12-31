"""Declarative cold-store-provider discovery.

Not every session the bridge is asked for is live (see
``visions/plugins/agent-bridge`` §Concepts/*cold-store providers*). A
**cold-store provider** answers *"give me this session's content"* when the
bridge's own live session ledger has nothing registered for the requested ID.
This mirrors :mod:`agent_bridge.provider_sources` (the ``codespace:`` /
``container:`` namespace-provider registry) almost exactly, but is keyed by
**capability** rather than address **namespace**, lives in its own
``cold-store-providers.d`` manifest directory (a cold-store provider and a
namespace provider are distinct registrations, even when the same plugin
supplies both), and drives a different verb over the process boundary
(``session-fetch <session-id>`` instead of ``namespace-list`` /
``namespace-resolve``).

Each provider plugin drops a small JSON manifest into
``~/.agent-bridge/cold-store-providers.d/`` from its own ``sessionStart``
bootstrap hook; the daemon scans that directory and, for each distinct
``capability``, drives the winning provider's binstub over a process boundary
-- never by importing the provider package (the daemon's own venv/PATH cannot
see it, exactly as for namespace providers).

Manifest schema (``~/.agent-bridge/cold-store-providers.d/<name>.json``)::

    {
      "schema_version": 1,
      "plugin": "agent-logger@copilot-extensions",
      "plugin_root": "/current/installed/plugin/root",
      "capability": "session-fetch",     # required: the retrieval capability
      "command": ["/abs/agent-logger"],  # required: absolute argv prefix
      "description": "agent-logger cold-store retrieval"  # optional
    }

Schema-v1 manifests are active only while the attributed plugin is effectively
enabled globally or in an adopted project and ``plugin_root`` exactly matches
its current identity-verified root -- the same attribution rule
:mod:`agent_bridge.provider_sources` enforces. Legacy anonymous (schema 0)
manifests remain loadable with an advisory during their compatibility window.

agent-bridge invokes ``<command...> session-fetch <session-id> --json`` to
resolve a single session's metadata + event content on demand. See
:mod:`agent_bridge.cold_store` for the process-boundary client that drives
this verb and maps its exit-code contract.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cold_store import ColdStoreClient

from dropin_registry import (
    EntryDecision,
    EntryStatus,
    Finding,
    ScanAuthority,
    ScanSnapshot,
    WarningTracker,
    scan_directory,
)
from plugin_activation import ActivationReport, resolve_active_plugins

from ._plugin_provider_discovery import (
    COLD_STORE_PROVIDER_REL,
    DiscoveryCache,
    PluginDiscoverySweep,
    is_plugin_template_entry,
    resolve_selected_active_plugins,
    walk_active_plugin_manifests,
)
from .install_paths import effective_config_dir, normalized_path

log = logging.getLogger("agent-bridge")

REGISTRY_NAME = "cold-store-providers.d"
_DISCOVERY_CACHE: DiscoveryCache[ColdStoreRegistryReport] = DiscoveryCache()
_PLUGIN_SWEEP_CACHE: DiscoveryCache[PluginDiscoverySweep] = DiscoveryCache()


def clear_cold_store_discovery_cache() -> None:
    """Clear the cached cold-store provider registry reports (primarily for tests)."""
    _DISCOVERY_CACHE.clear()
    _PLUGIN_SWEEP_CACHE.clear()

#: Environment override for the cold-store-provider manifest directory (tests
#: use it for hermetic isolation; also an operator escape hatch).
COLD_STORE_PROVIDERS_DIR_ENV = "AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR"


def cold_store_providers_dir() -> Path:
    """Resolve the ``cold-store-providers.d`` directory (does not create it)."""
    override = os.environ.get(COLD_STORE_PROVIDERS_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return effective_config_dir() / "cold-store-providers.d"


def _registry_targets_current_install(root: Path) -> bool:
    if root.name != REGISTRY_NAME:
        return True
    return normalized_path(root.parent) == normalized_path(effective_config_dir())


@dataclass(frozen=True)
class ColdStoreManifest:
    """A validated cold-store-provider drop-in manifest."""

    capability: str
    command: tuple[str, ...]
    description: str = ""
    source_path: str = ""
    schema_version: int = 0
    plugin: str | None = None
    plugin_root: str | None = None


class ManifestError(ValueError):
    """A cold-store-provider manifest was structurally invalid."""


class TargetUnusableError(ValueError):
    """A cold-store-provider target exists but cannot satisfy its contract."""


def parse_manifest(data: object, *, source_path: str = "") -> ColdStoreManifest:
    """Build a :class:`ColdStoreManifest` from parsed JSON.

    Raises :class:`ManifestError` on any structural problem so the caller can
    skip a single bad manifest without aborting discovery.
    """
    if not isinstance(data, dict):
        raise ManifestError("manifest root must be a JSON object")

    capability = data.get("capability")
    if not isinstance(capability, str) or not capability.strip():
        raise ManifestError("`capability` is required and must be a non-empty string")
    capability = capability.strip()

    cmd = data.get("command")
    if (
        not isinstance(cmd, list)
        or not cmd
        or not all(isinstance(x, str) and x for x in cmd)
    ):
        raise ManifestError("`command` must be a non-empty array of strings")

    desc = data.get("description", "")
    if not isinstance(desc, str):
        raise ManifestError("`description` must be a string when present")

    schema_version = data.get("schema_version", 0)
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in (0, 1)
    ):
        raise ManifestError("`schema_version` must be 0 or 1")

    plugin = data.get("plugin")
    plugin_root = data.get("plugin_root")
    if schema_version == 1:
        if not isinstance(plugin, str) or "@" not in plugin or not plugin.strip():
            raise ManifestError("schema v1 requires canonical `plugin` name@marketplace")
        if not isinstance(plugin_root, str) or not plugin_root.strip():
            raise ManifestError("schema v1 requires non-empty `plugin_root`")
    elif plugin is not None or plugin_root is not None:
        raise ManifestError("`plugin`/`plugin_root` require schema_version 1")

    return ColdStoreManifest(
        capability=capability,
        command=tuple(cmd),
        description=desc,
        source_path=source_path,
        schema_version=schema_version,
        plugin=plugin.strip() if isinstance(plugin, str) else None,
        plugin_root=plugin_root.strip() if isinstance(plugin_root, str) else None,
    )


@dataclass(frozen=True)
class ColdStoreRegistryReport:
    """Cold-store-provider scan plus its reconciled entries and winners."""

    snapshot: ScanSnapshot[ColdStoreManifest]
    entries: Mapping[str, ColdStoreManifest]
    manifests: Mapping[str, ColdStoreManifest]
    findings: tuple[Finding, ...]


def _inactive(
    path: Path,
    reason: str,
    *,
    target: str | None = None,
    detail: str | None = None,
    owner: str | None = None,
) -> EntryDecision[ColdStoreManifest]:
    return EntryDecision.inactive(
        Finding(
            registry=REGISTRY_NAME,
            entry=str(path),
            status="inactive",
            reason=reason,
            target=target,
            owner=owner,
            remedy=(
                f"Run `agent-bridge doctor`; remove {path} or "
                "reinstall/re-enable its provider."
            ),
            detail=detail,
        )
    )


def _indeterminate(
    path: Path,
    *,
    target: str | None = None,
    detail: str | None = None,
    owner: str | None = None,
) -> EntryDecision[ColdStoreManifest]:
    return EntryDecision.indeterminate(
        Finding(
            registry=REGISTRY_NAME,
            entry=str(path),
            status="indeterminate",
            reason="entry-indeterminate",
            target=target,
            owner=owner,
            remedy="Retry `agent-bridge doctor` after plugin settings are readable.",
            detail=detail,
        )
    )


def _resolve_command(command: tuple[str, ...]) -> tuple[str, ...]:
    first = command[0]
    candidate = Path(first).expanduser()
    has_path = candidate.is_absolute() or candidate.parent != Path(".")
    resolved = str(candidate) if has_path else shutil.which(first)
    if not resolved:
        raise FileNotFoundError(first)
    target = Path(resolved)
    info = target.stat()
    if not stat.S_ISREG(info.st_mode):
        raise TargetUnusableError("provider command is not a regular file")
    if os.name != "nt" and not os.access(target, os.X_OK):
        raise TargetUnusableError("provider command is not executable")
    return (str(target), *command[1:])


def _classify_attribution(
    path: Path,
    manifest: ColdStoreManifest,
    activation: ActivationReport,
) -> EntryDecision[ColdStoreManifest]:
    source = manifest.plugin or ""
    if activation.authority is ScanAuthority.INDETERMINATE:
        return _indeterminate(
            path,
            target=manifest.plugin_root,
            owner=source,
            detail="effective plugin activation evidence is indeterminate",
        )

    decision = activation.decisions.get(source)
    if decision is None:
        return _inactive(
            path,
            "not-enabled",
            target=manifest.plugin_root,
            owner=source,
            detail="plugin is not enabled globally or in any registered project",
        )
    if decision.status is EntryStatus.INDETERMINATE:
        detail = "; ".join(
            finding.detail or finding.reason for finding in decision.findings
        )
        return _indeterminate(
            path,
            target=manifest.plugin_root,
            owner=source,
            detail=detail or "plugin root eligibility is indeterminate",
        )
    if decision.status is EntryStatus.INACTIVE or decision.value is None:
        finding = decision.findings[0]
        return _inactive(
            path,
            finding.reason,
            target=finding.target or manifest.plugin_root,
            owner=source,
            detail=finding.detail,
        )

    expected_roots = {selected.root for selected in decision.value.live_roots}
    if Path(manifest.plugin_root or "") not in expected_roots:
        return _inactive(
            path,
            "identity-mismatch",
            target=manifest.plugin_root,
            owner=source,
            detail=(
                "provider root differs from authoritative live plugin roots "
                + ", ".join(str(root) for root in sorted(expected_roots))
            ),
        )
    if decision.status is EntryStatus.ACTIVE_WITH_ADVISORY:
        advisories = tuple(
            Finding(
                registry=REGISTRY_NAME,
                entry=str(path),
                status="advisory",
                reason=finding.reason,
                target=finding.target,
                owner=source,
                remedy="Run `agent-bridge doctor` and repair the plugin source.",
                detail=finding.detail,
            )
            for finding in decision.findings
        )
        return EntryDecision.advisory(manifest, *advisories)
    return EntryDecision.active(manifest)


def _classify_manifest(
    path: Path,
    activation_report: Callable[[], ActivationReport],
) -> EntryDecision[ColdStoreManifest]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        manifest = parse_manifest(data, source_path=str(path))
    except (json.JSONDecodeError, UnicodeDecodeError, ManifestError) as exc:
        return _inactive(path, "invalid-entry", detail=str(exc))

    try:
        command = _resolve_command(manifest.command)
    except FileNotFoundError:
        return _inactive(
            path,
            "missing-target",
            target=manifest.command[0],
            owner=manifest.plugin,
        )
    except TargetUnusableError as exc:
        return _inactive(
            path,
            "target-unusable",
            target=manifest.command[0],
            detail=str(exc),
            owner=manifest.plugin,
        )

    if manifest.schema_version == 1:
        root = Path(manifest.plugin_root or "").expanduser()
        try:
            root_info = root.stat()
            if not stat.S_ISDIR(root_info.st_mode):
                raise TargetUnusableError("plugin_root is not a directory")
            canonical_root = str(root.resolve(strict=True))
        except FileNotFoundError as exc:
            return _inactive(
                path,
                "missing-target",
                target=str(root),
                detail=str(exc),
                owner=manifest.plugin,
            )
        except TargetUnusableError as exc:
            return _inactive(
                path,
                "target-unusable",
                target=str(root),
                detail=str(exc),
                owner=manifest.plugin,
            )
        manifest = ColdStoreManifest(
            capability=manifest.capability,
            command=command,
            description=manifest.description,
            source_path=manifest.source_path,
            schema_version=manifest.schema_version,
            plugin=manifest.plugin,
            plugin_root=canonical_root,
        )
        return _classify_attribution(path, manifest, activation_report())

    manifest = ColdStoreManifest(
        capability=manifest.capability,
        command=command,
        description=manifest.description,
        source_path=manifest.source_path,
    )
    return EntryDecision.advisory(
        manifest,
        Finding(
            registry=REGISTRY_NAME,
            entry=str(path),
            status="advisory",
            reason="legacy-unattributed",
            target=command[0],
            remedy="Re-run the provider plugin's sessionStart registration hook.",
        ),
    )


def scan_cold_store_registry(
    directory: str | os.PathLike[str] | None = None,
    *,
    previous: Mapping[str, ColdStoreManifest] | None = None,
    activation_report: ActivationReport | None = None,
    include_plugins: bool | None = None,
    use_cache: bool = True,
) -> ColdStoreRegistryReport:
    """Scan, reconcile, and de-duplicate cold-store-provider manifests."""
    root = Path(directory) if directory is not None else cold_store_providers_dir()
    walk_plugins = (
        (directory is None and not os.environ.get(COLD_STORE_PROVIDERS_DIR_ENV))
        if include_plugins is None
        else include_plugins
    )
    if not _registry_targets_current_install(root):
        detail = (
            "cold-store-provider registry targets a different agent-bridge "
            f"installation: expected {effective_config_dir() / REGISTRY_NAME}"
        )
        return ColdStoreRegistryReport(
            snapshot=ScanSnapshot(
                registry=REGISTRY_NAME,
                authority=ScanAuthority.COMPLETE,
                decisions={},
                findings=(),
            ),
            entries={},
            manifests={},
            findings=(
                Finding(
                    registry=REGISTRY_NAME,
                    entry=str(root),
                    status="inactive",
                    reason="bridge-install-mismatch",
                    target=str(root),
                    owner=None,
                    remedy="Run `agent-bridge doctor` from the intended installation.",
                    detail=detail,
                ),
            ),
        )
    if use_cache and walk_plugins and previous is None and activation_report is None:
        cached = _DISCOVERY_CACHE.get(root, walk_plugins=walk_plugins)
        if cached is not None:
            return cached

    resolved_activation = activation_report

    def current_activation() -> ActivationReport:
        nonlocal resolved_activation
        if resolved_activation is None:
            resolved_activation = resolve_selected_active_plugins(resolve_active_plugins)
        return resolved_activation

    snapshot = scan_directory(
        root,
        lambda path: _classify_manifest(path, current_activation),
        registry=REGISTRY_NAME,
        suffixes=(".json",),
    )
    entries: dict[str, ColdStoreManifest] = dict(snapshot.reconcile(previous))
    findings = list(snapshot.findings)
    watched_extra: list[Path] = []

    plugin_entry_keys: set[str] = set()
    if walk_plugins:
        sweep: PluginDiscoverySweep | None = None
        if use_cache and activation_report is None:
            sweep = _PLUGIN_SWEEP_CACHE.get(root, walk_plugins=True)
        if sweep is None:
            activation = current_activation()
            templates, plugin_findings, watched_extra = walk_active_plugin_manifests(
                activation,
                relative_manifest=COLD_STORE_PROVIDER_REL,
                registry=REGISTRY_NAME,
            )
            sweep = PluginDiscoverySweep(
                activation=activation,
                templates=tuple(templates),
                findings=tuple(plugin_findings),
            )
            if use_cache and activation_report is None:
                _PLUGIN_SWEEP_CACHE.put(
                    root,
                    walk_plugins=True,
                    report=sweep,
                    watched_extra=watched_extra,
                )
        else:
            resolved_activation = sweep.activation

        activation = sweep.activation
        findings.extend(sweep.findings)
        for template in sweep.templates:
            try:
                discovered = parse_manifest(
                    template.data, source_path=str(template.source_path)
                )
            except ManifestError as exc:
                findings.append(
                    Finding(
                        registry=REGISTRY_NAME,
                        entry=str(template.source_path),
                        status="inactive",
                        reason="invalid-entry",
                        target=str(template.source_path),
                        owner=template.plugin,
                        remedy="Run `agent-bridge doctor` and repair the provider template.",
                        detail=str(exc),
                    )
                )
                continue
            entry_key = str(template.source_path)
            entries[entry_key] = discovered
            plugin_entry_keys.add(entry_key)
            findings.extend(template.advisories)

        # Preserve prior plugin-derived entries during indeterminate activation.
        if previous:
            for prev_key, prev_manifest in previous.items():
                if prev_key in entries or not is_plugin_template_entry(
                    prev_key, COLD_STORE_PROVIDER_REL
                ):
                    continue
                if activation.authority is ScanAuthority.INDETERMINATE:
                    entries[prev_key] = prev_manifest
                    plugin_entry_keys.add(prev_key)
                    findings.append(
                        Finding(
                            registry=REGISTRY_NAME,
                            entry=prev_key,
                            status="indeterminate",
                            reason="entry-indeterminate",
                            target=prev_manifest.plugin_root,
                            owner=prev_manifest.plugin,
                            remedy="Retry `agent-bridge doctor` after plugin settings are readable.",
                            detail="effective plugin activation evidence is indeterminate; retaining prior provider",
                        )
                    )
                    continue
                prev_decision = (
                    activation.decisions.get(prev_manifest.plugin)
                    if prev_manifest.plugin
                    else None
                )
                if (
                    prev_decision is not None
                    and prev_decision.status is EntryStatus.INDETERMINATE
                ):
                    entries[prev_key] = prev_manifest
                    plugin_entry_keys.add(prev_key)
                    findings.append(
                        Finding(
                            registry=REGISTRY_NAME,
                            entry=prev_key,
                            status="indeterminate",
                            reason="entry-indeterminate",
                            target=prev_manifest.plugin_root,
                            owner=prev_manifest.plugin,
                            remedy="Retry `agent-bridge doctor` after plugin settings are readable.",
                            detail="plugin activation decision is indeterminate; retaining prior provider",
                        )
                    )

    manifests: dict[str, ColdStoreManifest] = {}
    for entry, manifest in sorted(entries.items()):
        prior = manifests.get(manifest.capability)
        if prior is None:
            manifests[manifest.capability] = manifest
            continue
        if (
            prior.plugin is not None
            and prior.plugin == manifest.plugin
            and prior.plugin_root == manifest.plugin_root
            and prior.command == manifest.command
        ):
            if entry in plugin_entry_keys and prior.source_path not in plugin_entry_keys:
                manifests[manifest.capability] = manifest
            continue
        findings.append(
            Finding(
                registry=REGISTRY_NAME,
                entry=entry,
                status="inactive",
                reason="duplicate",
                target=manifest.capability,
                owner=manifest.plugin,
                remedy=f"Remove {entry} or the conflicting {prior.source_path}.",
                detail=f"capability already claimed by {prior.source_path}",
            )
        )
    report = ColdStoreRegistryReport(
        snapshot=snapshot,
        entries=entries,
        manifests=manifests,
        findings=tuple(findings),
    )
    if use_cache and walk_plugins and previous is None and activation_report is None:
        _DISCOVERY_CACHE.put(
            root,
            walk_plugins=walk_plugins,
            report=report,
            watched_extra=watched_extra,
        )
    return report


def discover_cold_store_manifests(
    directory: str | os.PathLike[str] | None = None,
) -> dict[str, ColdStoreManifest]:
    """Compatibility wrapper returning the active capability map."""
    return dict(scan_cold_store_registry(directory).manifests)


class ColdStoreProviderRegistry:
    """Owns the throttled scan/reconcile state for cold-store providers.

    Extracted from :class:`agent_bridge.agent_registry.AgentResolver` (which
    holds one instance) so the scan/reconcile logic -- a twin of
    ``AgentResolver.refresh_provider_resolvers`` -- lives next to the manifest
    schema it reconciles rather than growing that already-large module.
    """

    def __init__(self, *, scan_ttl: float = 10.0) -> None:
        self._scan_ts: float = 0.0
        self._scan_ttl = scan_ttl
        self._entries: dict[str, ColdStoreManifest] = {}
        self._manifests: dict[str, ColdStoreManifest] = {}
        self._warning_tracker = WarningTracker()

    def refresh(self, *, force: bool = False) -> None:
        """Rescan ``cold-store-providers.d`` and reconcile the capability map.

        Throttled to at most once per ``scan_ttl`` seconds unless ``force``.
        """
        now = time.monotonic()
        if not force and (now - self._scan_ts) < self._scan_ttl:
            return
        self._scan_ts = now

        try:
            report = scan_cold_store_registry(
                previous=self._entries,
                use_cache=not force,
            )
        except Exception:
            log.warning("Cold-store-provider manifest discovery failed", exc_info=True)
            return

        warning_batch = self._warning_tracker.select(list(report.findings))
        for finding in warning_batch.emitted:
            target = f" target={finding.target}" if finding.target else ""
            log.warning(
                "%s: %s (%s)%s; run `agent-bridge doctor`",
                finding.registry,
                finding.entry,
                finding.reason,
                target,
            )
        if warning_batch.suppressed:
            log.warning(
                "cold-store-providers.d: %d additional finding(s) suppressed; "
                "run `agent-bridge doctor`",
                warning_batch.suppressed,
            )
        if warning_batch.recovered:
            log.info(
                "cold-store-providers.d: %d prior finding(s) recovered",
                warning_batch.recovered,
            )

        self._manifests = dict(report.manifests)
        self._entries = dict(report.entries)

    def get_client(self, capability: str) -> ColdStoreClient | None:
        """Return a :class:`agent_bridge.cold_store.ColdStoreClient` for
        ``capability``'s registered provider, or ``None`` if unregistered."""
        from .cold_store import ColdStoreClient

        self.refresh()
        manifest = self._manifests.get(capability)
        if manifest is None:
            return None
        return ColdStoreClient(manifest.command, capability=capability)

