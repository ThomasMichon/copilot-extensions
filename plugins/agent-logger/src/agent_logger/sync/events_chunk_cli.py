"""CLI registration and dispatch for ``session-sync chunk-events``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_logger import sessions
from agent_logger.config import Config
from agent_logger.sync.events_chunk import (
    DEFAULT_FALLBACK_TAIL_BYTES,
    DEFAULT_MAX_CHUNK_BYTES,
    DEFAULT_MIN_IDLE_SECONDS,
    DEFAULT_THRESHOLD_BYTES,
    BackupError,
    ChunkSummary,
    RepairSummary,
    chunk_inactive_sessions,
    repair_chunked_sessions,
    resolve_backup_root,
    restore_events_backup,
    validate_session_id,
)
from agent_logger.sync.events_rotate_cli import (
    _non_negative_float,
    _positive_float,
    _positive_int,
)
from agent_logger.sync.lock import sync_lock


def register_chunk_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``session-sync chunk-events`` subcommand."""
    p = sub.add_parser(
        "chunk-events",
        help="split oversized events.jsonl logs of idle sessions into bounded "
        "events.<n>.jsonl segments with a verified pre-chunk ZIP backup "
        "(dry run unless --apply)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="chunk eligible sessions (or restore with --restore); without it, dry-run only",
    )
    p.add_argument(
        "--threshold-mb",
        type=_positive_float,
        default=DEFAULT_THRESHOLD_BYTES / (1024 * 1024),
        help="chunk logs at or above this size in MiB (default: 100)",
    )
    p.add_argument(
        "--max-chunk-mb",
        type=_positive_float,
        default=DEFAULT_MAX_CHUNK_BYTES / (1024 * 1024),
        help="maximum size per archived events.<n>.jsonl segment in MiB (default: 100)",
    )
    p.add_argument(
        "--min-idle-seconds",
        type=_non_negative_float,
        default=DEFAULT_MIN_IDLE_SECONDS,
        help="skip logs written more recently than this (default: 1800)",
    )
    p.add_argument(
        "--fallback-tail-mb",
        type=_positive_float,
        default=DEFAULT_FALLBACK_TAIL_BYTES / (1024 * 1024),
        help="active-tail size in MiB when no context_cleared/compaction boundary exists (default: 16)",
    )
    p.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="directory for pre-chunk ZIP backups (default: <agent-logger-home>/events-backups)",
    )
    p.add_argument(
        "--no-backup",
        action="store_true",
        help="skip writing a pre-chunk ZIP backup of the untouched events.jsonl",
    )
    p.add_argument(
        "--keep-noise-in-head",
        action="store_true",
        help="retain hook.* and session.usage_record lines in the head checkpoint replay",
    )
    p.add_argument(
        "--restore",
        type=Path,
        default=None,
        metavar="BACKUP_ZIP",
        help="restore a single --session's events.jsonl from a verified backup ZIP (requires --apply)",
    )
    p.add_argument(
        "--repair",
        action="store_true",
        help="repair already-chunked idle sessions missing prior durable root "
        "session.context_cleared / session.compaction_complete markers or post-clear "
        "witnesses (dry run unless --apply)",
    )
    p.add_argument(
        "--session-state-dir",
        type=Path,
        default=None,
        help="override session-state directory (default: <sync.source>/session-state)",
    )
    p.add_argument(
        "--session",
        action="append",
        default=None,
        help="limit to this session ID (repeatable)",
    )
    p.add_argument("--limit", type=_positive_int, default=None, help="process at most N sessions")
    p.add_argument("--json", action="store_true", help="emit JSON summary")
    p.add_argument("--verbose", action="store_true", help="per-session progress on stderr")


def _resolve_session_state_dir(cfg: Config, args: argparse.Namespace) -> Path:
    override = args.session_state_dir
    if isinstance(override, Path):
        return override.expanduser().resolve()
    return cfg.sync_source / sessions.SESSION_STATE_SUBDIR


