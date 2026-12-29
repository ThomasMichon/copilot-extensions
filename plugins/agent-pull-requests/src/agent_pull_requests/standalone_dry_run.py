"""Prerequisite-verified ``--dry-run`` evaluation helpers for standalone ``create`` and ``merge``."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cli_convergence import build_mutation_dry_run
from .create_attribution import attributed_body
from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    effective_shadow_only,
    enforce_mutation_allowed,
)
from .repo_config import ResolvedRepoConfig
from .standalone_cli import emit_error


def _resolve_driver_token_once(
    driver: Any, config: ResolvedRepoConfig,
) -> ResolvedToken | None:
    resolver = getattr(driver, "resolve_token", None)
    if callable(resolver):
        resolved = resolver(config)
        if isinstance(resolved, ResolvedToken):
            return resolved
    return None


def find_reusable_open_pr(
    driver: Any,
    repo: str,
    *,
    head: str,
    base: str,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
    raise_on_list_error: bool = False,
) -> dict[str, Any] | None:
    """Return an existing same-repository open PR matching ``(head, base)``, if any."""
    try:
        open_pulls = (
            driver.list_pulls(repo, state="open", limit=100, config=config, token=token)
            if token is not None
            else driver.list_pulls(repo, state="open", limit=100, config=config)
        )
    except Exception:
        if raise_on_list_error:
            raise
        return None
    for item in open_pulls:
        if not isinstance(item, dict):
            continue
        item_head = str(item.get("headRefName") or item.get("head_branch") or "")
        item_base = str(item.get("baseRefName") or item.get("base_branch") or "")
        item_num = int(item.get("number") or 0)
        if item_num <= 0 or item_head != head or (base and item_base and item_base != base):
            continue
        try:
            cand_status: dict[str, Any] | None = (
                driver.get_status(repo, item_num, config=config, token=token)
                if token is not None
                else driver.get_status(repo, item_num, config=config)
            )
        except (ProtocolError, RuntimeError, ValueError, OSError):
            if raise_on_list_error:
                raise
            cand_status = None
        if cand_status is None:
            continue
        cand_head_repo = str(cand_status.get("headRepository") or "").strip()
        if cand_status.get("isCrossRepository") is True or (
            cand_head_repo and cand_head_repo.casefold() != repo.casefold()
        ):
            continue
        return {**item, "body": cand_status.get("body")}
    return None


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
    cwd: Path,
    worktree_id: str | None,
    source_head_sha: str,
    peer_prefix: Callable[[], list[str]] | None,
) -> int:
    """Verify credentials, target reachability, and body/source policy without publishing."""
    no_open = bool(getattr(args, "no_open", False))
    if no_open:
        prerequisites: dict[str, object] = {
            "protocol": config.protocol,
            "api_base": config.api_base,
            "config_source": config.source,
            "project": config.project,
            "checkout_required": explicit_head is None,
            "no_open": True,
            "credentials_verified": None,
            "target_reachable": None,
            "required_body_sections_ok": None,
            "source_attribution_ok": None,
        }
    else:
        enforce_mutation_allowed(
            "create_pull",
            provider=config.protocol,
            shadow_only=effective_shadow_only(
                bool(getattr(driver, "shadow_only", False)), config.shadow_only,
            ),
        )
        resolved_tok = _resolve_driver_token_once(driver, config)
        existing_pr: dict[str, Any] | None = None
        if not getattr(args, "new", False):
            existing_pr = find_reusable_open_pr(
                driver, repo, head=head, base=base, config=config,
                token=resolved_tok, raise_on_list_error=True,
            )
        elif resolved_tok is not None:
            driver.list_pulls(repo, state="open", limit=1, config=config, token=resolved_tok)
        else:
            driver.list_pulls(repo, state="open", limit=1, config=config)
        if existing_pr is None:
            validate_required_body_sections(eff_body, config.required_body_sections)
        prerequisites = {
            "protocol": config.protocol,
            "api_base": config.api_base,
            "config_source": config.source,
            "project": config.project,
            "checkout_required": explicit_head is None,
            "credentials_verified": True,
            "target_reachable": True,
            "reuses_existing_pr": existing_pr is not None,
            "required_body_sections_ok": True,
        }
        if existing_pr is not None and int(existing_pr.get("number") or 0) > 0:
            prerequisites["existing_pr_number"] = int(existing_pr["number"])
        if resolved_tok is not None and resolved_tok.auth_kind:
            prerequisites["auth_kind"] = resolved_tok.auth_kind
        try:
            attributed_body(
                args, config, cwd=cwd, worktree_id=worktree_id, head=source_head_sha,
                body=eff_body, existing=existing_pr, peer_prefix=peer_prefix, driver=driver,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            prerequisites["source_attribution_ok"] = False
            emit_dry_run_error(str(exc), repo=repo, exc=exc, prerequisites=prerequisites)
            return 2 if isinstance(exc, ValueError) else 1
        prerequisites["source_attribution_ok"] = True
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
    rediscover_terminal: Callable[..., tuple[int, dict[str, Any]]] | None = None,
) -> int:
    """Verify credentials, PR state, checks, and mergeability for ``merge --dry-run`` without mutating."""
    if config.protocol == "gitea" and eff_auto and not eff_label:
        raise ValueError(
            f"Gitea repository {repo!r} does not support native --auto merge without a "
            "configured pr.automerge_label"
        )
    enforce_mutation_allowed(
        "merge_pull",
        provider=config.protocol,
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)), config.shadow_only,
        ),
    )
    resolved_tok = _resolve_driver_token_once(driver, config)
    pr_status = (
        driver.get_status(repo, number, config=config, token=resolved_tok)
        if resolved_tok is not None
        else driver.get_status(repo, number, config=config)
    )
    if rediscover_terminal is None:
        from .standalone_branch_discovery import rediscover_merge_status_if_terminal

        rediscover_terminal = rediscover_merge_status_if_terminal
    number, pr_status = rediscover_terminal(
        args,
        driver=driver,
        repo=repo,
        number=number,
        pr_status=pr_status,
        config=config,
        raw_key=str(getattr(args, "key", "") or "").strip(),
        token=resolved_tok,
    )
    immediate_merge = not eff_auto and not eff_label
    consent_mode = bool(eff_auto or eff_label or explicit_consent)
    eligible, ineligible_reason, head_sha = check_eligibility(
        pr_status,
        config=config,
        immediate_merge=immediate_merge,
        consent_mode=consent_mode,
    )
    checks_payload = (
        driver.get_checks(repo, number, config=config, token=resolved_tok)
        if resolved_tok is not None
        else driver.get_checks(repo, number, config=config)
    )
    checks_state = str(
        checks_payload.get("state") or checks_payload.get("checks_state") or ""
    ).lower()
    # For ADO, evaluate PR statuses before branch-policy evaluations so unmet blocking
    # policies report the specific policy diagnostic rather than a generic checks failure.
    status_gate_state = (
        str(checks_payload.get("status_state") or "").lower()
        if config.protocol == "azure-devops" and "status_state" in checks_payload
        else checks_state
    )
    checks_head = str(checks_payload.get("head_sha") or "").strip()
    mergeable = str(pr_status.get("mergeable") or "")
    unmet_policies: list[dict[str, str]] = []
    policies_checked = False
    review_decision = str(pr_status.get("reviewDecision") or "")
    merge_state_status = str(pr_status.get("mergeStateStatus") or "").strip().upper()
    github_required_checks_verified = (
        config.protocol == "github"
        and merge_state_status in {"CLEAN", "HAS_HOOKS", "UNSTABLE"}
    )
    if eligible and immediate_merge:
        if checks_head and head_sha and checks_head.casefold() != head_sha.casefold():
            eligible = False
            ineligible_reason = (
                f"pull request head moved between status and checks reads "
                f"({head_sha[:12]} -> {checks_head[:12]})"
            )
        elif config.protocol == "azure-devops" and not head_sha.strip():
            eligible = False
            ineligible_reason = "Azure DevOps PR source commit (lastMergeSourceCommit) is unavailable"
        elif config.protocol == "github" and review_decision.strip().upper() == "REVIEW_REQUIRED":
            eligible = False
            ineligible_reason = "GitHub branch protection requires review approval (REVIEW_REQUIRED)"
        elif (
            config.protocol == "github"
            and merge_state_status
            and not github_required_checks_verified
        ):
            eligible = False
            ineligible_reason = (
                f"GitHub merge state is {merge_state_status} "
                "(required checks, branch freshness, or branch protection not satisfied)"
            )
        elif mergeable.strip().upper() != "MERGEABLE":
            eligible = False
            ineligible_reason = (
                f"pull request mergeability is not confirmed (observed: {mergeable or 'unknown'})"
            )
        elif not github_required_checks_verified and status_gate_state in {"failure", "error"}:
            eligible = False
            ineligible_reason = f"checks are failing ({status_gate_state})"
        elif not github_required_checks_verified and status_gate_state in {"pending", "in_progress", "queued", "expected"}:
            eligible = False
            ineligible_reason = f"checks are still pending ({status_gate_state})"
        else:
            policy_reader = getattr(driver, "get_policy_evaluations", None)
            if callable(policy_reader):
                pol = policy_reader(
                    repo,
                    number,
                    project_id=str(pr_status.get("projectId") or ""),
                    config=config,
                    token=resolved_tok,
                )
                policies_checked = True
                raw_unmet = pol.get("blocking_unmet") if isinstance(pol, dict) else None
                if isinstance(raw_unmet, list) and raw_unmet:
                    unmet_policies = [
                        {"name": str(item.get("name") or "policy"), "status": str(item.get("status") or "unknown")}
                        for item in raw_unmet
                        if isinstance(item, dict)
                    ]
                    detail = ", ".join(f"{p['name']} ({p['status']})" for p in unmet_policies)
                    eligible = False
                    ineligible_reason = f"blocking branch policy unsatisfied: {detail}"
    identity_checked = False
    if eligible and config.protocol == "azure-devops" and (eff_auto or explicit_consent):
        id_reader = getattr(driver, "_authenticated_user_id", None)
        if callable(id_reader) and resolved_tok is not None:
            uid = id_reader(config, resolved_tok)
            identity_checked = True
            if not isinstance(uid, str) or not uid.strip():
                eligible = False
                ineligible_reason = "Azure DevOps connectionData did not include authenticatedUser.id"
    label_checked = False
    if eligible and config.protocol == "gitea" and eff_label:
        label_reader = getattr(driver, "_all_repo_labels", None)
        if callable(label_reader):
            repo_labels = label_reader(repo, config=config, token=resolved_tok)
            label_checked = True
            if not isinstance(repo_labels, dict) or eff_label.casefold() not in repo_labels:
                eligible = False
                ineligible_reason = f"Gitea consent label not found on {repo}: {eff_label!r}"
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
    if identity_checked:
        prerequisites["auto_complete_identity_verified"] = eligible
    if label_checked:
        prerequisites["consent_label_exists"] = eligible
    if policies_checked:
        prerequisites["blocking_policies_ok"] = len(unmet_policies) == 0
        if unmet_policies:
            prerequisites["unmet_blocking_policies"] = unmet_policies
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
