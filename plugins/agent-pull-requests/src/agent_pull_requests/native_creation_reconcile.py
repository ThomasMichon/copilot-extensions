"""Explicit ambiguous-creation reconciliation through the existing Worktrees owner."""
from __future__ import annotations

from collections.abc import Callable
import json
import subprocess
import time
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError

from . import native_author
from .native_command import run_command
from .watch_provider import command_path

CONTRACT = "agent-worktrees.pr-creation-reconciliation.v1"


def add_parser(subparsers: Any, handler: Any) -> None:
    from .native_cli import validate_selector

    parser = subparsers.add_parser(
        "reconcile-creation", allow_abbrev=False,
        help="locally retire one explicitly approved stale publishing creation in its owning worktree",
    )
    parser.add_argument("--worktree", required=True, help="exact full owning worktree ID")
    parser.add_argument("--creation", required=True, help="immutable creation ID")
    parser.add_argument("--expected-revision", required=True, type=int)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--confirm", action="store_true", help="requires actual operator approval")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate eligibility and preview retirement without modifying the ledger",
    )
    parser.add_argument("--worktrees-command", default=None, type=validate_selector)
    parser.add_argument(
        "--claimant-dir",
        default=None,
        help="absolute path to the tracked claimant worktree when running from an arbitrary directory",
    )
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(handler=handler)


def _failure(
    args: Any, error: str, status: str, body: Any = None,
) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = dict(body) if isinstance(body, dict) else {}
    payload.setdefault("worktree_id", args.worktree)
    payload.setdefault("pr_id", args.creation)
    if not payload.get("error"):
        payload["error"] = error
    frontend = payload.get("frontend")
    payload["frontend"] = {
        **(frontend if isinstance(frontend, dict) else {}),
        "reconciliation_status": status, "diagnostic": error,
        "selected_worktree_id": args.worktree, "selected_pr_id": args.creation,
        "selected_expected_revision": args.expected_revision, "selected_reason": args.reason,
    }
    return 1, payload


def _discovery(body: Any, args: Any) -> None:
    prs = body.get("prs") if isinstance(body, dict) else None
    if (
        not isinstance(body, dict) or body.get("error")
        or body.get("worktree_id") != args.worktree
        or body.get("creation_reconciliation_contract") != CONTRACT
        or not isinstance(prs, list) or any(not isinstance(pr, dict) for pr in prs)
        or sum(pr.get("pr_id") == args.creation for pr in prs) != 1
    ):
        raise ValueError(
            "Selected Worktrees runtime did not declare the v1 reconciliation contract "
            "and one exact creation in the same full worktree; retain/reconcile the original attempt"
        )


def _supports_absent_head(body: Any) -> bool:
    outcomes = body.get("creation_reconciliation_outcomes") if isinstance(body, dict) else None
    return isinstance(outcomes, list) and "absent-head" in outcomes


def _confirmed(
    body: Any, args: Any, *, dry_run: bool = False, allow_absent_head: bool = False,
) -> bool:
    allowed = ("unknown", "pushed-only", "absent-head") if allow_absent_head else ("unknown", "pushed-only")
    if not (
        isinstance(body, dict) and not body.get("error")
        and body.get("contract") == CONTRACT
        and body.get("worktree_id") == args.worktree and body.get("pr_id") == args.creation
        and body.get("success") is True
        and type(body.get("pr_revision")) is int
        and type(body.get("already_reconciled")) is bool
        and body.get("publication_outcome") in allowed
        and (body.get("publication_outcome") != "absent-head" or body.get("remote_branch_absent") is True)
        and body.get("provider_closed") is False and body.get("claim_released") is False
    ):
        return False
    if dry_run:
        return (
            body.get("dry_run") is True
            and body.get("creation_reconciled") is not True
            and type(body.get("would_reconcile")) is bool
            and body.get("proposed_state") == "abandoned"
        )
    return (
        body.get("state") == "abandoned"
        and body["pr_revision"] > args.expected_revision
        and body.get("creation_reconciled") is True
    )


