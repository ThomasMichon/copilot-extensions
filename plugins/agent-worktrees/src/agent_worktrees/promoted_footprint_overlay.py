"""Pure-schema local promoted-footprint marketplace overlay for managed checkouts.

When a machine configures a promoted-footprint override (env var
``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`` or
``~/.copilot-extensions/promoted-footprint-override.json``), stamps strictly
valid Copilot schema into ``<checkout>/.github/copilot/settings.local.json``::

    {
      "extraKnownMarketplaces": {
        "copilot-extensions": {
          "source": {
            "source": "directory",
            "path": "<active-generation-marketplace-dir>"
          }
        }
      }
    }

**Zero** non-Copilot keys are ever written into ``settings.local.json`` and
**zero** non-Copilot files are ever written under ``~/.copilot/``. All
ownership provenance lives in ``~/.copilot-extensions/agent-worktrees/
promoted-footprint-overlays.json``, enabling safe generation updates, operator
edit preservation, and clean retirement when the machine override is removed.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import contextvars
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from plugin_resolve import (
    PROMOTED_MARKETPLACE_NAME,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    resolve_promoted_marketplace_override,
)

from . import config as cfg
from . import git_ops, output, permissions, tracking
from . import knowledge_overlay as overlay
from . import knowledge_plugins as kp
from . import promoted_footprint_ledger as _ledger
from ._promoted_overlay_discovery import (
    append_git_exclude_rule as _append_git_exclude_rule_impl,
    collect_managed_checkouts as _collect_managed_checkouts_impl,
    git_exclude_has_rule as _git_exclude_has_rule,
    git_index_confirms_untracked as _git_index_confirms_untracked,
    gitignore_has_negation as _gitignore_has_negation,
    is_healable_footprint_marketplace_entry as _is_healable_footprint_marketplace_entry,
    list_live_git_worktrees as _list_live_git_worktrees_impl,
    resolve_git_common_dir as _resolve_git_common_dir,
    resolve_local_pair_worktree as _resolve_local_pair_worktree,
    snapshot_reuse as _snapshot_reuse,
)
from .promoted_footprint_ledger import (
    LEDGER_FILE_NAME as LEDGER_FILE_NAME,
    LEDGER_SCHEMA as LEDGER_SCHEMA,
    LEDGER_VERSION as LEDGER_VERSION,
    PromotedFootprintOverlayError as PromotedFootprintOverlayError,
    _check_ordinary_file as _check_ordinary_file,
    _load_ledger_unlocked as _load_ledger_unlocked,
    _normalize_key as _normalize_key,
)

_SETTINGS_REL = Path(".github") / "copilot" / "settings.local.json"
_GIT_EXCLUDE_RULE = "/.github/copilot/settings.local.json"
_UNSET = object()


def default_suite_root() -> Path:
    """Return the default suite state root (strictly outside ``~/.copilot``)."""
    return _ledger.default_suite_root()


def ledger_path(suite_root: Path | None = None) -> Path:
    """Return the ownership ledger path under ``~/.copilot-extensions/agent-worktrees``."""
    base = default_suite_root() if suite_root is None else Path(suite_root)
    return _ledger.ledger_path(base)


def _check_ordinary_checkout_settings(checkout: Path, settings_path: Path) -> None:
    """Refuse symlinks/reparse points on checkout or ``.github/copilot/settings.local.json``."""
    for candidate in (
        checkout,
        checkout / ".github",
        checkout / ".github" / "copilot",
        settings_path,
    ):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(
                f"Refusing linked settings path: {candidate}"
            )
        if candidate != settings_path and not stat.S_ISDIR(info.st_mode):
            raise PromotedFootprintOverlayError(
                f"Settings parent is not a directory: {candidate}"
            )
        if candidate == settings_path and not stat.S_ISREG(info.st_mode):
            raise PromotedFootprintOverlayError(
                f"Settings path is not a regular file: {candidate}"
            )


def _write_ledger_unlocked(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    _check_ordinary_file(path)
    if not entries:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise PromotedFootprintOverlayError(
                f"Cannot remove empty overlay ledger {path}: {exc}"
            ) from exc
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema": LEDGER_SCHEMA,
        "version": LEDGER_VERSION,
        "entries": dict(sorted(entries.items())),
    }
    rendered = json.dumps(document, indent=2, sort_keys=True) + "\n"
    staging: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            staging = Path(handle.name)
            handle.write(rendered)
        os.replace(staging, path)
    except OSError as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot update overlay ledger {path}: {exc}"
        ) from exc
    finally:
        if staging is not None:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass


def _default_ledger_lock(path: Path) -> tracking._RecordLock:
    return tracking._RecordLock(path, timeout=10.0, require_sidecar=True)


def is_ledger_owned_marketplace(
    settings_local_path: Path,
    marketplace: str,
    current_value: Any,
    *,
    suite_root: Path | None = None,
) -> bool:
    """True when ``settings_local_path``'s ``marketplace`` entry matches our ledger record."""
    return _ledger.is_ledger_owned_marketplace(
        settings_local_path,
        marketplace,
        current_value,
        suite_root=suite_root,
        lock_factory=_default_ledger_lock,
    )


