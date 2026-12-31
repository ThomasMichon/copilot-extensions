"""Reconcile local redirect receipts under the existing checkout overlay lease."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from plugin_resolve import PROMOTED_MARKETPLACE_NAME, PromotedMarketplaceOverride

from . import config, knowledge_overlay as overlay, knowledge_plugins, permissions, tracking
from . import local_marketplace_redirects as redirect, promoted_footprint_ledger as ledger

_UNSET = object()
_ACTIVE_ACTIONS = {"stamped", "updated", "unchanged"}


def _read_rules(checkout: Path) -> dict[str, redirect.Redirect]:
    return redirect.load_redirect_policy(checkout, lambda path: config._load_yaml_safe(path, strict=True))


def _match_rules(
    checkout: Path, rules: Mapping[str, redirect.Redirect],
) -> dict[str, redirect.Redirect]:
    if not rules:
        return {}
    declarations = overlay._read_repo_settings_strict(
        checkout, source_name="redirect source", native_local={},
    ).marketplaces
    return {
        alias: rule
        for alias, definition in declarations.items()
        if (rule := redirect.matching_redirect(definition, rules)) is not None
    }


def redirect_admission_required(checkout: Path) -> bool:
    """Classify a failed repair without consulting the ledger or mutating settings."""
    try:
        required = {repo: rule for repo, rule in _read_rules(checkout).items() if rule.on_missing == "fail"}
        return bool(_match_rules(checkout, required))
    except (redirect.MarketplaceRedirectError, overlay.KnowledgePluginError):
        # An unreadable policy, or unreadable declarations with a required rule,
        # cannot establish that the checkout has no required source.
        return True


def sync_checkout_overlay(
    checkout_path: str | Path,
    *,
    override: PromotedMarketplaceOverride | None | object = _UNSET,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = True,
    raise_on_error: bool = False,
    lock_timeout: float = 30.0,
    _ledger_snapshot: Mapping[str, dict[str, Any]] | None = None,
    _pending_ledger_writes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Reconcile both local marketplace contributors for one checkout."""
    from . import promoted_footprint_overlay as promoted

    checkout = Path(checkout_path).resolve()
    if not checkout.is_dir():
        raise ledger.PromotedFootprintOverlayError(f"Checkout directory does not exist: {checkout}")
    root = promoted.default_suite_root() if suite_root is None else Path(suite_root)
    resolved_override = (
        promoted.resolve_promoted_marketplace_override(root=root, env=env) if override is _UNSET
        else cast(PromotedMarketplaceOverride | None, override)
    )
    ledger_path = ledger.ledger_path(root)
    if _ledger_snapshot is None and os.path.lexists(ledger_path):
        _ledger_snapshot = ledger.OverlayLedgerSnapshot(ledger._load_ledger_unlocked(ledger_path))
    redirects = _sync_redirects(
        checkout, root, promoted_active=resolved_override is not None,
        lock_timeout=lock_timeout, snapshot=_ledger_snapshot,
    )
    if redirects is not None and redirects["action"] == "error":
        if raise_on_error:
            raise ledger.PromotedFootprintOverlayError(str(redirects["error"]))
        return redirects
    result = promoted._sync_promoted_overlay(
        checkout, resolved_override, root, ensure_trust=ensure_trust,
        lock_timeout=lock_timeout, _ledger_snapshot=_ledger_snapshot,
        _pending_ledger_writes=_pending_ledger_writes,
    )
    if redirects is None:
        return result
    redirect_active = redirects["action"] in _ACTIVE_ACTIONS
    if result["action"] == "no-op" or (redirect_active and result["action"] not in _ACTIVE_ACTIONS):
        if ensure_trust and redirect_active:
            redirects["trusted"] = permissions.ensure_trusted_folder(str(checkout))
        redirects["changed"] = redirects["changed"] or result["changed"]
        return redirects
    result["changed"] = result["changed"] or redirects["changed"]
    result["redirect_diagnostics"] = redirects["redirect_diagnostics"]
    return result


