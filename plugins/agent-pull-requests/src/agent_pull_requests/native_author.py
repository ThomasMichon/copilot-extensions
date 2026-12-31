"""Capability-directed authorship forwarding; no alternate forge transport."""
from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError

from .native_command import run_command


def claimant_run_kwargs(args: Any) -> dict[str, Any]:
    """Validate ``--claimant-dir`` and return ``run_command`` ``cwd``/``env`` overrides."""
    raw = getattr(args, "claimant_dir", None)
    if raw is None:
        return {}
    from .github_peer import claimant_subprocess_env, validate_claimant_dir

    return {"cwd": validate_claimant_dir(raw), "env": claimant_subprocess_env()}


def _anchor_path(
    raw: str, *, path_mod: Any, cwd: str, drive_cwd: Callable[[str], str],
) -> str:
    drive, tail = path_mod.splitdrive(raw)
    if drive and not path_mod.isabs(tail):
        base = drive_cwd(drive)
        return str(path_mod.join(base, tail)) if tail else base
    return str(path_mod.join(cwd, raw))


def anchor_caller_path(raw: str, *, has_claimant_dir: bool) -> str:
    """Prefix caller CWD (or drive CWD on Windows) without collapsing ``..``."""
    if not has_claimant_dir or not raw or "\0" in raw or Path(raw).is_absolute():
        return raw
    return _anchor_path(raw, path_mod=os.path, cwd=os.getcwd(), drive_cwd=os.path.abspath)