def _assert_untracked(checkout: Path) -> bool:
    """Fail closed unless ``.github/copilot/settings.local.json`` is untracked in Git.

    Returns ``True`` when ``checkout`` is a Git checkout (and the path is confirmed
    untracked), or ``False`` when ``checkout`` is not a Git checkout.
    """
    if not os.path.lexists(checkout / ".git"):
        return False
    rel_posix = _SETTINGS_REL.as_posix()
    if _git_index_confirms_untracked(checkout, rel_posix):
        return True
    try:
        tracked = git_ops.git(
            "ls-files", "--error-unmatch", "--", rel_posix,
            cwd=checkout, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True, check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot verify Git tracking state for {rel_posix} in {checkout}: {exc}"
        ) from exc
    if tracked.returncode == 0:
        raise PromotedFootprintOverlayError(
            f"Refusing to modify tracked {rel_posix} in {checkout}"
        )
    if tracked.returncode != 1:
        detail = os.fsdecode(tracked.stderr).strip() or f"exit {tracked.returncode}"
        raise PromotedFootprintOverlayError(
            f"Unexpected Git ls-files status for {rel_posix} in {checkout}: {detail}"
        )
    return True


def _append_git_exclude_rule(common_dir: Path) -> None:
    _append_git_exclude_rule_impl(common_dir, _GIT_EXCLUDE_RULE, PromotedFootprintOverlayError)


def _ensure_git_ignored(checkout: Path) -> None:
    """Ensure ``.github/copilot/settings.local.json`` is untracked and git-ignored."""
    if not _assert_untracked(checkout):
        return
    # Fast pure-Python path: when <common_dir>/info/exclude ALREADY has the
    # exclude rule (e.g. shared across sibling worktrees after the first stamp)
    # and no .gitignore along .github/copilot/ carries a '!' negation rule,
    # the path is guaranteed git-ignored without spawning git check-ignore.
    common_dir = _resolve_git_common_dir(checkout)
    if (
        common_dir is not None
        and _git_exclude_already_present(checkout)
        and not _gitignore_has_negation(checkout)
    ):
        return
    rel_posix = _SETTINGS_REL.as_posix()
    try:
        ignored = git_ops.git(
            "check-ignore", "-q", "--", rel_posix,
            cwd=checkout, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True, check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot verify Git ignore state for {rel_posix} in {checkout}: {exc}"
        ) from exc
    if ignored.returncode == 0:
        return
    if ignored.returncode != 1:
        detail = os.fsdecode(ignored.stderr).strip() or f"exit {ignored.returncode}"
        raise PromotedFootprintOverlayError(
            f"Unexpected Git check-ignore status for {rel_posix} in {checkout}: {detail}"
        )
    try:
        common_res = git_ops.git(
            "rev-parse", "--path-format=absolute", "--git-common-dir",
            cwd=checkout, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot locate Git common dir for {checkout}: {exc}"
        ) from exc
    _append_git_exclude_rule(Path(os.fsdecode(common_res.stdout).strip()))
    try:
        rechecked = git_ops.git(
            "check-ignore", "-q", "--", rel_posix,
            cwd=checkout, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True, check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot re-verify Git ignore state for {rel_posix} in {checkout}: {exc}"
        ) from exc
    if rechecked.returncode != 0:
        raise PromotedFootprintOverlayError(
            f"Refusing to write {rel_posix} in {checkout}: path remains unignored "
            "(for example due to a committed .gitignore negation rule)"
        )


def _read_ledger_entry(
    ledger_file: Path, entry_key: str, *, lock_timeout: float = 30.0,
) -> dict[str, Any] | None:
    try:
        ledger_file.lstat()
    except FileNotFoundError:
        return None
    with tracking._RecordLock(ledger_file, timeout=lock_timeout, require_sidecar=True):
        entries = _load_ledger_unlocked(ledger_file)
        record = entries.get(entry_key)
        return dict(record) if isinstance(record, dict) else None


