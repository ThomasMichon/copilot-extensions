"""Checkout discovery and healing rules for promoted-footprint overlays."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from plugin_resolve import PromotedMarketplaceOverride
from plugin_resolve.promoted_override import MAIN_MARKETPLACE_DIR_NAME

from . import config as cfg
from . import git_ops, installer, repos, tracking

_TERMINAL_STATUSES = frozenset({"finalizing", "complete", "completed", "finalized", "archived"})
_MANAGED_REPO_CLASSES = frozenset({"worktree", "knowledge"})
_DEFAULT_UPSTREAM_GITHUB_REPO = "thomasmichon/copilot-extensions"


def is_healable_footprint_marketplace_entry(
    current: Any,
    override: PromotedMarketplaceOverride,
    *,
    had_prior_ledger: bool = False,
    suite_root: Path | None = None,
) -> bool:
    """True when ``current`` is a default/footprint entry safe to reconcile to ``override``.

    Heals:
    1. Stale or constant-target local-promotion paths under ``override.footprint_root``.
    2. The Manager-owned ``<suite_root>/main-marketplace`` directory when switching
       between direct ``main`` sourcing and an explicit local-promotion override/lease.
    3. The default upstream GitHub ``ThomasMichon/copilot-extensions`` declaration
       left behind in an existing worktree's ``settings.local.json``.

    Preserves custom operator directory forks and unowned generation-pinned entries.
    """
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict):
        return False
    kind = source.get("source")
    if kind == "github":
        repo = source.get("repo")
        return (
            set(source) == {"source", "repo"}
            and isinstance(repo, str)
            and repo.strip().casefold() == _DEFAULT_UPSTREAM_GITHUB_REPO
        )
    if kind != "directory":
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
    if suite_root is not None:
        try:
            main_mp = (suite_root / MAIN_MARKETPLACE_DIR_NAME).resolve(strict=False)
        except OSError:
            main_mp = None
        if main_mp is not None and current_path == main_mp:
            return True
    if not current_path.is_relative_to(footprint_root):
        return False
    if had_prior_ledger or not current_path.is_dir():
        return True
    return not desired_market.is_relative_to(footprint_root / "generations")


def list_live_git_worktrees(anchor: Path) -> list[Path]:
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


def is_local_admitted_record(record: tracking.WorktreeRecord, config: cfg.Config) -> bool:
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


def resolve_local_pair_worktree(record: tracking.WorktreeRecord) -> Path | None:
    """Resolve ``record``'s paired companion worktree path if it is locally admitted."""
    if record.pair_kind != "worktree" or not record.pair_ref:
        return None
    claim = tracking.parse_claim_ref(record.pair_ref)
    if claim is None or not claim.project:
        return None
    pair_repo, pair_wt_id = claim.project, claim.worktree_id
    try:
        pair_record_path = cfg.tracking_dir(pair_repo) / f"{pair_wt_id}.yaml"
        if not pair_record_path.is_file():
            return None
        pair_record = tracking.load_record(pair_record_path)
        pair_config = cfg.load_config(
            cfg.project_dir(pair_repo) / "config.yaml", project=pair_repo,
        )
        if not is_local_admitted_record(pair_record, pair_config):
            return None
        pair_path = Path(pair_record.worktree_path).expanduser().resolve()
        return pair_path if pair_path.is_dir() else None
    except Exception:
        return None


def collect_managed_checkouts(
    *,
    anchors: bool,
    worktrees: bool,
    retiring: bool,
    ledger_file: Path,
    load_ledger: Callable[[Path], dict[str, dict[str, Any]]],
    normalize_key: Callable[[Path], str],
    list_worktrees: Callable[[Path], list[Path]] = list_live_git_worktrees,
) -> tuple[list[Path], list[str]]:
    """Collect deduplicated admitted anchor/worktree paths plus stale ledger keys to prune.

    Discovers:
    - Registered projects in ``projects.yaml`` and their paired companion knowledge anchors.
    - Worktree-capable (``class: worktree`` and ``class: knowledge``) repositories in
      ``repos.yaml`` — strictly excluding ``reference`` and ``singleton`` checkouts.
    - Every live non-bare checkout reported by ``git worktree list`` on those anchors.
    - Locally admitted active tracking records and their paired companion worktrees.
    - Ledger-derived checkouts only during full retirement (``retiring=True`` with both
      ``anchors`` and ``worktrees`` enabled).
    """
    candidates: dict[str, Path] = {}

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        candidates.setdefault(normalize_key(resolved), resolved)

    try:
        projects = installer.read_projects_registry(strict=False).get("projects", {})
        project_entries = projects if isinstance(projects, dict) else {}
    except Exception:
        project_entries = {}

    project_anchors: dict[str, Path] = {}
    tracked_repo_names: list[str] = []
    seen_repo_names: set[str] = set()

    def _record_repo_name(name: str) -> None:
        if name and name not in seen_repo_names:
            seen_repo_names.add(name)
            tracked_repo_names.append(name)

    def _record_anchor(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        project_anchors.setdefault(normalize_key(resolved), resolved)

    for project_name, meta in project_entries.items():
        _record_repo_name(project_name)
        anchor = meta.get("anchor") if isinstance(meta, dict) else None
        if isinstance(anchor, str) and anchor:
            _record_anchor(anchor)
        else:
            try:
                _entry, root = repos.resolve_registered_repo(project_name)
                _record_anchor(root)
            except Exception:
                pass
        try:
            project_config = cfg.load_config(
                cfg.project_dir(project_name) / "config.yaml", project=project_name,
            )
            knowledge_name = getattr(project_config, "knowledge_repo", None)
            if isinstance(knowledge_name, str) and knowledge_name:
                _record_repo_name(knowledge_name)
                _k_entry, k_root = repos.resolve_registered_repo(knowledge_name)
                _record_anchor(k_root)
        except Exception:
            pass

    try:
        registered_repos = repos.list_repos(strict=False)
    except Exception:
        registered_repos = []
    for entry in registered_repos:
        if entry.repo_class not in _MANAGED_REPO_CLASSES:
            continue
        _record_repo_name(entry.name)
        local_root = entry.local_path()
        if local_root:
            _record_anchor(local_root)

    if anchors:
        for anchor_path in project_anchors.values():
            _add(anchor_path)

    if worktrees:
        for anchor_key, anchor_path in project_anchors.items():
            if not anchor_path.is_dir():
                continue
            for wt_path in list_worktrees(anchor_path):
                if not anchors and normalize_key(wt_path) == anchor_key:
                    continue
                _add(wt_path)

        for repo_name in tracked_repo_names:
            try:
                project_config = cfg.load_config(
                    cfg.project_dir(repo_name) / "config.yaml", project=repo_name,
                )
                records = tracking.list_records(cfg.tracking_dir(repo_name), copy_records=False)
            except Exception:
                continue
            for record in records:
                if not is_local_admitted_record(record, project_config):
                    continue
                _add(record.worktree_path)
                pair_path = resolve_local_pair_worktree(record)
                if pair_path is not None:
                    _add(pair_path)

    stale_keys: list[str] = []
    if ledger_file.is_file():
        try:
            with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                entries = load_ledger(ledger_file)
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
