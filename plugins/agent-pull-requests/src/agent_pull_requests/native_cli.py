"""Thin native PR commands; Worktrees retains provider and publication policy."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any, cast

from agent_procutil.owned_process import OwnedCleanupError

from .native_command import run_command
from .watch_provider import NATIVE_SNAPSHOT_TIMEOUT, command_path, fetch_snapshot


def validate_selector(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("worktrees command selector must not be empty")
    return value


class MergeMethodAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        namespace.method = self.const
        namespace.method_explicit = True


def _consent_diagnostic(payload: dict[str, Any]) -> str:
    decisions = payload.get("decisions")
    if isinstance(decisions, list) and decisions and isinstance(decisions[0], dict):
        row = decisions[0]
        for key in ("error", "reason"):
            value = row.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _validate_merge_payload(
    payload: dict[str, Any], *, repo: str, number: int, consent: bool, dry_run: bool,
) -> bool:
    if payload.get("repo") != repo:
        return False
    if consent:
        decisions = payload.get("decisions")
        if (
            not isinstance(decisions, list)
            or len(decisions) != 1
            or not isinstance(decisions[0], dict)
            or type(payload.get("apply")) is not bool
            or payload["apply"] is dry_run
        ):
            return False
        row = decisions[0]
        action = row.get("action")
        if (
            type(row.get("pr")) is not int
            or row["pr"] != number
            or not isinstance(action, str)
            or action not in ("apply", "already")
        ):
            return False
        if type(payload.get("failed")) is not int or payload["failed"] != 0:
            return False
        if type(payload.get("applied")) is not int:
            return False
        if dry_run:
            return (
                ("applied" not in row or row["applied"] is False)
                and payload["applied"] == 0
            )
        if action == "apply":
            return row.get("applied") is True and payload["applied"] == 1
        return ("applied" not in row or row["applied"] is False) and payload["applied"] == 0
    if type(payload.get("pr")) is not int or payload["pr"] != number:
        return False
    if dry_run:
        return payload.get("action") == "dry-run" and payload.get("applied") is False
    return True


def _mutation(args: argparse.Namespace, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    from .native_author import anchor_caller_path, claimant_run_kwargs, create_options

    run_kwargs = claimant_run_kwargs(args)
    consent = False
    dry_run = False
    if args.command == "create":
        if not args.head.strip():
            raise ValueError("native create requires a nonempty pushed head branch")
        if args.base is not None:
            raise ValueError(
                "native create uses the target's configured base; --base is not supported"
            )
        argv = [
            "pr-create", f"--repo={args.repo}", f"--from-branch={args.head}",
            f"--title={args.title}", "--json",
        ]
        body_file = getattr(args, "body_file", None)
        if body_file:
            anchored_body = anchor_caller_path(body_file, has_claimant_dir=bool(run_kwargs))
            argv.insert(-1, f"--body-file={anchored_body}")
        else:
            argv.insert(-1, f"--body={args.body}")
        if args.draft:
            argv.append("--draft")
        argv.extend(create_options(args, prefix))
    else:
        if args.method_explicit or args.delete_branch or args.auto:
            raise ValueError(
                "native merge uses the target's merge policy; "
                "--squash, --merge, --rebase, --auto and --delete-branch are not supported"
            )
        if type(args.number) is not int or args.number < 1:
            raise ValueError("--number must be positive")
        consent = bool(getattr(args, "consent", False))
        dry_run = bool(getattr(args, "dry_run", False))
        argv = ["pr-merge", args.repo, str(args.number)]
        if not consent:
            argv.append("--now")
        if dry_run:
            argv.append("--dry-run")
        argv.append("--json")
    try:
        result = run_command([*prefix, *argv], timeout=90.0, **run_kwargs)
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        if dry_run:
            raise RuntimeError(
                "native PR dry-run did not return a confirmed result; "
                "no GitHub fallback was attempted"
            ) from None
        raise RuntimeError(
            "native PR command did not return a confirmed result; it may have applied. "
            "Reconcile with native status before retrying; no GitHub fallback was attempted"
        ) from None
    try:
        payload = json.loads(result.stdout)
        json.dumps(payload, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        detail = result.stderr.strip() or "native PR command returned non-JSON output"
        if dry_run:
            raise RuntimeError(f"{detail}; dry-run result unavailable") from None
        raise RuntimeError(f"{detail}; outcome unconfirmed, reconcile before retrying") from None
    if not isinstance(payload, dict):
        if dry_run:
            raise RuntimeError("native PR dry-run returned an invalid result")
        raise RuntimeError("native PR command returned an invalid result; reconcile before retrying")
    if result.returncode or payload.get("error"):
        if not payload.get("error"):
            payload["error"] = (
                (_consent_diagnostic(payload) if consent else "")
                or "native PR command refused or failed"
            )
        return result.returncode or 1, payload
    if args.command == "merge":
        if not _validate_merge_payload(
            payload, repo=args.repo, number=args.number, consent=consent, dry_run=dry_run,
        ):
            raise RuntimeError("native PR command returned a mismatched result; reconcile before retrying")
        return 0, payload
    if (
        payload.get("repo") != args.repo
        or type(payload.get("number")) is not int or payload["number"] <= 0
        or payload.get("pr_opened") is not True
        or not isinstance(payload.get("url"), str) or not payload["url"]
    ):
        raise RuntimeError("native PR command returned a mismatched result; reconcile before retrying")
    return 0, payload


def _read(args: argparse.Namespace, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    waiting = args.command == "wait"
    if waiting and any(
        not math.isfinite(value) or value < 0 for value in (args.timeout, args.interval)
    ):
        raise ValueError("native wait timeout and interval must be finite and nonnegative")
    deadline = time.monotonic() + args.timeout if waiting else 0.0
    while True:
        snapshot = fetch_snapshot(
            args.repo, args.number, args.worktrees_command, prefix=prefix,
            runner=lambda argv: run_command(argv, timeout=NATIVE_SNAPSHOT_TIMEOUT),
        )
        payload = dict(snapshot.native_snapshot or {})
        if not waiting:
            return 0, payload
        if snapshot.merged or snapshot.pr_state == "closed":
            return (0 if snapshot.merged else 1), {**payload, "timedOut": False}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 3, {**payload, "timedOut": True}
        time.sleep(min(args.interval, remaining))


def _is_worktree_native_fallback(args: argparse.Namespace) -> bool:
    cmd = str(args.command)
    if cmd in ("diff", "threads"):
        return args.repo is None or args.number is None
    if cmd == "complete":
        return (
            args.repo is None
            and args.expected_branch is None
            and args.expected_head is None
        )
    if cmd == "push":
        return (
            args.workspace is None
            and args.head is None
            and args.expected_head is None
        )
    if cmd in ("ready", "nudge"):
        return args.repo is None or args.number is None
    if cmd == "comment":
        return (
            getattr(args, "expected_head", None) is None
            and getattr(args, "operation_id", None) is None
        )
    if cmd == "review":
        if getattr(args, "operation_id", None) is not None:
            return False
        has_target = (
            getattr(args, "repo", None) is not None
            or getattr(args, "number", None) is not None
        )
        if has_target and getattr(args, "expected_head", None) is not None:
            return False
        return True
    return False


def run(
    args: argparse.Namespace, *, prefix_factory: Callable[[], list[str]] | None = None,
) -> int:
    from . import worktree_author

    is_wt_fallback = _is_worktree_native_fallback(args)
    if (
        getattr(args, "dry_run", False)
        and (is_wt_fallback or (args.command == "update" and getattr(args, "push", False)))
        and args.command in ("update", "push", "ready", "nudge", "comment", "review")
    ):
        from .cli_convergence import build_mutation_dry_run, convergence_enabled
        from .native_author import claimant_run_kwargs

        try:
            if not convergence_enabled():
                raise ValueError(f"--dry-run is disabled for {args.command}")
            claimant_run_kwargs(args)
            plan = build_mutation_dry_run(args).to_dict()
        except ValueError as exc:
            if args.json:
                print(json.dumps({"error": str(exc), "repo": getattr(args, "repo", None)}))
            else:
                print(f"agent-pull-requests: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0
    if is_wt_fallback:
        if args.command == "push":
            return worktree_author.run_worktree_push(args, prefix_factory=prefix_factory)
        if args.command in ("comment", "review", "ready", "nudge", "abandon"):
            from .shadow_only import preflight_native_mutation

            try:
                wt_launch = worktree_author.resolve_worktrees_prefix(
                    args, prefix_factory=prefix_factory, command_path_fn=command_path,
                )
                preflight_native_mutation(args, launch=wt_launch)
            except (ValueError, RuntimeError) as exc:
                if args.json:
                    print(json.dumps({"error": str(exc), "repo": getattr(args, "repo", None)}))
                else:
                    print(f"agent-pull-requests: {exc}", file=sys.stderr)
                return 2 if isinstance(exc, ValueError) else 1
            return worktree_author.run_worktree_simple(
                args, prefix_factory=prefix_factory, preflight_done=True,
            )
        return worktree_author.run_worktree_simple(args, prefix_factory=prefix_factory)
    push_outcome: dict[str, Any] | None = None
    if args.command == "update" and getattr(args, "push", False):
        has_metadata = (
            getattr(args, "title", None) is not None
            or getattr(args, "body", None) is not None
            or getattr(args, "body_file", None) is not None
            or bool(getattr(args, "reviewer", None))
            or bool(getattr(args, "work_item", None))
        )
        if not has_metadata:
            return worktree_author.run_worktree_push(args, prefix_factory=prefix_factory)
        from .shadow_only import preflight_native_mutation

        try:
            upd_launch = worktree_author.resolve_worktrees_prefix(
                args, prefix_factory=prefix_factory, command_path_fn=command_path,
            )
            preflight_native_mutation(args, launch=upd_launch)
            push_proc = worktree_author.run_worktree_push_captured(
                args, prefix_factory=prefix_factory,
            )
        except OwnedCleanupError:
            raise
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if args.json:
                print(json.dumps({"error": str(exc), "repo": getattr(args, "repo", None)}))
            else:
                print(f"agent-pull-requests: {exc}", file=sys.stderr)
            return 2 if isinstance(exc, ValueError) else 1
        if push_proc.returncode != 0:
            return worktree_author._forward_completed(push_proc)
        try:
            parsed_push = json.loads(push_proc.stdout) if push_proc.stdout.strip() else {}
        except ValueError:
            parsed_push = {"stdout": push_proc.stdout.strip()}
        push_outcome = parsed_push if isinstance(parsed_push, dict) else {"result": parsed_push}
        if push_proc.stderr:
            sys.stderr.write(push_proc.stderr)
            sys.stderr.flush()
    if args.command == "associations":
        from .native_associations import run as associations_run
        return int(associations_run(args, prefix_factory))
    if args.command == "diff":
        from .native_diff import run as diff_run
        return int(cast(Callable[..., int], diff_run)(args, prefix_factory))
    if args.command == "threads":
        from .native_threads import run as threads_run
        return int(cast(Callable[..., int], threads_run)(args, prefix_factory))
    if args.command == "complete":
        from .native_source_complete import run as complete_run
        return int(complete_run(args, prefix_factory))
    if args.command == "cancel-creation":
        from .native_creation_cancel import run as cancellation_run
        cancel_code, cancel_payload = cast(
            Callable[..., tuple[int, dict[str, Any]]], cancellation_run
        )(args, prefix_factory)
        if args.json or not cancel_payload.get("error"):
            print(json.dumps(cancel_payload, indent=2, sort_keys=True))
        else:
            print(f"agent-pull-requests: {cancel_payload['error']}", file=sys.stderr)
            diagnostic = cancel_payload["frontend"].get("diagnostic")
            if diagnostic and diagnostic != cancel_payload["error"]:
                print(f"agent-pull-requests: {diagnostic}", file=sys.stderr)
        return int(cancel_code)
    if args.command == "reconcile-creation":
        from .native_creation_reconcile import run as reconciliation_run
        rec_code, rec_payload = cast(
            Callable[..., tuple[int, dict[str, Any]]], reconciliation_run
        )(args, prefix_factory)
        if args.json or not rec_payload.get("error"):
            print(json.dumps(rec_payload, indent=2, sort_keys=True))
        else:
            print(f"agent-pull-requests: {rec_payload['error']}", file=sys.stderr)
            diagnostic = rec_payload["frontend"].get("diagnostic")
            if diagnostic and diagnostic != rec_payload["error"]:
                print(f"agent-pull-requests: {diagnostic}", file=sys.stderr)
        return int(rec_code)
    sanitized_cleanup: list[Any] = []
    retain_temp = False
    try:
        launch = worktree_author.resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_path_fn=command_path,
        )
        if args.command == "update" and (args.repo is None or args.number is None):
            active_repo, active_number = worktree_author.resolve_target_pr(
                args, launch, worktree_author._peer_run_kwargs(args),
            )
            args.repo = active_repo
            args.number = active_number
        if (
            getattr(args, "dry_run", False)
            and args.command in (
                "update", "push", "ready", "nudge", "comment", "review",
                "resolve-thread", "reopen-thread", "close",
            )
        ):
            from .cli_convergence import build_mutation_dry_run, convergence_enabled
            from .native_author import claimant_run_kwargs

            if convergence_enabled():
                claimant_run_kwargs(args)
                code, payload = 0, build_mutation_dry_run(args).to_dict()
            else:
                raise ValueError(f"--dry-run is disabled for {args.command}")
        else:
            from .shadow_only import preflight_native_mutation

            preflight_native_mutation(args)
            if args.command in ("resolve-thread", "reopen-thread"):
                from .native_thread_resolution import run as resolution_run
                code, payload = resolution_run(args, launch)
            elif args.command in ("comment", "review"):
                from .cli_convergence import prepare_sanitized_namespace
                from .native_feedback import run as feedback_run

                eff_args, sanitized_cleanup = prepare_sanitized_namespace(args)
                code, payload = feedback_run(eff_args, launch)
            elif args.command == "close":
                from .cli_convergence import prepare_sanitized_namespace
                from .native_close import run as close_run

                eff_args, sanitized_cleanup = prepare_sanitized_namespace(args)
                code, payload = close_run(eff_args, launch)
            elif args.command == "nudge":
                from .native_reviewer_request import run as nudge_run
                code, payload = nudge_run(args, launch)
            elif args.command in ("author-capabilities", "update", "push", "ready"):
                from .cli_convergence import prepare_sanitized_namespace
                from .native_author import run as author_run

                if args.command == "update":
                    eff_args, sanitized_cleanup = prepare_sanitized_namespace(args)
                else:
                    eff_args = args
                code, payload = author_run(eff_args, launch)
            else:
                if args.command in ("create", "merge"):
                    from .cli_idempotency import run_keyed_native_mutation

                    code, payload = run_keyed_native_mutation(args, launch, _mutation)
                else:
                    code, payload = _read(args, launch)
    except OwnedCleanupError:
        retain_temp = True
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        code, payload = 1, {"error": str(exc), "repo": args.repo}
        if args.command == "ready":
            from .native_author import readiness_failure
            payload = readiness_failure(args.repo, args.number, str(exc))
        elif args.command == "nudge":
            from .native_reviewer_request import failure as nudge_failure
            payload = nudge_failure(args.repo, args.number, str(exc))
        elif args.command in ("resolve-thread", "reopen-thread"):
            from .native_thread_resolution import failure as thread_failure
            payload = thread_failure(args, str(exc))
        elif args.command in ("comment", "review"):
            from .native_feedback import failure as feedback_failure
            payload = feedback_failure(args, str(exc))
        elif args.command == "close":
            from .native_close import failure as close_failure
            payload = close_failure(args, str(exc))
    finally:
        if not retain_temp:
            for tmp in sanitized_cleanup:
                tmp.unlink(missing_ok=True)
    if push_outcome is not None:
        payload = {**payload, "push": push_outcome}
    raw_fmt = getattr(args, "out_format", None)
    if raw_fmt == "jsonl" and not payload.get("error"):
        from agent_cli_core import emit_records

        emit_records([payload], fmt="jsonl")
    elif args.json or raw_fmt in {"json", "jsonl"}:
        print(json.dumps(payload, indent=(None if raw_fmt == "jsonl" else 2), sort_keys=True))
    elif payload.get("error"):
        print(f"agent-pull-requests: {payload['error']}", file=sys.stderr)
    else:
        # Retain native votes, gates, consent and completion evidence, not a
        # GitHub-shaped summary that could mistake a vote for approval.
        print(json.dumps(payload, indent=2, sort_keys=True))
    return int(code)
