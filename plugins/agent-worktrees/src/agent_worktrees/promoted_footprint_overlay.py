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
from . import git_ops, installer, permissions, repos, tracking
from . import knowledge_overlay as overlay
from . import knowledge_plugins as kp

LEDGER_FILE_NAME = "promoted-footprint-overlays.json"
LEDGER_SCHEMA = "copilot-extensions.promoted-footprint-overlays"
LEDGER_VERSION = 1
_SETTINGS_REL = Path(".github") / "copilot" / "settings.local.json"
_GIT_EXCLUDE_RULE = "/.github/copilot/settings.local.json"
_TERMINAL_STATUSES = frozenset({"finalizing", "complete", "completed", "finalized", "archived"})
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


def _is_healable_footprint_marketplace_entry(
    current: Any, override: PromotedMarketplaceOverride, *, had_prior_ledger: bool = False,
) -> bool:
    """True when ``current`` is a local-promotion path under ``override.footprint_root`` to reconcile."""
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict) or source.get("source") != "directory":
        return False
    raw_path = source.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    try:
        current_path = Path(raw_path.strip()).expanduser().resolve(strict=False)
        footprint_root = override.footprint_root.resolve(strict=False)
        desired_market = override.marketplace_dir.resolve(strict=False)
    except OSError:
        return False
    if not current_path.is_relative_to(footprint_root):
        return False
    if had_prior_ledger or not current_path.is_dir():
        return True
    return not desired_market.is_relative_to(footprint_root / "generations")