def _commit_ledger_entry(
    ledger_file: Path, entry_key: str, record: dict[str, Any] | None, *, lock_timeout: float = 30.0,
) -> None:
    if record is None:
        try:
            ledger_file.lstat()
        except FileNotFoundError:
            return
    else:
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
    with tracking._RecordLock(ledger_file, timeout=lock_timeout, require_sidecar=True):
        entries = _load_ledger_unlocked(ledger_file)
        if record is None:
            entries.pop(entry_key, None)
        else:
            entries[entry_key] = record
        _write_ledger_unlocked(ledger_file, entries)


def _commit_or_queue_ledger(
    ledger_file: Path,
    entry_key: str,
    record: dict[str, Any] | None,
    *,
    expected_prior: dict[str, Any] | None = None,
    lock_timeout: float = 30.0,
    pending: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = None,
) -> None:
    if pending is not None:
        base_prior = pending[entry_key][0] if entry_key in pending else expected_prior
        pending[entry_key] = (base_prior, record)
        return
    _commit_ledger_entry(ledger_file, entry_key, record, lock_timeout=lock_timeout)


def _git_exclude_already_present(checkout: Path) -> bool:
    """Fast pure-Python check whether ``/.github/copilot/settings.local.json`` is in git common exclude."""
    return _git_exclude_has_rule(checkout, _GIT_EXCLUDE_RULE)


