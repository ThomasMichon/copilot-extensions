"""CLI argument parser and detached-runner argv builder for ``footprint migrate``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="worktree-manager footprint", allow_abbrev=False,
        description="Move durable state between the legacy and app install footprints.",
    )
    commands = root.add_subparsers(dest="command", required=True)
    leases = commands.add_parser("leases", allow_abbrev=False, help="preview stale POSIX writer lease cleanup")
    leases.add_argument("--confirm", help="prune the exact lease set from this preview")
    leases.add_argument("--owner-session", help="owner of confirmed stale lease cleanup")
    reconcile = commands.add_parser("reconcile", allow_abbrev=False, help=(
        "preview or confirm reconciliation of late writes from the legacy footprint"
    ))
    action = reconcile.add_mutually_exclusive_group()
    action.add_argument("--confirm", help="apply the exact preview fingerprint")
    action.add_argument("--settle", help="settle an interrupted write using its exact settlement fingerprint")
    reconcile.add_argument("--owner-session", help="owner of confirmed reconciliation")
    migrate = commands.add_parser("migrate", allow_abbrev=False, help=(
        "plan, apply or roll back the legacy to app-footprint migration (JSON output)"
    ))
    mode = migrate.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="read-only state map and refusals")
    mode.add_argument("--apply", action="store_true", help="migrate legacy to the app footprint")
    mode.add_argument("--rollback", action="store_true", help="return to the legacy footprint")
    mode.add_argument("--status", action="store_true", help=(
        "the detached runner's state, receipt and recent progress (read-only)"
    ))
    mode.add_argument("--settle-launch", action="store_true", help=(
        "release an uncertain detached launch once no runner for it is running"
    ))
    mode.add_argument("--repair-fence", action="store_true", help=(
        "preview quarantine of a provably orphaned migration fence"
    ))
    mode.add_argument("--restore-user-marketplace", action="store_true", help=(
        "idempotently restore pending user-global settings.json entries from the rollback ledger"
    ))
    mode.add_argument("--reapply-user-marketplace", action="store_true", help=(
        "idempotently reapply pending user-global settings.json stamps from the rollback undo journal on the new footprint"
    ))
    migrate.add_argument("--dry-run", action="store_true", help=(
        "preview --restore-user-marketplace or --reapply-user-marketplace outcomes without acquiring locks or modifying files"
    ))
    migrate.add_argument("--confirm-fence", help=(
        "quarantine only the fence with this exact --repair-fence preview fingerprint"
    ))
    migrate.add_argument("--owner-session", help=(
        "session that owns the maintenance record (default: COPILOT_AGENT_SESSION_ID)"
    ))
    migrate.add_argument("--drain-timeout", type=float, default=None, help=(
        "seconds to wait for processes holding migrated state to exit (default: 120)"
    ))
    migrate.add_argument("--footprint", type=Path, help=(
        "an already prepared footprint to stage applications from"
    ))
    migrate.add_argument("--source", help=(
        "repository to prepare the footprint from (default: the Manager's configured source)"
    ))
    migrate.add_argument("--ref", help="ref to prepare the footprint from (default: configured)")
    migrate.add_argument("--detach", action="store_true", help=(
        "run --apply or --rollback as a durable detached process; read it with --status"
    ))
    migrate.add_argument("--no-legacy-shims", action="store_true", help=(
        "do not install legacy-footprint forwarding shims after switching to the new footprint"
    ))
    migrate.add_argument("--runner-of", type=int, help=argparse.SUPPRESS)
    migrate.add_argument("--run-id", help=argparse.SUPPRESS)
    return root


def reconciliation(args: argparse.Namespace) -> int:
    import json

    from .footprint_reconciliation import reconcile

    settlement = args.settle is not None
    result = reconcile(Path.home(), args.settle if settlement else args.confirm, args.owner_session, settle=settlement)
    print(json.dumps(result, indent=2))
    return {"preview": 0, "reconciled": 0, "settled": 0, "refused": 2}.get(result["outcome"], 1)


def parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    command = parser()
    args = command.parse_args(argv)
    if args.command != "migrate":
        return args
    user_mp_flag = (
        "--restore-user-marketplace" if getattr(args, "restore_user_marketplace", False)
        else "--reapply-user-marketplace" if getattr(args, "reapply_user_marketplace", False)
        else None
    )
    if user_mp_flag is not None:
        bad_opts = [
            flag for flag, present in (
                ("--footprint", args.footprint is not None),
                ("--source", bool(args.source)),
                ("--ref", bool(args.ref)),
                ("--no-legacy-shims", bool(args.no_legacy_shims)),
                ("--drain-timeout", args.drain_timeout is not None),
                ("--confirm-fence", args.confirm_fence is not None),
            ) if present
        ]
        if bad_opts:
            command.error(f"{user_mp_flag} does not accept migration options: {', '.join(bad_opts)}")
    if args.drain_timeout is None:
        args.drain_timeout = 120.0
    if not 0 <= args.drain_timeout <= 3600:
        command.error("--drain-timeout must be seconds in [0, 3600]")
    if (args.detach or args.runner_of is not None) and not (args.apply or args.rollback):
        command.error("--detach applies to --apply or --rollback")
    if args.detach and args.runner_of is not None:
        command.error("--detach starts a runner; it cannot be one")
    if args.footprint is not None and (args.source or args.ref):
        command.error("--footprint is already prepared; --source and --ref prepare one")
    if args.confirm_fence is not None and not args.repair_fence:
        command.error("--confirm-fence applies to --repair-fence")
    if getattr(args, "dry_run", False) and user_mp_flag is None:
        command.error("--dry-run applies to --restore-user-marketplace or --reapply-user-marketplace")
    return args


def runner_arguments(args: argparse.Namespace, owner: str) -> list[str]:
    """The runner's arguments, with local paths anchored here: it runs elsewhere."""
    from .source_config import absolute_local_source

    arguments = ["--apply" if args.apply else "--rollback", "--owner-session", owner,
                 "--drain-timeout", str(args.drain_timeout)]
    if args.footprint is not None:
        arguments += ["--footprint", str(args.footprint.absolute())]
    if args.source is not None:
        arguments += ["--source", absolute_local_source(args.source)]
    if args.ref is not None:
        arguments += ["--ref", args.ref]
    if args.no_legacy_shims:
        arguments.append("--no-legacy-shims")
    return arguments


