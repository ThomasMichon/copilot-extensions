"""CLI for manual checkout dehydration: ``dehydrate``, ``rehydrate`` and ``hydration``."""

from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any

from . import config as cfg
from . import output


def add_parsers(sub: Any) -> None:
    for name, help_text in (
        ("dehydrate", "Store a clean, inactive managed checkout and remove its files (manual)"),
        ("rehydrate", "Restore a dehydrated checkout at its original path on its recorded branch"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("worktree_id", nargs="?")
        if name == "dehydrate":
            p.add_argument("--plan", action="store_true", help="Check admission only; change nothing")
            p.add_argument(
                "--automatic", action="store_true",
                help="Enforce project checkout_dehydration.mode == automatic before and under removal locks",
            )
            p.add_argument(
                "--paired", action="store_true",
                help="Also dehydrate a paired knowledge sibling under joint pair admission",
            )
        p.add_argument("--capabilities", action="store_true")
        p.add_argument("--json", action="store_true")
    p = sub.add_parser("hydration", help="Reconcile interrupted dehydration or recover tracking from the catalog")
    effects = p.add_mutually_exclusive_group(required=False)
    effects.add_argument("--reconcile", metavar="WORKTREE_ID", help="Settle one interrupted transition")
    effects.add_argument("--recover", action="store_true", help="Report records reconstructable from the catalog")
    effects.add_argument(
        "--release-recovery-hold", metavar="WORKTREE_ID",
        help="Accept a recovered record once its relationships are reconciled",
    )
    effects.add_argument(
        "--run-pending", action="store_true",
        help="One bounded automatic-dehydration pass (resident maintenance); policy-gated",
    )
    effects.add_argument(
        "--hold", metavar="WORKTREE_ID",
        help="Persist a per-worktree dehydration hold (requires --reason)",
    )
    effects.add_argument(
        "--clear-hold", metavar="WORKTREE_ID",
        help="Remove a per-worktree dehydration hold",
    )
    effects.add_argument(
        "--policy", action="store_true",
        help="Report the machine-local automatic/manual dehydration policy",
    )
    effects.add_argument(
        "--set-mode", choices=("manual", "automatic"),
        help="Set machine-local checkout_dehydration.mode to manual or automatic",
    )
    p.add_argument("--reason", help="With --hold, the visible reason for retaining the checkout")
    p.add_argument("-n", "--dry-run", action="store_true", help="Preview --hold, --clear-hold or --set-mode without writing")
    p.add_argument("--apply", action="store_true", help="With --recover, write reconstructable held records")
    p.add_argument("--capabilities", action="store_true")
    p.add_argument("--json", action="store_true")


def _emit(args: argparse.Namespace, payload: dict[str, Any]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
        return
    if "entries" in payload:
        for item in payload["entries"]:
            print(f"{item.get('worktree_id')}: {item.get('verdict')} {item.get('reason', '')}".rstrip())
        return
    if payload.get("dry_run"):
        if payload.get("would_hold"):
            hold = payload.get("hold") or {}
            print(f"{payload.get('worktree_id')}: dry-run would hold ({hold.get('reason', '')})".rstrip())
            return
        if "would_clear" in payload:
            action = "would clear hold" if payload["would_clear"] else "no hold to clear"
            print(f"{payload.get('worktree_id')}: dry-run {action}")
            return
        if "mode" in payload and "key" in payload:
            print(f"{payload['key']}: dry-run {payload.get('current_mode', '?')} -> {payload['mode']}")
            return
    if "held" in payload:
        hold = payload.get("hold") or {}
        if payload["held"]:
            print(f"{payload.get('worktree_id')}: held ({hold.get('reason', '')})".rstrip())
        else:
            print(f"{payload.get('worktree_id')}: hold cleared")
        return
    if "mode" in payload and "key" in payload:
        print(f"{payload['key']}: {payload['mode']}")
        return
    state = payload.get("state") or ("admissible" if payload.get("admissible") else "?")
    detail = payload.get("reconciled") or payload.get("reason") or ""
    print(f"{payload.get('worktree_id')}: {state} {detail}".rstrip())


def _run_dehydrate(
    worktree_id: str,
    config: Any,
    *,
    automatic: bool,
    paired: bool,
) -> dict[str, Any]:
    from . import checkout_hydration as hydration
    from . import checkout_hydration_auto as auto_hydration
    from . import paired_cleanup, sessions, tracking

    def _policy_gate(repo_name: str | None) -> str | None:
        if not automatic:
            return None
        if auto_hydration.policy_mode(repo_name) != auto_hydration.MODE_AUTOMATIC:
            return "policy-manual"
        return None

    if automatic and _policy_gate(config.repo_name) is not None:
        raise hydration.HydrationRefused(
            "policy-manual",
            f"automatic dehydration is disabled for {config.repo_name} (checkout_dehydration.mode != automatic)",
        )
    harness_ledger = hydration._ledger(worktree_id, config)
    harness_record = tracking.load_record(harness_ledger) if paired and harness_ledger.exists() else None
    pair_claim = (
        harness_record.pair_claim_ref
        if (
            paired
            and harness_record is not None
            and harness_record.pair_kind == "worktree"
            and harness_record.pair_role == "harness"
        )
        else None
    )
    if pair_claim is None or not pair_claim.project or not pair_claim.worktree_id:
        return hydration.dehydrate(
            worktree_id,
            config,
            final_check=(lambda: _policy_gate(config.repo_name)) if automatic else None,
        )

    assert harness_record is not None
    # Validate BOTH members, policies, reciprocal pair identity, and admission plans
    # BEFORE removing either checkout so a companion refusal never leaves a half-dehydrated pair.
    pair_config = cfg.load_project_config(pair_claim.project)
    if automatic and _policy_gate(pair_config.repo_name) is not None:
        raise hydration.HydrationRefused(
            "policy-manual",
            f"automatic dehydration is disabled for paired project {pair_config.repo_name}",
        )
    sibling_ledger = hydration._ledger(pair_claim.worktree_id, pair_config)
    sibling_record = tracking.load_record(sibling_ledger)
    sibling_back = sibling_record.pair_claim_ref
    if (
        sibling_record.pair_id != harness_record.pair_id
        or sibling_record.pair_role != "knowledge"
        or sibling_record.pair_kind != "worktree"
        or sibling_back is None
        or sibling_back.project != harness_record.repo
        or sibling_back.worktree_id != harness_record.worktree_id
    ):
        raise hydration.HydrationRefused(
            "pair-mismatch",
            f"paired companion {pair_claim.project}/{pair_claim.worktree_id} does not reciprocally match {worktree_id}",
        )

    def _joint_final_check() -> str | None:
        if automatic:
            if _policy_gate(config.repo_name) is not None or _policy_gate(pair_config.repo_name) is not None:
                return "policy-manual"
        if auto_hydration.entry_lease_pending(harness_ledger) or auto_hydration.entry_lease_pending(sibling_ledger):
            return "entry-pending"
        try:
            fresh_harness = tracking.load_record(harness_ledger)
            verdict = sessions.verify_worktree_active(fresh_harness, strict=True)
            if not getattr(verdict, "probes_ok", False):
                return "probes-unavailable"
            if getattr(verdict, "active", False) or getattr(verdict, "mux_live", False):
                return "live-session"
        except Exception:
            return "record-unreadable"
        return None

    with paired_cleanup.admit_joint_dehydration(harness_record, sibling_record):
        # Plan both members upfront before any destructive checkout removal.
        hydration.plan(worktree_id, config)
        hydration.plan(pair_claim.worktree_id, pair_config)
        # Dehydrate the knowledge companion FIRST while the harness checkout is still intact
        # (and re-verified inactive inside _joint_final_check), then dehydrate the harness.
        pair_result = hydration.dehydrate(
            pair_claim.worktree_id,
            pair_config,
            final_check=_joint_final_check,
        )
        result = hydration.dehydrate(
            worktree_id,
            config,
            final_check=_joint_final_check,
        )
    return {**result, "paired": pair_result}


def cmd_hydration(args: argparse.Namespace) -> int:
    from yaml import YAMLError

    from . import checkout_hydration as hydration
    from . import checkout_hydration_controls as controls
    from . import git_ops

    if args.capabilities:
        print(json.dumps(hydration.capabilities(), sort_keys=True))
        return 0
    try:
        config = cfg.load_config()
        if args.command == "dehydrate":
            if not args.worktree_id:
                raise hydration.HydrationRefused("invalid-id", "dehydrate requires an exact worktree ID")
            if args.plan:
                result = hydration.plan(args.worktree_id, config)
            else:
                result = _run_dehydrate(
                    args.worktree_id,
                    config,
                    automatic=bool(getattr(args, "automatic", False)),
                    paired=bool(getattr(args, "paired", False)),
                )
        elif args.command == "rehydrate":
            if not args.worktree_id:
                raise hydration.HydrationRefused("invalid-id", "rehydrate requires an exact worktree ID")
            result = hydration.rehydrate(args.worktree_id, config)
        elif getattr(args, "dry_run", False) and not (
            getattr(args, "hold", None) or getattr(args, "clear_hold", None) or getattr(args, "set_mode", None)
        ):
            raise hydration.HydrationRefused(
                "usage", "--dry-run is supported only with --hold, --clear-hold or --set-mode",
            )
        elif args.reconcile:
            result = hydration.reconcile(args.reconcile, config)
        elif args.recover:
            result = hydration.recover(config, apply=args.apply)
        elif args.release_recovery_hold:
            result = hydration.release_recovery_hold(args.release_recovery_hold, config)
        elif getattr(args, "run_pending", False):
            from . import checkout_hydration_auto

            result = {"schema": hydration.SCHEMA, **checkout_hydration_auto.run_pending(config)}
        elif getattr(args, "hold", None):
            result = controls.set_hold(args.hold, args.reason, config, dry_run=bool(getattr(args, "dry_run", False)))
        elif getattr(args, "clear_hold", None):
            result = controls.clear_hold(args.clear_hold, config, dry_run=bool(getattr(args, "dry_run", False)))
        elif getattr(args, "policy", False):
            result = controls.policy_status(config)
        elif getattr(args, "set_mode", None):
            result = controls.set_policy_mode(args.set_mode, config, dry_run=bool(getattr(args, "dry_run", False)))
        else:
            raise hydration.HydrationRefused(
                "usage",
                "hydration needs --reconcile, --recover, --release-recovery-hold, --run-pending, "
                "--hold, --clear-hold, --policy or --set-mode",
            )
        _emit(args, result)
        held = result.get("state") == "hold" or any(e.get("verdict") == "hold" for e in result.get("entries", []))
        return 2 if held else 0
    except hydration.HydrationRefused as exc:
        payload = {"schema": hydration.SCHEMA, "complete": False, **exc.to_dict()}
    except (ValueError, OSError, RuntimeError, git_ops.GitError, YAMLError, subprocess.TimeoutExpired) as exc:
        payload = {"schema": hydration.SCHEMA, "complete": False, "code": "error", "error": str(exc)}
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True, default=str))
    else:
        output.err(f"{args.command} refused ({payload['code']}): {payload['error']}")
    return 1