def _sync_redirects(
    checkout: Path,
    suite_root: Path,
    *,
    promoted_active: bool,
    lock_timeout: float,
    snapshot: Mapping[str, dict[str, Any]] | None,
) -> dict[str, Any] | None:
    from . import promoted_footprint_overlay as promoted

    settings_path = checkout / promoted._SETTINGS_REL
    ledger_path = ledger.ledger_path(suite_root)
    prefix = ledger.redirect_key_prefix(settings_path)
    base = {"checkout": str(checkout), "settings_local": str(settings_path), "changed": False, "trusted": False}
    try:
        rules = _read_rules(checkout)
    except redirect.MarketplaceRedirectError as exc:
        return {
            **base, "action": "error", "error": str(exc), "required_redirect_failed": True,
            "redirect_diagnostics": [{"code": exc.code, "message": str(exc)}],
        }

    if not rules:
        if isinstance(snapshot, ledger.OverlayLedgerSnapshot):
            if not snapshot.redirects.get(prefix):
                return None
        elif not os.path.lexists(ledger_path) or not ledger.redirect_records(
            ledger._load_ledger_unlocked(ledger_path), prefix,
        ):
            return None

    with knowledge_plugins._overlay_transaction(settings_path, timeout=lock_timeout):
        promoted._check_ordinary_checkout_settings(checkout, settings_path)
        legacy_key = ledger._normalize_key(settings_path)
        existing = overlay._load_json_object(settings_path)
        current = overlay._dict_setting(existing, "extraKnownMarketplaces", settings_path)
        matches = _match_rules(checkout, rules)
        resolver = redirect.LocalMarketplaceResolver(suite_root)
        marker_names = _contributor_aliases(existing)

        def plan(
            previous: dict[str, dict[str, Any]], legacy: dict[str, Any],
        ) -> _RedirectPlan:
            return _plan_redirects(
                previous, legacy, current, matches, resolver, marker_names,
                promoted_active=promoted_active, checkout=checkout, settings_path=settings_path,
            )

        planned: _RedirectPlan | None = None
        if isinstance(snapshot, ledger.OverlayLedgerSnapshot):
            previous = snapshot.redirects.get(prefix, {})
            candidate = plan(previous, snapshot.get(legacy_key, {}))
            # A snapshot can prove a no-op, never authorize a settings or ledger write.
            if (
                not candidate.transferred_legacy and candidate.records == previous
                and overlay.same_json_value(current, candidate.updated)
                and (previous or not matches)
                and (not candidate.records or _git_ignore_looks_ready(checkout))
            ):
                planned = candidate
        if planned is None:
            entries = ledger._load_ledger_unlocked(ledger_path)
            previous = ledger.redirect_records(entries, prefix)
            planned = plan(previous, entries.get(legacy_key, {}))
        if not matches and not previous:
            return None
        updated, records = planned.updated, planned.records
        diagnostics, transferred_legacy = planned.diagnostics, planned.transferred_legacy
        failures = [item["message"] for item in diagnostics if item["on_missing"] == "fail"]
        if failures:
            return {
                **base, "action": "error", "error": "; ".join(failures),
                "required_redirect_failed": True, "redirect_diagnostics": diagnostics,
            }

        if records:
            from repository_policy import AgentHostingError
            from . import agent_policy

            try:
                agent_policy.require(checkout)
            except AgentHostingError:
                return {**base, "action": "hosting_denied", "redirect_diagnostics": diagnostics}

        changed = not overlay.same_json_value(current, updated)
        if records and (
            not _git_ignore_looks_ready(checkout)
            or any(not overlay.same_json_value(current.get(alias), updated[alias]) for alias in records)
        ):
            promoted._ensure_git_ignored(checkout)
        elif records or changed:
            promoted._assert_untracked(checkout)

        if records != previous or transferred_legacy:
            ledger._check_ordinary_file(ledger_path)
            with tracking._RecordLock(ledger_path, timeout=lock_timeout, require_sidecar=True):
                live = ledger._load_ledger_unlocked(ledger_path)
                for alias in previous:
                    live.pop(prefix + alias, None)
                if transferred_legacy:
                    live.pop(legacy_key, None)
                live.update({prefix + alias: record for alias, record in records.items()})
                if changed:
                    _write_settings(settings_path, existing, updated)
                promoted._write_ledger_unlocked(ledger_path, live)
        elif changed:
            _write_settings(settings_path, existing, updated)

    if records:
        action = ("updated" if previous else "stamped") if changed else "unchanged"
    else:
        action = "retired" if previous else "no-op"
    return {**base, "action": action, "changed": changed, "redirect_diagnostics": diagnostics}


def _git_ignore_looks_ready(checkout: Path) -> bool:
    from . import promoted_footprint_overlay as promoted
    from ._promoted_overlay_discovery import gitignore_has_negation

    return not os.path.lexists(checkout / ".git") or (
        promoted._git_exclude_already_present(checkout) and not gitignore_has_negation(checkout)
    )


@dataclass
class _RedirectPlan:
    updated: dict[str, Any]
    records: dict[str, dict[str, Any]]
    diagnostics: list[dict[str, str]]
    transferred_legacy: bool = False


def _plan_redirects(
    previous: dict[str, dict[str, Any]],
    legacy: dict[str, Any],
    current: dict[str, Any],
    matches: dict[str, redirect.Redirect],
    resolver: redirect.LocalMarketplaceResolver,
    marker_names: set[str],
    *,
    promoted_active: bool,
    checkout: Path,
    settings_path: Path,
) -> _RedirectPlan:
    plan = _RedirectPlan(dict(current), {}, [])
    for alias in sorted(matches.keys() | previous.keys()):
        receipt = previous.get(alias)
        owned = receipt is not None and alias in current and overlay.same_json_value(
            current[alias], receipt.get("value"),
        )
        rule = matches.get(alias)
        retiring_legacy = (
            not promoted_active and alias == PROMOTED_MARKETPLACE_NAME
            and legacy.get("marketplace") == alias and alias in current
            and overlay.same_json_value(current[alias], legacy.get("value"))
        )
        if (
            alias in marker_names or (alias in current and not owned and not retiring_legacy)
            or (promoted_active and alias == PROMOTED_MARKETPLACE_NAME)
            or rule is None
        ):
            if owned and alias not in marker_names:
                plan.updated.pop(alias)
            continue

        desired, diagnostic = resolver.resolve(rule, alias)
        if diagnostic is not None:
            plan.diagnostics.append(diagnostic)
            if owned:
                plan.updated.pop(alias)
            continue
        assert desired is not None
        plan.updated[alias] = desired
        plan.transferred_legacy |= retiring_legacy
        plan.records[alias] = {
            "checkout": str(checkout), "settings_local": str(settings_path),
            "marketplace": alias, "value": desired,
        }
    return plan


def _contributor_aliases(settings: dict[str, Any]) -> set[str]:
    aliases: set[str] = set()
    for key in (overlay.KEY, overlay._OVERLAY_KEY):
        marker = settings.get(key)
        if isinstance(marker, dict):
            values = marker.get("extraKnownMarketplaces", marker.get("marketplaces"))
            if isinstance(values, dict):
                aliases.update(values)
    return aliases


def _write_settings(path: Path, existing: dict[str, Any], updated: dict[str, Any]) -> None:
    if updated:
        existing["extraKnownMarketplaces"] = updated
    else:
        existing.pop("extraKnownMarketplaces", None)
    overlay._write_overlay(path, existing)
