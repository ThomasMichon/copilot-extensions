"""Capability-selected candidate-fenced, confirmed PR close forwarding."""

from __future__ import annotations

from argparse import Namespace
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError

from .native_command import run_command

CLOSE_SCHEMA = "agent-worktrees.pr-close"
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_COMMENT_STATUSES = frozenset({"skipped", "not-attempted", "confirmed", "failed", "unknown"})
_CLOSE_STATUSES = frozenset({"not-attempted", "confirmed", "failed", "unknown"})


def _has_requested_comment(args: Namespace) -> bool:
    return (
        getattr(args, "comment", None) is not None
        or getattr(args, "comment_file", None) is not None
    )


def failure(
    args: Namespace,
    error: str,
    *,
    provider: str | None = None,
    close_status: str = "not-attempted",
    comment_status: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Preserve exact close request identity even when owner output is lost."""
    if comment_status is None:
        if close_status == "unknown":
            comment_status = "unknown" if _has_requested_comment(args) else "skipped"
        else:
            comment_status = "not-attempted" if _has_requested_comment(args) else "skipped"
    if reason is None:
        reason = "owner-unconfirmed" if close_status == "unknown" else "admission-refused"
    return {
        "schema": CLOSE_SCHEMA,
        "version": 1,
        "repo": args.repo,
        "number": args.number,
        "operation_id": args.operation_id,
        "expected_head": args.expected_head,
        "observed_head": None,
        "provider": provider,
        "actor": None,
        "ok": False,
        "reason": reason,
        "error": error,
        "receipt": None,
        "actions": {
            "comment": {"status": comment_status},
            "close": {"status": close_status},
        },
    }


def _positive_int(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _validate_receipt(
    receipt: Any,
    *,
    expected_head: str,
    expect_comment: bool,
) -> bool:
    if not isinstance(receipt, dict):
        return False
    if str(receipt.get("state") or "").strip().lower() != "closed":
        return False
    closed_head = receipt.get("closed_head")
    if not isinstance(closed_head, str) or closed_head.strip().lower() != expected_head:
        return False
    if expect_comment:
        comment = receipt.get("comment")
        if not isinstance(comment, dict):
            return False
        if not (_positive_int(comment.get("id")) or _positive_int(comment.get("thread_id"))):
            return False
    return True


def _validate(body: Any, args: Namespace, provider: str, code: int) -> None:
    if not isinstance(body, dict):
        raise ValueError("Invalid native close response")
    actions = body.get("actions")
    comment_action = actions.get("comment") if isinstance(actions, dict) else None
    close_action = actions.get("close") if isinstance(actions, dict) else None
    comment_status = comment_action.get("status") if isinstance(comment_action, dict) else None
    close_status = close_action.get("status") if isinstance(close_action, dict) else None
    expect_comment = _has_requested_comment(args)
    confirmed = close_status == "confirmed" and (
        comment_status == "confirmed" if expect_comment else comment_status == "skipped"
    )
    if (
        body.get("schema") != CLOSE_SCHEMA
        or type(body.get("version")) is not int
        or body["version"] != 1
        or body.get("repo") != args.repo
        or type(body.get("number")) is not int
        or body["number"] != args.number
        or body.get("operation_id") != args.operation_id
        or body.get("expected_head") != args.expected_head
        or comment_status not in _COMMENT_STATUSES
        or close_status not in _CLOSE_STATUSES
        or (not expect_comment and comment_status != "skipped")
        or (expect_comment and comment_status == "skipped")
        or not (
            body.get("provider") == provider
            or (
                close_status == "not-attempted"
                and comment_status in ("skipped", "not-attempted")
                and "provider" in body
                and body["provider"] is None
            )
        )
        or type(body.get("ok")) is not bool
        or body["ok"] != confirmed
        or bool(code) == confirmed
        or not isinstance(body.get("reason"), str)
        or not body["reason"]
        or (confirmed and body.get("error"))
        or (not confirmed and (not isinstance(body.get("error"), str) or not body["error"].strip()))
    ):
        raise ValueError("Inconsistent native close response")
    if confirmed:
        reconciled = body.get("reconciled")
        if reconciled is not None and type(reconciled) is not bool:
            raise ValueError("Invalid reconciled indicator in native close response")
        if not reconciled and body.get("observed_head") != args.expected_head:
            raise ValueError("Fresh native close confirmation lacks matching observed_head")
        actor = body.get("actor")
        if (
            not isinstance(actor, str)
            or not actor.strip()
            or not _validate_receipt(
                body.get("receipt"),
                expected_head=args.expected_head,
                expect_comment=expect_comment,
            )
        ):
            raise ValueError("Native close confirmation lacks actor or receipt readback evidence")


def run(args: Namespace, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    """Negotiate pr-close capability, dispatch once with --confirm, and validate."""
    from .native_author import anchor_caller_path, capability, claimant_run_kwargs, config_options

    if not getattr(args, "confirm", False):
        return 1, failure(
            args,
            "Native close requires explicit --confirm after operator approval; "
            "no remote close was attempted",
            reason="confirmation-required",
        )
    if type(args.number) is not int or not (0 < args.number <= 2**63 - 1):
        raise ValueError("--number must be a positive native PR number")
    if not isinstance(args.expected_head, str) or _FULL_SHA_RE.fullmatch(args.expected_head) is None:
        raise ValueError("--expected-head must be a full lowercase Git commit SHA")
    if not isinstance(args.operation_id, str) or _OP_ID_RE.fullmatch(args.operation_id) is None:
        raise ValueError("--operation-id must match [A-Za-z0-9_.:-]{1,128}")

    comment_text: str | None = getattr(args, "comment", None)
    comment_file: str | None = getattr(args, "comment_file", None)
    if comment_text is not None:
        if not isinstance(comment_text, str) or not comment_text.strip() or "\0" in comment_text:
            raise ValueError("Explicit --comment must be a nonblank UTF-8 string without NUL bytes")
    if comment_file is not None:
        if not isinstance(comment_file, str) or not comment_file or "\0" in comment_file or not Path(comment_file).is_file():
            raise ValueError("Explicit --comment-file is unavailable")

    run_kwargs = claimant_run_kwargs(args)
    has_claimant = bool(run_kwargs)
    support = capability(args, prefix, "pr-close")
    provider = str(support["provider"])

    argv = [
        *prefix, "pr-author-close", f"--repo={args.repo}", "--json",
        f"--number={args.number}",
        f"--expected-head={args.expected_head}",
        f"--operation-id={args.operation_id}",
        "--confirm",
        *config_options(args),
    ]
    if comment_file is not None:
        argv.append(f"--comment-file={anchor_caller_path(comment_file, has_claimant_dir=has_claimant)}")
    elif comment_text is not None:
        argv.append(f"--comment={comment_text}")

    parsed: Any = None
    try:
        response = run_command(argv, timeout=90.0, **run_kwargs)
        candidate = json.loads(response.stdout)
        json.dumps(candidate, allow_nan=False)
        parsed = candidate
        _validate(parsed, args, provider, response.returncode)
        return response.returncode, parsed
    except OwnedCleanupError as cleanup_error:
        try:
            cleanup_error.retry_cleanup(deadline=time.monotonic() + 5.0)
        except Exception as retry_exc:
            raise cleanup_error from retry_exc
        return 1, failure(
            args,
            "Selected native close response is unconfirmed after delayed cleanup settlement; "
            "retain this operation ID and reconcile before retrying",
            provider=provider,
            close_status="unknown",
        )
    except (ValueError, TypeError, RecursionError, OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        result = failure(
            args,
            "Selected native close response is unconfirmed; retain this operation ID and reconcile before retrying",
            provider=provider,
            close_status="unknown",
        )
        if isinstance(parsed, dict) and all(
            parsed.get(key) == getattr(args, key)
            for key in ("repo", "number", "operation_id", "expected_head")
        ):
            result["owner_observation"] = {
                key: parsed.get(key)
                for key in ("actor", "observed_head", "receipt", "actions", "reason", "error")
                if key in parsed
            }
        return 1, result