def _stderr(response: subprocess.CompletedProcess[str], fallback: str) -> str:
    value = response.stderr
    return (value.strip() or fallback) if isinstance(value, str) else fallback


def _decode(response: subprocess.CompletedProcess[str]) -> Any:
    try:
        return json.loads(response.stdout)
    except (ValueError, TypeError):
        raise ValueError(_stderr(response, "Worktrees returned non-JSON reconciliation output")) from None


def run(
    args: Any, prefix_factory: Callable[[], list[str]] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Admission precedes discovery; after dispatch an invalid result stays unknown."""
    dispatched, body = False, None
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        if any(
            not value.strip() or value != value.strip() or value.startswith("-") or "\0" in value
            for value in (args.worktree, args.creation)
        ) or type(args.expected_revision) is not int or args.expected_revision < 0:
            raise ValueError("Reconciliation requires exact worktree/creation IDs and a nonnegative integer revision")
        if not args.reason.strip() or "\0" in args.reason:
            raise ValueError("Reconciliation requires a nonblank --reason")
        if dry_run and args.confirm:
            raise ValueError("Reconciliation cannot combine --dry-run with --confirm")
        if not args.confirm and not dry_run:
            raise ValueError(
                "Reconciliation requires actual operator approval and explicit --confirm "
                "(or --dry-run to preview without mutating the ledger). "
                "Verify no provider PR exists and worktree source has landed before retiring locally."
            )
        run_kwargs = native_author.claimant_run_kwargs(args)
        from .worktree_author import resolve_worktrees_prefix
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_path_fn=command_path,
        )
        response = run_command(
            [*prefix, "pr-status", args.worktree, "--all", "--no-live", "--json"],
            timeout=20.0,
            **run_kwargs,
        )
        body = _decode(response)
        if response.returncode:
            raise ValueError(_stderr(response, "Worktrees reconciliation discovery failed"))
        _discovery(body, args)
        allow_absent_head = _supports_absent_head(body)
        body = None
        dispatched = not dry_run
        mode_flag = "--dry-run" if dry_run else "--confirm"
        cmd = [
            *prefix, "pr-reconcile-creation", args.worktree, f"--creation={args.creation}",
            f"--expected-revision={args.expected_revision}", f"--reason={args.reason}",
            mode_flag, "--json",
        ]
        if allow_absent_head:
            cmd.append("--allow-absent-head")
        response = run_command(cmd, timeout=90.0, **run_kwargs)
        body = _decode(response)
        if response.returncode or not _confirmed(
            body, args, dry_run=dry_run, allow_absent_head=allow_absent_head,
        ):
            raise ValueError(_stderr(response, "Worktrees reconciliation result is unconfirmed"))
        assert isinstance(body, dict)
        frontend = body.get("frontend")
        body["frontend"] = {
            **(frontend if isinstance(frontend, dict) else {}),
            "reconciliation_status": "dry-run" if dry_run else "confirmed",
        }
        return 0, body
    except OwnedCleanupError as cleanup_error:
        try:
            cleanup_error.retry_cleanup(deadline=time.monotonic() + 5.0)
        except Exception as retry_exc:
            raise cleanup_error from retry_exc
        status = "unknown" if dispatched else "not-attempted"
        detail = (
            f"{cleanup_error}; delayed cleanup settled, reconciliation outcome is unknown. "
            "Inspect this original owner/attempt before retrying with the original revision and reason; "
            "no retry or fallback was attempted"
            if dispatched
            else f"{cleanup_error}; delayed cleanup settled before dispatch"
        )
        return _failure(args, detail, status, body)
    except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        status = "unknown" if dispatched else "not-attempted"
        detail = (
            f"{exc}; reconciliation outcome is unknown. Inspect this original owner/attempt "
            "before retrying with the original revision and reason; no retry or fallback was attempted"
            if dispatched else str(exc)
        )
        return _failure(args, detail, status, body)
