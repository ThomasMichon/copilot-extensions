"""Ordered sibling-first managed teardown for concluded disposable worktrees."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config as cfg
from . import terminal_pair_progress, tracking


def teardown_disposable_worktree(
    yaml_path: Path,
    record: tracking.WorktreeRecord,
    config: cfg.Config,
    result: dict[str, Any],
    *,
    sweep_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Sweep any verified pending terminal-pair sibling before the primary.

    Preserves all safety checks for dirty, live, claimed, unfinalized, or
    tampered siblings: when a sibling cannot be removed, the primary remains
    preserved and this raises with the concrete sibling skip reason.
    """
    terminal_pair_progress.reconcile_retired_sibling_receipt(yaml_path)
    pending_sibling = terminal_pair_progress.pending_sibling_target(yaml_path)
    if pending_sibling is not None:
        sibling_repo, sibling_id, sibling_path = pending_sibling
        sibling_config = cfg.load_project_config(sibling_repo)
        sibling_report = sweep_fn(
            min_idle_secs=0,
            config=sibling_config,
            tracking_path=sibling_path.parent,
            worktree_ids={sibling_id},
        )
        sibling_removed = next(
            (
                entry
                for entry in sibling_report["removed"]
                if entry.get("id") == sibling_id
            ),
            None,
        )
        if sibling_removed is not None:
            result["pair_sibling_removal"] = sibling_removed
        elif terminal_pair_progress.gc_preservation_reason(yaml_path) is None:
            result["pair_sibling_removal"] = {
                "id": sibling_id,
                "reason": "managed-gc-already-removed",
            }
        else:
            sibling_skipped = next(
                (
                    entry
                    for entry in sibling_report["skipped"]
                    if entry.get("id") == sibling_id
                ),
                None,
            )
            sibling_reason = (
                sibling_skipped.get("reason")
                if isinstance(sibling_skipped, dict)
                else "sibling was not selected"
            )
            raise RuntimeError(
                "managed teardown skipped: "
                f"terminal-pair-sibling-gc-pending ({sibling_reason})"
            )

    report = sweep_fn(
        min_idle_secs=0,
        config=config,
        tracking_path=yaml_path.parent,
        worktree_ids={record.worktree_id},
    )
    removed = next(
        (entry for entry in report["removed"] if entry.get("id") == record.worktree_id),
        None,
    )
    if removed is None:
        try:
            yaml_path.lstat()
        except FileNotFoundError:
            result.update(
                action="already-removed",
                reason="managed-gc-already-removed",
                managed_gc_eligible=False,
            )
            return result
        skipped = next(
            (
                entry
                for entry in report["skipped"]
                if entry.get("id") == record.worktree_id
            ),
            None,
        )
        reason = (
            skipped.get("reason")
            if isinstance(skipped, dict)
            else "worktree was not selected"
        )
        raise RuntimeError(f"managed teardown skipped: {reason}")
    result.update(
        action="removed",
        reason="managed-gc-removed",
        managed_gc_eligible=False,
        removal=removed,
    )
    return result