def add_parsers(subparsers: Any, *, repo_type: Any, handler: Any) -> None:
    from .native_cli import validate_selector
    from .native_creation_reconcile import add_parser as add_reconciliation_parser
    from .native_source_complete import add_parser as add_complete_parser
    from .native_thread_resolution import parse_thread_id
    from .worktree_author_parsers import add_binding_arguments

    add_complete_parser(subparsers, repo_type, handler)
    add_reconciliation_parser(subparsers, handler)

    for name in (
        "author-capabilities", "update", "push", "ready", "nudge",
        "resolve-thread", "reopen-thread", "comment", "review", "close",
    ):
        author = subparsers.add_parser(name, help={
            "author-capabilities": "read target-qualified PR author capabilities",
            "update": "update existing PR metadata (and optionally push commits)",
            "push": "push local branch or pinned source workspace",
            "ready": "mark a draft pull request ready for review",
            "nudge": "request the repository's configured reviewer on a pull request",
            "resolve-thread": "resolve one review discussion thread",
            "reopen-thread": "reopen one review discussion thread",
            "comment": "post a pull-request comment",
            "review": "submit a pull-request review",
            "close": "close an open pull request with explicit --confirm",
        }[name], allow_abbrev=False)
        author.add_argument("--repo", default=None, type=repo_type)
        author.add_argument("--worktrees-command", default=None, type=validate_selector)
        author.add_argument(
            "--claimant-dir",
            default=None,
            help="absolute path to the tracked claimant worktree when running from an arbitrary directory",
        )
        author.add_argument("--config", help="Explicit delivered worker policy (native only)")
        add_binding_arguments(author)
        author.add_argument("--json", action="store_true")
        author.set_defaults(handler=handler)
        if name == "author-capabilities":
            continue
        author.add_argument(
            "--dry-run",
            action="store_true",
            help="emit a structured DryRunPlan without mutating the pull request",
        )
        if name in ("update", "comment", "review", "close"):
            author.add_argument(
                "--allow-mentions",
                action="store_true",
                help="preserve bare @mentions without inline-code neutralization",
            )
        if name == "close":
            author.add_argument("--number", default=None, type=int)
            author.add_argument("--expected-head", default=None)
            author.add_argument("--operation-id", default=None)
            author.add_argument("--confirm", action="store_true", default=False)
            close_comment = author.add_mutually_exclusive_group()
            close_comment.add_argument("--comment")
            close_comment.add_argument("--comment-file")
            continue
        if name in ("comment", "review"):
            author.add_argument("--number", default=None, type=int)
            author.add_argument("--expected-head", default=None)
            author.add_argument("--operation-id", default=None)
            if name == "comment":
                author.add_argument(
                    "--path",
                    default=None,
                    help="repository-relative file path for an inline review comment (standalone)",
                )
                author.add_argument(
                    "--line",
                    default=None,
                    type=int,
                    help="1-based start line number for an inline review comment (standalone)",
                )
                author.add_argument(
                    "--end-line",
                    default=None,
                    type=int,
                    dest="end_line",
                    help="1-based inclusive end line for a multi-line inline comment (standalone)",
                )
                author.add_argument(
                    "--side",
                    default=None,
                    choices=("RIGHT", "LEFT", "right", "left"),
                    help="diff side for an inline comment: RIGHT (default) or LEFT (standalone)",
                )
                author.add_argument(
                    "--thread",
                    default=None,
                    type=parse_thread_id,
                    help="existing review thread ID to reply to (standalone)",
                )
            if name == "review":
                verdict = author.add_mutually_exclusive_group()
                verdict.add_argument("--event", default=None)
                verdict.add_argument("--approve", dest="event", action="store_const", const="APPROVED")
                verdict.add_argument(
                    "--approve-with-suggestions",
                    dest="event",
                    action="store_const",
                    const="APPROVED_WITH_SUGGESTIONS",
                    help="submit Azure DevOps +5 Approved with suggestions verdict (standalone ADO)",
                )
                verdict.add_argument("--request-changes", dest="event", action="store_const", const="CHANGES_REQUESTED")
                verdict.add_argument(
                    "--wait-for-author",
                    dest="event",
                    action="store_const",
                    const="WAITING_FOR_AUTHOR",
                    help="submit Azure DevOps -5 Waiting for author verdict (standalone ADO)",
                )
                verdict.add_argument(
                    "--reject",
                    dest="event",
                    action="store_const",
                    const="REJECTED",
                    help="submit Azure DevOps -10 Rejected verdict (standalone ADO)",
                )
                verdict.add_argument(
                    "--reset-vote",
                    dest="event",
                    action="store_const",
                    const="NO_VOTE",
                    help="submit Azure DevOps 0 No vote verdict to clear an existing vote (standalone ADO)",
                )
                verdict.add_argument("--comment", dest="event", action="store_const", const="COMMENTED")
                author.add_argument(
                    "--comments-file",
                    default=None,
                    dest="comments_file",
                    help="UTF-8 JSON file of inline review comments [{path, line, [end_line], [side], body}] (standalone)",
                )
            feedback_body = author.add_mutually_exclusive_group(required=(name == "comment"))
            feedback_body.add_argument("--body")
            feedback_body.add_argument("--body-file")
            continue
        if name in ("resolve-thread", "reopen-thread"):
            author.add_argument("--number", default=None, type=int)
            author.add_argument("--thread", required=True, type=parse_thread_id)
            if name == "resolve-thread":
                author.add_argument(
                    "--status",
                    default=None,
                    choices=("fixed", "closed", "wontfix", "bydesign"),
                    help="Azure DevOps thread resolution status (default: fixed; standalone ADO only)",
                )
            author.add_argument("--expected-candidate", default=None)
            author.add_argument("--expected-thread", default=None)
            author.add_argument("--operation-id", default=None)
            continue
        if name in ("ready", "nudge"):
            author.add_argument("--number", default=None, type=int)
            continue
        author.add_argument("--publication-origin")
        author.add_argument("--publication-label", action="append", default=[])
        if name == "update":
            author.add_argument("--number", default=None, type=int)
            author.add_argument("--title")
            author.add_argument("--push", action="store_true", help="also push current worktree commits to the PR branch")
            body = author.add_mutually_exclusive_group()
            body.add_argument("--body")
            body.add_argument("--body-file")
            author.add_argument("--reviewer", action="append", default=[])
            author.add_argument("--work-item", action="append", default=[])
        else:
            author.add_argument("--workspace", default=None)
            author.add_argument("--head", default=None)
            author.add_argument("--expected-head", default=None)
            author.add_argument("--expected-remote-head", default=None)
            author.add_argument("--title", default=None, help="commit title when pushing from a local worktree")
            author.add_argument(
                "--credential-command",
                help="Trusted non-secret JSON argv for typed ADO provider observation, not Git credentials",
            )


def config_options(args: Any) -> list[str]:
    path = getattr(args, "config", None)
    if path is None:
        return []
    if not path or not Path(path).is_file():
        raise ValueError("Explicit native author configuration file is unavailable")
    return [f"--config={Path(path).resolve()}"]


