"""Capability-selected candidate-fenced PR comment and review forwarding."""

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

COMMENT_SCHEMA = "agent-worktrees.pr-comment"
REVIEW_SCHEMA = "agent-worktrees.pr-review"
VALID_EVENTS = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def failure(
    args: Namespace,
    error: str,
    *,
    provider: str | None = None,
    status: str = "not-attempted",
) -> dict[str, Any]:
    """Preserve exact request identity even when owner output is lost."""
    is_review = args.command == "review"
    payload: dict[str, Any] = {
        "schema": REVIEW_SCHEMA if is_review else COMMENT_SCHEMA,
        "version": 1,
        "repo": args.repo,
        "number": args.number,
        "operation_id": args.operation_id,
        "expected_head": args.expected_head,
        "observed_head": None,
        "provider": provider,
        "actor": None,
        "ok": False,
        "reason": "owner-unconfirmed" if status == "unknown" else "admission-refused",
        "error": error,
        "receipt": None,
        "actions": {"review" if is_review else "comment": {"status": status}},
    }
    if is_review:
        raw_event = getattr(args, "event", "")
        payload["event"] = raw_event.strip().upper() if isinstance(raw_event, str) else str(raw_event)
    return payload


_EXPECTED_REVIEW_STATE: dict[str, dict[str, str]] = {
    "github": {
        "APPROVED": "APPROVED",
        "CHANGES_REQUESTED": "CHANGES_REQUESTED",
        "COMMENTED": "COMMENTED",
    },
    "gitea": {
        "APPROVED": "APPROVED",
        "CHANGES_REQUESTED": "REQUEST_CHANGES",
        "COMMENTED": "COMMENT",
    },
}


def _validate_receipt(
    receipt: Any,
    *,
    actor: str,
    provider: str,
    is_review: bool,
    expected_head: str,
    canonical_event: str,
) -> bool:
    if not isinstance(receipt, dict):
        return False
    rid = receipt.get("id")
    if type(rid) is not int or not (0 < rid <= 2**63 - 1):
        return False
    author = receipt.get("author")
    if not isinstance(author, str) or not author.strip() or author.strip().casefold() != actor.strip().casefold():
        return False
    if is_review:
        commit_id = receipt.get("commit_id")
        state = receipt.get("state")
        expected_state = (_EXPECTED_REVIEW_STATE.get(provider) or {}).get(canonical_event)
        if (
            not isinstance(commit_id, str)
            or commit_id.strip().lower() != expected_head
            or not isinstance(state, str)
            or expected_state is None
            or state.strip().upper() != expected_state
        ):
            return False
    return True


def _validate(
    body: Any, args: Namespace, provider: str, code: int, *, canonical_event: str,
) -> None:
    if not isinstance(body, dict):
        raise ValueError("Invalid native feedback response")
    is_review = args.command == "review"
    actions = body.get("actions")
    action = actions.get("review" if is_review else "comment") if isinstance(actions, dict) else None
    status = action.get("status") if isinstance(action, dict) else None
    confirmed = status == "confirmed"
    if (
        body.get("schema") != (REVIEW_SCHEMA if is_review else COMMENT_SCHEMA)
        or type(body.get("version")) is not int
        or body["version"] != 1
        or body.get("repo") != args.repo
        or type(body.get("number")) is not int
        or body["number"] != args.number
        or body.get("operation_id") != args.operation_id
        or body.get("expected_head") != args.expected_head
        or (is_review and body.get("event") != canonical_event)
        or status not in ("not-attempted", "confirmed", "failed", "unknown")
        or not (
            body.get("provider") == provider
            or (status == "not-attempted" and "provider" in body and body["provider"] is None)
        )
        or type(body.get("ok")) is not bool
        or body["ok"] != confirmed
        or bool(code) == confirmed
        or not isinstance(body.get("reason"), str)
        or not body["reason"]
        or (confirmed and body.get("error"))
        or (not confirmed and (not isinstance(body.get("error"), str) or not body["error"].strip()))
    ):
        raise ValueError("Inconsistent native feedback response")
    if confirmed:
        reconciled = body.get("reconciled")
        if reconciled is not None and type(reconciled) is not bool:
            raise ValueError("Invalid reconciled indicator in native feedback response")
        if not reconciled and body.get("observed_head") != args.expected_head:
            raise ValueError("Fresh native feedback confirmation lacks matching observed_head")
        actor = body.get("actor")
        if (
            not isinstance(actor, str)
            or not actor.strip()
            or not _validate_receipt(
                body.get("receipt"),
                actor=actor,
                provider=provider,
                is_review=is_review,
                expected_head=args.expected_head,
                canonical_event=canonical_event,
            )
        ):
            raise ValueError("Native feedback confirmation lacks actor or receipt readback evidence")


def _shadow_only_from_config_file(path_raw: object, repo: str) -> bool:
    if not isinstance(path_raw, str) or not path_raw.strip():
        return False
    config_path = Path(path_raw)
    if not config_path.is_file():
        return False
    import yaml

    from .shadow_only import parse_shadow_only_flag

    try:
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return False
    if not isinstance(loaded, dict):
        return False
    candidates: list[dict[str, Any]] = []
    top_pr = loaded.get("pr")
    if isinstance(top_pr, dict):
        candidates.append(top_pr)
    repos = loaded.get("repos")
    if isinstance(repos, dict):
        repo_cf = repo.casefold()
        for key, entry in repos.items():
            if not isinstance(entry, dict):
                continue
            pr_sec = entry.get("pr")
            if not isinstance(pr_sec, dict):
                continue
            entry_repo = str(pr_sec.get("repository") or "").strip()
            if (
                key == "pr-worker"
                or (isinstance(key, str) and key.casefold() == repo_cf)
                or (entry_repo and entry_repo.casefold() == repo_cf)
            ):
                candidates.append(pr_sec)
    for pr_sec in candidates:
        if parse_shadow_only_flag(pr_sec.get("shadow_only")):
            return True
    return False


