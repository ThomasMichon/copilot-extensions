"""CLI parser registration and command dispatch for ``events.jsonl`` pruning."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_logger import sessions
from agent_logger.config import Config
from agent_logger.sync.events_prune import (
    compress_finalized_worktree_events,
    truncate_superseded_reasoning,
)
from agent_logger.sync.lock import sync_lock


def add_compact_finalized_args(parser: argparse.ArgumentParser) -> None:
    """Attach ``--finalized-worktrees`` options to ``session-sync compact``."""
    parser.add_argument(
        "--finalized-worktrees",
        action="store_true",
        help="also compress events.jsonl in place for sessions belonging to removed "
        "worktrees no longer in the active worktree roster",
    )
    parser.add_argument(
        "--min-size-mb",
        type=float,
        default=10.0,
        help="minimum events.jsonl size in MB for --finalized-worktrees (default: 10)",
    )
    parser.add_argument(
        "--min-idle-seconds",
        type=float,
        default=300.0,
        help="minimum idle seconds since last events.jsonl write (default: 300)",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="optional directory to write pre-edit events.jsonl backups",
    )


def register_prune_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``session-sync prune-reasoning`` subcommand."""
    p_prune = sub.add_parser(
        "prune-reasoning",
        help="truncate opaque encrypted reasoning blocks from superseded events.jsonl branches",
    )
    p_prune.add_argument(
        "--file",
        type=Path,
        default=None,
        help="explicit path to a single events.jsonl file",
    )
    p_prune.add_argument(
        "--session",
        default=None,
        help="single session ID under ~/.copilot/session-state/<id>/events.jsonl",
    )
    p_prune.add_argument(
        "--finalized-worktrees",
        action="store_true",
        help="compress events.jsonl in place for sessions of removed worktrees absent from the roster",
    )
    p_prune.add_argument(
        "--include-active-window",
        action="store_true",
        help="also strip encrypted reasoning in the active window (use only for finalized/retired sessions)",
    )
    p_prune.add_argument(
        "--compaction-tail-keep",
        type=int,
        default=20,
        help="assistant messages immediately before compaction_complete to keep intact (default: 20)",
    )
    p_prune.add_argument(
        "--min-size-mb",
        type=float,
        default=10.0,
        help="minimum events.jsonl size in MB when scanning finalized worktrees (default: 10)",
    )
    p_prune.add_argument(
        "--min-idle-seconds",
        type=float,
        default=300.0,
        help="minimum idle seconds since last events.jsonl write (default: 300)",
    )
    p_prune.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="optional directory to save original events.jsonl backup(s) before in-place edit",
    )
    p_prune.add_argument("--dry-run", action="store_true", help="report savings without modifying files")
    p_prune.add_argument("--json", action="store_true", help="emit JSON summary")
    p_prune.add_argument("--verbose", action="store_true", help="verbose output to stderr")


def run_compact_command(cfg: Config, args: argparse.Namespace) -> int:
    """Dispatch ``session-sync compact`` including optional ``--finalized-worktrees``."""
    from agent_logger.sync import protection_engine as _pe
    from agent_logger.sync.compact import run_compact

    if _pe.refuse_compact(cfg):
        return 1
    result = run_compact(cfg, dry_run=args.dry_run, verbose=args.verbose)
    rc = 0
    if not args.dry_run:
        mb = result.reclaimed_bytes / (1024 * 1024)
        print(
            f"session-sync compact: archived {result.compacted} "
            f"session(s), reclaimed {mb:.1f} MB"
        )
        if result.failed:
            print(
                f"session-sync compact: {len(result.failed)} failed: "
                f"{'; '.join(result.failed)}",
                file=sys.stderr,
            )
            rc = 1
    if getattr(args, "finalized_worktrees", False):
        if run_compact_finalized(cfg, args) != 0:
            rc = 1
    return rc


