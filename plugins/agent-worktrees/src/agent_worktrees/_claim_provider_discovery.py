"""Active-root and override discovery helpers for claim-provider manifests."""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

from dropin_registry import EntryDecision, EntryStatus, Finding, scan_directory
from plugin_activation import ActivationReport

TManifest = TypeVar("TManifest")


def _call_resolve_active_plugins(
    resolve_active_plugins_fn: Callable[..., ActivationReport],
    *,
    user_home: Path,
    copilot_home: Path,
) -> ActivationReport:
    params = inspect.signature(resolve_active_plugins_fn).parameters
    kwargs: dict[str, Any] = {}
    if "home" in params:
        kwargs["home"] = user_home
    if "copilot_home" in params:
        kwargs["copilot_home"] = copilot_home
    return resolve_active_plugins_fn(**kwargs)


def _scope_indeterminate_finding(
    finding: Finding,
    expected_source: str | None,
) -> Finding:
    """Scope unscoped indeterminate scan findings to the active plugin source.

    Preserves any existing ``owner`` or ``target`` so callers can distinguish
    registry-wide activation uncertainty (``target is None``) from a single
    plugin's unreadable or non-directory ``claim-providers`` path.
    """
    if expected_source is None:
        return finding
    status_val = getattr(finding.status, "value", finding.status)
    if status_val != "indeterminate":
        return finding
    if finding.owner is not None and finding.target is not None:
        return finding
    return replace(
        finding,
        owner=finding.owner if finding.owner is not None else expected_source,
        target=finding.target if finding.target is not None else expected_source,
    )


def _scan_claim_provider_targets(
    targets: list[tuple[Path, str | None, Path | None]],
    get_activation: Callable[[], ActivationReport],
    classify_fn: Callable[..., EntryDecision[TManifest]],
    *,
    registry_name: str,
    subdir: str,
) -> tuple[dict[str, TManifest], list[Finding]]:
    providers: dict[str, TManifest] = {}
    findings: list[Finding] = []
    for plugin_dir, expected_source, expected_root in targets:
        claim_providers_dir = plugin_dir / subdir

        def _classify_entry(
            path: Path,
            root: Path = plugin_dir,
            src: str | None = expected_source,
            pinned: Path | None = expected_root,
        ) -> EntryDecision[TManifest]:
            return classify_fn(
                path,
                root,
                get_activation(),
                expected_source=src,
                expected_root=pinned,
            )

        snapshot = scan_directory(
            claim_providers_dir,
            _classify_entry,
            registry=registry_name,
            suffixes={".json"},
        )
        findings.extend(
            _scope_indeterminate_finding(finding, expected_source)
            for finding in snapshot.findings
        )
        for entry, decision in sorted(snapshot.decisions.items()):
            if decision.value is None:
                continue
            manifest = decision.value
            namespace = getattr(manifest, "namespace")
            prior = providers.get(namespace)
            if prior is not None:
                prior_source_path = getattr(prior, "source_path")
                findings.append(
                    Finding(
                        registry=registry_name,
                        entry=entry,
                        status="inactive",
                        reason="duplicate",
                        target=namespace,
                        owner=getattr(manifest, "plugin"),
                        remedy=f"Remove {entry} or the conflicting {prior_source_path}.",
                        detail=f"namespace already claimed by {prior_source_path}",
                    )
                )
                continue
            providers[namespace] = manifest
    return providers, findings


