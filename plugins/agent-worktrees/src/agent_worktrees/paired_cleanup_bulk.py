"""Bulk joint cleanup orchestration for finalized paired checkouts (#16130)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

from . import config as cfg
from . import output, paired_cleanup, paired_cleanup_state, tracking
from .checkout_hydration_catalog import is_dehydrated


def requires_joint_paired_cleanup(rec: tracking.WorktreeRecord) -> bool:
    """True when *rec* is a non-anchor paired worktree that must use ``--paired``."""
    return bool(
        any((rec.pair_id, rec.pair_role, rec.pair_ref, rec.pair_kind))
        and not (rec.pair_kind == "anchor" and rec.pair_role == "harness")
    )


def is_retired_paired_tombstone(
    rec: tracking.WorktreeRecord,
    companion_dirs: dict[str, Path],
) -> bool:
    """True for a completed or fully-absent finalized non-anchor paired tombstone.

    Paired records retain ``status: finalized`` after retirement instead of
    becoming ``archived``. Suppress only records whose pair has completed joint
    cleanup or whose sibling checkout is also absent (preserving absent
    finalized harnesses that still have an extant companion so unpaired
    ``cleanup`` keeps showing ``--paired`` recovery guidance).
    """
    if (
        not requires_joint_paired_cleanup(rec)
        or rec.status != "finalized"
        or is_dehydrated(rec)
        or not rec.worktree_path
    ):
        return False
    try:
        if not paired_cleanup_state.absent(rec.worktree_path):
            return False
        ref = rec.pair_claim_ref
        if ref is None or not ref.is_qualified or not ref.project:
            return False
        comp_dir = companion_dirs.get(ref.project)
        if comp_dir is None:
            comp_dir = cfg.project_dir(ref.project) / "worktrees"
            companion_dirs[ref.project] = comp_dir
        if not comp_dir.is_dir():
            return False
        sibling_yaml = comp_dir / f"{ref.worktree_id}.yaml"
        if sibling_yaml.is_symlink():
            return False
        harness_receipt = (
            paired_cleanup_state.journal_path(rec)
            if rec.pair_role == "harness"
            else comp_dir / f"{ref.worktree_id}.paired-cleanup.json"
        )
        if not sibling_yaml.exists():
            return not (harness_receipt.exists() or harness_receipt.is_symlink())
        sibling = tracking.load_record(sibling_yaml)
        if paired_cleanup_state.completed_history(rec, sibling):
            return True
        if harness_receipt.exists() or harness_receipt.is_symlink():
            return False
        return (
            sibling.status in {"finalized", "archived"}
            and not is_dehydrated(sibling)
            and bool(sibling.worktree_path)
            and paired_cleanup_state.absent(sibling.worktree_path)
        )
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return False


def unpaired_pair_skip_reason(rec: tracking.WorktreeRecord) -> str | None:
    """Return an actionable skip reason for an extant paired worktree under unpaired cleanup."""
    if not requires_joint_paired_cleanup(rec):
        return None
    pair_ref = rec.pair_claim_ref
    if rec.pair_role == "knowledge":
        if pair_ref is not None and pair_ref.project and pair_ref.worktree_id:
            return (
                f"paired checkout requires joint cleanup "
                f"(Next step: run 'agent-worktrees --project {pair_ref.project} cleanup "
                f"--worktree-id {pair_ref.worktree_id} --paired' or "
                f"'agent-worktrees --project {pair_ref.project} cleanup --clean --paired')"
            )
        return (
            "paired checkout requires joint cleanup "
            "(Next step: run 'agent-worktrees --project <harness-repo> cleanup --clean --paired')"
        )
    return (
        f"paired checkout requires joint cleanup "
        f"(Next step: run 'agent-worktrees --project {rec.repo} cleanup "
        f"--worktree-id {rec.worktree_id} --paired' or "
        f"'agent-worktrees --project {rec.repo} cleanup --clean --paired')"
    )


def selected_worktree_ids(args: argparse.Namespace) -> list[str]:
    """Normalize ``args.worktree_id`` (string, list, or None) to ordered unique IDs.

    Raises ``ValueError`` if any supplied selector is blank.
    """
    raw = getattr(args, "worktree_id", None)
    if raw is None:
        return []
    values: list[object] = [raw] if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    ordered: list[str] = []
    for item in values:
        token = str(item).strip() if item is not None else ""
        if not token:
            raise ValueError("--worktree-id cannot be blank")
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def _is_historically_absent_pair(
    rec: tracking.WorktreeRecord,
    tdir: Path,
    companion_dirs: dict[str, Path],
) -> bool:
    """Return True for a finalized historical pair with neither checkout on disk and no receipt.

    Bulk ``cleanup --clean --paired`` should not re-scan hundreds of already-gone
    pre-receipt finalized records on every pass. Any pair with an extant harness
    checkout, an extant (orphaned) companion checkout, a journal/completed receipt,
    an unfinalized companion, a missing companion registry, or an unreadable
    path/record stays in scope so ``reap_pair`` reports its per-pair refusal
    without aborting healthy pairs.
    """
    if rec.status != "finalized":
        return False
    try:
        if not rec.worktree_path or not paired_cleanup_state.absent(rec.worktree_path):
            return False
        receipt = tdir / f"{rec.worktree_id}.paired-cleanup.json"
        if receipt.exists() or receipt.is_symlink():
            return False
        ref = rec.pair_claim_ref
        if ref is None or not ref.is_qualified or not ref.project:
            return False
        comp_dir = companion_dirs.get(ref.project)
        if comp_dir is None:
            comp_dir = cfg.project_dir(ref.project) / "worktrees"
            companion_dirs[ref.project] = comp_dir
        if not comp_dir.is_dir():
            return False
        sibling_yaml = comp_dir / f"{ref.worktree_id}.yaml"
        if sibling_yaml.is_symlink():
            return False
        if not sibling_yaml.exists():
            return True
        sibling = tracking.load_record(sibling_yaml)
        return (
            sibling.status in {"finalized", "archived"}
            and bool(sibling.worktree_path)
            and paired_cleanup_state.absent(sibling.worktree_path)
        )
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return False


def _candidate_pair_ids() -> list[str]:
    """Ordered harness worktree IDs eligible to attempt joint cleanup in this project."""
    tdir = cfg.tracking_dir()
    records = tracking.list_records(tdir)
    companion_dirs: dict[str, Path] = {}
    eligible = [
        rec for rec in records
        if rec.is_paired
        and rec.pair_role == "harness"
        and rec.pair_kind == "worktree"
        and rec.kind not in tracking.MANAGED_KINDS
        and rec.status != "archived"
        and (rec.dispatch_attempt is None or rec.status == "finalized")
        and not _is_historically_absent_pair(rec, tdir, companion_dirs)
    ]
    eligible.sort(key=lambda rec: (rec.started_at or "", rec.worktree_id))
    return [rec.worktree_id for rec in eligible]


def handle_paired_cleanup(args: argparse.Namespace, worktree_ids: list[str]) -> int:
    """Validate flags and run single or bulk joint paired cleanup."""
    if getattr(args, "automatic", False):
        return output._json_error("--paired forbids --automatic", 2)
    if getattr(args, "force", False):
        return output._json_error("joint cleanup does not accept --force", 2)
    if getattr(args, "reconcile_prs", False):
        return output._json_error(
            "joint cleanup does not accept --reconcile-prs; refresh both members' PR state before retrying",
            2,
        )
    clean_all = bool(getattr(args, "clean", False))
    if clean_all and worktree_ids:
        return output._json_error("--paired accepts either --clean or --worktree-id, not both", 2)
    if not clean_all and not worktree_ids:
        return output._json_error("--paired requires --clean or --worktree-id", 2)

    include_unused = bool(getattr(args, "include_unused", False))
    include_conversations = bool(getattr(args, "include_conversations", False))
    json_out = bool(getattr(args, "json", False))

    # Preserve the exact single-item envelope for one explicit --worktree-id.
    if len(worktree_ids) == 1 and not clean_all:
        wid = worktree_ids[0]
        payload = paired_cleanup.reap_pair(
            wid,
            include_unused=include_unused,
            include_conversations=include_conversations,
        )
        if json_out:
            output._json_output(payload)
        else:
            print(payload["reason"] or f"{wid}: pair removed")
        return 0 if payload["ok"] else 1

    candidates = worktree_ids if worktree_ids else _candidate_pair_ids()
    removed: list[dict[str, Any]] = []
    already_retired: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for wid in candidates:
        outcome = paired_cleanup.reap_pair(
            wid,
            include_unused=include_unused,
            include_conversations=include_conversations,
        )
        if outcome.get("ok") and outcome.get("removed"):
            removed.append({
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair removed",
            })
        elif outcome.get("ok") and outcome.get("already_retired"):
            already_retired.append({
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair already retired",
            })
        elif outcome.get("removed") or outcome.get("partial_removal"):
            entry: dict[str, Any] = {
                "worktree_id": wid,
                "removed": bool(outcome.get("removed")),
                "partial_removal": bool(outcome.get("partial_removal")),
                "reason": outcome.get("reason") or "checkouts partially or fully removed; completion incomplete",
            }
            warnings = list(outcome.get("warnings") or [])
            if warnings:
                entry["warnings"] = warnings
            failed.append(entry)
        else:
            entry = {
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair not admitted for joint cleanup",
            }
            warnings = list(outcome.get("warnings") or [])
            if warnings:
                entry["warnings"] = warnings
            skipped.append(entry)

    # Project-wide --clean --paired expects busy/unfinalized pairs to be skipped,
    # but any post-removal incomplete failure fails the pass. Explicit multi-ID
    # selection also fails if any requested ID was skipped.
    ok = (len(failed) == 0) if clean_all else (len(failed) == 0 and len(skipped) == 0)
    result: dict[str, Any] = {
        "ok": ok,
        "mode": "bulk-paired",
        "removed": removed,
        "already_retired": already_retired,
        "skipped": skipped,
        "failed": failed,
        "removed_count": len(removed),
        "already_retired_count": len(already_retired),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
    }
    if json_out:
        output._json_output(result)
        return 0 if ok else 1

    if not candidates:
        print("No paired worktrees to clean.")
        return 0
    for item in removed:
        print(f"  removed {item['worktree_id']}: {item['reason']}")
    for item in already_retired:
        print(f"  already retired {item['worktree_id']}: {item['reason']}")
    for item in skipped:
        print(f"  skipped {item['worktree_id']}: {item['reason']}")
    for item in failed:
        stage = (
            "partial checkout removal; incomplete"
            if item.get("partial_removal") and not item.get("removed")
            else "checkouts removed; incomplete"
        )
        print(f"  failed {item['worktree_id']} ({stage}): {item['reason']}")
    summary = (
        f"Paired cleanup: {len(removed)} removed, "
        f"{len(already_retired)} already retired, {len(skipped)} skipped"
    )
    if failed:
        summary += f", {len(failed)} failed"
    print(f"{summary}.")
    return 0 if ok else 1
