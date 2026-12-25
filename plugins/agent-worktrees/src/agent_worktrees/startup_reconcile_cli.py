"""CLI entry point for ``agent-worktrees startup-reconcile``."""

from __future__ import annotations

import argparse
from typing import Any

from . import config as cfg
from . import output, startup_reconcile


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-worktrees startup-reconcile",
        description=(
            "Detect ungracefully terminated local sessions (recovery_candidate) and/or "
            "reconcile opt-in auto-embody startup policies on login. Defaults to a safe "
            "dry-run preview unless --apply is passed."
        ),
    )
    parser.add_argument(
        "--detect-crash",
        action="store_true",
        help="Run evidence-only recovery_candidate crash detection before startup reconciliation",
    )
    parser.add_argument(
        "--detect-only",
        action="store_true",
        help="Run only evidence-only crash detection without startup policy reconciliation",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist recovery_candidate updates and launch eligible auto-embody worktrees "
        "(without --apply, runs in dry-run preview mode)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicitly preview without mutating sidecars or launching sessions (default)",
    )
    parser.add_argument(
        "--epoch",
        default="",
        help="Current host boot epoch identifier used for crash evidence and per-boot idempotency",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow auto-embody even if this worktree was already reconciled in --epoch",
    )
    parser.add_argument(
        "--stagger",
        type=float,
        default=startup_reconcile.DEFAULT_STAGGER_SECONDS,
        help="Delay in seconds between consecutive auto-embody launches (default: 2.0)",
    )
    parser.add_argument(
        "--max-launches",
        type=int,
        default=None,
        help="Maximum number of auto-embody launches to execute in this pass",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def run_startup_reconcile(argv: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.apply and args.dry_run:
        output.err("Pass either --apply or --dry-run, not both.")
        return 2
    if args.stagger < 0:
        output.err("--stagger must be non-negative.")
        return 2
    if args.max_launches is not None and args.max_launches < 0:
        output.err("--max-launches must be non-negative.")
        return 2

    dry_run = not args.apply
    resolved_epoch = str(args.epoch or "").strip() or startup_reconcile.resolve_local_boot_epoch()
    if args.apply and not args.detect_only and not resolved_epoch and not args.force:
        msg = (
            "Could not determine local boot epoch for per-boot idempotency; "
            "pass --epoch or --force to apply startup reconciliation."
        )
        if args.json:
            output._json_output({"ok": False, "dry_run": False, "epoch": "", "error": msg})
        else:
            output.err(msg)
        return 1

    tracking_dir = cfg.tracking_dir()
    payload: dict[str, Any] = {"ok": True, "dry_run": dry_run, "epoch": resolved_epoch}

    crash_report = None
    if args.detect_crash or args.detect_only:
        crash_report = startup_reconcile.detect_recovery_candidates(
            tracking_dir,
            current_epoch=resolved_epoch,
            dry_run=dry_run,
        )
        payload["crash_detection"] = crash_report.to_dict()

    reconcile_report = None
    if not args.detect_only:
        reconcile_report = startup_reconcile.reconcile_startup_policies(
            tracking_dir,
            current_epoch=resolved_epoch,
            dry_run=dry_run,
            force=args.force,
            stagger_seconds=args.stagger,
            max_launches=args.max_launches,
        )
        payload["reconcile"] = reconcile_report.to_dict()
        if reconcile_report.failed:
            payload["ok"] = False

    if args.json:
        output._json_output(payload)
    else:
        mode_label = "DRY-RUN" if dry_run else "APPLY"
        if crash_report is not None:
            print(
                f"[{mode_label}] Crash detection: {len(crash_report.flagged)} flagged, "
                f"{len(crash_report.cleared)} cleared, {len(crash_report.unknown)} unknown."
            )
        if reconcile_report is not None:
            print(
                f"[{mode_label}] Startup reconcile: {len(reconcile_report.launched)} launched, "
                f"{len(reconcile_report.pending_auth)} pending_auth, "
                f"{len(reconcile_report.reopen_tab_candidates)} reopen-tab, "
                f"{len(reconcile_report.failed)} failed."
            )
    return 0 if payload["ok"] else 1
