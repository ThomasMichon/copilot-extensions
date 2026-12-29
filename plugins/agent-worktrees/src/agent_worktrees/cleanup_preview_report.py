"""Strictly read-only JSON preview report for ``agent-worktrees cleanup --json``.

Reuses the native ``cleanup`` disposition, blocker enrichment, and liveness
evidence without scheduling work, persisting sidecars, running ``git fetch``,
or deleting checkouts. Separates preview eligibility, held/unknown reasons,
preserved non-eligible content, and worktree-root free-space reporting.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from . import claimant as claimant_mod
from . import (
    cleanup_liveness,
    git_ops,
    git_process,
    output,
    paired_cleanup_bulk,
    prune,
    sessions,
    sessions_messages,
    tracking,
    worktree_git_facts,
)
from . import config as cfg
from .checkout_hydration_catalog import is_dehydrated
from .cleanup_blockers import _closure_blockers, _enrich_reason_with_blockers
from .retirement_safety import retirement_blocker

SCHEMA = "agent-worktrees.cleanup-preview/v1"
CAPABILITIES_SCHEMA = "agent-worktrees.cleanup-preview-capabilities/v1"
VERSION = 1

_PRESERVED_BUCKETS = frozenset({"unused", "conversation", "dirty", "wip"})


def _age_str(started_at: str) -> str:
    from . import __main__ as core

    return str(core._age_str(started_at))


def _build_active_paths(*args: Any, **kwargs: Any) -> set[str]:
    from . import __main__ as core

    return set(core._build_active_paths(*args, **kwargs))


def _probe_disk_space(worktree_root: str) -> dict[str, Any]:
    """Read free/total disk space for ``worktree_root`` without creating directories.

    Walks to the nearest existing ancestor ONLY when ``worktree_root`` itself
    is missing (``FileNotFoundError``) and flags ``ancestor_fallback=True``.
    Never masks permission or volume-unavailable errors with an ancestor path.
    """
    configured = Path(worktree_root)
    probed = configured
    ancestor_fallback = False

    while True:
        try:
            usage = shutil.disk_usage(probed)
            total = int(usage.total)
            used = int(usage.used)
            free = int(usage.free)
            used_pct = round((used / total) * 100.0, 2) if total > 0 else None
            return {
                "status": "available",
                "configured_path": str(configured),
                "probed_path": str(probed),
                "ancestor_fallback": ancestor_fallback,
                "total_bytes": total,
                "used_bytes": used,
                "free_bytes": free,
                "free_gib": round(free / (1024**3), 2),
                "used_percent": used_pct,
            }
        except FileNotFoundError:
            parent = probed.parent
            if parent == probed:
                return {
                    "status": "unavailable",
                    "configured_path": str(configured),
                    "probed_path": str(probed),
                    "ancestor_fallback": ancestor_fallback,
                    "error": "worktree root path does not exist",
                }
            probed = parent
            ancestor_fallback = True
        except OSError as exc:
            return {
                "status": "unavailable",
                "configured_path": str(configured),
                "probed_path": str(probed),
                "ancestor_fallback": ancestor_fallback,
                "error": f"{type(exc).__name__}: {exc.strerror or exc}",
            }


def _scan_inventory_health(tracking_path: Path) -> tuple[str, int, str]:
    """Inspect tracking directory readability and count unloadable YAML records."""
    try:
        entries = list(os.scandir(tracking_path))
    except FileNotFoundError:
        return "complete", 0, ""
    except OSError as exc:
        return "unavailable", 0, f"{type(exc).__name__}: {exc.strerror or exc}"
    unreadable = 0
    for entry in entries:
        if not entry.name.lower().endswith(".yaml"):
            continue
        try:
            rec = tracking.load_record(Path(entry.path))
            if rec is None or not rec.worktree_id or not rec.branch:
                unreadable += 1
        except (
            OSError, ValueError, KeyError, TypeError, RuntimeError, yaml.YAMLError, UnicodeError,
        ):
            unreadable += 1
    status = "partial" if unreadable > 0 else "complete"
    return status, unreadable, ""


def _gone_branch_merge_status(
    branch: str, upstream: str, *, anchor: str,
) -> tuple[str, str]:
    """Verify whether a missing worktree's branch is merged with error-aware content checks."""
    if not branch:
        return "merged", "gone; no branch recorded"
    try:
        if not anchor or not Path(anchor).is_dir():
            return "unknown", "anchor git repository unavailable to verify branch merge state"
        head_ok = git_ops.git("rev-parse", "--git-dir", cwd=anchor, check=False)
        if head_ok.returncode != 0:
            return "unknown", "anchor git repository unavailable to verify branch merge state"
        refs = git_ops.git("show-ref", "--heads", cwd=anchor, check=False)
        if refs.returncode == 0:
            local_heads = {
                line.split(None, 1)[1].strip()
                for line in refs.stdout.splitlines()
                if len(line.split(None, 1)) == 2
            }
            if f"refs/heads/{branch}" not in local_heads:
                return "merged", "gone; branch ref already removed"
        elif refs.returncode == 1 and not refs.stdout.strip() and not refs.stderr.strip():
            return "merged", "gone; branch ref already removed"
        else:
            return "unknown", "unable to enumerate local branch refs in anchor repository"

        up_ok = git_ops.git("rev-parse", "--verify", "--quiet", upstream, cwd=anchor, check=False)
        if up_ok.returncode != 0:
            return "unknown", f"upstream ref '{upstream}' unavailable to verify branch merge state"

        branch_ref = f"refs/heads/{branch}"
        anc = git_ops.git(
            "merge-base", "--is-ancestor", branch_ref, upstream, cwd=anchor, check=False,
        )
        if anc.returncode == 0:
            return "merged", "gone; branch merged"
        if anc.returncode != 1:
            return "unknown", "unable to verify ancestry for missing worktree branch"

        mb = git_ops.git("merge-base", upstream, branch_ref, cwd=anchor, check=False)
        mb_sha = mb.stdout.strip()
        if mb.returncode != 0 or not mb_sha:
            return "unknown", "unable to resolve merge base for missing worktree branch"

        changed = git_ops.git(
            "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--ignore-submodules=none", "-z", "--name-only",
            mb_sha, branch_ref, cwd=anchor, check=False,
        )
        if changed.returncode != 0:
            return "unknown", "unable to inspect changed files for missing worktree branch"
        touched = [entry for entry in changed.stdout.split("\0") if entry]
        if not touched:
            return "merged", "gone; branch has no content diff"

        # Content equivalence (squash-merge): exit 0 = identical, 1 = differs, >1 = error.
        literal_paths = [f":(literal){path}" for path in touched]
        eq = git_ops.git(
            "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--ignore-submodules=none", "--quiet",
            upstream, branch_ref, "--", *literal_paths,
            cwd=anchor, check=False,
        )
        if eq.returncode == 0:
            return "merged", "gone; branch content merged"
        if eq.returncode != 1:
            return "unknown", "unable to compare branch content against upstream"

        cherry = git_ops.git("cherry", upstream, branch_ref, cwd=anchor, check=False)
        if cherry.returncode != 0:
            return "unknown", "unable to compare patch-ids for missing worktree branch"
        cherry_lines = [line for line in cherry.stdout.splitlines() if line.strip()]
        if cherry_lines and all(line.startswith("- ") for line in cherry_lines):
            return "merged", "gone; branch patches merged"
    except git_process.ReadOnlyGitUnsupportedError as exc:
        return "unknown", str(exc)
    except (OSError, subprocess.SubprocessError):
        return "unknown", "anchor git repository unavailable to verify branch merge state"
    return "unmerged", "branch has unmerged commits (worktree dir missing)"