def _run_restore(cfg: Config, args: argparse.Namespace) -> int:
    if not args.session or len(args.session) != 1:
        print(
            "session-sync chunk-events --restore requires exactly one --session <id>",
            file=sys.stderr,
        )
        return 2
    session_id = args.session[0]
    try:
        validate_session_id(session_id)
    except BackupError as exc:
        print(f"session-sync chunk-events: {exc}", file=sys.stderr)
        return 2
    session_dir = _resolve_session_state_dir(cfg, args) / session_id
    if not args.apply:
        payload = {
            "session_id": session_id,
            "session_dir": str(session_dir),
            "backup_path": str(args.restore.expanduser().resolve()),
            "status": "dry-run",
            "reason": "pass --apply to restore events.jsonl from backup",
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"session-sync chunk-events: would restore {session_id} from "
                f"{args.restore} (dry run; pass --apply to restore)"
            )
        return 0

    lock_file = cfg.home / cfg.sync_lock_name
    with sync_lock(lock_file, timeout=cfg.sync_lock_timeout) as acquired:
        if not acquired:
            print(
                "session-sync chunk-events: another sync holds the lock; skipping",
                file=sys.stderr,
            )
            return 1
        res = restore_events_backup(
            args.restore.expanduser(),
            session_dir,
            min_idle_seconds=args.min_idle_seconds,
        )

    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        mib = 1024 * 1024
        if res.status == "restored":
            removed = f", removed {len(res.removed_segments)} segment(s)" if res.removed_segments else ""
            print(
                f"session-sync chunk-events: restored {res.session_id} "
                f"({res.restored_bytes / mib:.1f} MiB{removed})"
            )
        else:
            print(
                f"session-sync chunk-events: {res.status} {res.session_id}: {res.reason}",
                file=sys.stderr,
            )
    return 0 if res.status == "restored" else 1


def _run_repair(cfg: Config, args: argparse.Namespace) -> int:
    if args.session:
        for sid in args.session:
            try:
                validate_session_id(sid)
            except BackupError as exc:
                print(f"session-sync chunk-events: {exc}", file=sys.stderr)
                return 2

    session_state = _resolve_session_state_dir(cfg, args)
    backup_root = None if args.no_backup else resolve_backup_root(cfg.home, args.backup_dir)
    excluded_backup_roots = (session_state, cfg.compact_archive_root)
    dry_run = not args.apply

    def _run() -> RepairSummary:
        return repair_chunked_sessions(
            session_state,
            min_idle_seconds=args.min_idle_seconds,
            backup_root=backup_root,
            excluded_backup_roots=excluded_backup_roots,
            session_ids=args.session,
            limit=args.limit,
            dry_run=dry_run,
            verbose=args.verbose,
        )

    if dry_run:
        summary = _run()
    else:
        lock_file = cfg.home / cfg.sync_lock_name
        with sync_lock(lock_file, timeout=cfg.sync_lock_timeout) as acquired:
            if not acquired:
                print(
                    "session-sync chunk-events: another sync holds the lock; skipping",
                    file=sys.stderr,
                )
                return 1
            summary = _run()

    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        mib = 1024 * 1024
        for res in summary.results:
            detail = f" ({res.reason})" if res.reason else ""
            if res.status == "repaired":
                bkp = (
                    f", backup {res.backup.compressed_bytes / mib:.1f} MiB"
                    if res.backup is not None
                    else ""
                )
                detail = (
                    f" clears {res.head_clears_before} -> {res.head_clears_after}"
                    f" (+{res.missing_clears} clear, +{res.missing_compactions} compaction,"
                    f" +{res.missing_witnesses} witness{bkp})"
                )
            print(f"  {res.status:<12} {res.session_id}{detail}")
        if dry_run:
            backup_note = "no backup" if backup_root is None else f"backup dir: {backup_root}"
            print(
                f"session-sync chunk-events --repair: {summary.candidates} session(s) would be "
                f"repaired, {summary.skipped_compatible} already compatible, "
                f"{summary.skipped_active} skipped as active ({backup_note}; "
                f"dry run; pass --apply to repair)"
            )
        else:
            bkp_total = (
                f", {summary.backup_bytes / mib:.1f} MiB ZIP backup(s)"
                if summary.backup_bytes > 0
                else ""
            )
            print(
                f"session-sync chunk-events --repair: repaired {summary.repaired}/"
                f"{summary.candidates}, {summary.skipped_compatible} already compatible, "
                f"{summary.skipped_active} skipped as active{bkp_total}"
            )
        if summary.failed:
            print(
                f"session-sync chunk-events --repair: {len(summary.failed)} failed: "
                f"{'; '.join(summary.failed)}",
                file=sys.stderr,
            )
    return 1 if summary.failed else 0


