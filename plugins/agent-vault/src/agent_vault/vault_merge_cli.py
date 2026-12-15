"""CLI subcommands for KeePassXC conflict-safe backup and merge."""

from __future__ import annotations

import json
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


def cmd_vault_backup(args: Any) -> int:
    try:
        kpdb = _resolve_kpdb(args)
        backup = kdbx_merge.snapshot_backup(
            kpdb,
            backup_dir=Path(args.backup_dir) if args.backup_dir else None,
            keep=args.keep,
        )
    except (OSError, ValueError) as exc:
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
        else:
            from .terminal_input import _has_controlling_tty, _read_password_from_tty

            if _has_controlling_tty():
                password = _read_password_from_tty(f"Master password for {kpdb.name}: ")

    report = kdbx_merge.reconcile_conflicts(
        backend._cli_path,
        kpdb,
        password,
        apply=args.apply,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        archive_dir=Path(args.archive_dir) if args.archive_dir else None,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        state = report["state"]
        count = len(report["conflicts"])
        print(f"Vault conflict check ({kpdb.name}): {state} ({count} conflict copy/copies)")
        for item in report["conflicts"]:
            print(f"  - {item}")
    if report["state"] in ("clean", "merged"):
        return 0
    if report["state"] in ("conflicts-detected", "locked"):
        return 2
    return 1


def register(vault_sub: Any) -> None:
    bp = vault_sub.add_parser(
        "backup",
        help="Take a local owner-private backup snapshot of the KeePass database",
    )
    bp.add_argument("--kpdb", help="Explicit KeePass database path (overrides configured vault)")
    bp.add_argument("--backup-dir", help="Override local backup directory")
    bp.add_argument("--keep", type=int, default=kdbx_merge.DEFAULT_BACKUP_KEEP, help="Number of snapshots to retain")
    bp.add_argument("--json", action="store_true", help="Emit JSON output")
    bp.set_defaults(func=cmd_vault_backup)

    mp = vault_sub.add_parser(
        "merge-conflicts",
        help="Detect and optionally merge cloud-sync conflict copies via keepassxc-cli merge",
    )
    mp.add_argument("--kpdb", help="Explicit KeePass database path (overrides configured vault)")
    mp.add_argument("--apply", action="store_true", help="Back up target, merge conflicts, and archive merged copies")
    mp.add_argument("--password-stdin", action="store_true", help="Read vault master password from stdin")
    mp.add_argument("--backup-dir", help="Override local backup directory")
    mp.add_argument("--archive-dir", help="Override local merged-conflicts archive directory")
    mp.add_argument("--json", action="store_true", help="Emit JSON output")
    mp.set_defaults(func=cmd_vault_merge_conflicts)