def _is_tool_profile_owned_marketplace(existing: Mapping[str, Any], current: Any) -> bool:
    """True when ``_agentWorktreesToolPluginOverlay`` currently owns ``copilot-extensions``."""
    tool_marker = existing.get(overlay.KEY)
    if not isinstance(tool_marker, dict):
        return False
    tool_mps = tool_marker.get("extraKnownMarketplaces")
    if not isinstance(tool_mps, dict):
        tool_mps = tool_marker.get("marketplaces")
    if not isinstance(tool_mps, dict) or PROMOTED_MARKETPLACE_NAME not in tool_mps:
        return False
    return overlay.same_json_value(tool_mps[PROMOTED_MARKETPLACE_NAME], current)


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
    """Apply, update, or retire the promoted-footprint marketplace overlay for one checkout."""
    checkout = Path(checkout_path).resolve()
    if not checkout.is_dir():
        raise PromotedFootprintOverlayError(f"Checkout directory does not exist: {checkout}")
    effective_suite_root = default_suite_root() if suite_root is None else Path(suite_root)
    resolved_override: PromotedMarketplaceOverride | None
    if override is _UNSET:
        resolved_override = resolve_promoted_marketplace_override(root=effective_suite_root, env=env)
    else:
        resolved_override = override  # type: ignore[assignment]

    settings_path = checkout / _SETTINGS_REL
    ledger_file = ledger_path(effective_suite_root)
    entry_key = _normalize_key(settings_path)

    # Fast no-op when both override and ledger are absent (including under symlinked profiles).
    if resolved_override is None:
        if _ledger_snapshot is not None:
            if entry_key not in _ledger_snapshot:
                return {
                    "action": "no-op",
                    "checkout": str(checkout),
                    "settings_local": str(settings_path),
                    "changed": False,
                    "trusted": False,
                }
        else:
            try:
                ledger_file.lstat()
            except FileNotFoundError:
                return {
                    "action": "no-op",
                    "checkout": str(checkout),
                    "settings_local": str(settings_path),
                    "changed": False,
                    "trusted": False,
                }

    with kp._overlay_transaction(settings_path, timeout=lock_timeout):
        _check_ordinary_checkout_settings(checkout, settings_path)
        used_snapshot = _ledger_snapshot is not None
        if _ledger_snapshot is not None:
            raw_prior = _ledger_snapshot.get(entry_key)
            prior = dict(raw_prior) if isinstance(raw_prior, dict) else None
        else:
            prior = _read_ledger_entry(ledger_file, entry_key, lock_timeout=lock_timeout)
        prior_value = prior.get("value") if isinstance(prior, dict) else None

        if resolved_override is None:
            if used_snapshot:
                # Re-read live ledger under the checkout lock before retirement mutations.
                prior = _read_ledger_entry(ledger_file, entry_key, lock_timeout=lock_timeout)
                prior_value = prior.get("value") if isinstance(prior, dict) else None
            if prior is None:
                return {
                    "action": "no-op",
                    "checkout": str(checkout),
                    "settings_local": str(settings_path),
                    "changed": False,
                    "trusted": False,
                }
            if not settings_path.is_file():
                _commit_ledger_entry(ledger_file, entry_key, None, lock_timeout=lock_timeout)
                return {
                    "action": "retired",
                    "checkout": str(checkout),
                    "settings_local": str(settings_path),
                    "changed": False,
                    "trusted": False,
                }
            existing = overlay._load_json_object(settings_path)
            marketplaces = overlay._dict_setting(existing, "extraKnownMarketplaces", settings_path)
            current = marketplaces.get(PROMOTED_MARKETPLACE_NAME)
            if current is not None and not overlay.same_json_value(current, prior_value):
                _commit_ledger_entry(ledger_file, entry_key, None, lock_timeout=lock_timeout)
                return {
                    "action": "preserved_operator_edit",
                    "checkout": str(checkout),
                    "settings_local": str(settings_path),
                    "changed": False,
                    "trusted": False,
                }
            # Run Git tracking check outside the shared ledger lock before mutating/deleting.
            _assert_untracked(checkout)
            result = dict(existing)
            marketplaces.pop(PROMOTED_MARKETPLACE_NAME, None)
            if marketplaces:
                result["extraKnownMarketplaces"] = marketplaces
            else:
                result.pop("extraKnownMarketplaces", None)
            changed = overlay._write_overlay(settings_path, result)
            _commit_ledger_entry(ledger_file, entry_key, None, lock_timeout=lock_timeout)
            return {
                "action": "retired",
                "checkout": str(checkout),
                "settings_local": str(settings_path),
                "changed": changed,
                "trusted": False,
            }

        desired = resolved_override.marketplace_definition()
        from repository_policy import AgentHostingError
        from . import agent_policy

        try:
            agent_policy.require(checkout)
        except AgentHostingError:
            return {
                "action": "hosting_denied",
                "checkout": str(checkout),
                "settings_local": str(settings_path),
                "changed": False,
                "trusted": False,
            }

        existing = overlay._load_json_object(settings_path)
        marketplaces = overlay._dict_setting(existing, "extraKnownMarketplaces", settings_path)
        current = marketplaces.get(PROMOTED_MARKETPLACE_NAME)

        # If snapshot disagrees with actual settings (e.g. a concurrent sync updated
        # this checkout before we acquired its lock), re-read the live ledger entry
        # under the checkout lock so ownership decisions use fresh state.
        if used_snapshot and not (
            current is not None
            and prior_value is not None
            and overlay.same_json_value(current, prior_value)
            and overlay.same_json_value(current, desired)
        ):
            prior = _read_ledger_entry(ledger_file, entry_key, lock_timeout=lock_timeout)
            prior_value = prior.get("value") if isinstance(prior, dict) else None

        transfer_from_knowledge = False
        owned_by_ledger = False
        if current is not None:
            owned_by_ledger = prior_value is not None and overlay.same_json_value(current, prior_value)
            if not owned_by_ledger:
                knowledge_marker = existing.get(overlay._OVERLAY_KEY)
                knowledge_mps = (
                    knowledge_marker.get("marketplaces")
                    if isinstance(knowledge_marker, dict)
                    else None
                )
                if (
                    isinstance(knowledge_mps, dict)
                    and PROMOTED_MARKETPLACE_NAME in knowledge_mps
                    and overlay.same_json_value(knowledge_mps[PROMOTED_MARKETPLACE_NAME], current)
                ):
                    transfer_from_knowledge = True
                elif _is_tool_profile_owned_marketplace(existing, current) or not _is_healable_footprint_marketplace_entry(
                    current,
                    resolved_override,
                    had_prior_ledger=prior is not None,
                    suite_root=effective_suite_root,
                ):
                    # Never claim a tool-profile-owned or unowned operator-authored entry.
                    if prior is not None:
                        _commit_ledger_entry(ledger_file, entry_key, None, lock_timeout=lock_timeout)
                    return {
                        "action": "preserved_operator_edit",
                        "checkout": str(checkout),
                        "settings_local": str(settings_path),
                        "changed": False,
                        "trusted": False,
                    }

        ledger_record = {
            "checkout": str(checkout),
            "settings_local": str(settings_path),
            "marketplace": PROMOTED_MARKETPLACE_NAME,
            "value": desired,
            "footprint_root": str(resolved_override.footprint_root),
            "generation_dir": resolved_override.generation_dir,
            "source_commit": resolved_override.source_commit,
        }
        if (
            owned_by_ledger
            and not transfer_from_knowledge
            and overlay.same_json_value(current, desired)
            and _git_exclude_already_present(checkout)
            and not _gitignore_has_negation(checkout)
        ):
            # settings.local.json already matches desired and git exclude is present:
            # skip git probes and file writes; defer metadata-only ledger refresh to CAS batch.
            changed = False
            if prior != ledger_record:
                _commit_or_queue_ledger(
                    ledger_file, entry_key, ledger_record,
                    expected_prior=prior, lock_timeout=lock_timeout, pending=_pending_ledger_writes,
                )
        else:
            # Run Git probes/exclude updates and commit ledger under checkout-local lock
            # so settings.local.json and ledger ownership stay atomic against concurrent syncs.
            _ensure_git_ignored(checkout)
            result = dict(existing)
            if transfer_from_knowledge:
                marker_copy = dict(result[overlay._OVERLAY_KEY])
                marker_mps = dict(marker_copy["marketplaces"])
                marker_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
                marker_copy["marketplaces"] = marker_mps
                result[overlay._OVERLAY_KEY] = marker_copy
                overlay.preserve_guard(result)
            marketplaces[PROMOTED_MARKETPLACE_NAME] = desired
            result["extraKnownMarketplaces"] = marketplaces
            changed = overlay._write_overlay(settings_path, result)
            _commit_ledger_entry(ledger_file, entry_key, ledger_record, lock_timeout=lock_timeout)

    trusted = False
    if ensure_trust:
        trusted = permissions.ensure_trusted_folder(str(checkout))

    if not changed and prior is not None:
        action = "unchanged"
    elif prior is not None:
        action = "updated"
    else:
        action = "stamped"
    return {
        "action": action,
        "checkout": str(checkout),
        "settings_local": str(settings_path),
        "marketplace_dir": str(resolved_override.marketplace_dir),
        "changed": changed,
        "trusted": trusted,
    }