def capability(args: Any, prefix: list[str], operation: str | None = None) -> dict[str, Any]:
    run_kwargs = claimant_run_kwargs(args)
    options = config_options(args)
    try:
        response = run_command(
            [*prefix, "pr-author-capabilities", f"--repo={args.repo}", "--json", *options],
            timeout=20.0,
            **run_kwargs,
        )
    except OwnedCleanupError as cleanup_error:
        try:
            cleanup_error.retry_cleanup(deadline=time.monotonic() + 5.0)
        except Exception as retry_exc:
            raise cleanup_error from retry_exc
        raise ValueError(
            "Native author capability probe failed before dispatch after delayed cleanup settlement; "
            "no author operation was attempted"
        ) from None
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError(
            f"Native author capability probe failed before dispatch: {exc}; "
            "no author operation was attempted"
        ) from None
    try:
        body = json.loads(response.stdout)
    except (ValueError, TypeError):
        body = None
    if (
        operation is None and response.returncode == 1 and isinstance(body, dict)
        and body.get("schema") == "agent-worktrees.pr-author-capabilities"
        and type(body.get("version")) is int and body["version"] == 1
        and body.get("repo") == args.repo
        and isinstance(body.get("error"), str) and body["error"].strip()
    ):
        raise ValueError(body["error"])
    if (
        response.returncode or not isinstance(body, dict)
        or body.get("schema") != "agent-worktrees.pr-author-capabilities"
        or type(body.get("version")) is not int or body["version"] != 1
        or body.get("repo") != args.repo or not isinstance(body.get("operations"), dict)
        or (operation is not None and body["operations"].get(operation) is not True)
        or (operation in ("draft-ready", "reviewer-request", "metadata-update") and (
            not isinstance(body.get("provider"), str) or not body["provider"].strip()
        ))
        or (operation == "reviewer-request" and body.get("provider") != "github")
        or (operation in ("thread-resolve", "thread-reopen")
        and body.get("provider") not in ("azure-devops", "github"))
        or (operation in ("comment-post", "review-submit")
        and body.get("provider") not in ("github", "gitea"))
        or (options and body["operations"].get("worker-policy-config") is not True)
    ):
        raise ValueError(
            "Selected Worktrees runtime does not advertise this target-qualified author operation; "
            "no forge fallback or runtime update was attempted"
        )
    return body


def create_options(args: Any, prefix: list[str]) -> list[str]:
    has_claimant = getattr(args, "claimant_dir", None) is not None
    workspace = getattr(args, "source_workspace", None)
    expected = getattr(args, "expected_head", None)
    if bool(workspace) != bool(expected):
        raise ValueError("--source-workspace and --expected-head must be supplied together")
    if not workspace:
        if getattr(args, "body_file", None) or config_options(args):
            capability(args, prefix, "qualified-create")
        return config_options(args)
    capability(args, prefix, "qualified-create")
    anchored_workspace = anchor_caller_path(workspace, has_claimant_dir=has_claimant)
    return [f"--source-workspace={anchored_workspace}", f"--expected-head={expected}", *config_options(args)]


def readiness_failure(repo: str, number: int, error: str, *,
                      provider: str | None = None, status: str = "not-attempted") -> dict[str, Any]:
    """Keep synthesized outcomes on the same versioned readiness wire contract."""
    return {
        "schema": "agent-worktrees.pr-ready", "version": 1,
        "repo": repo, "number": number, "provider": provider, "ok": False,
        "actions": {"draft": {"status": status}}, "error": error,
    }


