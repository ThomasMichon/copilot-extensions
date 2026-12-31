"""CLI registration and dispatch for ``session-sync rotate-events``."""

from __future__ import annotations

import argparse
import json
import math
import sys

from agent_logger import sessions
from agent_logger.config import Config
from agent_logger.sync.events_rotate import (
    DEFAULT_MIN_IDLE_SECONDS,
    DEFAULT_THRESHOLD_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    RotateSummary,
    rotate_inactive_sessions,
)
from agent_logger.sync.lock import sync_lock


def _finite_float(text: str, *, allow_zero: bool) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        bound = "a finite number >= 0" if allow_zero else "a finite number > 0"
        raise argparse.ArgumentTypeError(f"must be {bound}: {text!r}")
    return value


def _positive_float(text: str) -> float:
    return _finite_float(text, allow_zero=False)


def _non_negative_float(text: str) -> float:
    return _finite_float(text, allow_zero=True)


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0: {text!r}")
    return value


def register_rotate_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``session-sync rotate-events`` subcommand."""
    p = sub.add_parser(
        "rotate-events",
        help="have Copilot rotate oversized events.jsonl logs of inactive sessions "
        "(dry run unless --apply)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="rotate eligible sessions; without it, only list them",
    )
    p.add_argument(
        "--threshold-mb",
        type=_positive_float,
        default=DEFAULT_THRESHOLD_BYTES / (1024 * 1024),
        help="rotate logs at or above this size in MiB (default: 100)",
    )
    p.add_argument(
        "--min-idle-seconds",
        type=_non_negative_float,
        default=DEFAULT_MIN_IDLE_SECONDS,
        help="skip logs written more recently than this (default: 1800)",
    )
    p.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="seconds allowed per session (default: 300)",
    )
    p.add_argument(
        "--session",
        action="append",
        default=None,
        help="limit to this session ID (repeatable)",
    )
    p.add_argument("--limit", type=_positive_int, default=None, help="rotate at most N sessions")
    p.add_argument("--json", action="store_true", help="emit JSON summary")
    p.add_argument("--verbose", action="store_true", help="per-session progress on stderr")


def run_rotate_command(cfg: Config, args: argparse.Namespace) -> int:
    """Dispatch ``session-sync rotate-events``."""
    session_state = cfg.sync_source / sessions.SESSION_STATE_SUBDIR
    threshold = int(args.threshold_mb * 1024 * 1024)
    dry_run = not args.apply

    def _run() -> RotateSummary:
        return rotate_inactive_sessions(
            session_state,
            threshold_bytes=threshold,
            min_idle_seconds=args.min_idle_seconds,
            timeout=args.timeout,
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
                    "session-sync rotate-events: another sync holds the lock; skipping",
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
            print(
                f"  {res.status:<12} {res.session_id} {res.original_bytes / mib:8.1f} MiB{detail}"
            )
        if dry_run:
            print(
                f"session-sync rotate-events: {summary.candidates} session(s) would be "
                f"rotated, {summary.skipped_active} skipped as active "
                f"(dry run; pass --apply to rotate)"
            )
        else:
            print(
                f"session-sync rotate-events: rotated {summary.rotated}/{summary.candidates}, "
                f"declined by runtime {summary.declined}, "
                f"{summary.bytes_before / mib:.1f} MiB -> {summary.bytes_after / mib:.1f} MiB "
                f"for rotated logs"
            )
        if summary.failed:
            print(
                f"session-sync rotate-events: {len(summary.failed)} failed: "
                f"{'; '.join(summary.failed)}",
                file=sys.stderr,
            )
    return 1 if summary.failed else 0