def discover_active_claim_providers(
    plugins_root: str | os.PathLike[str] | None,
    *,
    plugins_root_env: str,
    installed_plugins_dir_fn: Callable[[str | os.PathLike[str] | None], Path],
    home_fn: Callable[[], Path],
    copilot_home_fn: Callable[..., Path],
    resolve_active_plugins_fn: Callable[..., ActivationReport],
    classify_fn: Callable[..., EntryDecision[TManifest]],
    registry_name: str,
    subdir: str,
) -> tuple[dict[str, TManifest], tuple[Finding, ...]]:
    """Discover claim-provider manifests across active live_roots or an override."""
    explicit_override = plugins_root is not None or bool(os.environ.get(plugins_root_env))
    if explicit_override:
        root = installed_plugins_dir_fn(plugins_root)
        if not root.is_dir():
            return {}, ()
        try:
            plugin_dirs = sorted(p for p in root.glob("*/*") if p.is_dir())
        except OSError:
            return {}, ()

        activation_report: ActivationReport | None = None

        def current_activation() -> ActivationReport:
            nonlocal activation_report
            if activation_report is None:
                user_home = home_fn()
                copilot_home = copilot_home_fn(fallback_home=user_home)
                activation_report = _call_resolve_active_plugins(
                    resolve_active_plugins_fn,
                    user_home=user_home,
                    copilot_home=copilot_home,
                )
            return activation_report

        targets: list[tuple[Path, str | None, Path | None]] = [
            (plugin_dir, None, None) for plugin_dir in plugin_dirs
        ]
        providers, findings = _scan_claim_provider_targets(
            targets,
            current_activation,
            classify_fn,
            registry_name=registry_name,
            subdir=subdir,
        )
        return providers, tuple(findings)

    try:
        user_home = home_fn()
        copilot_home = copilot_home_fn(fallback_home=user_home)
    except OSError as exc:
        return (
            {},
            (
                Finding(
                    registry=registry_name,
                    entry=registry_name,
                    status="indeterminate",
                    reason="entry-indeterminate",
                    detail=f"plugin activation failed: {exc}",
                ),
            ),
        )

    try:
        activation = _call_resolve_active_plugins(
            resolve_active_plugins_fn,
            user_home=user_home,
            copilot_home=copilot_home,
        )
    except OSError as exc:
        return (
            {},
            (
                Finding(
                    registry=registry_name,
                    entry=str(copilot_home),
                    status="indeterminate",
                    reason="entry-indeterminate",
                    detail=f"plugin activation failed: {exc}",
                ),
            ),
        )

    if activation.authority.value == "indeterminate":
        return (
            {},
            (
                Finding(
                    registry=registry_name,
                    entry=str(copilot_home),
                    status="indeterminate",
                    reason="entry-indeterminate",
                    detail="plugin activation evidence is indeterminate",
                ),
            ),
        )

    source_findings: list[Finding] = []
    targets = []
    for source, decision in sorted(activation.decisions.items()):
        if decision.status is EntryStatus.INDETERMINATE:
            source_findings.append(
                Finding(
                    registry=registry_name,
                    entry=source,
                    status="indeterminate",
                    reason="entry-indeterminate",
                    target=source,
                    owner=source,
                    detail=f"{source} activation is indeterminate",
                )
            )
            continue
        if (
            decision.status not in (EntryStatus.ACTIVE, EntryStatus.ACTIVE_WITH_ADVISORY)
            or decision.value is None
        ):
            if decision.findings:
                for finding in decision.findings:
                    source_findings.append(
                        replace(
                            finding,
                            registry=registry_name,
                            owner=finding.owner if finding.owner is not None else source,
                            target=finding.target if finding.target is not None else source,
                        )
                    )
            else:
                source_findings.append(
                    Finding(
                        registry=registry_name,
                        entry=source,
                        status="inactive",
                        reason="not-enabled",
                        target=source,
                        owner=source,
                        detail=f"{source} is not enabled",
                    )
                )
            continue
        active = decision.value
        directory_roots = [
            selected.root
            for selected in active.live_roots
            if selected.kind == "directory"
        ]
        chosen_roots = (
            directory_roots
            if directory_roots
            else [selected.root for selected in active.live_roots]
        )
        for selected_root in sorted(dict.fromkeys(chosen_roots), key=str):
            targets.append((selected_root, source, selected_root))

    providers, scan_findings = _scan_claim_provider_targets(
        targets,
        lambda: activation,
        classify_fn,
        registry_name=registry_name,
        subdir=subdir,
    )

    # Diagnostic-only pass for legacy installed-plugins entries whose source is
    # absent from activation.decisions (disabled legacy plugins). Shadowed
    # roots for any source already present in activation.decisions are skipped
    # so they never supply providers or produce spurious duplicate/mismatch
    # findings.
    legacy_findings: list[Finding] = []
    legacy_root = copilot_home / "installed-plugins"
    try:
        legacy_dirs = (
            sorted(p for p in legacy_root.glob("*/*") if p.is_dir())
            if legacy_root.is_dir()
            else []
        )
    except OSError:
        legacy_dirs = []
    legacy_targets: list[tuple[Path, str | None, Path | None]] = []
    for plugin_dir in legacy_dirs:
        legacy_source = f"{plugin_dir.name}@{plugin_dir.parent.name}"
        if legacy_source in activation.decisions:
            continue
        legacy_targets.append((plugin_dir, legacy_source, None))
    if legacy_targets:
        _ignored_providers, raw_legacy_findings = _scan_claim_provider_targets(
            legacy_targets,
            lambda: activation,
            classify_fn,
            registry_name=registry_name,
            subdir=subdir,
        )
        legacy_findings = [
            replace(finding, status="inactive")
            if getattr(finding.status, "value", finding.status) == "indeterminate"
            else finding
            for finding in raw_legacy_findings
        ]

    return providers, tuple([*source_findings, *scan_findings, *legacy_findings])
