"""Parser extensions for worktree-aware PR authorship verbs in ``agent-pull-requests``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from typing import Any


def reject_peer_binding_overrides(args: argparse.Namespace) -> int | None:
    """Refuse standalone-only binding flags when explicit ``--worktrees-command`` peer mode is chosen."""
    bad = [
        flag for attr, flag in (
            ("protocol", "--protocol"),
            ("perspective", "--perspective"),
            ("api_base", "--api-base"),
            ("comments_file", "--comments-file"),
        )
        if getattr(args, attr, None) is not None
    ]
    if getattr(args, "direct", False):
        bad.append("--direct")
    cmd = getattr(args, "command", None)
    if cmd == "comment":
        for attr, flag in (
            ("path", "--path"),
            ("line", "--line"),
            ("end_line", "--end-line"),
            ("side", "--side"),
            ("thread", "--thread"),
        ):
            if getattr(args, attr, None) is not None:
                bad.append(flag)
    if cmd == "review":
        raw_event = getattr(args, "event", None)
        if isinstance(raw_event, str):
            norm_event = raw_event.strip().lower().replace("-", "_")
            if norm_event in {
                "approve_with_suggestions",
                "approved_with_suggestions",
                "wait_for_author",
                "waiting_for_author",
                "reject",
                "rejected",
                "reset_vote",
                "no_vote",
            }:
                bad.append(f"--event {raw_event}")
    if cmd == "resolve-thread" and getattr(args, "status", None) is not None:
        bad.append("--status")
    if not bad:
        return None
    msg = (
        f"{', '.join(bad)} are standalone overrides and are not supported with "
        "--worktrees-command; omit --worktrees-command for standalone execution"
    )
    if getattr(args, "json", False) or getattr(args, "out_format", None) in {"json", "jsonl"}:
        print(json.dumps({"error": msg, "repo": getattr(args, "repo", None)}))
    else:
        print(f"agent-pull-requests: {msg}", file=sys.stderr)
    return 2


def add_binding_arguments(parser: argparse.ArgumentParser) -> None:
    """Add optional standalone protocol/perspective/endpoint overrides to a subcommand parser."""
    parser.add_argument(
        "--protocol",
        choices=("github", "gitea", "azure-devops"),
        default=None,
        help="override repository protocol (default: resolved from repo config / remote)",
    )
    parser.add_argument(
        "--perspective",
        choices=("author", "reviewer"),
        default=None,
        help="override subscription perspective (default: resolved from repo config / verb)",
    )
    parser.add_argument(
        "--api-base",
        default=None,
        help="override forge API base URL for non-default GHE/Gitea/ADO endpoints",
    )


def register_core_parsers(
    subparsers: Any,
    *,
    repo_type: Callable[[str], str],
    validate_selector: Callable[[str], str],
    merge_method_action: type[argparse.Action],
    status_handler: Callable[[argparse.Namespace], int],
    create_handler: Callable[[argparse.Namespace], int],
    merge_handler: Callable[[argparse.Namespace], int],
    wait_handler: Callable[[argparse.Namespace], int],
) -> tuple[argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser, argparse.ArgumentParser]:
    """Register the core ``status``, ``create``, ``merge``, and ``wait`` parsers."""
    status = subparsers.add_parser("status", help="read pull request status (active worktree PR or --repo/--number)")
    status.add_argument("--repo", default=None, type=repo_type, help="owner/name (default: active worktree PR)")
    status.add_argument("--number", default=None, type=int, help="pull request number (default: active worktree PR)")
    status.add_argument("--all", action="store_true", help="list every tracked PR for the worktree")
    status.add_argument("--no-live", action="store_true", dest="no_live", help="skip live provider read")
    status.add_argument(
        "--direct",
        action="store_true",
        help="query the forge directly (bypass federated master cache) for full PR details, reviewer roster, and revision lineage",
    )
    status.add_argument("--threads", action="store_true", help="include PR review threads")
    status.add_argument("--resolve-threads", action="store_true", dest="resolve_threads", help="resolve active threads")
    status.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    status.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    status.set_defaults(handler=status_handler)

    create = subparsers.add_parser("create", help="open a pull request (local worktree or explicit --repo/--head)")
    create.add_argument("--repo", default=None, type=repo_type, help="owner/name (default: active worktree repo)")
    create.add_argument("--head", default=None, help="already-pushed head branch (omit to publish from current worktree)")
    create.add_argument("--base", default=None, help="base branch (defaults to the repo default)")
    create.add_argument("--title", default=None, help="pull request title")
    create_body = create.add_mutually_exclusive_group()
    create_body.add_argument("--body", default="", help="pull request body (default: empty)")
    create_body.add_argument("--body-file", help="UTF-8 body file read by the native owner")
    create.add_argument("--branch", default=None, help="override generated feature branch name (worktree mode)")
    create.add_argument("--topic", default=None, help="mini-task token folded into generated branch name (worktree mode)")
    create.add_argument("--draft", action="store_true", help="open as a draft pull request")
    create.add_argument("--new", action="store_true", help="force a brand-new PR even if one is open (worktree mode)")
    create.add_argument("--no-open", action="store_true", dest="no_open", help="push branch without opening PR")
    create.add_argument("--no-attribution", action="store_true", dest="no_attribution", help="omit source attribution")
    create.add_argument("--confirm-fork", action="store_true", dest="confirm_fork", help="confirm fork publication")
    create.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    create.add_argument("--source-workspace", help="Exact reachable delegated Git root (native only)")
    create.add_argument("--expected-head", help="Full reviewed source commit (native only)")
    create.add_argument("--config", help="Explicit delivered worker policy (native only)")
    create.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    create.set_defaults(handler=create_handler)

    merge = subparsers.add_parser("merge", help="merge or grant merge consent on a pull request")
    merge.add_argument("--repo", default=None, type=repo_type, help="owner/name (default: active worktree PR)")
    merge.add_argument("--number", default=None, type=int, help="pull request number (default: active worktree PR)")
    method_group = merge.add_mutually_exclusive_group()
    method_group.add_argument("--squash", dest="method", action=merge_method_action, nargs=0, const="squash", help="squash-merge (default)")
    method_group.add_argument("--merge", dest="method", action=merge_method_action, nargs=0, const="merge", help="ordinary merge commit")
    method_group.add_argument("--rebase", dest="method", action=merge_method_action, nargs=0, const="rebase", help="rebase-merge")
    merge.set_defaults(method="squash", method_explicit=False)
    merge.add_argument("--auto", action="store_true", help="enable auto-merge instead of merging immediately")
    merge.add_argument("--delete-branch", action="store_true", help="delete the head branch after merging")
    merge.add_argument("--now", action="store_true", help="direct submitter self-merge on pr-self-merge repos")
    merge.add_argument("--all", action="store_true", help="sweep every open PR (consent-sweep mode)")
    merge.add_argument("--consent", action="store_true", help="signal merge consent or auto-complete instead of --now")
    merge.add_argument("--dry-run", action="store_true", help="preview native merge or consent eligibility")
    merge.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    merge.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    merge.set_defaults(handler=merge_handler)

    wait = subparsers.add_parser("wait", help="wait until a pull request transitions, merges, or closes")
    wait.add_argument("--repo", default=None, type=repo_type, help="owner/name (default: active worktree PR)")
    wait.add_argument("--number", default=None, type=int, help="pull request number (default: active worktree PR)")
    wait.add_argument("--until", default=None, help="comma-list of transitions or 'any' (worktree pr-watch mode)")
    wait.add_argument("--since", default=None, help="baseline watch cursor (worktree pr-watch mode)")
    wait.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="base poll interval in seconds (backs off up to 60s on unchanged polls and resets on cursor changes)",
    )
    wait.add_argument("--timeout", type=float, default=600.0, help="give up after this many seconds")
    wait.add_argument(
        "--direct",
        action="store_true",
        help="poll the forge directly (bypass federated master cache)",
    )
    wait.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    wait.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    wait.set_defaults(handler=wait_handler)

    for command in (status, create, merge, wait):
        add_binding_arguments(command)
        command.add_argument(
            "--worktrees-command", type=validate_selector,
            help="explicit absolute Worktrees command for native peer delegation",
        )
    for command in (status, wait):
        command.add_argument("--master-config", default=None, help="master federation JSON path")
    return status, create, merge, wait


def next_wait_sleep(interval: float, unchanged_polls: int) -> float:
    """Gently relax long unchanged polls (up to 60s) to ease forge API quota pressure."""
    if interval >= 10.0 and unchanged_polls >= 2:
        return min(max(interval, 60.0), interval * (1.5 if unchanged_polls < 4 else 2.0))
    return interval


def register_worktree_author_parsers(
    subparsers: Any,
    *,
    repo_type: Callable[[str], str],
    validate_selector: Callable[[str], str],
    simple_handler: Callable[[argparse.Namespace], int],
) -> None:
    """Register additional PR verbs (``abandon``, ``cursor``, ``bar``, ``rounds``, ``research``, ``set``)."""
    abandon = subparsers.add_parser(
        "abandon",
        help="close a tracked PR without merging (two-step: --reason + explicit --confirm)",
    )
    abandon.add_argument("--repo", default=None, type=repo_type, help="target repo slug (default: tracked repo)")
    abandon_selector = abandon.add_mutually_exclusive_group()
    abandon_selector.add_argument("--number", default=None, type=int, help="PR number (default: active tracked PR)")
    abandon_selector.add_argument("--creation", default=None, help="cancel one unpublished local attempt by PR ID")
    abandon.add_argument("--expected-revision", default=None, type=int, help="exact creation revision being confirmed")
    abandon.add_argument("--reason", required=True, help="why this PR is being abandoned")
    abandon.add_argument("--confirm", action="store_true", help="confirm closing past the first-call warning")
    abandon.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    abandon.add_argument("--worktrees-command", default=None, type=validate_selector)
    add_binding_arguments(abandon)
    abandon.add_argument("--json", action="store_true")
    abandon.set_defaults(handler=simple_handler)

    cursor = subparsers.add_parser(
        "cursor",
        help="print the current baseline watch cursor for a pull request",
    )
    cursor.add_argument("--repo", default=None, type=repo_type, help="target repo slug (default: active worktree PR)")
    cursor.add_argument("--number", default=None, type=int, help="PR number (default: active worktree PR)")
    cursor.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    cursor.add_argument("--worktrees-command", default=None, type=validate_selector)
    add_binding_arguments(cursor)
    cursor.set_defaults(handler=simple_handler)

    for name, help_text in (
        ("bar", "check the active PR against its merge bar, clause by clause"),
        ("rounds", "report review/fix loop convergence round N of M"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("--repo", default=None, type=repo_type)
        sub.add_argument("--number", default=None, type=int)
        sub.add_argument("--json", action="store_true")
        sub.add_argument("--claimant-dir", default=None)
        sub.add_argument("--worktrees-command", default=None, type=validate_selector)
        add_binding_arguments(sub)
        sub.add_argument("passthrough", nargs=argparse.REMAINDER, help="additional arguments for " + name)
        sub.set_defaults(handler=simple_handler)

    research = subparsers.add_parser(
        "research",
        help="inspect a repo's live provider settings and derive its PR policy matrix (read-only)",
    )
    research.add_argument("--repo", default=None, type=repo_type, help="target repo slug (default: active project)")
    research.add_argument("--default-branch", default=None, help="branch to read protection from")
    research.add_argument("--claimant-dir", default=None)
    research.add_argument("--worktrees-command", default=None, type=validate_selector)
    add_binding_arguments(research)
    research.add_argument("--json", action="store_true")
    research.set_defaults(handler=simple_handler)

    set_pr = subparsers.add_parser(
        "set",
        help="record PR metadata (URL/number/state) on the current worktree",
    )
    set_pr.add_argument("--url", default=None, help="PR URL")
    set_pr.add_argument("--number", default=None, type=int, help="PR number")
    set_pr.add_argument("--state", default=None, choices=["creating", "open", "merged", "closed"])
    set_pr.add_argument("--provider", default=None, help="PR provider (gitea|github|azure-devops)")
    set_pr.add_argument("--branch", default=None, help="feature branch name")
    set_pr.add_argument("--pr", default=None, type=int, help="tracked PR number to update")
    set_pr.add_argument("--select-branch", default=None, help="tracked PR branch to update")
    set_pr.add_argument("--claimant-dir", default=None)
    set_pr.add_argument("--worktrees-command", default=None, type=validate_selector)
    set_pr.add_argument("--json", action="store_true")
    set_pr.set_defaults(handler=simple_handler)

    file_read = subparsers.add_parser(
        "file",
        help="read a bounded repository file at a PR revision (head, merge-base, target, or commit SHA)",
        allow_abbrev=False,
    )
    file_read.add_argument("--repo", default=None, type=repo_type, help="target repo slug (default: active worktree PR)")
    file_read.add_argument("--number", default=None, type=int, help="PR number (required unless --ref is a 40-char commit SHA)")
    file_read.add_argument("--path", required=True, help="repository-relative file path to read")
    file_read.add_argument(
        "--ref",
        default="head",
        help="revision to read: head (default), base (PR merge base), target (target branch), or a 40-char commit SHA",
    )
    file_read.add_argument("--start-line", default=None, type=int, dest="start_line", help="1-based inclusive start line")
    file_read.add_argument("--end-line", default=None, type=int, dest="end_line", help="1-based inclusive end line")
    file_read.add_argument(
        "--max-bytes",
        default=None,
        type=int,
        dest="max_bytes",
        help="maximum file size in bytes (default: 262144, max: 1048576)",
    )
    file_read.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    file_read.add_argument("--refresh", action="store_true", help="bypass cached PR state and fetch fresh content from the forge")
    add_binding_arguments(file_read)
    file_read.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    file_read.set_defaults(handler=simple_handler)

    bundle = subparsers.add_parser(
        "bundle",
        help="fetch PR status, checks, threads, and diff concurrently in one call (standalone)",
        allow_abbrev=False,
    )
    bundle.add_argument("--repo", default=None, type=repo_type, help="target repo slug (default: active worktree PR)")
    bundle.add_argument("--number", default=None, type=int, help="PR number (default: active worktree PR)")
    bundle.add_argument(
        "--path",
        dest="paths",
        action="append",
        default=[],
        help="restrict diff output to one or more repository-relative file paths (repeatable)",
    )
    bundle.add_argument("--no-checks", action="store_true", dest="no_checks", help="omit checks/policy fetch")
    bundle.add_argument("--no-threads", action="store_true", dest="no_threads", help="omit discussion threads fetch")
    bundle.add_argument("--no-diff", action="store_true", dest="no_diff", help="omit unified diff fetch")
    bundle.add_argument("--refresh", action="store_true", help="bypass cached PR state and fetch every requested section live from the forge")
    bundle.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    add_binding_arguments(bundle)
    bundle.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    bundle.set_defaults(handler=simple_handler)
