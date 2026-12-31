"""Reconcile local redirect receipts under the existing checkout overlay lease."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from plugin_resolve import PromotedMarketplaceOverride

from . import config, knowledge_overlay as overlay, knowledge_plugins, tracking
from . import local_marketplace_redirects as redirect, promoted_footprint_ledger as ledger

_UNSET = object()


def sync_checkout_overlay(
    checkout_path: str | Path,
    *,
    override: PromotedMarketplaceOverride | None | object = _UNSET,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = True,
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
    redirects = _sync_redirects(
        checkout, root, promoted_active=resolved_override is not None,
        lock_timeout=lock_timeout, snapshot=_ledger_snapshot,
    )
    if redirects is not None and redirects["action"] == "error":
        return redirects
    result = promoted._sync_promoted_overlay(
        checkout, resolved_override, root, ensure_trust=ensure_trust,
        lock_timeout=lock_timeout, _ledger_snapshot=_ledger_snapshot,
        _pending_ledger_writes=_pending_ledger_writes,
    )
    if redirects is None:
        return result
    if result["action"] == "no-op":
        if ensure_trust and redirects["action"] in {"stamped", "updated", "unchanged"}:
            redirects["trusted"] = promoted.permissions.ensure_trusted_folder(str(checkout))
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
        rules = redirect.load_redirect_policy(checkout, lambda path: config._load_yaml_safe(path, strict=True))
    except redirect.MarketplaceRedirectError as exc:
        return {**base, "action": "error", "error": str(exc), "redirect_diagnostics": [
            {"code": exc.code, "message": str(exc)},
        ]}

    if not rules:
        if snapshot is None and not os.path.lexists(ledger_path):
            return None
        known = snapshot if snapshot is not None else ledger._load_ledger_unlocked(ledger_path)
        if not ledger.redirect_records(known, prefix):
            return None

    with knowledge_plugins._overlay_transaction(settings_path, timeout=lock_timeout):
        promoted._check_ordinary_checkout_settings(checkout, settings_path)
        entries = ledger._load_ledger_unlocked(ledger_path)
        previous = ledger.redirect_records(entries, prefix)
        legacy_key = ledger._normalize_key(settings_path)
        legacy = entries.get(legacy_key, {})
        existing = overlay._load_json_object(settings_path)
        current = overlay._dict_setting(existing, "extraKnownMarketplaces", settings_path)
        matches: dict[str, redirect.Redirect] = {}
        if rules:
            declarations = overlay._read_repo_settings_strict(
                checkout, source_name="redirect source", native_local={},
            ).marketplaces
            matches = {
                alias: rule
                for alias, definition in declarations.items()
                if (rule := redirect.matching_redirect(definition, rules)) is not None
            }
        if not matches and not previous:
            return None

        updated = dict(current)
        records: dict[str, dict[str, Any]] = {}
        diagnostics: list[dict[str, str]] = []
        resolver = redirect.LocalMarketplaceResolver(suite_root)
        marker_names = _contributor_aliases(existing)
        transferred_legacy = False
        for alias in sorted(matches.keys() | previous.keys()):
            receipt = previous.get(alias)
            owned = receipt is not None and alias in current and overlay.same_json_value(
                current[alias], receipt.get("value"),
            )
            rule = matches.get(alias)
            retiring_legacy = (
                not promoted_active and alias == ledger.PROMOTED_MARKETPLACE_NAME
                and legacy.get("marketplace") == alias and alias in current
                and overlay.same_json_value(current[alias], legacy.get("value"))
            )
            if (
                alias in marker_names or (alias in current and not owned and not retiring_legacy)
                or (promoted_active and alias == ledger.PROMOTED_MARKETPLACE_NAME)
            ):
                if owned and alias not in marker_names:
                    updated.pop(alias)
                continue
            if rule is None:
                if owned:
                    updated.pop(alias)
                continue

            desired, diagnostic = resolver.resolve(rule, alias)
            if diagnostic is not None:
                diagnostics.append(diagnostic)
                if owned:
                    updated.pop(alias)
                continue
            assert desired is not None
            updated[alias] = desired
            transferred_legacy |= retiring_legacy
            records[alias] = {
                **{key: base[key] for key in ("checkout", "settings_local")},
                "marketplace": alias, "value": desired,
            }

        failures = [item["message"] for item in diagnostics if item["on_missing"] == "fail"]
        if failures:
            return {**base, "action": "error", "error": "; ".join(failures), "redirect_diagnostics": diagnostics}

        if records:
            from repository_policy import AgentHostingError
            from . import agent_policy

            try:
                agent_policy.require(checkout)
            except AgentHostingError:
                return {**base, "action": "hosting_denied", "redirect_diagnostics": diagnostics}

        changed = not overlay.same_json_value(current, updated)
        if changed:
            if any(not overlay.same_json_value(current.get(alias), updated[alias]) for alias in records):
                promoted._ensure_git_ignored(checkout)
            else:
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
