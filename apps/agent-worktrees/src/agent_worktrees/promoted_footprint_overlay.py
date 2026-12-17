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
import json
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from plugin_resolve import (
    PROMOTED_MARKETPLACE_NAME,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    resolve_promoted_marketplace_override,
)

from . import config as cfg
from . import git_ops, permissions, tracking
from . import knowledge_overlay as overlay
from . import knowledge_plugins as kp
from ._promoted_overlay_discovery import (
    collect_managed_checkouts as _collect_managed_checkouts_impl,
    is_healable_footprint_marketplace_entry as _is_healable_footprint_marketplace_entry,
    list_live_git_worktrees as _list_live_git_worktrees_impl,
    resolve_local_pair_worktree as _resolve_local_pair_worktree,
)

LEDGER_FILE_NAME = "promoted-footprint-overlays.json"
LEDGER_SCHEMA = "copilot-extensions.promoted-footprint-overlays"
LEDGER_VERSION = 1
_SETTINGS_REL = Path(".github") / "copilot" / "settings.local.json"
_GIT_EXCLUDE_RULE = "/.github/copilot/settings.local.json"
_UNSET = object()


class PromotedFootprintOverlayError(RuntimeError):
    """Raised when a promoted-footprint settings overlay cannot be safely managed."""


def default_suite_root() -> Path:
    """Return the default suite state root (strictly outside ``~/.copilot``)."""
    return Path.home() / ".copilot-extensions"


def ledger_path(suite_root: Path | None = None) -> Path:
    """Return the external ownership ledger path under ``~/.copilot-extensions/agent-worktrees``."""
    base = default_suite_root() if suite_root is None else Path(suite_root)
    return base / "agent-worktrees" / LEDGER_FILE_NAME


def _normalize_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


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


def _check_ordinary_file(path: Path) -> None:
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(
                f"Refusing linked overlay ledger path: {candidate}"
            )


def _load_ledger_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    _check_ordinary_file(path)
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=overlay.unique_json_object,
        )
    except (OSError, ValueError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot read promoted-footprint overlay ledger {path}: {exc}"
        ) from exc
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != LEDGER_SCHEMA
        or parsed.get("version") != LEDGER_VERSION
        or not isinstance(parsed.get("entries"), dict)
    ):
        raise PromotedFootprintOverlayError(
            f"Unsupported promoted-footprint overlay ledger format: {path}"
        )
    entries: dict[str, dict[str, Any]] = {}
    for key, value in parsed["entries"].items():
        if isinstance(key, str) and isinstance(value, dict):
            entries[key] = dict(value)
    return entries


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


def is_ledger_owned_marketplace(
    settings_local_path: Path,
    marketplace: str,
    current_value: Any,
    *,
    suite_root: Path | None = None,
) -> bool:
    """True when ``settings_local_path``'s ``marketplace`` entry matches our ledger record."""
    if marketplace != PROMOTED_MARKETPLACE_NAME or current_value is None:
        return False
    path = ledger_path(suite_root)
    try:
        if not path.is_file():
            return False
        with tracking._RecordLock(path, timeout=10.0, require_sidecar=True):
            entries = _load_ledger_unlocked(path)
    except (OSError, TimeoutError, PromotedFootprintOverlayError):
        return False
    record = entries.get(_normalize_key(settings_local_path))
    if not isinstance(record, dict) or record.get("marketplace") != marketplace:
        return False
    return overlay.same_json_value(current_value, record.get("value"))


def _assert_untracked(checkout: Path) -> bool:
    """Fail closed unless ``.github/copilot/settings.local.json`` is untracked in Git.

    Returns ``True`` when ``checkout`` is a Git checkout (and the path is confirmed
    untracked), or ``False`` when ``checkout`` is not a Git checkout.
    """
    if not os.path.lexists(checkout / ".git"):
        return False
    rel_posix = _SETTINGS_REL.as_posix()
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


def _ensure_git_ignored(checkout: Path) -> None:
    """Ensure ``.github/copilot/settings.local.json`` is untracked and git-ignored."""
    if not _assert_untracked(checkout):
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
    common_dir = Path(os.fsdecode(common_res.stdout).strip())
    info_dir = common_dir / "info"
    exclude_path = info_dir / "exclude"
    for candidate in (common_dir, info_dir, exclude_path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(
                f"Refusing linked Git exclude path: {candidate}"
            )
    info_dir.mkdir(parents=True, exist_ok=True)
    existing_text = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    lines = [line.strip() for line in existing_text.splitlines()]
    if _GIT_EXCLUDE_RULE not in lines:
        prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
        with exclude_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{prefix}{_GIT_EXCLUDE_RULE}\n")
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


def _git_exclude_already_present(checkout: Path) -> bool:
    """Fast pure-Python check whether ``/.github/copilot/settings.local.json`` is in git common exclude."""
    marker = checkout / ".git"
    if not os.path.lexists(marker):
        return True
    try:
        if marker.is_dir():
            common_dir = marker
        elif marker.is_file():
            text = marker.read_text(encoding="utf-8")
            if not text.startswith("gitdir:"):
                return False
            target = Path(text[len("gitdir:"):].strip())
            git_dir = target if target.is_absolute() else (checkout / target)
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                rel_common = commondir_file.read_text(encoding="utf-8").strip()
                common_dir = Path(rel_common) if Path(rel_common).is_absolute() else (git_dir / rel_common)
            else:
                common_dir = git_dir
        else:
            return False
        exclude_path = common_dir.resolve() / "info" / "exclude"
        if not exclude_path.is_file() or exclude_path.is_symlink():
            return False
        return _GIT_EXCLUDE_RULE in [line.strip() for line in exclude_path.read_text(encoding="utf-8").splitlines()]
    except (OSError, UnicodeError):
        return False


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
        prior = _read_ledger_entry(ledger_file, entry_key, lock_timeout=lock_timeout)
        prior_value = prior.get("value") if isinstance(prior, dict) else None

        if resolved_override is None:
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
            and prior == ledger_record
            and _git_exclude_already_present(checkout)
        ):
            changed = False
        else:
            # Run Git probes/exclude updates under checkout-local lock only (never holding ledger lock).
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

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for target in targets:
        try:
            results.append(
                sync_checkout_overlay(
                    target,
                    override=resolved_override,
                    suite_root=suite_root,
                    env=env,
                    ensure_trust=ensure_trust,
                )
            )
        except (
            PromotedFootprintOverlayError,
            PromotedOverrideError,
            overlay.KnowledgePluginError,
            permissions.FolderTrustError,
            OSError,
        ) as exc:
            errors.append({"checkout": str(target), "error": str(exc)})

    pruned = 0
    if stale_keys:
        ledger_file = ledger_path(suite_root)
        if ledger_file.is_file():
            try:
                with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                    entries = _load_ledger_unlocked(ledger_file)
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