def inspection(home: Path, args: argparse.Namespace) -> dict[str, Any] | None:
    if getattr(args, "restore_user_marketplace", False):
        from ._promoted_user_settings_rollback import (
            UserSettingsRollbackError,
            preview_user_global_marketplace_rollback,
            rollback_user_global_marketplace_serialized,
        )

        if getattr(args, "dry_run", False):
            try:
                preview = preview_user_global_marketplace_rollback(home)
            except (UserSettingsRollbackError, OSError) as exc:
                return {
                    "outcome": "failed",
                    "dryRun": True,
                    "userGlobalRollback": {"status": "error", "results": [], "errors": [{"error": str(exc)}]},
                }
            status = preview.get("status")
            outcome = (
                "preview"
                if status in ("preview", "ok", "unchanged")
                else ("refused" if status == "skipped_standing_new_footprint" else "partial")
            )
            return {"outcome": outcome, "dryRun": True, "userGlobalRollback": preview}
        try:
            report = rollback_user_global_marketplace_serialized(
                home, owner_session=getattr(args, "owner_session", None),
            )
        except (UserSettingsRollbackError, OSError) as exc:
            return {
                "outcome": "failed",
                "userGlobalRollback": {"status": "error", "results": [], "errors": [{"error": str(exc)}]},
            }
        status = report.get("status")
        outcome = (
            "restored"
            if status in ("ok", "unchanged")
            else ("refused" if status in ("skipped_standing_new_footprint", "maintenance_active") else "failed")
        )
        return {"outcome": outcome, "userGlobalRollback": report}
    if getattr(args, "reapply_user_marketplace", False):
        from ._promoted_user_settings_rollback import UserSettingsRollbackError
        from ._promoted_user_settings_rollback_undo import (
            preview_user_marketplace_reapply,
            reapply_user_marketplace_serialized,
        )

        if getattr(args, "dry_run", False):
            try:
                preview = preview_user_marketplace_reapply(home)
            except (UserSettingsRollbackError, OSError) as exc:
                return {
                    "outcome": "failed",
                    "dryRun": True,
                    "userGlobalRestamped": {"status": "error", "results": [], "errors": [{"error": str(exc)}]},
                }
            status = preview.get("status")
            outcome = (
                "preview"
                if status in ("preview", "ok", "unchanged")
                else ("refused" if status == "skipped_standing_legacy_footprint" else "partial")
            )
            return {"outcome": outcome, "dryRun": True, "userGlobalRestamped": preview}
        try:
            report = reapply_user_marketplace_serialized(
                home, owner_session=getattr(args, "owner_session", None),
            )
        except (UserSettingsRollbackError, OSError) as exc:
            return {
                "outcome": "failed",
                "userGlobalRestamped": {"status": "error", "results": [], "errors": [{"error": str(exc)}]},
            }
        status = report.get("status")
        outcome = (
            "reapplied"
            if status in ("ok", "unchanged")
            else ("refused" if status in ("skipped_standing_legacy_footprint", "maintenance_active") else "failed")
        )
        return {"outcome": outcome, "userGlobalRestamped": report}
    if args.repair_fence:
        from .footprint_fence_repair import repair

        return repair(home, args.confirm_fence, args.owner_session)
    if args.status or args.settle_launch:
        from . import footprint_migration_detach as detached

        return detached.status(home) if args.status else detached.settle(home)
    return None


def exit_code(result: dict[str, Any]) -> int:
    outcome = result.get("outcome")
    if result.get("mode") in ("plan", "status") or outcome in (
        "applied", "rolled-back", "detached", "launch-settled", "preview", "repaired", "restored", "reapplied",
    ):
        return 0
    return {"refused": 2, "stopped-before-copy": 3}.get(str(outcome), 1)