def build_cleanup_preview_report(
    config: cfg.Config,
    *,
    tracking_path: Path,
    include_unused: bool = False,
    include_conversations: bool = False,
) -> dict[str, Any]:
    """Build a strictly read-only cleanup preview report reusing native classification."""
    repo = config.default_repo
    include_unused_eff = bool(include_unused or include_conversations)
    include_conv_eff = bool(include_conversations)

    scan_status, unreadable_records, scan_error = _scan_inventory_health(tracking_path)
    disk_space = _probe_disk_space(repo.worktree_root)

    if scan_status == "unavailable":
        return {
            "schema": SCHEMA,
            "version": VERSION,
            "ok": False,
            "read_only": True,
            "fetch": "skipped",
            "project": config.repo_name,
            "worktree_root": repo.worktree_root,
            "scan_status": scan_status,
            "scan_error": scan_error,
            "unreadable_records": unreadable_records,
            "options": {
                "include_unused": include_unused_eff,
                "include_conversations": include_conv_eff,
            },
            "summary": {
                "total": 0,
                "eligible_count": 0,
                "held_count": 0,
                "unknown_count": 0,
                "preserved_count": 0,
            },
            "eligible": [],
            "held_or_unknown": [],
            "preserved": [],
            "disk_space": disk_space,
        }

    records = paired_cleanup_bulk.list_unpaired_cleanup_records(tracking_path)
    upstream = f"{repo.remote}/{repo.default_branch}"

    eligible: list[dict[str, Any]] = []
    held_or_unknown: list[dict[str, Any]] = []
    preserved: list[dict[str, Any]] = []

    with sessions_messages.no_persist_sidecar(), git_process.read_only_git_probes():
        session_ctx = sessions.scan_sessions_fast(records) if records else None
        if records and session_ctx is not None:
            active_paths, batch_liveness = cleanup_liveness.capture_batch_active_paths(
                records, session_ctx, _build_active_paths,
            )
        else:
            active_paths, batch_liveness = set(), None

        for rec in records:
            wt_path = Path(rec.worktree_path) if rec.worktree_path else None
            path_present = bool(wt_path is not None and wt_path.exists())
            git_dir_present = bool(wt_path is not None and (wt_path / ".git").exists())

            git_unsupported_reason = ""
            if path_present and git_dir_present and rec.worktree_path:
                try:
                    raw_info = git_ops.classify_worktree(
                        rec.worktree_path,
                        rec.branch,
                        fetch=False,
                        remote=repo.remote,
                        default_branch=repo.default_branch,
                        active_paths=active_paths,
                    )
                except git_process.ReadOnlyGitUnsupportedError as exc:
                    raw_info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
                    git_unsupported_reason = str(exc)
                if raw_info.state == git_ops.WorktreeState.UNKNOWN:
                    info = raw_info
                else:
                    info = worktree_git_facts.apply_tracking_override(rec, raw_info)
            elif is_dehydrated(rec):
                info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.DEHYDRATED)
            elif not path_present and rec.status == "finalized":
                info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)
            else:
                info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.GONE)

            age = _age_str(rec.started_at)
            norm = sessions._normalize_path(rec.worktree_path) if rec.worktree_path else ""
            turns = session_ctx.turn_count.get(norm, 0) if session_ctx is not None else 0
            unconfirmed_liveness = (
                batch_liveness.unconfirmed_reason(rec, session_ctx)
                if batch_liveness is not None and session_ctx is not None
                else ""
            )

            base_entry: dict[str, Any] = {
                "worktree_id": rec.worktree_id,
                "state": info.state.value,
                "age": age,
                "path": rec.worktree_path,
                "path_present": path_present,
            }

            if unconfirmed_liveness:
                held_or_unknown.append({
                    **base_entry,
                    "disposition": "unknown",
                    "bucket": "unconfirmed-liveness",
                    "reason": unconfirmed_liveness,
                    "blockers": ["unconfirmed-liveness"],
                })
                continue

            snapshot = batch_liveness.snapshot if batch_liveness is not None else None
            if snapshot is not None:
                if norm and norm in snapshot.positive_active:
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "held",
                        "bucket": "active",
                        "reason": "active Copilot session in use",
                        "blockers": ["active"],
                    })
                    continue
                if norm and norm in snapshot.active_paths:
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "unknown",
                        "bucket": "unconfirmed-liveness",
                        "reason": "hosted session binding is opaque or in unknown state",
                        "blockers": ["unconfirmed-liveness"],
                    })
                    continue
                if snapshot.mux_sessions is None:
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "unknown",
                        "bucket": "mux-unknown",
                        "reason": "mux session listing is unavailable; liveness unconfirmed",
                        "blockers": ["mux-unknown"],
                    })
                    continue
            elif norm and norm in active_paths:
                held_or_unknown.append({
                    **base_entry,
                    "disposition": "held",
                    "bucket": "active",
                    "reason": "active Copilot session in use",
                    "blockers": ["active"],
                })
                continue

            if info.state == git_ops.WorktreeState.UNKNOWN:
                bucket = (
                    "read-only-git-unsupported" if git_unsupported_reason else "unknown-git-state"
                )
                reason_text = (
                    git_unsupported_reason
                    or "git classification failed or returned unknown state"
                )
                held_or_unknown.append({
                    **base_entry,
                    "disposition": "unknown",
                    "bucket": bucket,
                    "reason": reason_text,
                    "blockers": [bucket],
                })
                continue

            if info.state == git_ops.WorktreeState.GONE:
                blocker = retirement_blocker(rec)
                if blocker is not None:
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "held",
                        "bucket": blocker.bucket,
                        "reason": blocker.reason,
                        "blockers": [blocker.bucket],
                    })
                    continue
                merge_state, merge_reason = _gone_branch_merge_status(
                    rec.branch, upstream, anchor=repo.anchor,
                )
                if merge_state == "unknown":
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "unknown",
                        "bucket": "unverified-branch",
                        "reason": merge_reason,
                        "blockers": ["unverified-branch"],
                    })
                    continue
                if merge_state == "unmerged":
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "held",
                        "bucket": "unmerged",
                        "reason": merge_reason,
                        "blockers": ["unmerged"],
                    })
                    continue
                if pair_skip := paired_cleanup_bulk.unpaired_pair_skip_reason(rec):
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "held",
                        "bucket": "paired-pending",
                        "reason": pair_skip,
                        "blockers": ["paired-pending"],
                    })
                    continue
                eligible.append({
                    **base_entry,
                    "bucket": "gone-merged",
                    "reason": merge_reason,
                    "subject_to_revalidation": True,
                    "reclaims_checkout_bytes": path_present,
                })
                continue

            claimant_probe_result: list[bool | None] = []

            def _probe_claimant(
                owner_ref: str, *, _results: list[bool | None] = claimant_probe_result,
            ) -> bool | None:
                res = claimant_mod.resolve_claimant_alive(owner_ref, allow_remote=False)
                _results.append(res)
                return res

            disp = prune.cleanup_disposition(
                rec,
                info,
                turn_count=turns,
                include_unused=include_unused_eff,
                include_conversations=include_conv_eff,
                claimant_alive=_probe_claimant,
                paired_sibling_final=prune.default_paired_sibling_final,
            )
            raw_blockers = _closure_blockers(rec, info, disp, turn_count=turns)
            blocker_codes: list[str] = []
            for raw_b in raw_blockers:
                code = str(raw_b.get("code") or disp.bucket)
                if code not in blocker_codes:
                    blocker_codes.append(code)
            reason = disp.reason
            if disp.bucket == "active" and unconfirmed_liveness:
                reason = unconfirmed_liveness
            enriched_reason = (
                _enrich_reason_with_blockers(reason, raw_blockers) if reason else reason
            )

            if disp.cleanable:
                if pair_skip := paired_cleanup_bulk.unpaired_pair_skip_reason(rec):
                    held_or_unknown.append({
                        **base_entry,
                        "disposition": "held",
                        "bucket": "paired-pending",
                        "reason": pair_skip,
                        "blockers": ["paired-pending"],
                    })
                else:
                    eligible.append({
                        **base_entry,
                        "bucket": disp.bucket,
                        "reason": disp.reason,
                        "subject_to_revalidation": True,
                        "reclaims_checkout_bytes": path_present,
                    })
            elif disp.bucket in _PRESERVED_BUCKETS:
                preserved.append({
                    **base_entry,
                    "bucket": disp.bucket,
                    "reason": enriched_reason or disp.bucket,
                })
            else:
                is_unknown = bool(
                    (disp.bucket == "active" and unconfirmed_liveness)
                    or (disp.bucket == "claimed" and any(v is None for v in claimant_probe_result))
                )
                held_or_unknown.append({
                    **base_entry,
                    "disposition": "unknown" if is_unknown else "held",
                    "bucket": disp.bucket,
                    "reason": enriched_reason or disp.bucket,
                    "blockers": blocker_codes if blocker_codes else [disp.bucket],
                })

    held_count = sum(1 for item in held_or_unknown if item["disposition"] == "held")
    unknown_count = sum(1 for item in held_or_unknown if item["disposition"] == "unknown")
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "ok": True,
        "read_only": True,
        "fetch": "skipped",
        "project": config.repo_name,
        "worktree_root": repo.worktree_root,
        "scan_status": scan_status,
        "unreadable_records": unreadable_records,
        "options": {
            "include_unused": include_unused_eff,
            "include_conversations": include_conv_eff,
        },
        "summary": {
            "total": len(records),
            "eligible_count": len(eligible),
            "held_count": held_count,
            "unknown_count": unknown_count,
            "preserved_count": len(preserved),
        },
        "eligible": eligible,
        "held_or_unknown": held_or_unknown,
        "preserved": preserved,
        "disk_space": disk_space,
    }