def _resolve_local_shadow_only(args: Namespace, provider: str) -> bool:
    if _shadow_only_from_config_file(getattr(args, "config", None), str(args.repo)):
        return True
    from .repo_config import resolve_repo_config

    claimant = getattr(args, "claimant_dir", None)
    cwd = Path(claimant) if isinstance(claimant, str) and claimant.strip() else None
    try:
        resolved = resolve_repo_config(
            str(args.repo),
            cwd=cwd,
            protocol=provider,
        )
    except ValueError as exc:
        if "shadow_only" in str(exc):
            raise
        return False
    except OSError:
        return False
    return bool(resolved.shadow_only)


def run(args: Namespace, prefix: list[str]) -> tuple[int, dict[str, Any]]:
    """Negotiate the selected owner, dispatch once, and preserve its envelope."""
    from .native_author import anchor_caller_path, capability, claimant_run_kwargs, config_options

    is_review = args.command == "review"
    if type(args.number) is not int or not (0 < args.number <= 2**63 - 1):
        raise ValueError("--number must be a positive native PR number")
    if not isinstance(args.expected_head, str) or _FULL_SHA_RE.fullmatch(args.expected_head) is None:
        raise ValueError("--expected-head must be a full lowercase Git commit SHA")
    if not isinstance(args.operation_id, str) or _OP_ID_RE.fullmatch(args.operation_id) is None:
        raise ValueError("--operation-id must match [A-Za-z0-9_.:-]{1,128}")

    canonical_event = ""
    if is_review:
        raw_event = getattr(args, "event", "")
        canonical_event = raw_event.strip().upper() if isinstance(raw_event, str) else ""
        if canonical_event not in VALID_EVENTS:
            raise ValueError(f"--event must be one of {VALID_EVENTS}; got {raw_event!r}")

    body_text: str | None = getattr(args, "body", None)
    body_file: str | None = getattr(args, "body_file", None)
    if body_text is not None and ("\0" in body_text):
        raise ValueError("--body must not contain NUL bytes")
    if body_file is not None:
        if not body_file or "\0" in body_file or not Path(body_file).is_file():
            raise ValueError("Explicit --body-file is unavailable")
    if not is_review:
        if body_file is None and (body_text is None or not body_text.strip()):
            raise ValueError("Native comment requires a nonblank --body or readable --body-file")
    elif canonical_event in ("COMMENTED", "CHANGES_REQUESTED"):
        if body_file is None and (body_text is None or not body_text.strip()):
            raise ValueError(
                f"Native review with --event {canonical_event} requires a nonblank --body or --body-file"
            )

    run_kwargs = claimant_run_kwargs(args)
    has_claimant = bool(run_kwargs)
    operation = "review-submit" if is_review else "comment-post"
    support = capability(args, prefix, operation)
    provider = str(support["provider"])
    local_repo_shadow_only = _resolve_local_shadow_only(args, provider)
    effective_shadow = bool(support.get("shadow_only", False)) or local_repo_shadow_only
    from .protocol_base import ADO_VERDICT_VOTE_CODES, enforce_mutation_allowed
    enforce_mutation_allowed(
        operation,
        provider=provider,
        shadow_only=effective_shadow,
        vote=(
            ADO_VERDICT_VOTE_CODES.get(canonical_event)
            if is_review and provider == "azure-devops"
            else None
        ),
    )

    verb = "pr-author-review" if is_review else "pr-author-comment"
    argv = [
        *prefix, verb, f"--repo={args.repo}", "--json",
        f"--number={args.number}",
        f"--expected-head={args.expected_head}",
        f"--operation-id={args.operation_id}",
        *config_options(args),
    ]
    if is_review:
        argv.append(f"--event={canonical_event}")
    if body_file is not None:
        argv.append(f"--body-file={anchor_caller_path(body_file, has_claimant_dir=has_claimant)}")
    elif body_text is not None:
        argv.append(f"--body={body_text}")

    parsed: Any = None
    try:
        response = run_command(argv, timeout=90.0, **run_kwargs)
        candidate = json.loads(response.stdout)
        json.dumps(candidate, allow_nan=False)
        parsed = candidate
        _validate(parsed, args, provider, response.returncode, canonical_event=canonical_event)
        return response.returncode, parsed
    except OwnedCleanupError as cleanup_error:
        try:
            cleanup_error.retry_cleanup(deadline=time.monotonic() + 5.0)
        except Exception as retry_exc:
            raise cleanup_error from retry_exc
        return 1, failure(
            args,
            (
                "Selected native review response is unconfirmed after delayed cleanup settlement; "
                "retain this operation ID and reconcile before retrying"
                if is_review else
                "Selected native comment response is unconfirmed after delayed cleanup settlement; "
                "retain this operation ID and reconcile before retrying"
            ),
            provider=provider,
            status="unknown",
        )
    except (ValueError, TypeError, RecursionError, OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        result = failure(
            args,
            (
                "Selected native review response is unconfirmed; retain this operation ID and reconcile before retrying"
                if is_review else
                "Selected native comment response is unconfirmed; retain this operation ID and reconcile before retrying"
            ),
            provider=provider,
            status="unknown",
        )
        if isinstance(parsed, dict) and all(
            parsed.get(key) == getattr(args, key)
            for key in ("repo", "number", "operation_id", "expected_head")
        ):
            result["owner_observation"] = {
                key: parsed.get(key)
                for key in ("actor", "observed_head", "receipt", "reason", "error")
            }
        return 1, result
