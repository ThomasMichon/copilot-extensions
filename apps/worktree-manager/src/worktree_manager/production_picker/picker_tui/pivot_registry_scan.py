"""Scan, classify, and materialize cross-plugin picker pivots."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

from dropin_registry import (
    EntryDecision,
    EntryStatus,
    Finding,
    ScanAuthority,
    ScanSnapshot,
    WarningTracker,
    scan_directory,
)
from plugin_activation import ActivationReport, ActivePlugin, resolve_active_plugins
from ... import picker_review

from .pivot_actions import ManifestError, parse_config_sections, parse_worktree_actions
from .pivot_manifest import (
    MANAGED_SCHEMA_VERSION,
    REGISTRY_NAME,
    _KNOWN_LEGACY_PIVOTS,
    _MANAGED_BRIDGE_KEYS,
    _MANAGED_POINTER_KEYS,
    _PLUGIN_SOURCE_RE,
    PivotContribution,
    PivotRegistryReport,
    _read_json,
    parse_manifest,
    pivots_dir,
)
from .pivot_registry_materialization import (
    TargetUnusableError,
    _activation_from_plugins_root,
    _has_canonical_replacement,
    _managed_manifest_data,
    _materialize_active_pivots,
    _read_verified_template,
    _rewrite_manifest_commands,
)

log = logging.getLogger("agent-worktrees.pivots")
if not log.handlers:
    log.addHandler(logging.NullHandler())

_LAST_KNOWN: dict[str, dict[str, PivotContribution]] = {}
_WARNING_TRACKER = WarningTracker()

def _remedy(entry: Path, *, entry_class: str, owner: str | None = None) -> str:
    if entry_class == "managed-plugin" and owner:
        return (
            f"Re-enable or reinstall {owner}, then reopen the Picker to refresh "
            f"{entry}; agent-worktrees will not remove it."
        )
    if entry_class == "legacy-plugin":
        return (
            f"Re-enable or update {owner or 'the contributing plugin'} and reopen "
            f"the Picker so {entry} is rewritten with current attribution."
        )
    if entry_class == "operator":
        return f"Fix the operator-owned manifest at {entry}; agent-worktrees will not remove it."
    return (
        f"Fix or remove the unrecognized legacy manifest at {entry} if no "
        "longer intended; agent-worktrees will not remove it."
    )


def _finding(
    entry: Path, reason: str, *, status: str = "inactive",
    target: str | Path | None = None, entry_class: str,
    owner: str | None = None, detail: str | None = None,
) -> Finding:
    return Finding(
        registry=REGISTRY_NAME, entry=str(entry), status=status, reason=reason,
        target=str(target) if target is not None else None, owner=owner,
        remedy=_remedy(entry, entry_class=entry_class, owner=owner), detail=detail,
    )


def _parse_contribution(
    data: Mapping[str, object], *, path: Path, entry_class: str, owner: str | None,
) -> PivotContribution:
    pivot = parse_manifest(data, name=path.stem, source_path=str(path)) if "list" in data else None
    if pivot is not None:
        from dataclasses import replace
        pivot = replace(pivot, source_owner=owner)
    worktree_actions = parse_worktree_actions(data, name=path.stem)
    config_sections = parse_config_sections(data, name=path.stem)
    if pivot is None and not worktree_actions and not config_sections:
        raise ManifestError(
            "manifest must contribute a list pivot, worktree action, or config section"
        )
    return PivotContribution(
        entry=path,
        entry_class=entry_class,
        owner=owner,
        pivot=pivot,
        worktree_actions=worktree_actions,
        config_sections=config_sections,
    )


def _activation_decision(
    entry: Path,
    *,
    source: str,
    stored_root: Path | None,
    entry_class: str,
    activation: ActivationReport,
) -> tuple[ActivePlugin | None, EntryDecision[PivotContribution] | None]:
    source_decision = activation.decisions.get(source)
    if (
        activation.authority is ScanAuthority.INDETERMINATE
        or (
            source_decision is not None
            and source_decision.status is EntryStatus.INDETERMINATE
        )
    ):
        return None, EntryDecision.indeterminate(
            _finding(
                entry,
                "entry-indeterminate",
                status="indeterminate",
                target=stored_root,
                entry_class=entry_class,
                owner=source,
                detail="plugin activation or root evidence is indeterminate",
            )
        )
    if source_decision is None or source_decision.status is EntryStatus.INACTIVE:
        reason = "not-enabled"
        detail = "plugin is not enabled globally or in an adopted project"
        if source_decision is not None and source_decision.findings:
            finding = source_decision.findings[0]
            reason = finding.reason
            detail = finding.detail or detail
        return None, EntryDecision.inactive(
            _finding(
                entry,
                reason,
                target=stored_root,
                entry_class=entry_class,
                owner=source,
                detail=detail,
            )
        )
    return cast(ActivePlugin, source_decision.value), None


def _classify_managed(
    entry: Path,
    data: dict[str, object],
    *,
    activation: ActivationReport,
    legacy: bool = False,
    bridge: bool = False,
) -> EntryDecision[PivotContribution]:
    """Classify a managed-plugin registration bridge or legacy pointer entry.

    ``bridge=True`` handles the single unversioned registration bridge
    (``{plugin, template}``), resolving the live plugin root directly from
    ``activation`` on every scan.

    ``legacy=True`` handles a superseded schema-v2 fully-baked entry at its
    canonical filename through the same activation/root/template identity
    verification as a current entry, marked advisory with ``unknown-legacy``
    precedence so it can never outrank a canonical managed entry. Hash-suffixed
    or non-canonical filenames (``entry.name != template``) are retired as
    inactive/prunable.
    """
    effective_class = "unknown-legacy" if legacy else "managed-plugin"
    source = data.get("plugin")
    template_name = data.get("template")
    if bridge:
        if (
            set(data) != _MANAGED_BRIDGE_KEYS
            or not isinstance(source, str)
            or not _PLUGIN_SOURCE_RE.fullmatch(source)
            or not isinstance(template_name, str)
            or Path(template_name).name != template_name
            or not template_name.endswith(".json")
        ):
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    entry_class=effective_class,
                    detail="managed registration bridge requires exactly plugin and template",
                )
            )
        if entry.name != template_name:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "identity-mismatch",
                    entry_class=effective_class,
                    owner=source,
                    detail=(
                        f"hashed or non-canonical pivot manifest filename {entry.name!r} "
                        f"is retired; use {template_name!r}"
                    ),
                )
            )
        active, verdict = _activation_decision(
            entry,
            source=source,
            stored_root=None,
            entry_class=effective_class,
            activation=activation,
        )
        if verdict is not None:
            return verdict
        active = cast(ActivePlugin, active)
        candidate_roots = tuple(selected.root for selected in active.live_roots)
    else:
        raw_root = data.get("plugin_root")
        if (
            (not legacy and set(data) != _MANAGED_POINTER_KEYS)
            or not isinstance(source, str)
            or not _PLUGIN_SOURCE_RE.fullmatch(source)
            or not isinstance(raw_root, str)
            or not raw_root.strip()
            or not isinstance(template_name, str)
            or Path(template_name).name != template_name
            or not template_name.endswith(".json")
        ):
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    entry_class=effective_class,
                    detail=(
                        "managed pointer requires exactly schema_version, plugin, "
                        "plugin_root, and template (schema_version="
                        f"{MANAGED_SCHEMA_VERSION})"
                    ),
                )
            )
        stored_root = Path(raw_root).expanduser()
        if not stored_root.is_absolute():
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    target=stored_root,
                    entry_class=effective_class,
                    owner=source,
                    detail="plugin_root must be absolute",
                )
            )
        active, verdict = _activation_decision(
            entry,
            source=source,
            stored_root=stored_root,
            entry_class=effective_class,
            activation=activation,
        )
        if verdict is not None:
            if (
                verdict.status is EntryStatus.INACTIVE
                and verdict.findings
                and verdict.findings[0].reason == "not-enabled"
                and _has_canonical_replacement(entry, source=source, template_name=template_name)
            ):
                return EntryDecision.inactive(
                    _finding(
                        entry, "identity-mismatch", target=entry.parent / template_name,
                        entry_class=effective_class, owner=source,
                        detail=f"non-canonical pivot manifest {entry.name!r} is superseded by {template_name!r}",
                    )
                )
            return verdict
        active = cast(ActivePlugin, active)
        try:
            canonical_root = stored_root.resolve(strict=True)
        except FileNotFoundError as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "identity-mismatch",
                    target=stored_root,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        except OSError as exc:
            return EntryDecision.indeterminate(
                _finding(
                    entry,
                    "entry-indeterminate",
                    status="indeterminate",
                    target=stored_root,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        live_roots = {selected.root for selected in active.live_roots}
        if canonical_root not in live_roots:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "identity-mismatch",
                    target=canonical_root,
                    entry_class=effective_class,
                    owner=source,
                    detail=(
                        "manifest root differs from authoritative live plugin roots "
                        + ", ".join(str(root) for root in sorted(live_roots))
                    ),
                )
            )
        candidate_roots = (canonical_root,)

    expected = None
    last_missing: FileNotFoundError | None = None
    seen_roots: set[Path] = set()
    for canonical_root in candidate_roots:
        if canonical_root in seen_roots:
            continue
        seen_roots.add(canonical_root)
        template_path = canonical_root / "pivots" / template_name
        try:
            template = _read_verified_template(canonical_root, template_name)
        except FileNotFoundError as exc:
            last_missing = exc
            continue
        except (UnicodeDecodeError, json.JSONDecodeError, ManifestError) as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "identity-mismatch",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        except TargetUnusableError as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "target-unusable",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        except OSError as exc:
            return EntryDecision.indeterminate(
                _finding(
                    entry,
                    "target-unusable",
                    status="indeterminate",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        try:
            if not isinstance(template, dict):
                raise ManifestError("plugin pivot template must be a JSON object")
            expected = _managed_manifest_data(
                template,
                source=source,
                root=canonical_root,
                template_name=template_name,
                require_targets=True,
            )
        except FileNotFoundError as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "missing-target",
                    target=str(exc.filename or exc),
                    entry_class=effective_class,
                    owner=source,
                )
            )
        except ManifestError as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "identity-mismatch",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        except TargetUnusableError as exc:
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "target-unusable",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        except OSError as exc:
            return EntryDecision.indeterminate(
                _finding(
                    entry,
                    "target-unusable",
                    status="indeterminate",
                    target=template_path,
                    entry_class=effective_class,
                    owner=source,
                    detail=str(exc),
                )
            )
        break
    if expected is None:
        return EntryDecision.inactive(
            _finding(
                entry,
                "missing-target",
                target=str(
                    (last_missing.filename if last_missing and last_missing.filename else None)
                    or template_name
                ),
                entry_class=effective_class,
                owner=source,
            )
        )
    if entry.name != template_name:
        return EntryDecision.inactive(
            _finding(
                entry,
                "identity-mismatch",
                entry_class=effective_class,
                owner=source,
                detail=(
                    f"non-canonical pivot manifest filename {entry.name!r} "
                    f"is retired; use {template_name!r}"
                ),
            )
        )
    try:
        contribution = _parse_contribution(
            expected,
            path=entry,
            entry_class=effective_class,
            owner=source,
        )
    except ManifestError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "invalid-entry",
                entry_class=effective_class,
                owner=source,
                detail=str(exc),
            )
        )
    if activation.decisions[source].status is EntryStatus.ACTIVE_WITH_ADVISORY:
        advisories = tuple(
            replace(
                finding,
                registry=REGISTRY_NAME,
                entry=str(entry),
                status="active-with-advisory",
                owner=source,
                remedy=_remedy(
                    entry,
                    entry_class=effective_class,
                    owner=source,
                ),
            )
            for finding in activation.decisions[source].findings
        )
        if legacy:
            advisories = (
                _finding(
                    entry,
                    "legacy-unattributed",
                    status="active-with-advisory",
                    entry_class=effective_class,
                    owner=source,
                    detail=(
                        "superseded schema-v2 (fully-baked) manifest remains "
                        "active for compatibility; the materializer will not "
                        "republish at this schema version again"
                    ),
                ),
                *advisories,
            )
        return EntryDecision.advisory(contribution, *advisories)
    if legacy:
        return EntryDecision.advisory(
            contribution,
            _finding(
                entry,
                "legacy-unattributed",
                status="active-with-advisory",
                entry_class=effective_class,
                owner=source,
                detail=(
                    "superseded schema-v2 (fully-baked) manifest remains "
                    "active for compatibility; the materializer will not "
                    "republish at this schema version again"
                ),
            ),
        )
    return EntryDecision.active(contribution)


def _classify_legacy(
    entry: Path,
    data: dict[str, object],
    *,
    source: str,
    activation: ActivationReport,
) -> EntryDecision[PivotContribution]:
    active, verdict = _activation_decision(
        entry,
        source=source,
        stored_root=None,
        entry_class="legacy-plugin",
        activation=activation,
    )
    if verdict is not None:
        return verdict
    active = cast(ActivePlugin, active)
    template_path = active.root / "pivots" / entry.name
    matched_root: Path | None = None
    for selected in active.live_roots:
        candidate = selected.root / "pivots" / entry.name
        try:
            if _read_json(candidate) == data:
                matched_root = selected.root
                template_path = candidate
                break
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        except OSError as exc:
            return EntryDecision.indeterminate(
                _finding(
                    entry,
                    "target-unusable",
                    status="indeterminate",
                    target=candidate,
                    entry_class="legacy-plugin",
                    owner=source,
                    detail=str(exc),
                )
            )
    if matched_root is None:
        return EntryDecision.inactive(
            _finding(
                entry,
                "identity-mismatch",
                target=template_path,
                entry_class="legacy-plugin",
                owner=source,
                detail="legacy manifest differs from every active plugin template",
            )
        )
    try:
        resolved = _rewrite_manifest_commands(
            data,
            root=matched_root,
            require_targets=True,
        )
        contribution = _parse_contribution(
            resolved,
            path=entry,
            entry_class="legacy-plugin",
            owner=source,
        )
    except FileNotFoundError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "missing-target",
                target=str(exc.filename or exc),
                entry_class="legacy-plugin",
                owner=source,
            )
        )
    except TargetUnusableError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "target-unusable",
                target=template_path,
                entry_class="legacy-plugin",
                owner=source,
                detail=str(exc),
            )
        )
    except OSError as exc:
        return EntryDecision.indeterminate(
            _finding(
                entry,
                "target-unusable",
                status="indeterminate",
                target=template_path,
                entry_class="legacy-plugin",
                owner=source,
                detail=str(exc),
            )
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ManifestError) as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "invalid-entry",
                target=template_path,
                entry_class="legacy-plugin",
                owner=source,
                detail=str(exc),
            )
        )
    return EntryDecision.advisory(
        contribution,
        _finding(
            entry,
            "legacy-unattributed",
            status="active-with-advisory",
            target=template_path,
            entry_class="legacy-plugin",
            owner=source,
            detail="legacy manifest remains active during attribution migration",
        ),
    )


def _classify_unattributed(
    entry: Path,
    data: dict[str, object],
    *,
    entry_class: str,
    advisory: bool,
) -> EntryDecision[PivotContribution]:
    try:
        resolved = _rewrite_manifest_commands(
            data,
            root=None,
            require_targets=True,
        )
        contribution = _parse_contribution(
            resolved,
            path=entry,
            entry_class=entry_class,
            owner=None,
        )
    except FileNotFoundError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "missing-target",
                target=str(exc.filename or exc),
                entry_class=entry_class,
            )
        )
    except TargetUnusableError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "target-unusable",
                entry_class=entry_class,
                detail=str(exc),
            )
        )
    except OSError as exc:
        return EntryDecision.indeterminate(
            _finding(
                entry,
                "entry-indeterminate",
                status="indeterminate",
                entry_class=entry_class,
                detail=str(exc),
            )
        )
    except ManifestError as exc:
        return EntryDecision.inactive(
            _finding(
                entry,
                "invalid-entry",
                entry_class=entry_class,
                detail=str(exc),
            )
        )
    if not advisory:
        return EntryDecision.active(contribution)
    return EntryDecision.advisory(
        contribution,
        _finding(
            entry,
            "legacy-unattributed",
            status="active-with-advisory",
            entry_class=entry_class,
            detail="unattributed schema-v1 manifest remains active for compatibility",
        ),
    )


def _withdraw_confirmed_disappearances(
    snapshot: ScanSnapshot[PivotContribution],
) -> ScanSnapshot[PivotContribution]:
    if snapshot.authority is not ScanAuthority.COMPLETE:
        return snapshot
    decisions = dict(snapshot.decisions)
    findings = list(snapshot.findings)
    for key, decision in tuple(decisions.items()):
        if decision.status is not EntryStatus.INDETERMINATE:
            continue
        try:
            Path(key).lstat()
        except FileNotFoundError:
            del decisions[key]
            findings = [finding for finding in findings if finding.entry != key]
        except OSError:
            continue
    return replace(
        snapshot,
        decisions=decisions,
        findings=tuple(findings),
    )


def scan_pivot_registry(
    base: str | os.PathLike[str] | None = None,
    *,
    previous: Mapping[str, PivotContribution] | None = None,
    activation_report: ActivationReport | None = None,
    materialize: bool = True,
) -> PivotRegistryReport:
    """Scan, classify, reconcile, and de-duplicate Picker contributions."""
    directory = pivots_dir(base)
    activation = activation_report or resolve_active_plugins()
    if materialize and not picker_review.active() and not os.environ.get(
        "WORKTREE_MANAGER_PICKER_NO_PIVOT_MATERIALIZE"
    ):
        _materialize_active_pivots(directory, activation)
    entry_classes: dict[str, str] = {}

    def classify(entry: Path) -> EntryDecision[PivotContribution]:
        try:
            data = _read_json(entry)
        except UnicodeDecodeError as exc:
            entry_classes[str(entry)] = "unknown"
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    entry_class="unknown",
                    detail=f"manifest is not valid UTF-8: {exc}",
                )
            )
        except json.JSONDecodeError as exc:
            entry_classes[str(entry)] = "unknown"
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    entry_class="unknown",
                    detail=f"manifest is not valid JSON: {exc}",
                )
            )
        if not isinstance(data, dict):
            entry_classes[str(entry)] = "unknown"
            return EntryDecision.inactive(
                _finding(
                    entry,
                    "invalid-entry",
                    entry_class="unknown",
                    detail="manifest root must be a JSON object",
                )
            )
        schema = data.get("schema_version")
        if schema == MANAGED_SCHEMA_VERSION:
            entry_classes[str(entry)] = "managed-plugin"
            return _classify_managed(entry, data, activation=activation)
        if schema == 2:
            # Superseded fully-baked managed shape (pre-pointer redesign).
            # Routed through the SAME activation/root/template identity
            # verification as a current pointer (unlike an unattributed
            # manifest, which skips that check entirely) -- a disabled
            # plugin or a stale/tampered root still deactivates it. Only the
            # strict pointer key-set check is relaxed (v2 still carries its
            # old baked content alongside the attribution fields), and the
            # result is always advisory. The materializer never republishes
            # at this schema version again.
            entry_classes[str(entry)] = "unknown-legacy"
            return _classify_managed(entry, data, activation=activation, legacy=True)
        if schema == 1:
            source = _KNOWN_LEGACY_PIVOTS.get(entry.name)
            if source:
                entry_classes[str(entry)] = "legacy-plugin"
                return _classify_legacy(
                    entry,
                    data,
                    source=source,
                    activation=activation,
                )
            entry_classes[str(entry)] = "unknown-legacy"
            return _classify_unattributed(
                entry,
                data,
                entry_class="unknown-legacy",
                advisory=True,
            )
        if schema is None:
            if "plugin" in data or "template" in data:
                entry_classes[str(entry)] = "managed-plugin"
                return _classify_managed(
                    entry, data, activation=activation, bridge=True
                )
            entry_classes[str(entry)] = "operator"
            return _classify_unattributed(
                entry,
                data,
                entry_class="operator",
                advisory=False,
            )
        entry_classes[str(entry)] = "unknown"
        return EntryDecision.inactive(
            _finding(
                entry,
                "invalid-entry",
                entry_class="unknown",
                detail=f"unsupported schema_version {schema!r}",
            )
        )

    snapshot = scan_directory(
        directory,
        classify,
        registry=REGISTRY_NAME,
        suffixes=(".json",),
    )
    snapshot = _withdraw_confirmed_disappearances(snapshot)
    if snapshot.findings:
        snapshot = replace(
            snapshot,
            findings=tuple(
                replace(
                    finding,
                    remedy=(
                        (
                            f"Restore readable access to {directory}, then run "
                            "`agent-worktrees doctor` again; current pivots are retained."
                        )
                        if finding.reason == "registry-indeterminate"
                        else _remedy(
                            Path(finding.entry),
                            entry_class=entry_classes.get(
                                finding.entry, "unknown"
                            ),
                            owner=finding.owner,
                        )
                    ),
                )
                if not finding.remedy
                else finding
                for finding in snapshot.findings
            ),
        )

    try:
        root_key = str(directory.expanduser().resolve(strict=False))
    except OSError:
        root_key = os.path.abspath(os.path.expanduser(str(directory)))
    prior = dict(previous) if previous is not None else dict(
        _LAST_KNOWN.get(root_key, {})
    )
    reconciled = snapshot.reconcile(prior)
    active_entries = dict(reconciled)

    decisions = dict(snapshot.decisions)
    findings = list(snapshot.findings)
    owners: dict[str, str] = {}
    precedence = {
        "operator": 0,
        "managed-plugin": 1,
        "legacy-plugin": 2,
        "unknown-legacy": 3,
    }
    ordered_entries = sorted(
        active_entries,
        key=lambda key: (
            precedence.get(active_entries[key].entry_class, 4),
            key,
        ),
    )
    for key in ordered_entries:
        contribution = active_entries[key]
        duplicate_of = next(
            (owners[identity] for identity in contribution.identities if identity in owners),
            None,
        )
        if duplicate_of is None:
            for identity in contribution.identities:
                owners[identity] = key
            continue
        active_entries.pop(key)
        current = decisions.get(key)
        if current is None or current.status is EntryStatus.INDETERMINATE:
            continue
        duplicate = _finding(
            Path(key),
            "duplicate",
            target=duplicate_of,
            entry_class=entry_classes.get(key, "unknown"),
            owner=contribution.owner,
            detail="a prior active entry already claims one of this manifest's identities",
        )
        decisions[key] = EntryDecision.inactive(duplicate)
        findings = [finding for finding in findings if finding.entry != key]
        findings.append(duplicate)
    snapshot = replace(
        snapshot,
        decisions=decisions,
        findings=tuple(findings),
    )
    if previous is None:
        _LAST_KNOWN[root_key] = reconciled
    return PivotRegistryReport(
        snapshot=snapshot,
        active_entries=active_entries,
        entry_classes=entry_classes,
    )



def warn_pivot_findings(report: PivotRegistryReport) -> None:
    """Emit bounded, fingerprint-deduplicated Picker registry warnings."""
    actionable: list[Finding] = []
    for finding in report.findings:
        if finding.status == "inactive" and finding.reason == "not-enabled":
            target = f" target={finding.target}" if finding.target else ""
            log.debug("%s entry=%s reason=%s%s", REGISTRY_NAME, finding.entry, finding.reason, target)
            continue
        actionable.append(finding)
    batch = _WARNING_TRACKER.select(actionable)
    for finding in batch.emitted:
        target = f" target={finding.target}" if finding.target else ""
        log.warning(
            "%s entry=%s reason=%s%s; run `agent-worktrees doctor`",
            REGISTRY_NAME,
            finding.entry,
            finding.reason,
            target,
        )
    if batch.suppressed:
        log.warning(
            "%s: %d additional findings suppressed; run `agent-worktrees doctor`",
            REGISTRY_NAME,
            batch.suppressed,
        )


def ensure_pivots(
    base: str | os.PathLike[str] | None = None,
    plugins_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Materialize active plugin manifests as attributed runtime entries.

    Cached installed payloads are never authority by themselves. Only roots
    returned by :func:`resolve_active_plugins` may create or refresh a managed
    pivot entry. Existing operator/unknown entries are never overwritten.

    ``plugins_root`` remains a test-only compatibility input. When supplied,
    candidates are discovered from that synthetic tree and treated as active.
    """
    activation = (
        _activation_from_plugins_root(Path(plugins_root))
        if plugins_root is not None
        else resolve_active_plugins()
    )
    return _materialize_active_pivots(pivots_dir(base), activation)
