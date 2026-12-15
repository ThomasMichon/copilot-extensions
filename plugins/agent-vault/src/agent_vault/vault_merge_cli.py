"""CLI subcommands for KeePassXC conflict-safe backup and merge."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import config, kdbx_merge
from .keepassxc import KeePassXCBackend


def _resolve_kpdb(args: Any) -> Path:
    explicit = getattr(args, "kpdb", None)
    if explicit:
        return Path(explicit).expanduser()
    resolved = config.resolve_context()
    if not resolved.kpdb:
        raise ValueError("No KeePass database configured for this vault")
    return Path(resolved.kpdb).expanduser()


def _is_agent_session() -> bool:
    return bool(os.environ.get("COPILOT_AGENT_SESSION_ID", "").strip())


def _print_human_report(kpdb: Path, report: dict[str, Any]) -> None:
    state = report["state"]
    conflicts = report.get("conflicts") or []
    ambiguous = report.get("ambiguous_candidates") or []
    print(f"Vault conflict check ({kpdb.name}): {state} ({len(conflicts)} conflict copy/copies)")
    if report.get("detail"):
        print(f"  Detail: {report['detail']}")
    for item in conflicts:
        print(f"  - conflict: {item}")
    for item in ambiguous:
        print(f"  - ambiguous sibling (pass --source to merge): {item}")
    for row in report.get("results") or []:
        status = "OK" if row.get("ok") else "FAILED"
        print(f"  [{status}] {row.get('source')}: {row.get('detail', '')}")
        backup_path = row.get("backup_path")
        if backup_path:
            print(f"    backup: {backup_path}")
        if not row.get("ok"):
            if row.get("restored_from_backup"):
                print("    recovery: target restored from backup")
            elif backup_path:
                print(
                    "    WARNING: backup restore failed; target may need manual recovery from "
                    f"{backup_path}"
                )
        if row.get("archived_to"):
            print(f"    archived: {row['archived_to']}")
        if row.get("recovery_path"):
            print(f"    unmerged recovery copy: {row['recovery_path']}")
        if row.get("archive_error"):
            print(f"    archive issue: {row['archive_error']}")


def cmd_vault_backup(args: Any) -> int:
    try:
        kpdb = _resolve_kpdb(args)
        backup_dir = Path(args.backup_dir) if args.backup_dir else None
        if getattr(args, "dry_run", False):
            plan = kdbx_merge.plan_snapshot_backup(kpdb, backup_dir=backup_dir, keep=args.keep)
            if args.json:
                print(json.dumps(plan, indent=2))
            else:
                prune = plan["would_prune"]
                print(
                    f"[DRY-RUN] Would snapshot {kpdb} into {plan['backup_dir']} "
                    f"(keep={plan['keep']}, prune={len(prune)} snapshot(s))"
                )
                for stale in prune:
                    print(f"  - would prune: {stale}")
            return 0
        backup = kdbx_merge.snapshot_backup(kpdb, backup_dir=backup_dir, keep=args.keep)
    except (OSError, ValueError, PermissionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    payload = {"target": str(kpdb), "backup_path": str(backup)}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Backup written: {backup}")
    return 0


def cmd_vault_merge_conflicts(args: Any) -> int:
    try:
        kpdb = _resolve_kpdb(args)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    backend = KeePassXCBackend()
    password: str | None = None
    if args.apply:
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        elif not _is_agent_session():
            from .terminal_input import _has_controlling_tty, _read_password_from_tty

            if _has_controlling_tty():
                password = _read_password_from_tty(f"Master password for {kpdb.name}: ")

    explicit_sources = [Path(s) for s in (getattr(args, "sources", None) or [])]
    report = kdbx_merge.reconcile_conflicts(
        backend._cli_path,
        kpdb,
        password,
        apply=args.apply,
        sources=explicit_sources or None,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        archive_dir=Path(args.archive_dir) if args.archive_dir else None,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human_report(kpdb, report)
    if report["state"] in ("clean", "merged"):
        return 0
    if report["state"] in ("conflicts-detected", "ambiguous-candidates", "locked"):
        return 2
    return 1


def register(vault_sub: Any) -> None:
    bp = vault_sub.add_parser(
        "backup",
        help="Take a local owner-private backup snapshot of the KeePass database",
    )
    bp.add_argument("--kpdb", help="Explicit KeePass database path (overrides configured vault)")
    bp.add_argument("--backup-dir", help="Override local backup directory")
    bp.add_argument(
        "--keep",
        type=int,
        default=kdbx_merge.DEFAULT_BACKUP_KEEP,
        help="Number of snapshots to retain",
    )
    bp.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview planned snapshot and retention pruning without modifying files",
    )
    bp.add_argument("--json", action="store_true", help="Emit JSON output")
    bp.set_defaults(func=cmd_vault_backup)

    mp = vault_sub.add_parser(
        "merge-conflicts",
        help="Detect and optionally merge cloud-sync conflict copies via keepassxc-cli merge",
    )
    mp.add_argument("--kpdb", help="Explicit KeePass database path (overrides configured vault)")
    mp.add_argument(
        "--source",
        dest="sources",
        action="append",
        help=(
            "Explicit conflict/sibling database to merge "
            "(required for ambiguous <stem>-<HOST>.kdbx copies)"
        ),
    )
    mp.add_argument(
        "--apply",
        action="store_true",
        help="Back up target, merge conflicts, and archive merged copies",
    )
    mp.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read vault master password from stdin",
    )
    mp.add_argument("--backup-dir", help="Override local backup directory")
    mp.add_argument("--archive-dir", help="Override local merged-conflicts archive directory")
    mp.add_argument("--json", action="store_true", help="Emit JSON output")
    mp.set_defaults(func=cmd_vault_merge_conflicts)