def run(args: Any, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    try:
        return _run(args, prefix)
    except OwnedCleanupError:
        raise
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        if args.command != "update":
            raise
        return 1, {"repo": args.repo, "number": args.number, "error": str(exc)}


def _run(args: Any, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    run_kwargs = claimant_run_kwargs(args)
    has_claimant = bool(run_kwargs)
    if args.command == "author-capabilities":
        return 0, {
            **capability(args, prefix),
            "frontend": {
                "worker-policy-config": True,
                "claimant-dir": True,
                "merge-consent": True,
                "merge-dry-run": True,
                "comment-post": True,
                "review-submit": True,
                "source-push-observe-credentials": True,
            },
        }
    if args.command == "ready" and args.number < 1:
        raise ValueError("--number must be positive")
    operation = {"update": "metadata-update", "push": "source-push", "ready": "draft-ready"}[args.command]
    support = capability(args, prefix, operation)
    credential_command = getattr(args, "credential_command", None) if args.command == "push" else None
    if credential_command is not None and (
        support.get("provider") != "azure-devops"
        or support["operations"].get("source-push-observe-credentials") is not True
    ):
        raise ValueError(
            "Selected Worktrees runtime does not advertise typed source-push observation; "
            "no source push or credential fallback was attempted"
        )
    command = {"update": "pr-update", "push": "pr-push", "ready": "pr-author-ready"}[args.command]
    argv = [command, f"--repo={args.repo}", "--json"]
    argv.extend(config_options(args))
    if args.command == "update":
        if args.number < 1:
            raise ValueError("--number must be positive")
        argv.append(f"--number={args.number}")
        if args.title is not None:
            argv.append(f"--title={args.title}")
        if args.body_file:
            argv.append(f"--body-file={anchor_caller_path(args.body_file, has_claimant_dir=has_claimant)}")
        elif args.body is not None:
            argv.append(f"--body={args.body}")
        for value in args.reviewer:
            argv.append(f"--reviewer={value}")
        for value in args.work_item:
            argv.append(f"--work-item={value}")
    elif args.command == "ready":
        argv.append(f"--number={args.number}")
    else:
        anchored_workspace = anchor_caller_path(args.workspace, has_claimant_dir=has_claimant)
        argv.extend((
            f"--workspace={anchored_workspace}", f"--branch={args.head}",
            f"--expected-head={args.expected_head}",
        ))
        if args.expected_remote_head is not None:
            argv.append(f"--expected-remote-head={args.expected_remote_head}")
        if credential_command is not None:
            argv.append(f"--credential-command={credential_command}")
    if getattr(args, "publication_origin", None):
        argv.append(f"--publication-origin={args.publication_origin}")
    argv.extend(f"--publication-label={label}" for label in getattr(args, "publication_label", ()))
    try:
        return _execute(args, prefix, argv, support, run_kwargs=run_kwargs)
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
        if args.command == "update" and support.get("provider") in ("github", "gitea"):
            from .native_metadata import failure
            return 1, failure(args, str(exc), provider=support["provider"])
        if args.command != "ready":
            raise
        return 1, readiness_failure(
            args.repo, args.number, str(exc), provider=support["provider"], status="unknown",
        )


def _execute(args: Any, prefix: list[str], argv: list[str],
             support: dict[str, Any], *,
             run_kwargs: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    try:
        result = run_command([*prefix, *argv], timeout=90.0, **(run_kwargs or {}))
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError(
            "Native author response is unconfirmed; reconcile the same source/PR before retrying"
        ) from None
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise RuntimeError(
            "Native author response is unconfirmed; reconcile the same source/PR before retrying"
        ) from None
    if (args.command != "ready"
            and not (args.command == "update" and support.get("provider") in ("github", "gitea"))
            and isinstance(payload, dict) and result.returncode
            and payload.get("error") and "repo" not in payload):
        return result.returncode, payload
    if not isinstance(payload, dict) or payload.get("repo") != args.repo:
        raise RuntimeError("Native author response does not identify the selected target; reconcile before retrying")
    if args.command in ("update", "ready") and (
        type(payload.get("number")) is not int or payload["number"] != args.number
    ):
        raise RuntimeError("Native author response does not identify the selected PR; reconcile before retrying")
    if args.command == "ready":
        action = payload.get("actions")
        draft = action.get("draft") if isinstance(action, dict) else None
        status = draft.get("status") if isinstance(draft, dict) else None
        if (
            payload.get("schema") != "agent-worktrees.pr-ready"
            or type(payload.get("version")) is not int or payload["version"] != 1
            or not isinstance(support.get("provider"), str) or not support["provider"]
            or not (
                payload.get("provider") == support["provider"]
                or (status == "not-attempted" and "provider" in payload and payload["provider"] is None)
            )
            or status not in ("not-attempted", "confirmed", "failed", "unknown")
            or type(payload.get("ok")) is not bool
            or payload["ok"] != (status == "confirmed")
            or (payload["ok"] and result.returncode)
            or (not payload["ok"] and (
                not isinstance(payload.get("error"), str) or not payload["error"].strip()
            ))
            or (payload["ok"] and payload.get("error"))
        ):
            raise RuntimeError("Native readiness response is unconfirmed; reconcile this PR before retrying")
    if args.command == "update" and support.get("provider") in ("github", "gitea"):
        from .native_metadata import validate
        validate(args, payload, result.returncode, provider=support["provider"])
    if result.returncode or payload.get("ok") is not True:
        return result.returncode or 1, payload
    if args.command == "push" and (
        payload.get("head") != args.expected_head or payload.get("observed_head") != args.expected_head
        or payload.get("branch") != args.head or payload.get("publication_state") != "pushed"
        or (getattr(args, "credential_command", None) is not None
            and payload.get("provider_observed_head") != args.expected_head)
    ):
        raise RuntimeError("Native source response does not confirm the selected candidate; reconcile before retrying")
    return 0, payload