_DEFAULT_SYNC_CHECKOUT_OVERLAY = sync_checkout_overlay


def sync_checkout_overlay_best_effort(
    checkout_path: str | Path,
    *,
    override: PromotedMarketplaceOverride | None | object = _UNSET,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = False,
    lock_timeout: float = 2.0,
) -> dict[str, Any]:
    """Dynamically repair one checkout's ``settings.local.json`` overlay without blocking launch."""
    try:
        return sync_checkout_overlay(
            checkout_path,
            override=override,
            suite_root=suite_root,
            env=env,
            ensure_trust=ensure_trust,
            lock_timeout=lock_timeout,
        )
    except (
        PromotedFootprintOverlayError,
        PromotedOverrideError,
        overlay.KnowledgePluginError,
        permissions.FolderTrustError,
        TimeoutError,
        OSError,
    ) as exc:
        print(
            f"[promoted-overlay] skipped repair for {checkout_path}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return {
            "action": "error",
            "checkout": str(checkout_path),
            "changed": False,
            "trusted": False,
            "error": str(exc),
        }


def sync_record_and_pair_overlays(
    record: tracking.WorktreeRecord,
    *,
    config: cfg.Config | None = None,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = False,
    lock_timeout: float = 2.0,
) -> list[dict[str, Any]]:
    """Dynamically repair ``settings.local.json`` on an admitted worktree and its paired sibling."""
    del config  # Reserved for future project-scoped options.
    if not record.worktree_path or not Path(record.worktree_path).is_dir():
        return []
    effective_suite_root = default_suite_root() if suite_root is None else Path(suite_root)
    try:
        resolved_override = resolve_promoted_marketplace_override(root=effective_suite_root, env=env)
    except (PromotedOverrideError, OSError) as exc:
        print(
            f"[promoted-overlay] skipped repair for {record.worktree_path}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return [{
            "action": "error",
            "checkout": str(record.worktree_path),
            "changed": False,
            "trusted": False,
            "error": str(exc),
        }]
    results = [
        sync_checkout_overlay_best_effort(
            record.worktree_path,
            override=resolved_override,
            suite_root=effective_suite_root,
            env=env,
            ensure_trust=ensure_trust,
            lock_timeout=lock_timeout,
        )
    ]
    pair_path = _resolve_local_pair_worktree(record)
    if pair_path is not None:
        results.append(
            sync_checkout_overlay_best_effort(
                pair_path,
                override=resolved_override,
                suite_root=effective_suite_root,
                env=env,
                ensure_trust=ensure_trust,
                lock_timeout=lock_timeout,
            )
        )
    return results


def _list_live_git_worktrees(anchor: Path) -> list[Path]:
    return _list_live_git_worktrees_impl(anchor)


