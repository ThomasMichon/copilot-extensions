"""Doctor command arguments, independent of repair execution machinery."""

from __future__ import annotations

import argparse


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    sp = sub.add_parser(
        "doctor",
        help="Diagnose (and with --fix, repair) worktree/session health: "
        "corrupt tracking records, empty session registries, stale "
        "status, orphaned empty session shells, cwd/path misalignment, "
        "and drop-in registry hygiene.",
    )
    sp.add_argument(
        "--fix",
        action="store_true",
        help="Apply non-destructive repairs (YAML integrity, "
        "registry/title backfill, stale status, selected creation setup). Default: "
        "report only.",
    )
    sp.add_argument(
        "--gc-sessions",
        action="store_true",
        dest="gc_sessions",
        help="With --fix, also delete empty (0-user-message) "
        "session-state shells and purge their session-store "
        "rows (destructive; guarded by age/lock/current/"
        "registered).",
    )
    sp.add_argument(
        "--prune-pivots",
        action="store_true",
        dest="prune_pivots",
        help="With --fix, also delete stale Picker pivot manifest "
        "files (duplicate/identity-mismatch/missing-target/"
        "invalid-entry) once a live, correct manifest for the "
        "same plugin already exists elsewhere in the registry "
        "(destructive; never touches an operator-authored or "
        "indeterminate manifest -- explicit opt-in, off by "
        "default even with --fix).",
    )
    sp.add_argument(
        "--apply-daemon-health",
        action="store_true",
        dest="apply_daemon_health",
        help="Apply the resident status-monitor daemon-health repair path "
        "(identity-bound duplicate/stale generation reap). Default: report only.",
    )
    sp.add_argument("--json", action="store_true", help="Emit the health report as JSON.")
    sp.add_argument("--agenda", metavar="WORKTREE_ID", help="Inspect one legacy agenda; --fix explicitly preserves and retires it.")
    for name in ("source-home", "export-home", "lane", "store-id", "operation-id"):
        sp.add_argument(f"--agenda-{name}")
    sp.add_argument("--agenda-expected-revision", type=int)
    sp.add_argument(
        "--recovery-report", metavar="REQUEST_JSON",
        help="Report only exact recovery inputs from a bounded request file; "
        "no discovery, repair, migration or ownership admission.",
    )
    sp.add_argument(
        "--guest-distribution", metavar="NAME",
        help="Inspect only the designated WSL guest/default. With --fix, register "
        "a verified named guest entry; never change the host default or repair records.",
    )
    from .tracking_yaml_repair import add_doctor_arguments
    add_doctor_arguments(sp)
    from . import orphaned_owner_repair
    orphaned_owner_repair.add_doctor_arguments(sp)
    from . import session_cwd_guard
    session_cwd_guard.add_doctor_arguments(sp)
    from . import ownership_doctor
    ownership_doctor.add_doctor_arguments(sp)
    from . import closeout_reconcile
    closeout_reconcile.add_doctor_arguments(sp)
    sp.add_argument(
        "--repair-machine-record", metavar="WORKTREE_ID",
        help="Read-only compatibility notice for retired machine-label repair; "
        "canonical naming is derived live, including with --fix.",
    )
    sp.add_argument(
        "--from-machine", metavar="NAME",
        help="Legacy label accepted by --repair-machine-record; no longer used for identity or writes.",
    )
    sp.add_argument(
        "--to-machine", metavar="KEY",
        help="Legacy target accepted by --repair-machine-record; never selects or relabels a record.",
    )
    sp.add_argument(
        "--repair-creation", metavar="WORKTREE_ID",
        help="Inspect only a cold worktree's retained New setup; --fix completes it.",
    )
    sp.add_argument(
        "--seed-id", metavar="ID",
        help="With --repair-creation: exact retained New identity; required with --fix.",
    )
    sp.add_argument(
        "--projection-budget",
        type=int,
        default=256,
        help="Maximum exact session projection relations to inspect (default: 256)",
    )