def run_cleanup_preview_json(args: argparse.Namespace) -> int:
    """CLI handler for unpaired, no-ID ``agent-worktrees cleanup --json`` preview."""
    if getattr(args, "clean", False):
        return output._json_error(
            "--json without --worktree-id or --paired is preview-only; "
            "omit --clean or pass --worktree-id / --paired",
            2,
        )
    if getattr(args, "reconcile_prs", False):
        return output._json_error(
            "--reconcile-prs persists tracked PR state and is refused in read-only "
            "cleanup --json preview",
            2,
        )
    if getattr(args, "force", False):
        return output._json_error(
            "--force requires --worktree-id and is refused in read-only cleanup --json preview",
            2,
        )
    try:
        with sessions_messages.no_persist_sidecar(), git_process.read_only_git_probes():
            config = cfg.load_config()
            tracking_path = cfg.tracking_dir()
            report = build_cleanup_preview_report(
                config,
                tracking_path=tracking_path,
                include_unused=bool(getattr(args, "include_unused", False)),
                include_conversations=bool(getattr(args, "include_conversations", False)),
            )
    except git_process.ReadOnlyGitUnsupportedError as exc:
        return output._json_error(str(exc), 1)
    output._json_output(report)
    return 0 if report.get("ok") else 1


def run_cleanup_capabilities(args: argparse.Namespace | None = None) -> int:
    """Emit static read-only cleanup preview capability JSON without config or Git I/O."""
    if args is not None and (
        getattr(args, "clean", False)
        or getattr(args, "paired", False)
        or getattr(args, "worktree_id", None)
        or getattr(args, "force", False)
        or getattr(args, "automatic", False)
        or getattr(args, "reconcile_prs", False)
    ):
        return output._json_error(
            "--capabilities cannot be combined with cleanup execution or target flags",
            2,
        )
    output._json_output({
        "schema": CAPABILITIES_SCHEMA,
        "version": VERSION,
        "ok": True,
        "preview_schema": SCHEMA,
        "read_only_json_preview": True,
    })
    return 0


__all__ = [
    "CAPABILITIES_SCHEMA",
    "SCHEMA",
    "VERSION",
    "build_cleanup_preview_report",
    "run_cleanup_capabilities",
    "run_cleanup_preview_json",
]