def _collect_managed_checkouts(
    *,
    anchors: bool,
    worktrees: bool,
    retiring: bool,
    suite_root: Path | None,
) -> tuple[list[Path], list[str]]:
    return _collect_managed_checkouts_impl(
        anchors=anchors,
        worktrees=worktrees,
        retiring=retiring,
        ledger_file=ledger_path(suite_root),
        load_ledger=_load_ledger_unlocked,
        normalize_key=_normalize_key,
        list_worktrees=_list_live_git_worktrees,
    )


def refresh_managed_overlays(
    *,
    checkouts: list[Path] | None = None,
    anchors: bool = True,
    worktrees: bool = True,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = True,
) -> dict[str, Any]:
    """Refresh (or retire) promoted-footprint overlays across managed anchors and worktrees."""
    effective_suite_root = default_suite_root() if suite_root is None else Path(suite_root)
    resolved_override = resolve_promoted_marketplace_override(root=effective_suite_root, env=env)
    # Fast-path exit: when neither override nor ledger exists, skip all project/worktree discovery.
    if resolved_override is None and checkouts is None:
        try:
            ledger_path(effective_suite_root).lstat()
        except FileNotFoundError:
            return {
                "override_active": False,
                "marketplace_dir": None,
                "processed": 0,
                "changed": 0,
                "pruned_stale_entries": 0,
                "results": [],
                "errors": [],
            }

    with _snapshot_reuse():
        stale_keys: list[str] = []
        if checkouts is not None:
            targets = [Path(path).resolve() for path in checkouts]
        else:
            targets, stale_keys = _collect_managed_checkouts(
                anchors=anchors,
                worktrees=worktrees,
                retiring=resolved_override is None,
                suite_root=suite_root,
            )

        ledger_file = ledger_path(effective_suite_root)
        ledger_snapshot: dict[str, dict[str, Any]] | None = None
        try:
            ledger_file.lstat()
        except FileNotFoundError:
            ledger_snapshot = {}
        else:
            try:
                with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                    ledger_snapshot = _load_ledger_unlocked(ledger_file)
            except (OSError, TimeoutError, PromotedFootprintOverlayError):
                ledger_snapshot = None

        batch_trust = (
            ensure_trust
            and resolved_override is not None
            and permissions.ensure_trusted_folder is permissions._DEFAULT_ENSURE_TRUSTED_FOLDER
        )
        pending_ledger_writes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = (
            {} if ledger_snapshot is not None else None
        )
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        trust_indices: list[tuple[int, str]] = []
        total_targets = len(targets)
        last_heartbeat = time.monotonic()

        def _maybe_heartbeat(done_count: int) -> None:
            nonlocal last_heartbeat
            now = time.monotonic()
            if now - last_heartbeat >= 15.0:
                output._human(f"Refreshing promoted overlays ({done_count}/{total_targets})...")
                last_heartbeat = now

        if len(targets) <= 1 or sync_checkout_overlay is not _DEFAULT_SYNC_CHECKOUT_OVERLAY:
            for index, target in enumerate(targets, start=1):
                _maybe_heartbeat(index)
                try:
                    item = sync_checkout_overlay(
                        target,
                        override=resolved_override,
                        suite_root=suite_root,
                        env=env,
                        ensure_trust=False if batch_trust else ensure_trust,
                        _ledger_snapshot=ledger_snapshot,
                        _pending_ledger_writes=pending_ledger_writes,
                    )
                    results.append(item)
                    if batch_trust and item.get("action") in {"stamped", "updated", "unchanged"}:
                        trust_indices.append((len(results) - 1, str(item["checkout"])))
                except (
                    PromotedFootprintOverlayError,
                    PromotedOverrideError,
                    overlay.KnowledgePluginError,
                    permissions.FolderTrustError,
                    OSError,
                ) as exc:
                    errors.append({"checkout": str(target), "error": str(exc)})
        else:
            def _sync_one(
                target: Path,
            ) -> tuple[
                dict[str, Any] | None,
                dict[str, str] | None,
                dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None,
            ]:
                local_pending: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = (
                    {} if ledger_snapshot is not None else None
                )
                try:
                    item = sync_checkout_overlay(
                        target,
                        override=resolved_override,
                        suite_root=suite_root,
                        env=env,
                        ensure_trust=False if batch_trust else ensure_trust,
                        _ledger_snapshot=ledger_snapshot,
                        _pending_ledger_writes=local_pending,
                    )
                    return item, None, local_pending
                except (
                    PromotedFootprintOverlayError,
                    PromotedOverrideError,
                    overlay.KnowledgePluginError,
                    permissions.FolderTrustError,
                    OSError,
                ) as exc:
                    return None, {"checkout": str(target), "error": str(exc)}, local_pending

            ordered: list[
                tuple[
                    dict[str, Any] | None,
                    dict[str, str] | None,
                    dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None,
                ]
            ] = [(None, None, None)] * total_targets
            workers = min(8, total_targets)
            completed = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                in_flight: dict[
                    Future[
                        tuple[
                            dict[str, Any] | None,
                            dict[str, str] | None,
                            dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] | None,
                        ]
                    ],
                    int,
                ] = {}
                next_idx = 0
                while next_idx < total_targets or in_flight:
                    while next_idx < total_targets and len(in_flight) < workers * 2:
                        ctx = contextvars.copy_context()
                        fut = pool.submit(ctx.run, _sync_one, targets[next_idx])
                        in_flight[fut] = next_idx
                        next_idx += 1
                    remaining = max(0.05, 15.0 - (time.monotonic() - last_heartbeat))
                    done, _ = wait(in_flight, timeout=remaining, return_when=FIRST_COMPLETED)
                    for fut in done:
                        idx = in_flight.pop(fut)
                        ordered[idx] = fut.result()
                        completed += 1
                    _maybe_heartbeat(completed)
            for sync_item, sync_err, local_pending in ordered:
                if pending_ledger_writes is not None and local_pending:
                    pending_ledger_writes.update(local_pending)
                if sync_item is not None:
                    results.append(sync_item)
                    if batch_trust and sync_item.get("action") in {"stamped", "updated", "unchanged"}:
                        trust_indices.append((len(results) - 1, str(sync_item["checkout"])))
                if sync_err is not None:
                    errors.append(sync_err)

    if batch_trust and trust_indices:
        try:
            newly_trusted = permissions.ensure_trusted_folders([path for _, path in trust_indices])
            for idx, path in trust_indices:
                results[idx]["trusted"] = path in newly_trusted
        except permissions.FolderTrustError:
            failed_indices: set[int] = set()
            for idx, path in trust_indices:
                try:
                    results[idx]["trusted"] = permissions.ensure_trusted_folder(path)
                except permissions.FolderTrustError as exc:
                    failed_indices.add(idx)
                    errors.append({"checkout": path, "error": str(exc)})
            if failed_indices:
                results = [item for idx, item in enumerate(results) if idx not in failed_indices]

    pruned = 0
    if pending_ledger_writes or stale_keys:
        has_writes = bool(
            pending_ledger_writes and any(rec is not None for _exp, rec in pending_ledger_writes.values())
        )
        if has_writes or ledger_file.is_file():
            try:
                if has_writes:
                    ledger_file.parent.mkdir(parents=True, exist_ok=True)
                with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                    entries = _load_ledger_unlocked(ledger_file)
                    if pending_ledger_writes:
                        for key, (expected_prior, record) in pending_ledger_writes.items():
                            # CAS guard: never overwrite newer state committed by a concurrent sync.
                            if entries.get(key) != expected_prior:
                                continue
                            if record is None:
                                entries.pop(key, None)
                            else:
                                entries[key] = record
                    for key in stale_keys:
                        if key in entries:
                            entries.pop(key, None)
                            pruned += 1
                    _write_ledger_unlocked(ledger_file, entries)
            except (OSError, TimeoutError, PromotedFootprintOverlayError) as exc:
                errors.append({"checkout": str(ledger_file), "error": str(exc)})

    return {
        "override_active": resolved_override is not None,
        "marketplace_dir": str(resolved_override.marketplace_dir) if resolved_override else None,
        "processed": len(results),
        "changed": sum(1 for item in results if item.get("changed")),
        "pruned_stale_entries": pruned,
        "results": results,
        "errors": errors,
    }