def run_compact_finalized(cfg: Config, args: argparse.Namespace) -> int:
    """Execute the optional ``--finalized-worktrees`` pass of ``compact``."""
    fw = compress_finalized_worktree_events(
        cfg,
        include_active_window=True,
        min_size_mb=args.min_size_mb,
        min_idle_seconds=args.min_idle_seconds,
        backup_dir=args.backup_dir,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )
    if fw.roster_unresolved:
        print(
            "session-sync compact --finalized-worktrees: worktree roster "
            "unavailable; skipped safely",
            file=sys.stderr,
        )
        return 1
    verb = "would compress" if args.dry_run else "compressed"
    saved_mb = fw.bytes_saved / (1024 * 1024)
    print(
        f"session-sync compact --finalized-worktrees: {verb} "
        f"{fw.compressed}/{fw.eligible} finalized-worktree session(s), "
        f"saved {saved_mb:.1f} MB"
    )
    if fw.failed:
        print(
            f"session-sync compact --finalized-worktrees: {len(fw.failed)} failed: "
            f"{'; '.join(fw.failed)}",
            file=sys.stderr,
        )
        return 1
    return 0


def run_prune_command(cfg: Config, args: argparse.Namespace) -> int:
    """Dispatch ``session-sync prune-reasoning``."""
    if args.file is not None or args.session is not None:
        target_path = (
            args.file
            if args.file is not None
            else (
                cfg.sync_source
                / sessions.SESSION_STATE_SUBDIR
                / args.session
                / "events.jsonl"
            )
        )
        if args.dry_run:
            res = truncate_superseded_reasoning(
                target_path,
                compaction_tail_keep=args.compaction_tail_keep,
                include_active_window=args.include_active_window,
                min_idle_seconds=args.min_idle_seconds,
                backup_dir=args.backup_dir,
                dry_run=True,
            )
        else:
            lock_file = cfg.home / cfg.sync_lock_name
            with sync_lock(lock_file, timeout=cfg.sync_lock_timeout) as acquired:
                if not acquired:
                    print(
                        "session-sync prune-reasoning: another sync holds the lock; skipping",
                        file=sys.stderr,
                    )
                    return 1
                res = truncate_superseded_reasoning(
                    target_path,
                    compaction_tail_keep=args.compaction_tail_keep,
                    include_active_window=args.include_active_window,
                    min_idle_seconds=args.min_idle_seconds,
                    backup_dir=args.backup_dir,
                    dry_run=False,
                )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            saved_mb = res.bytes_saved / (1024 * 1024)
            orig_mb = res.original_bytes / (1024 * 1024)
            verb = "would save" if args.dry_run else "saved"
            status = (
                f"skipped ({res.skipped_reason})"
                if res.skipped_reason
                else f"{verb} {saved_mb:.1f} MB of {orig_mb:.1f} MB "
                f"({res.messages_truncated} messages, boundary={res.boundary_type})"
            )
            print(f"session-sync prune-reasoning: {target_path}: {status}")
        return 0

    if args.finalized_worktrees:
        fw = compress_finalized_worktree_events(
            cfg,
            include_active_window=args.include_active_window,
            compaction_tail_keep=args.compaction_tail_keep,
            min_size_mb=args.min_size_mb,
            min_idle_seconds=args.min_idle_seconds,
            backup_dir=args.backup_dir,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "scanned": fw.scanned,
                        "eligible": fw.eligible,
                        "compressed": fw.compressed,
                        "bytes_saved": fw.bytes_saved,
                        "skipped_tracked": fw.skipped_tracked,
                        "skipped_not_worktree": fw.skipped_not_worktree,
                        "skipped_active": fw.skipped_active,
                        "skipped_small": fw.skipped_small,
                        "skipped_unclassified": fw.skipped_unclassified,
                        "skipped_unchanged": fw.skipped_unchanged,
                        "roster_unresolved": fw.roster_unresolved,
                        "failed": fw.failed,
                        "results": [r.to_dict() for r in fw.results],
                    },
                    indent=2,
                )
            )
        else:
            if fw.roster_unresolved:
                print(
                    "session-sync prune-reasoning: worktree roster unavailable; aborted safely",
                    file=sys.stderr,
                )
                return 1
            verb = "would compress" if args.dry_run else "compressed"
            saved_mb = fw.bytes_saved / (1024 * 1024)
            print(
                f"session-sync prune-reasoning: {verb} {fw.compressed}/{fw.eligible} "
                f"finalized-worktree session(s), saved {saved_mb:.1f} MB"
            )
        return 1 if (fw.roster_unresolved or fw.failed) else 0

    print(
        "session-sync prune-reasoning: specify --file, --session, or --finalized-worktrees",
        file=sys.stderr,
    )
    return 2