def _list_live_git_worktrees(anchor: Path) -> list[Path]:
    """Return every live, non-bare, non-prunable checkout reported by ``git worktree list``."""
    is_git_root = os.path.lexists(anchor / ".git") or (
        (anchor / "HEAD").is_file() and (anchor / "objects").is_dir()
    )
    if not is_git_root:
        return []
    try:
        result = git_ops.git(
            "worktree", "list", "--porcelain", "-z",
            cwd=anchor, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True, check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    tokens = os.fsdecode(result.stdout).split("\0")
    discovered: list[Path] = []
    wt_path: str | None = None
    is_bare = False
    is_prunable = False

    def _flush() -> None:
        nonlocal wt_path, is_bare, is_prunable
        if wt_path and not is_bare and not is_prunable:
            candidate = Path(wt_path)
            if candidate.is_dir():
                discovered.append(candidate)
        wt_path = None
        is_bare = False
        is_prunable = False

    for token in tokens:
        if token == "":
            _flush()
        elif token.startswith("worktree "):
            wt_path = token[len("worktree "):]
        elif token == "bare":
            is_bare = True
        elif token == "prunable" or token.startswith("prunable "):
            is_prunable = True
    _flush()
    return discovered


def _read_ledger_entry(ledger_file: Path, entry_key: str) -> dict[str, Any] | None:
    try:
        ledger_file.lstat()
    except FileNotFoundError:
        return None
    with tracking._RecordLock(ledger_file, timeout=30.0, require_sidecar=True):
        entries = _load_ledger_unlocked(ledger_file)
        record = entries.get(entry_key)
        return dict(record) if isinstance(record, dict) else None


def _commit_ledger_entry(
    ledger_file: Path, entry_key: str, record: dict[str, Any] | None,
) -> None:
    if record is None:
        try:
            ledger_file.lstat()
        except FileNotFoundError:
            return
    else:
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
    with tracking._RecordLock(ledger_file, timeout=30.0, require_sidecar=True):
        entries = _load_ledger_unlocked(ledger_file)
        if record is None:
            entries.pop(entry_key, None)
        else:
            entries[entry_key] = record
        _write_ledger_unlocked(ledger_file, entries)


def sync_checkout_overlay(
    checkout_path: str | Path,
    *,
    override: PromotedMarketplaceOverride | None | object = _UNSET,
    suite_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    ensure_trust: bool = True,
) -> dict[str, Any]:
    """Apply, update, or retire the promoted-footprint marketplace overlay for one checkout."""
    checkout = Path(checkout_path).resolve()
    if not checkout.is_dir():
        raise PromotedFootprintOverlayError(f"Checkout directory does not exist: {checkout}")
    resolved_override: PromotedMarketplaceOverride | None
    if override is _UNSET:
        resolved_override = resolve_promoted_marketplace_override(root=suite_root, env=env)
    else:
        resolved_override = override  # type: ignore[assignment]

    settings_path = checkout / _SETTINGS_REL
    ledger_file = ledger_path(suite_root)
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

    with kp._overlay_transaction(settings_path):
        _check_ordinary_checkout_settings(checkout, settings_path)
        prior = _read_ledger_entry(ledger_file, entry_key)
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
                _commit_ledger_entry(ledger_file, entry_key, None)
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
                _commit_ledger_entry(ledger_file, entry_key, None)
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
            _commit_ledger_entry(ledger_file, entry_key, None)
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
                elif not _is_healable_footprint_marketplace_entry(
                    current, resolved_override, had_prior_ledger=prior is not None,
                ):
                    # Never claim an unowned operator-authored entry (even if its value
                    # happens to match desired) -- equality does not establish ownership.
                    if prior is not None:
                        _commit_ledger_entry(ledger_file, entry_key, None)
                    return {
                        "action": "preserved_operator_edit",
                        "checkout": str(checkout),
                        "settings_local": str(settings_path),
                        "changed": False,
                        "trusted": False,
                    }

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
        _commit_ledger_entry(
            ledger_file,
            entry_key,
            {
                "checkout": str(checkout),
                "settings_local": str(settings_path),
                "marketplace": PROMOTED_MARKETPLACE_NAME,
                "value": desired,
                "footprint_root": str(resolved_override.footprint_root),
                "generation_dir": resolved_override.generation_dir,
                "source_commit": resolved_override.source_commit,
            },
        )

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


def _is_local_admitted_record(record: tracking.WorktreeRecord, config: cfg.Config) -> bool:
    """Validate native execution-space ownership before acting on a tracking record."""
    if record.status in _TERMINAL_STATUSES:
        return False
    if not record.worktree_path:
        return False
    from . import execution_spaces, retained_checkout

    try:
        execution_spaces.require_record_mutation(record, config)
    except execution_spaces.ExecutionSpaceError:
        return False
    if retained_checkout.is_local(record, config):
        return True
    actual = cfg.detect_platform()
    if record.platform != actual or config.platform != actual:
        return False
    try:
        local = execution_spaces.require_owner_identity(record.execution_machine, config)
    except execution_spaces.ExecutionSpaceError:
        if record.machine_identity is not None and record._reporting_context is None:
            return False
        local = False
    if local:
        return True
    from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

    ref = tracking.parse_claim_ref(
        tracking.format_claim_ref(record.execution_machine, record.repo, record.worktree_id),
    )
    return ref is not None and resolve_legacy_wsl_owner_ref(ref, config) is not None


def _collect_managed_checkouts(
    *,
    anchors: bool,
    worktrees: bool,
    retiring: bool,
    suite_root: Path | None,
) -> tuple[list[Path], list[str]]:
    """Collect deduplicated admitted anchor/worktree paths plus stale ledger keys to prune.

    Anchors come exclusively from registered projects (never inventory-only
    ``repos.list_repos()`` reference checkouts). Worktree records are filtered by
    native execution-space locality (mirroring ``worktree_trust.ensure_record_trusted``).
    Ledger-derived checkouts are included only for full retirement (``retiring=True``
    with both ``anchors`` and ``worktrees`` enabled), never bypassing explicit filters
    or re-admitting terminal worktrees.
    """
    candidates: dict[str, Path] = {}

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        candidates.setdefault(_normalize_key(resolved), resolved)

    try:
        projects = installer.read_projects_registry(strict=False).get("projects", {})
        project_entries = projects if isinstance(projects, dict) else {}
    except Exception:
        project_entries = {}

    project_anchors: dict[str, Path] = {}

    def _record_anchor(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        project_anchors.setdefault(_normalize_key(resolved), resolved)

    for project_name, meta in project_entries.items():
        anchor = meta.get("anchor") if isinstance(meta, dict) else None
        if isinstance(anchor, str) and anchor:
            _record_anchor(anchor)
        else:
            try:
                _entry, root = repos.resolve_registered_repo(project_name)
                _record_anchor(root)
            except Exception:
                pass
        # Also include any paired companion knowledge repo anchor configured for this project.
        try:
            project_config = cfg.load_config(
                cfg.project_dir(project_name) / "config.yaml", project=project_name,
            )
            knowledge_name = getattr(project_config, "knowledge_repo", None)
            if isinstance(knowledge_name, str) and knowledge_name:
                _k_entry, k_root = repos.resolve_registered_repo(knowledge_name)
                _record_anchor(k_root)
        except Exception:
            pass

    if anchors:
        for anchor_path in project_anchors.values():
            _add(anchor_path)

    if worktrees:
        # Discover every live checkout reported by `git worktree list` (including unindexed,
        # detached, or manually created worktrees) for each registered project/companion anchor.
        for anchor_key, anchor_path in project_anchors.items():
            if not anchor_path.is_dir():
                continue
            for wt_path in _list_live_git_worktrees(anchor_path):
                if not anchors and _normalize_key(wt_path) == anchor_key:
                    continue
                _add(wt_path)

        for project_name in project_entries:
            try:
                project_config = cfg.load_config(
                    cfg.project_dir(project_name) / "config.yaml", project=project_name,
                )
                records = tracking.list_records(cfg.tracking_dir(project_name), copy_records=False)
            except Exception:
                continue
            for record in records:
                if not _is_local_admitted_record(record, project_config):
                    continue
                _add(record.worktree_path)
                # Follow paired companion worktree refs (e.g. knowledge repos not in projects.yaml).
                if record.pair_kind == "worktree" and record.pair_ref:
                    claim = tracking.parse_claim_ref(record.pair_ref)
                    if claim is None or not claim.project:
                        continue
                    pair_repo, pair_wt_id = claim.project, claim.worktree_id
                    try:
                        pair_record_path = cfg.tracking_dir(pair_repo) / f"{pair_wt_id}.yaml"
                        if not pair_record_path.is_file():
                            continue
                        pair_record = tracking.load_record(pair_record_path)
                        pair_config = cfg.load_config(
                            cfg.project_dir(pair_repo) / "config.yaml", project=pair_repo,
                        )
                        if _is_local_admitted_record(pair_record, pair_config):
                            _add(pair_record.worktree_path)
                    except Exception:
                        continue

    stale_keys: list[str] = []
    ledger_file = ledger_path(suite_root)
    if ledger_file.is_file():
        try:
            with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                entries = _load_ledger_unlocked(ledger_file)
            for key, entry_record in entries.items():
                raw_checkout = entry_record.get("checkout") if isinstance(entry_record, dict) else None
                if isinstance(raw_checkout, str) and raw_checkout:
                    path = Path(raw_checkout)
                    if not path.is_dir():
                        stale_keys.append(key)
                    elif retiring and anchors and worktrees:
                        _add(path)
        except Exception:
            pass

    existing = [path for path in candidates.values() if path.is_dir()]
    return existing, stale_keys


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
    resolved_override = resolve_promoted_marketplace_override(root=suite_root, env=env)
    # Fast-path exit: when neither override nor ledger exists, skip all project/worktree discovery.
    if resolved_override is None and checkouts is None:
        try:
            ledger_path(suite_root).lstat()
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
    from contextlib import ExitStack
    from plugin_resolve.promoted_override import resolve_leased_promoted_marketplace_override
    from ._promoted_payload import active_scoped_machine_override

    with ExitStack() as stack:
        # Share the enclosing scope's already-leased selection when inside an update/reconcile
        # scope so acquisition and runtime planning cannot diverge if the override changes mid-run;
        # otherwise lock, recheck selection, and validate fail-closed here.
        in_scope, scoped_override = active_scoped_machine_override()
        if in_scope:
            override = scoped_override
        else:
            override = stack.enter_context(resolve_leased_promoted_marketplace_override())
        if override is None:
            # When a temporary lease expired or was released and no standing override exists,
            # retire ledger-owned checkout overlays (including the fallback checkout for user-
            # global None contexts) before payload acquisition, preserving operator edits.
            retire_targets: list[Path] = []
            has_none_ctx = False
            for raw_ctx in dict.fromkeys(contexts):
                if raw_ctx is None:
                    has_none_ctx = True
                elif raw_ctx.is_dir():
                    retire_targets.append(raw_ctx)
            if has_none_ctx:
                try:
                    fb = fallback_resolver()
                except Exception:
                    fb = None
                if fb is not None and fb.is_dir():
                    retire_targets.append(fb)
                try:
                    cwd_path = Path.cwd().resolve()
                except OSError:
                    cwd_path = None
                if cwd_path is not None and cwd_path.is_dir():
                    retire_targets.append(cwd_path)
            for target_ctx in dict.fromkeys(retire_targets):
                sync_checkout_overlay(target_ctx, override=None, ensure_trust=False)
            yield {}
            return
        try:
            fallback = fallback_resolver()
        except Exception:
            fallback = None
        iso_path = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ce-promoted-acq-")))
        mapping: dict[Path | None, Path | None] = {}
        for raw_ctx in dict.fromkeys(contexts):
            mapping[raw_ctx] = materialize_acquisition_context(
                raw_ctx, override=override, fallback=fallback, isolated_dir=iso_path,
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
