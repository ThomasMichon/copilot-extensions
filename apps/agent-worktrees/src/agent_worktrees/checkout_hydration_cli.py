"""CLI for manual checkout dehydration: ``dehydrate``, ``rehydrate`` and ``hydration``."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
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
        elif name == "rehydrate":
            p.add_argument(
                "--paired", action="store_true",
                help="Restore the worktree plus any paired sibling and run pair preparation for entry",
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
    plan_only: bool = False,
) -> dict[str, Any]:
    from . import checkout_hydration as hydration
    from . import checkout_hydration_auto as auto_hydration
    from . import paired_cleanup, tracking, tracking_lookup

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
    expected_harness_gen = (
        auto_hydration.current_entry_generation(harness_ledger) if automatic else None
    )
    _harness_anchor, harness_root = hydration._repo(config)
    initial_harness = tracking.load_record(harness_ledger) if paired and harness_ledger.exists() else None
    declares_worktree_pair = (
        paired
        and initial_harness is not None
        and any((
            initial_harness.pair_id,
            initial_harness.pair_role,
            initial_harness.pair_ref,
            initial_harness.pair_kind,
        ))
        and not (initial_harness.pair_kind == "anchor" and initial_harness.pair_role == "harness")
    )
    pair_claim = (
        initial_harness.pair_claim_ref
        if (
            declares_worktree_pair
            and initial_harness is not None
            and initial_harness.pair_kind == "worktree"
            and initial_harness.pair_role == "harness"
        )
        else None
    )
    if declares_worktree_pair and (
        pair_claim is None or not pair_claim.project or not pair_claim.worktree_id
    ):
        raise hydration.HydrationRefused(
            "pair-mismatch",
            f"worktree {worktree_id} declares a pair without a usable qualified pair_ref",
        )
    if pair_claim is None or not pair_claim.project or not pair_claim.worktree_id:
        if plan_only:
            with hydration._locked(harness_ledger, harness_root):
                if automatic and _policy_gate(config.repo_name) is not None:
                    raise hydration.HydrationRefused(
                        "policy-manual",
                        f"automatic dehydration is disabled for {config.repo_name}",
                    )
                if automatic:
                    entry_refusal = auto_hydration.automatic_entry_refusal(
                        harness_ledger, expected_generation=expected_harness_gen,
                    )
                    if entry_refusal is not None:
                        raise hydration.HydrationRefused(
                            entry_refusal, "automatic dehydration superseded by entry",
                        )
                return hydration.inspect_or_already_dehydrated_locked(
                    worktree_id, config, reconcile_existing=False,
                )
        if not automatic:
            return hydration.dehydrate(worktree_id, config)
        marker, generation = auto_hydration.arm_automatic_generation(
            harness_ledger, expected_generation=expected_harness_gen,
        )
        try:
            return hydration.dehydrate(
                worktree_id,
                config,
                final_check=auto_hydration._final_check(
                    marker, generation, harness_ledger, repo_name=config.repo_name,
                ),
            )
        finally:
            auto_hydration.release_automatic_generation(marker, generation)

    pair_config = cfg.load_project_config(pair_claim.project)
    sibling_ledger = hydration._ledger(pair_claim.worktree_id, pair_config)
    expected_sibling_gen = (
        auto_hydration.current_entry_generation(sibling_ledger) if automatic else None
    )
    _sibling_anchor, sibling_root = hydration._repo(pair_config)

    armed: list[tuple[Any, str]] = []

    def _joint_final_check() -> str | None:
        if automatic:
            if _policy_gate(config.repo_name) is not None or _policy_gate(pair_config.repo_name) is not None:
                return "policy-manual"
            if len(armed) == 2:
                h_refusal = auto_hydration._final_check(
                    armed[0][0], armed[0][1], harness_ledger, repo_name=config.repo_name,
                )()
                if h_refusal is not None:
                    return h_refusal
                s_refusal = auto_hydration._final_check(
                    armed[1][0], armed[1][1], sibling_ledger, repo_name=pair_config.repo_name,
                )()
                if s_refusal is not None:
                    return s_refusal
                return None
            h_entry = auto_hydration.automatic_entry_refusal(
                harness_ledger, expected_generation=expected_harness_gen,
            )
            if h_entry is not None:
                return h_entry
            s_entry = auto_hydration.automatic_entry_refusal(
                sibling_ledger, expected_generation=expected_sibling_gen,
            )
            if s_entry is not None:
                return s_entry
        try:
            fresh_harness = tracking.load_record(harness_ledger)
            fresh_sibling = tracking.load_record(sibling_ledger)
        except Exception:
            return "record-unreadable"
        for rec, led in ((fresh_harness, harness_ledger), (fresh_sibling, sibling_ledger)):
            if auto_hydration._ineligible(rec):
                return "ineligible"
            reason = auto_hydration._confirm_retired(rec, led)
            if reason is not None:
                return reason
        return None

    try:
        if automatic and not plan_only:
            armed.append(auto_hydration.arm_automatic_generation(
                harness_ledger, expected_generation=expected_harness_gen,
            ))
            armed.append(auto_hydration.arm_automatic_generation(
                sibling_ledger, expected_generation=expected_sibling_gen,
            ))
        # Hold BOTH members' finalize/lifecycle/launch-admission guards in consistent order
        # across reciprocal pair verification, admission validation, and both removals so a
        # concurrent harness launch can never use the knowledge sibling mid-removal.
        with hydration._locked_many([(harness_ledger, harness_root), (sibling_ledger, sibling_root)]):
            if automatic and _policy_gate(config.repo_name) is not None:
                raise hydration.HydrationRefused(
                    "policy-manual",
                    f"automatic dehydration is disabled for {config.repo_name}",
                )
            if automatic and _policy_gate(pair_config.repo_name) is not None:
                raise hydration.HydrationRefused(
                    "policy-manual",
                    f"automatic dehydration is disabled for paired project {pair_config.repo_name}",
                )
            harness_record = hydration._load_admitted(
                harness_ledger, config, recover_receiving=not plan_only,
            )
            sibling_record = hydration._load_admitted(
                sibling_ledger, pair_config, recover_receiving=not plan_only,
            )
            # Validate reciprocal pair identity and receiving-subject locality through the
            # provider's canonical owner (handles machine renames without raw label equality).
            resolved_sibling = tracking_lookup.find_paired_record(harness_record)
            if (
                harness_record.pair_role != "harness"
                or harness_record.pair_kind != "worktree"
                or resolved_sibling is None
                or resolved_sibling.repo != sibling_record.repo
                or resolved_sibling.worktree_id != sibling_record.worktree_id
                or sibling_record.pair_role != "knowledge"
                or sibling_record.pair_kind != "worktree"
                or not tracking_lookup.local_pair_subjects(harness_record, sibling_record)
            ):
                raise hydration.HydrationRefused(
                    "pair-mismatch",
                    f"paired companion {pair_claim.project}/{pair_claim.worktree_id} does not reciprocally match {worktree_id}",
                )

            with paired_cleanup.admit_joint_dehydration(harness_record, sibling_record):
                # Validate BOTH members (accepting already-dehydrated catalog-backed members so
                # partial completion or repeated retries succeed idempotently) BEFORE removal.
                harness_check = hydration.inspect_or_already_dehydrated_locked(
                    worktree_id, config, reconcile_existing=not plan_only,
                )
                sibling_check = hydration.inspect_or_already_dehydrated_locked(
                    pair_claim.worktree_id, pair_config, reconcile_existing=not plan_only,
                )
                joint_refusal = _joint_final_check()
                if joint_refusal is not None:
                    raise hydration.HydrationRefused(
                        joint_refusal,
                        "paired dehydration admission check refused",
                    )
                if plan_only:
                    return {**harness_check, "paired": sibling_check}
                # Dehydrate the knowledge companion FIRST while the harness checkout is still intact
                # (and guarded under _locked_many), then dehydrate the harness.
                pair_result = hydration._dehydrate_locked(
                    pair_claim.worktree_id,
                    pair_config,
                    final_check=_joint_final_check,
                )
                result = hydration._dehydrate_locked(
                    worktree_id,
                    config,
                    final_check=_joint_final_check,
                )
        return {**result, "paired": pair_result}
    finally:
        for marker, generation in armed:
            auto_hydration.release_automatic_generation(marker, generation)


def _run_rehydrate(worktree_id: str, config: Any, *, paired: bool) -> dict[str, Any]:
    from . import checkout_hydration as hydration
    from . import checkout_hydration_auto as auto_hydration
    from . import tracking_lookup

    if not paired:
        return hydration.rehydrate(worktree_id, config)
    ledger = hydration._ledger(worktree_id, config)
    record = hydration._load_admitted(ledger, config)
    reports = auto_hydration.ensure_entry(record, config)
    if not Path(record.worktree_path).is_dir():
        raise hydration.HydrationRefused(
            "missing-checkout",
            f"worktree checkout is absent and has no dehydration catalog: {record.worktree_path}",
        )
    if record.pair_kind == "worktree" and record.pair_role == "harness":
        sibling = tracking_lookup.find_paired_record(record)
        if sibling is None or not Path(sibling.worktree_path).is_dir():
            missing_path = sibling.worktree_path if sibling is not None else "unknown companion"
            raise hydration.HydrationRefused(
                "missing-checkout",
                f"paired companion checkout is absent and has no dehydration catalog: {missing_path}",
            )
    return {
        "schema": hydration.SCHEMA,
        "worktree_id": worktree_id,
        "state": "hydrated",
        "complete": True,
        "paired": True,
        "reports": reports,
    }


def cmd_hydration(args: argparse.Namespace) -> int:
    from yaml import YAMLError

    from . import checkout_hydration as hydration
    from . import checkout_hydration_controls as controls
    from . import git_ops
    from .launch_admission import LaunchAdmissionBusy

    if args.capabilities:
        print(json.dumps(hydration.capabilities(), sort_keys=True))
        return 0
    try:
        config = cfg.load_config()
        if args.command == "dehydrate":
            if not args.worktree_id:
                raise hydration.HydrationRefused("invalid-id", "dehydrate requires an exact worktree ID")
            result = _run_dehydrate(
                args.worktree_id,
                config,
                automatic=bool(getattr(args, "automatic", False)),
                paired=bool(getattr(args, "paired", False)),
                plan_only=bool(getattr(args, "plan", False)),
            )
        elif args.command == "rehydrate":
            if not args.worktree_id:
                raise hydration.HydrationRefused("invalid-id", "rehydrate requires an exact worktree ID")
            result = _run_rehydrate(
                args.worktree_id,
                config,
                paired=bool(getattr(args, "paired", False)),
            )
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
    except (TimeoutError, LaunchAdmissionBusy) as exc:
        payload = {"schema": hydration.SCHEMA, "complete": False, "code": "busy", "error": str(exc)}
    except (ValueError, OSError, RuntimeError, git_ops.GitError, YAMLError, subprocess.TimeoutExpired) as exc:
        payload = {"schema": hydration.SCHEMA, "complete": False, "code": "error", "error": str(exc)}
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True, default=str))
    else:
        output.err(f"{args.command} refused ({payload['code']}): {payload['error']}")
    return 1
