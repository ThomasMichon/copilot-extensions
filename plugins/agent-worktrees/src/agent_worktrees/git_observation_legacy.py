"""Unchanged ordinary POSIX classification while its deadline work stays open."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any


def classify(
    go: Any, worktree_path: str, branch: str, *, fetch: bool, remote: str, default_branch: str,
    active_paths: set[str] | None, fetch_backoff_ok: bool = False,
) -> Any:
    path = Path(worktree_path)
    if not path.exists() or not (path / ".git").exists():
        from .checkout_hydration_catalog import is_dehydrated_checkout
        held = is_dehydrated_checkout(path)
        return go.WorktreeStateInfo(state=go.WorktreeState.DEHYDRATED if held else go.WorktreeState.GONE)
    actual = go._get_current_branch_safe(path)
    drift = bool(actual and actual != branch)
    norm = worktree_path.rstrip("/\\")
    if active_paths is not None and norm in active_paths:
        return go.WorktreeStateInfo(
            state=go.WorktreeState.ACTIVE, current_branch=actual, branch_drift=drift,
        )
    try:
        return go._classify_git_state(
            path, actual if drift else branch, f"{remote}/{default_branch}",
            fetch=fetch, remote=remote, default_branch=default_branch,
            actual_branch=actual, drift=drift, fetch_backoff_ok=fetch_backoff_ok,
        )
    except subprocess.TimeoutExpired:
        go.log.warning("classify_worktree: git timed out for %s -- reporting UNKNOWN", path)
        return go.WorktreeStateInfo(
            state=go.WorktreeState.UNKNOWN, current_branch=actual, branch_drift=drift,
            fetch_requested=fetch, fetch_failed=fetch,
        )
