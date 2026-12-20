"""Explicit ambiguous-creation reconciliation through the existing Worktrees owner."""
from __future__ import annotations

from collections.abc import Callable
import json
import subprocess
from typing import Any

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


def _confirmed(body: Any, args: Any) -> bool:
    return (
        isinstance(body, dict) and not body.get("error")
        and body.get("contract") == CONTRACT
        and body.get("worktree_id") == args.worktree and body.get("pr_id") == args.creation
        and body.get("success") is True and body.get("state") == "abandoned"
        and type(body.get("pr_revision")) is int
        and body["pr_revision"] > args.expected_revision
        and body.get("creation_reconciled") is True
        and type(body.get("already_reconciled")) is bool
        and body.get("publication_outcome") == "unknown"
        and body.get("provider_closed") is False and body.get("claim_released") is False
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
    try:
        if any(
            not value.strip() or value != value.strip() or value.startswith("-") or "\0" in value
            for value in (args.worktree, args.creation)
        ) or type(args.expected_revision) is not int or args.expected_revision < 0:
            raise ValueError("Reconciliation requires exact worktree/creation IDs and a nonnegative integer revision")
        if not args.reason.strip() or "\0" in args.reason:
            raise ValueError("Reconciliation requires a nonblank --reason")
        if not args.confirm:
            raise ValueError(
                "Reconciliation requires actual operator approval and explicit --confirm. "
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
        body = None
        dispatched = True
        response = run_command([
            *prefix, "pr-reconcile-creation", args.worktree, f"--creation={args.creation}",
            f"--expected-revision={args.expected_revision}", f"--reason={args.reason}",
            "--confirm", "--json",
        ], timeout=90.0, **run_kwargs)
        body = _decode(response)
        if response.returncode or not _confirmed(body, args):
            raise ValueError(_stderr(response, "Worktrees reconciliation result is unconfirmed"))
        assert isinstance(body, dict)
        frontend = body.get("frontend")
        body["frontend"] = {
            **(frontend if isinstance(frontend, dict) else {}), "reconciliation_status": "confirmed",
        }
        return 0, body
    except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        status = "unknown" if dispatched else "not-attempted"
        detail = (
            f"{exc}; reconciliation outcome is unknown. Inspect this original owner/attempt "
            "before retrying with the original revision and reason; no retry or fallback was attempted"
            if dispatched else str(exc)
        )
        return _failure(args, detail, status, body)