def materialize_acquisition_context(
    context: Path | None,
    *,
    override: PromotedMarketplaceOverride | None = None,
    fallback: Path | None = None,
    isolated_dir: Path | None = None,
) -> Path | None:
    """Ensure ``copilot`` payload acquisition sees a local promoted directory, never silent remote fallback."""
    active = override if override is not None else resolve_promoted_marketplace_override()
    if active is None:
        return context
    target = context if (context is not None and context.is_dir()) else (
        fallback if (fallback is not None and fallback.is_dir()) else None
    )
    if target is not None:
        try:
            res = sync_checkout_overlay(target, override=active, ensure_trust=False)
            action = res.get("action")
            if action in {"stamped", "updated", "unchanged"}:
                return target
            if action == "preserved_operator_edit":
                from plugin_resolve import local_marketplace_path, read_repo_settings

                if local_marketplace_path(
                    PROMOTED_MARKETPLACE_NAME, read_repo_settings(target), repo_dir=target,
                ) is not None:
                    return target
        except (PromotedFootprintOverlayError, PromotedOverrideError, overlay.KnowledgePluginError, OSError):
            pass
    if isolated_dir is not None:
        settings_file = isolated_dir / _SETTINGS_REL
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(
            json.dumps(
                {"extraKnownMarketplaces": {PROMOTED_MARKETPLACE_NAME: active.marketplace_definition()}},
                indent=2,
                sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        return isolated_dir
    return target


@contextmanager
def promoted_acquisition_contexts(
    contexts: Iterable[Path | None],
    *,
    fallback_resolver: Callable[[], Path | None],
) -> Iterator[dict[Path | None, Path | None]]:
    """Hold the shared promoted-footprint read lease and materialize acquisition contexts."""
    from contextlib import ExitStack, suppress
    from ._promoted_payload import (
        acquire_promoted_override, lease_acquisition_targets,
        materialize_leased_context, record_acquisition_overrides,
    )

    with ExitStack() as stack:
        suppressed, override = stack.enter_context(acquire_promoted_override())
        if suppressed:
            yield {}
            return
        unique_contexts = list(dict.fromkeys(contexts))
        try:
            fallback = fallback_resolver()
        except Exception:
            fallback = None
        if override is None:
            retire_targets = [c for c in unique_contexts if c is not None and c.is_dir()]
            if any(c is None for c in unique_contexts):
                if fallback is not None and fallback.is_dir():
                    retire_targets.append(fallback)
                with suppress(OSError):
                    if (cwd_path := Path.cwd().resolve()).is_dir():
                        retire_targets.append(cwd_path)
            for target_ctx in dict.fromkeys(retire_targets):
                sync_checkout_overlay(target_ctx, override=None, ensure_trust=False)
            yield {}
            return
        target_overrides = lease_acquisition_targets(
            stack, unique_contexts, machine_override=override, fallback=fallback,
        )
        iso_by_root: dict[str, Path] = {}
        mapping: dict[Path | None, Path | None] = {
            raw_ctx: materialize_leased_context(
                raw_ctx, machine_override=override, fallback=fallback,
                target_overrides=target_overrides, iso_by_root=iso_by_root,
                stack=stack, materialize_fn=materialize_acquisition_context,
            ) for raw_ctx in unique_contexts
        }
        record_acquisition_overrides(
            mapping, fallback=fallback, target_overrides=target_overrides,
        )
        yield mapping


def add_parsers(sub: Any) -> None:
    """Register the ``refresh-promoted-overlays`` subcommand on ``sub``."""
    sp = sub.add_parser(
        "refresh-promoted-overlays",
        help="Stamp, refresh, or retire pure-schema promoted-footprint settings.local.json overlays",
        allow_abbrev=False,
    )
    sp.add_argument(
        "--checkout", action="append", default=[], metavar="PATH",
        help="Target checkout path (repeatable; defaults to all registered anchors and active worktrees)",
    )
    sp.add_argument("--no-anchors", action="store_true", help="Skip registered repository anchors")
    sp.add_argument("--no-worktrees", action="store_true", help="Skip active worktrees")
    sp.add_argument("--no-trust", action="store_true", help="Do not update Copilot trustedFolders")
    sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")


add_parser = add_parsers


def cmd_refresh_promoted_overlays(args: argparse.Namespace) -> int:
    """CLI handler for ``agent-worktrees refresh-promoted-overlays``."""
    raw_checkouts = getattr(args, "checkout", None) or []
    checkouts = [Path(item) for item in raw_checkouts] if raw_checkouts else None
    try:
        report = refresh_managed_overlays(
            checkouts=checkouts,
            anchors=not getattr(args, "no_anchors", False),
            worktrees=not getattr(args, "no_worktrees", False),
            ensure_trust=not getattr(args, "no_trust", False),
        )
    except (PromotedOverrideError, PromotedFootprintOverlayError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        else:
            from . import output

            output.err(f"Promoted-footprint overlay refresh failed: {exc}")
        return 1

    if getattr(args, "json", False):
        print(json.dumps({"ok": not report["errors"], **report}, sort_keys=True))
    else:
        from . import output

        mode = f"active ({report['marketplace_dir']})" if report["override_active"] else "retired/inactive"
        output.ok(
            f"Promoted-footprint overlays {mode}: {report['processed']} checked, "
            f"{report['changed']} updated, {len(report['errors'])} error(s)"
        )
        for item in report["errors"]:
            output.warn(f"  {item['checkout']}: {item['error']}")
    return 1 if report["errors"] else 0
