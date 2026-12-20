"""Prerequisite-verified ``--dry-run`` evaluation helpers for standalone ``create`` and ``merge``."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from typing import Any

from .cli_convergence import build_mutation_dry_run
from .repo_config import ResolvedRepoConfig
from .standalone_cli import emit_error


def validate_required_body_sections(body: str, required_sections: tuple[str, ...]) -> None:
    """Validate that every configured required PR body section has non-empty content."""
    if not required_sections:
        return
    missing: list[str] = []
    for section in required_sections:
        pattern = re.compile(
            rf"(?im)^\s*#{{1,6}}\s+{re.escape(section)}\s*$\n(.*?)(?=^\s*#{{1,6}}\s+|\Z)",
            re.DOTALL,
        )
        match = pattern.search(body)
        if match is None or not match.group(1).strip():
            missing.append(section)
    if missing:
        raise ValueError(
            f"PR body is missing required non-empty section(s): {', '.join(missing)}"
        )


def emit_dry_run_error(
    message: str,
    *,
    repo: str | None = None,
    number: int | None = None,
    exc: BaseException | None = None,
    prerequisites: dict[str, Any] | None = None,
) -> None:
    """Emit a structured ``ok: false, dry_run: true`` JSON error envelope."""
    payload: dict[str, object] = {"ok": False, "dry_run": True, "error": message}
    if repo:
        payload["repo"] = repo
    if number is not None:
        payload["number"] = number
    if prerequisites is not None:
        payload["prerequisites"] = prerequisites
    if exc is not None and hasattr(exc, "retryable"):
        payload["retryable"] = bool(getattr(exc, "retryable", False))
        if hasattr(exc, "refresh_hint_sent"):
            payload["refresh_hint_sent"] = bool(getattr(exc, "refresh_hint_sent", False))
    from . import consumer_telemetry, rotating_logs

    consumer_telemetry.note_failure_reason(message, exc=exc)
    rotating_logs.note_cli_detail(message)
    print(json.dumps(payload))


def emit_create_or_merge_error(
    message: str,
    *,
    json_mode: bool,
    is_dry: bool,
    repo: str | None = None,
    number: int | None = None,
    exc: BaseException | None = None,
) -> None:
    if is_dry:
        emit_dry_run_error(message, repo=repo, number=number, exc=exc)
    else:
        emit_error(message, json_mode=json_mode, repo=repo, number=number, exc=exc)


def execute_create_dry_run(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    head: str,
    base: str,
    eff_title: str,
    eff_body: str,
    explicit_head: object,
    config: ResolvedRepoConfig,
) -> int:
    """Verify body sections, credentials, and read-only target reachability for ``create --dry-run``."""
    if not getattr(args, "no_open", False):
        validate_required_body_sections(eff_body, config.required_body_sections)
    cred_info: dict[str, str] = {}
    verifier = getattr(driver, "verify_credentials", None)
    if callable(verifier):
        cred_info = verifier(config)
    driver.list_pulls(repo, state="open", limit=1, config=config)
    prerequisites: dict[str, object] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "config_source": config.source,
        "project": config.project,
        "checkout_required": explicit_head is None,
        "credentials_verified": True,
        "target_reachable": True,
        "required_body_sections_ok": True,
    }
    if cred_info.get("auth_kind"):
        prerequisites["auth_kind"] = cred_info["auth_kind"]
    args.repo = repo
    args.head = head
    args.base = base
    args.title = eff_title
    plan = build_mutation_dry_run(
        args,
        extra_step_fields={
            "protocol": config.protocol,
            "api_base": config.api_base,
            "prerequisites": prerequisites,
        },
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def execute_merge_dry_run(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    number: int,
    config: ResolvedRepoConfig,
    eff_auto: bool,
    eff_label: str,
    explicit_consent: bool,
    check_eligibility: Callable[..., tuple[bool, str, str]],
) -> int:
    """Verify credentials, PR state, checks, and mergeability for ``merge --dry-run`` without mutating."""
    pr_status = driver.get_status(repo, number, config=config)
    immediate_merge = not eff_auto and not eff_label
    consent_mode = bool(eff_auto or eff_label or explicit_consent)
    eligible, ineligible_reason, head_sha = check_eligibility(
        pr_status,
        config=config,
        immediate_merge=immediate_merge,
        consent_mode=consent_mode,
    )
    checks_payload = driver.get_checks(repo, number, config=config)
    checks_state = str(
        checks_payload.get("state") or checks_payload.get("checks_state") or ""
    ).lower()
    mergeable = str(pr_status.get("mergeable") or "")
    if eligible and immediate_merge:
        if not mergeable.strip():
            eligible = False
            ineligible_reason = "pull request mergeability is unknown or still computing"
        elif checks_state in {"failure", "error"}:
            eligible = False
            ineligible_reason = f"checks are failing ({checks_state})"
        elif checks_state in {"pending", "in_progress", "queued"}:
            eligible = False
            ineligible_reason = f"checks are still pending ({checks_state})"
    merge_mode = (
        "consent"
        if (eff_label or explicit_consent)
        else ("auto" if eff_auto else "now")
    )
    prerequisites: dict[str, object] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "config_source": config.source,
        "project": config.project,
        "checkout_required": False,
        "credentials_verified": True,
        "mode": merge_mode,
        "state": str(pr_status.get("state") or ""),
        "is_draft": bool(pr_status.get("isDraft", False)),
        "mergeable": mergeable,
        "review_decision": str(pr_status.get("reviewDecision") or ""),
        "checks_state": checks_state,
        "head_sha": head_sha,
        "eligible": eligible,
    }
    if not eligible:
        prerequisites["reason"] = ineligible_reason
        emit_dry_run_error(
            f"cannot merge {repo}#{number}: {ineligible_reason}",
            repo=repo,
            number=number,
            prerequisites=prerequisites,
        )
        return 2
    args.repo = repo
    args.number = number
    plan = build_mutation_dry_run(
        args,
        extra_step_fields={
            "protocol": config.protocol,
            "api_base": config.api_base,
            "mode": merge_mode,
            "head_sha": head_sha,
            "prerequisites": prerequisites,
        },
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0