def run_chunk_command(cfg: Config, args: argparse.Namespace) -> int:
    """Dispatch ``session-sync chunk-events``."""
    if args.restore is not None and args.repair:
        print(
            "session-sync chunk-events: --restore and --repair cannot be combined",
            file=sys.stderr,
        )
        return 2
    if args.restore is not None:
        return _run_restore(cfg, args)
    if args.repair:
        return _run_repair(cfg, args)

    if cfg.sync_protection.essential_only:
        msg = (
            "session-sync chunk-events: refused while sync.session_files=essential "
            "(essential publication excludes linked events.<n>.jsonl predecessor segments)"
        )
        if args.json:
            print(json.dumps({"error": msg, "chunked": 0}, indent=2))
        else:
            print(msg, file=sys.stderr)
        return 1

    session_state = _resolve_session_state_dir(cfg, args)
    threshold = int(args.threshold_mb * 1024 * 1024)
    max_chunk = int(args.max_chunk_mb * 1024 * 1024)
    fallback_tail = int(args.fallback_tail_mb * 1024 * 1024)
    backup_root = None if args.no_backup else resolve_backup_root(cfg.home, args.backup_dir)
    excluded_backup_roots = (session_state, cfg.compact_archive_root)
    dry_run = not args.apply

    def _run() -> ChunkSummary:
        return chunk_inactive_sessions(
            session_state,
            threshold_bytes=threshold,
            max_chunk_bytes=max_chunk,
            min_idle_seconds=args.min_idle_seconds,
            fallback_tail_bytes=fallback_tail,
            drop_noise_in_head=not args.keep_noise_in_head,
            backup_root=backup_root,
            excluded_backup_roots=excluded_backup_roots,
            session_ids=args.session,
            limit=args.limit,
            dry_run=dry_run,
            verbose=args.verbose,
        )

    if dry_run:
        summary = _run()
    else:
        lock_file = cfg.home / cfg.sync_lock_name
        with sync_lock(lock_file, timeout=cfg.sync_lock_timeout) as acquired:
            if not acquired:
                print(
                    "session-sync chunk-events: another sync holds the lock; skipping",
                    file=sys.stderr,
                )
                return 1
            summary = _run()

    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        mib = 1024 * 1024
        for res in summary.results:
            detail = f" ({res.reason})" if res.reason else ""
            if res.status == "chunked" and res.final_bytes is not None:
                segs = f", {len(res.segments)} segment(s)"
                bkp = f", backup {res.backup.compressed_bytes / mib:.1f} MiB" if res.backup else ""
                detail = f" -> {res.final_bytes / mib:.1f} MiB head{segs}{bkp}"
            print(
                f"  {res.status:<12} {res.session_id} {res.original_bytes / mib:8.1f} MiB{detail}"
            )
        if dry_run:
            backup_note = "no backup" if backup_root is None else f"backup dir: {backup_root}"
            print(
                f"session-sync chunk-events: {summary.candidates} session(s) would be "
                f"chunked, {summary.skipped_active} skipped as active ({backup_note}; "
                f"dry run; pass --apply to chunk)"
            )
        else:
            bkp_total = (
                f", {summary.backup_bytes / mib:.1f} MiB ZIP backup(s)"
                if summary.backup_bytes > 0
                else ""
            )
            print(
                f"session-sync chunk-events: chunked {summary.chunked}/{summary.candidates}, "
                f"{summary.bytes_before / mib:.1f} MiB -> {summary.bytes_after / mib:.1f} MiB "
                f"live head(s){bkp_total}"
            )
        if summary.failed:
            print(
                f"session-sync chunk-events: {len(summary.failed)} failed: "
                f"{'; '.join(summary.failed)}",
                file=sys.stderr,
            )
    return 1 if summary.failed else 0
