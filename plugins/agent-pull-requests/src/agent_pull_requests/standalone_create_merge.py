"""Standalone ``create`` and ``merge`` CLI verbs for ``agent-pull-requests``.

Executes PR creation and merge/consent operations directly via standalone
``PRProtocolDriver`` implementations (GitHub/GHE, Gitea, Azure DevOps) with
idempotency reconciliation, mention sanitization, and automatic dynamic
subscription lifecycle enrollment/retirement — zero fallback to
``agent-worktrees`` PR commands.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .cli_convergence import (
    build_mutation_dry_run,
    convergence_enabled,
    record_created_pr_artifact,
    sanitize_outbound_mentions,
)
from .cli_idempotency import IdempotencyLedger, ReconcileResult
from .dynamic_subscriptions import _normalize_api_base
from .protocol_base import ProtocolError, strip_wip_title
from .protocol_drivers import get_protocol_driver, resolve_driver_and_config
from .protocol_github import github_endpoints
from .repo_config import (
    ResolvedRepoConfig,
    _api_bases_match,
    _find_git_root,
    _git_output,
    _read_git_origin_url,
    parse_remote_slug_and_protocol,
)
from .standalone_cli import (
    emit_error,
    resolve_cwd,
    resolve_pr_target,
    resolve_project,
    resolve_target,
)
from .standalone_subscriptions import (
    WatchRequest,
    enroll_for_author_lifecycle,
    notify_master_refresh_hint,
    resolve_state_root,
    retire_for_pr,
)
from .standalone_worktree import (
    current_git_branch,
    current_git_head_sha,
    derive_publication_branch,
    git_push_branch,
    latest_git_commit_subject,
    resolve_active_tracked_pr_entry,
    resolve_local_worktree_id,
    update_local_tracked_pr,
    validate_publication_branch,
)


def read_text_input(
    args: argparse.Namespace,
    *,
    text_attr: str = "body",
    file_attr: str = "body_file",
    required: bool = False,
) -> str:
    file_path = getattr(args, file_attr, None)
    if file_path:
        text = Path(str(file_path)).read_text(encoding="utf-8")
    else:
        raw = getattr(args, text_attr, None)
        text = str(raw) if raw is not None else ""
    if required and not text.strip():
        raise ValueError(
            f"{args.command} requires non-empty --{text_attr.replace('_', '-')} "
            f"or --{file_attr.replace('_', '-')}"
        )
    if getattr(args, "allow_mentions", False):
        return text
    return sanitize_outbound_mentions(text)


def _validate_required_body_sections(body: str, required_sections: tuple[str, ...]) -> None:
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


def _effective_push_urls(git_root: Path, remote: str = "origin") -> list[str]:
    """Return all effective push URLs for ``remote``, honoring ``pushurl`` and ``pushInsteadOf``."""
    raw = _git_output(git_root, "remote", "get-url", "--push", "--all", remote)
    if raw is not None:
        urls = [line.strip() for line in raw.splitlines() if line.strip()]
        if urls:
            return urls
    fallback = _read_git_origin_url(git_root) if remote == "origin" else ""
    return [fallback] if fallback else []


def validate_checkout_push_binding(cwd: Path, repo: str, config: ResolvedRepoConfig) -> None:
    """Confirm every effective push URL for ``origin`` matches target and enforce publication_checks."""
    if config.publication_checks:
        raise ValueError(
            f"repository {repo!r} configures pr.publication_checks "
            f"({', '.join(config.publication_checks)}), which require Worktrees pre-publication "
            "verification; pass an explicit --worktrees-command"
        )
    git_root = _find_git_root(cwd) or cwd
    push_urls = _effective_push_urls(git_root, remote="origin")
    if not push_urls:
        raise ValueError(
            f"local checkout {cwd} has no origin push URL; refusing to push for target {repo!r}"
        )
    for push_url in push_urls:
        origin_slug, origin_proto, origin_api = parse_remote_slug_and_protocol(push_url)
        if not origin_slug or origin_slug.casefold() != repo.casefold():
            raise ValueError(
                f"refusing local push: effective push destination {origin_slug or push_url!r} "
                f"does not match target repository {repo!r}"
            )
        if origin_proto is not None and origin_proto != config.protocol:
            raise ValueError(
                f"refusing local push: effective push destination protocol {origin_proto!r} "
                f"does not match target protocol {config.protocol!r}"
            )
        if config.protocol == "github":
            origin_rest, _ = github_endpoints(origin_api)
            cfg_rest, _ = github_endpoints(config.api_base)
            if origin_rest.casefold() != cfg_rest.casefold():
                raise ValueError(
                    f"refusing local push: effective push destination endpoint {origin_rest!r} "
                    f"does not match target endpoint {cfg_rest!r}"
                )
        else:
            norm_origin_api = _normalize_api_base(origin_api) if origin_api else ""
            norm_cfg_api = _normalize_api_base(config.api_base) if config.api_base else ""
            if norm_origin_api and norm_cfg_api and not _api_bases_match(
                config.protocol, norm_origin_api, norm_cfg_api,
            ):
                raise ValueError(
                    f"refusing local push: effective push destination endpoint {norm_origin_api!r} "
                    f"does not match target endpoint {norm_cfg_api!r}"
                )


def _capture_create_baseline(
    driver: Any, repo: str, *, config: ResolvedRepoConfig, source_head_sha: str,
) -> dict[str, Any]:
    preexisting: list[int] = []
    baseline_captured = False
    try:
        pulls = driver.list_pulls(repo, state="all", limit=100, config=config)
        preexisting = [
            int(item["number"])
            for item in pulls
            if isinstance(item, dict) and int(item.get("number") or 0) > 0
        ]
        baseline_captured = len(pulls) < 100
    except Exception:
        baseline_captured = False
    return {
        "baseline_captured": baseline_captured,
        "preexisting_numbers": preexisting,
        "source_head_sha": source_head_sha,
    }


def _reconcile_standalone_create(
    driver: Any,
    repo: str,
    *,
    head: str,
    base: str,
    title: str,
    config: ResolvedRepoConfig,
    raw_key: str,
    attempt_meta: dict[str, Any] | None = None,
) -> ReconcileResult:
    meta = dict(attempt_meta or {})
    if not meta.get("baseline_captured"):
        return (
            "uncertain",
            f"previous create with --key {raw_key!r} has no complete pre-dispatch baseline; "
            "reconcile provider state manually before retrying",
        )
    raw_pre = meta.get("preexisting_numbers")
    preexisting = {int(n) for n in raw_pre if isinstance(n, int)} if isinstance(raw_pre, list) else set()
    expected_sha = str(meta.get("source_head_sha") or "").strip().lower()
    limit = 100
    try:
        # Search across ALL states (open, closed, merged) and ignore any PR that existed
        # before this attempt was dispatched.
        pulls = driver.list_pulls(repo, state="all", limit=limit, config=config)
    except Exception as exc:
        return (
            "uncertain",
            f"previous create with --key {raw_key!r} failed reconciliation ({exc}); check PR status",
        )
    want_fork_owner, has_fork_sep, head_branch_only = head.partition(":")
    expected_head_branch = head_branch_only if has_fork_sep else head
    for item in pulls:
        num = int(item.get("number") or 0)
        if num <= 0 or num in preexisting:
            continue
        item_head = str(item.get("headRefName") or item.get("head_branch") or "")
        item_base = str(item.get("baseRefName") or item.get("base_branch") or "")
        item_title = str(item.get("title") or "")
        item_sha = str(item.get("headRefOid") or item.get("head_sha") or "").strip().lower()
        if item_head != expected_head_branch or (base and item_base and item_base != base) or item_title != title:
            continue
        if expected_sha and item_sha and item_sha != expected_sha:
            continue
        try:
            cand_status = driver.get_status(repo, num, config=config)
        except (ProtocolError, RuntimeError, ValueError, OSError):
            return (
                "uncertain",
                f"previous create with --key {raw_key!r} could not verify head repository of PR #{num}",
            )
        cand_head_repo = str(cand_status.get("headRepository") or "").strip()
        if has_fork_sep:
            cand_owner = cand_head_repo.split("/", 1)[0] if "/" in cand_head_repo else ""
            if cand_owner and cand_owner.casefold() != want_fork_owner.casefold():
                continue
        elif cand_status.get("isCrossRepository") is True or (
            cand_head_repo and cand_head_repo.casefold() != repo.casefold()
        ):
            continue
        return (
            "applied",
            {
                "repo": repo,
                "number": num,
                "url": str(item.get("url") or ""),
                "title": item_title,
                "head": item_head,
                "base": item_base,
                "state": str(item.get("state") or "").lower(),
                "created": True,
            },
        )
    if len(pulls) >= limit:
        return (
            "uncertain",
            f"previous create with --key {raw_key!r} could not prove non-application "
            f"from a truncated listing ({len(pulls)} PRs); reconcile manually",
        )
    return ("not_applied", None)


def _reconcile_standalone_merge(
    driver: Any,
    repo: str,
    number: int,
    *,
    method: str,
    auto: bool,
    config: ResolvedRepoConfig,
    raw_key: str,
) -> ReconcileResult:
    try:
        status = driver.get_status(repo, number, config=config)
    except Exception as exc:
        return (
            "uncertain",
            f"previous merge with --key {raw_key!r} failed reconciliation ({exc}); check PR status",
        )
    pr_state = str(status.get("state") or "").lower()
    if bool(status.get("merged")) or pr_state == "merged":
        return (
            "applied",
            {
                "repo": repo,
                "number": number,
                "merged": True,
                "method": method,
                "auto": auto,
                "message": f"reconciled merged PR {repo}#{number}",
            },
        )
    if pr_state == "open" and not auto:
        return ("not_applied", None)
    return (
        "uncertain",
        f"previous merge with --key {raw_key!r} left {repo}#{number} in state {pr_state!r}",
    )


def create_via_driver(
    repo: str,
    head: str,
    base: str | None,
    title: str,
    body: str,
    draft: bool,
    *,
    protocol: str | None = None,
    api_base: str = "",
    project: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    driver, config = resolve_driver_and_config(
        repo=repo,
        protocol=protocol,
        perspective="author",
        api_base=api_base,
        project=project,
        verb="create",
        cwd=cwd,
    )
    eff_base = base or config.default_branch
    return driver.create_pull(
        config.repo,
        head=head,
        base=eff_base,
        title=title,
        body=body,
        draft=draft,
        config=config,
    )


def _resolve_merge_mode(
    config: ResolvedRepoConfig,
    *,
    explicit_now: bool,
    explicit_auto: bool,
    explicit_consent: bool,
) -> tuple[bool, str]:
    """Resolve ``(auto, automerge_label)`` honoring role, human-merge, and consent-label policy."""
    if config.has_roles:
        raise ValueError(
            f"repository {config.repo!r} defines pr.roles overrides; "
            "refusing standalone merge without actor role resolution (pass --worktrees-command)"
        )
    merge_actor = config.merge_actor.strip().lower()
    strategy = config.strategy.strip().lower()
    is_canonical_human_merge = (
        config.pr_enabled is True
        and not config.automerge_label
        and not config.self_approve
        and merge_actor != "submitter-direct"
    )
    if merge_actor == "human" or strategy in {"pr-human-merge", "human-merge", "human"} or is_canonical_human_merge:
        raise ValueError(
            f"repository {config.repo!r} merge policy requires a human merge actor "
            "(human-merge configuration); refusing automated standalone merge"
        )
    if (config.automerge_label or strategy in {"pr-consent", "consent"}) and (explicit_now or explicit_auto):
        flag = "--now" if explicit_now else "--auto"
        raise ValueError(
            f"repository {config.repo!r} uses consent merge policy "
            f"({config.automerge_label or strategy!r}); use --consent instead of {flag}"
        )
    if explicit_auto:
        return True, ""
    want_consent = explicit_consent or (bool(config.automerge_label) and not explicit_now)
    if want_consent:
        if config.automerge_label and config.protocol in {"github", "gitea"}:
            # GitHub/Gitea label-consent workflow applies the label with auto=False.
            return False, config.automerge_label
        # Azure DevOps (or repos without a consent label) use native auto-complete/auto-merge.
        return True, ""
    return False, ""


def _check_merge_eligibility(
    status: dict[str, Any],
    *,
    config: ResolvedRepoConfig,
    immediate_merge: bool,
    consent_mode: bool = False,
) -> tuple[bool, str, str]:
    """Verify current-head merge eligibility against holds, draft/WIP, base branch, and review policy.

    Returns ``(eligible, reason, head_sha)``.
    """
    head_sha = str(status.get("headRefOid") or status.get("head_sha") or "")
    state = str(status.get("state") or "OPEN").upper()
    if state != "OPEN":
        return False, f"pull request state is {state}", head_sha
    if bool(status.get("isDraft", False)):
        return False, "pull request is still a draft", head_sha
    title = str(status.get("title") or "")
    if title:
        _, is_wip = strip_wip_title(title, config.wip_title_prefixes)
        if is_wip:
            return False, f"pull request title carries a WIP prefix ({title!r})", head_sha
    raw_labels = status.get("labels")
    labels = {str(lbl).lower() for lbl in raw_labels if isinstance(lbl, str)} if isinstance(raw_labels, list) else set()
    active_holds = [lbl for lbl in config.hold_labels if lbl.lower() in labels]
    if active_holds:
        return False, f"blocked by hold label(s): {', '.join(active_holds)}", head_sha
    if consent_mode and config.default_branch:
        base_ref = str(status.get("baseRefName") or status.get("base_branch") or "").strip()
        if base_ref and base_ref != config.default_branch:
            return (
                False,
                f"target base {base_ref!r} differs from configured default branch {config.default_branch!r}",
                head_sha,
            )
    mergeable = str(status.get("mergeable") or "").upper()
    if mergeable in {"CONFLICTING", "DIRTY"}:
        return False, f"pull request has merge conflicts ({mergeable})", head_sha
    # Auto-merge consent signals author readiness, never reviewer approval -- the
    # forge / review gate enforces required reviews before merging.
    if not consent_mode:
        decision = str(status.get("reviewDecision") or "").upper()
        if decision == "CHANGES_REQUESTED":
            return False, "blocked by unresolved CHANGES_REQUESTED review", head_sha
        if immediate_merge and config.review_blocking:
            if decision != "APPROVED":
                return False, f"review approval required before merge (observed: {decision or 'none'})", head_sha
            if status.get("approval_stale") is True:
                return False, "approval is stale for the current head commit", head_sha
            if config.protocol == "gitea" and status.get("approval_head_verified") is not True:
                return False, "head-qualified approval evidence is required for Gitea merge", head_sha
    return True, "", head_sha


def merge_via_driver(
    repo: str,
    number: int,
    method: str,
    auto: bool,
    delete_branch: bool,
    *,
    protocol: str | None = None,
    api_base: str = "",
    project: str | None = None,
    cwd: Path | None = None,
    consent: bool = False,
) -> dict[str, Any]:
    driver, config = resolve_driver_and_config(
        repo=repo,
        protocol=protocol,
        perspective="author",
        api_base=api_base,
        project=project,
        verb="merge",
        cwd=cwd,
    )
    eff_auto, eff_label = _resolve_merge_mode(
        config,
        explicit_now=not auto and not consent,
        explicit_auto=auto,
        explicit_consent=consent,
    )
    return driver.merge_pull(
        config.repo,
        number,
        method=method,
        auto=eff_auto,
        delete_branch=delete_branch,
        automerge_label=eff_label,
        config=config,
    )


def run_create(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    journal_claim: Callable[..., str | None] | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    is_dry = bool(getattr(args, "dry_run", False))
    raw_key = str(getattr(args, "key", "") or "").strip()

    if is_dry and not convergence_enabled():
        emit_error("--dry-run on create is disabled by killswitch", json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2
    if raw_key and not convergence_enabled():
        emit_error("--key on create is disabled by killswitch", json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2

    try:
        if (
            getattr(args, "source_workspace", None) is not None
            or getattr(args, "expected_head", None) is not None
            or getattr(args, "config", None) is not None
        ):
            raise ValueError(
                "Delegated creation (--source-workspace, --expected-head, --config) requires "
                "an explicit --worktrees-command"
            )
        cwd = resolve_cwd(args)
        project = resolve_project(args)
        explicit_claimant_dir = getattr(args, "claimant_dir", None)
        worktree_id = resolve_local_worktree_id(cwd, project=project)
        if explicit_claimant_dir is not None and not worktree_id:
            raise ValueError(
                f"--claimant-dir {explicit_claimant_dir!r} does not trace to a tracked local worktree"
            )

        repo, _, config = resolve_target(args, verb="create", require_number=False)
        driver = get_protocol_driver(config.protocol)
        if config.has_roles:
            raise ValueError(
                f"repository {config.repo!r} defines pr.roles overrides; "
                "refusing standalone create without actor role resolution (pass --worktrees-command)"
            )
        if config.publication_checks:
            checks_list = ", ".join(config.publication_checks)
            raise ValueError(
                f"repository {config.repo!r} requires pr.publication_checks ({checks_list}); "
                "pass an explicit --worktrees-command so configured publication checks run"
            )

        explicit_head = getattr(args, "head", None)
        base = getattr(args, "base", None) or config.default_branch
        allow_mentions = bool(getattr(args, "allow_mentions", False))

        if explicit_head is not None:
            wt_only = [
                flag for attr, flag in (
                    ("no_open", "--no-open"), ("branch", "--branch"), ("topic", "--topic"),
                    ("new", "--new"), ("no_attribution", "--no-attribution"), ("confirm_fork", "--confirm-fork"),
                ) if getattr(args, attr, False)
            ]
            if wt_only:
                raise ValueError(
                    f"{', '.join(wt_only)} cannot be used with --head; omit --head for local checkout create"
                )
            head = str(explicit_head).strip()
            if not head:
                raise ValueError("--head must be a non-empty branch name")
            raw_title = str(getattr(args, "title", None) or "").strip()
            if not raw_title:
                raise ValueError("creating a pull request with --head requires --title")
        else:
            if config.fork_enabled or getattr(args, "confirm_fork", False):
                raise ValueError(
                    "fork-based PR creation (pr.fork.enabled / --confirm-fork) requires "
                    "an explicit --worktrees-command; refusing upstream origin push"
                )
            validate_checkout_push_binding(cwd, repo, config)
            branch_override = getattr(args, "branch", None)
            tracked_entry = (
                None
                if getattr(args, "new", False)
                else resolve_active_tracked_pr_entry(cwd, project=project)
            )
            if isinstance(tracked_entry, dict) and str(tracked_entry.get("state") or "open").lower() not in {"merged", "closed", "abandoned"}:
                t_remote = str(tracked_entry.get("remote") or "").strip()
                t_head_repo = str(tracked_entry.get("head_repo") or "").strip()
                t_base_repo = str(tracked_entry.get("repo") or repo).strip()
                if (t_remote and t_remote != "origin") or (
                    t_head_repo and t_base_repo and t_head_repo.casefold() != t_base_repo.casefold()
                ):
                    raise ValueError(
                        f"refusing standalone create for fork-headed tracked PR "
                        f"(remote={t_remote!r}, head_repo={t_head_repo!r}); "
                        "push directly to the fork remote or pass an explicit --worktrees-command"
                    )
            tracked_branch = (
                str(tracked_entry.get("branch") or "").strip()
                if isinstance(tracked_entry, dict)
                and str(tracked_entry.get("repo") or "").casefold() == repo.casefold()
                and str(tracked_entry.get("state") or "open").lower() not in {"merged", "closed", "abandoned"}
                else ""
            )
            raw_title = str(getattr(args, "title", None) or "").strip() or latest_git_commit_subject(cwd)
            if not raw_title:
                raise ValueError("pull request --title is required when no commit subject is available")
            raw_branch = str(branch_override).strip() if branch_override else (tracked_branch or current_git_branch(cwd))
            head = (
                validate_publication_branch(raw_branch)
                if branch_override or tracked_branch
                else derive_publication_branch(raw_branch, title=raw_title, topic=str(getattr(args, "topic", None) or ""))
            )
            if head == base:
                raise ValueError(f"refusing to open a pull request from base branch {base!r} to itself")

        eff_title = raw_title if allow_mentions else sanitize_outbound_mentions(raw_title)
        eff_body = read_text_input(args, text_attr="body", file_attr="body_file", required=False)
        source_head_sha = current_git_head_sha(cwd) if explicit_head is None else ""

        norm_api = _normalize_api_base(config.api_base)
        scope = f"create:{config.protocol}:{norm_api}:{repo.casefold()}"
        fp = IdempotencyLedger.fingerprint({
            "repo": repo, "api_base": norm_api, "head": head, "source_head_sha": source_head_sha,
            "base": base, "title": eff_title, "body": eff_body, "draft": bool(getattr(args, "draft", False)),
        })
        ledger = IdempotencyLedger() if raw_key else None
        if is_dry:
            if ledger is not None:
                ledger.lookup(scope, raw_key, fp)
            if not getattr(args, "no_open", False):
                _validate_required_body_sections(eff_body, config.required_body_sections)
            cred_info: dict[str, str] = {}
            verifier = getattr(driver, "verify_credentials", None)
            if callable(verifier):
                cred_info = verifier(config)
            # Perform a read-only authenticated target check so expired/unauthorized tokens
            # or nonexistent repos fail closed instead of reporting ok: true.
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

        # Resolve idempotency BEFORE pushing local commits so replays never re-push
        # and conflicting key reuse fails before publishing any commit.
        token = ""
        if ledger is not None:
            token, cached = ledger.acquire_or_wait(
                scope,
                raw_key,
                fp,
                reconcile_fn=lambda: _reconcile_standalone_create(
                    driver,
                    repo,
                    head=head,
                    base=base,
                    title=eff_title,
                    config=config,
                    raw_key=raw_key,
                    attempt_meta=ledger.get_attempt_meta(scope, raw_key),
                ),
            )
            if cached is not None:
                if json_mode:
                    print(json.dumps(cached, indent=2, sort_keys=True))
                else:
                    print(f"replayed: {cached.get('url', '')}")
                return 0

        # Reconcile an existing open PR on the target head branch unless --new is set.
        existing_pr: dict[str, Any] | None = None
        if not getattr(args, "new", False) and not getattr(args, "no_open", False):
            try:
                open_pulls = driver.list_pulls(repo, state="open", limit=100, config=config)
            except Exception:
                open_pulls = []
            for item in open_pulls:
                item_head = str(item.get("headRefName") or item.get("head_branch") or "")
                item_base = str(item.get("baseRefName") or item.get("base_branch") or "")
                item_num = int(item.get("number") or 0)
                if item_num <= 0 or item_head != head or (base and item_base and item_base != base):
                    continue
                # Verify same-repository head so a contributor's fork PR sharing the same
                # branch name is never adopted as this repository's PR.
                try:
                    cand_status: dict[str, Any] | None = driver.get_status(repo, item_num, config=config)
                except (ProtocolError, RuntimeError, ValueError, OSError):
                    cand_status = None
                if cand_status is None:
                    continue
                cand_head_repo = str(cand_status.get("headRepository") or "").strip()
                if cand_status.get("isCrossRepository") is True or (
                    cand_head_repo and cand_head_repo.casefold() != repo.casefold()
                ):
                    continue
                existing_pr = item
                break

        if existing_pr is None and not getattr(args, "no_open", False):
            try:
                _validate_required_body_sections(eff_body, config.required_body_sections)
            except ValueError:
                if ledger is not None:
                    ledger.release_not_attempted(scope, raw_key, token)
                raise

        if explicit_head is None:
            try:
                push_info = git_push_branch(
                    head, cwd=cwd, dry_run=False, expected_head=source_head_sha or None,
                    expected_remote_head="" if getattr(args, "new", False) else None,
                    protected_branches=config.protected_branches, default_branch=config.default_branch,
                )
            except Exception:
                if ledger is not None:
                    ledger.release_not_attempted(scope, raw_key, token)
                raise
            if getattr(args, "no_open", False):
                if ledger is not None:
                    ledger.release_not_attempted(scope, raw_key, token)
                out = {"repo": repo, "pr_opened": False, **push_info}
                if json_mode:
                    print(json.dumps(out, indent=2, sort_keys=True))
                else:
                    print(f"pushed {head} ({push_info.get('head_sha', '')[:12]}) without opening PR")
                return 0

        if existing_pr is not None:
            pr_number = int(existing_pr.get("number") or 0)
            pr_url = str(existing_pr.get("url") or "")
            result: dict[str, Any] = {
                "repo": repo,
                "number": pr_number,
                "url": pr_url,
                "title": str(existing_pr.get("title") or eff_title),
                "head": head,
                "base": base,
                "pr_opened": False,
                "reused": True,
                "provider": config.protocol,
            }
        else:
            try:
                if ledger is not None:
                    attempt_meta = _capture_create_baseline(
                        driver, repo, config=config, source_head_sha=source_head_sha,
                    )
                    ledger.mark_dispatched(scope, raw_key, token, attempt_meta=attempt_meta)
                result = driver.create_pull(
                    repo,
                    head=head,
                    base=base,
                    title=eff_title,
                    body=eff_body,
                    draft=bool(getattr(args, "draft", False)),
                    config=config,
                )
            except Exception as exc:
                if ledger is not None:
                    ledger.mark_uncertain(scope, raw_key, token, str(exc))
                raise
            result["pr_opened"] = True
            result["reused"] = False

        pr_number = int(result.get("number") or 0)
        pr_url = str(result.get("url") or "")
        result.setdefault("repo", repo)
        result.setdefault("head", head)
        result.setdefault("base", base)
        result.setdefault("title", eff_title)

        # Automatically subscribe to the created PR for its full author lifetime.
        if pr_number > 0:
            sub_res = enroll_for_author_lifecycle(
                repo, pr_number, config=config, watch_request=watch_request, state_root=root,
            )
            notify_master_refresh_hint(repo, pr_number, config=config, state_root=root)
            sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
            if isinstance(sub_obj, dict):
                result["subscription_id"] = sub_obj.get("subscription_id")
                result["subscription_scope"] = sub_obj.get("scope")
                result["subscription_perspective"] = sub_obj.get("perspective")
            record_created_pr_artifact(repo, pr_number, pr_url)
            if worktree_id and explicit_head is None:
                update_local_tracked_pr(
                    cwd,
                    repo=repo,
                    url=pr_url or None,
                    number=pr_number,
                    state="open",
                    provider=config.protocol,
                    branch=head,
                    project=project,
                    upsert=True,
                )

        if worktree_id and journal_claim is not None and pr_url:
            claim_err = journal_claim(
                worktree_id, pr_url, note=f"PR #{pr_number} ({repo})",
                claimant_dir=cwd if explicit_claimant_dir is not None else None,
            )
            result["claimed_by"] = worktree_id if claim_err is None else None
            if claim_err:
                result["claim_warning"] = (
                    f"PR opened, but claiming it onto worktree {worktree_id!r} failed: {claim_err}"
                )

        if ledger is not None:
            ledger.complete(scope, raw_key, token, {**result, "created": True})
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(
            str(exc),
            json_mode=json_mode or is_dry,
            repo=getattr(args, "repo", None),
            exc=exc,
            dry_run=is_dry,
        )
        return 2 if isinstance(exc, ValueError) else 1

    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"created:  {result.get('url', '')}")
        print(f"repo:     {result.get('repo', repo)}")
        print(f"number:   #{result.get('number', 0)}")
        print(f"head/base: {result.get('head', head)} -> {result.get('base', base)}")
    return 0


def run_merge(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    is_dry = bool(getattr(args, "dry_run", False))
    raw_key = str(getattr(args, "key", "") or "").strip()

    if raw_key and not convergence_enabled():
        emit_error("--key on merge is disabled by killswitch", json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2

    try:
        if getattr(args, "all", False):
            if getattr(args, "number", None) is not None:
                raise ValueError("--all cannot be combined with --number")
            if raw_key:
                raise ValueError("--key is not supported with merge --all")
            repo, _, config = resolve_target(args, verb="merge", require_number=False)
            driver = get_protocol_driver(config.protocol)
            sweep_limit = 100
            open_prs = driver.list_pulls(repo, state="open", limit=sweep_limit, config=config)
            eff_auto, eff_label = _resolve_merge_mode(
                config,
                explicit_now=bool(getattr(args, "now", False)),
                explicit_auto=bool(getattr(args, "auto", False)),
                explicit_consent=True,
            )
            decisions: list[dict[str, Any]] = []
            for item in open_prs:
                num = int(item.get("number") or 0)
                if num <= 0:
                    continue
                pr_status = driver.get_status(repo, num, config=config)
                eligible, reason, head_sha = _check_merge_eligibility(
                    pr_status,
                    config=config,
                    immediate_merge=not eff_auto and not eff_label,
                    consent_mode=True,
                )
                if not eligible:
                    decisions.append({"pr": num, "action": "skip", "applied": False, "reason": reason})
                    continue
                if is_dry:
                    decisions.append({"pr": num, "action": "dry-run", "applied": False, "head_sha": head_sha})
                    continue
                res = driver.merge_pull(
                    repo,
                    num,
                    method=str(getattr(args, "method", "squash") or "squash"),
                    auto=eff_auto,
                    delete_branch=bool(getattr(args, "delete_branch", False)),
                    expected_head_sha=head_sha,
                    automerge_label=eff_label,
                    config=config,
                )
                decisions.append({"pr": num, "applied": True, **res})
                if res.get("merged"):
                    retire_for_pr(repo, num, config=config, watch_request=watch_request, state_root=root)
                else:
                    enroll_for_author_lifecycle(
                        repo, num, config=config, watch_request=watch_request, state_root=root,
                    )
                notify_master_refresh_hint(repo, num, config=config, state_root=root)
            out = {
                "repo": repo,
                "apply": not is_dry,
                "limit": sweep_limit,
                "truncated": len(open_prs) >= sweep_limit,
                "decisions": decisions,
            }
            print(json.dumps(out, indent=2, sort_keys=True))
            return 0

        repo, number, config = resolve_pr_target(args, verb="merge")
        driver = get_protocol_driver(config.protocol)
        method = str(getattr(args, "method", "squash") or "squash")
        explicit_now = bool(getattr(args, "now", False))
        explicit_auto = bool(getattr(args, "auto", False))
        explicit_consent = bool(getattr(args, "consent", False))
        eff_auto, eff_label = _resolve_merge_mode(
            config,
            explicit_now=explicit_now,
            explicit_auto=explicit_auto,
            explicit_consent=explicit_consent,
        )
        delete_branch = bool(getattr(args, "delete_branch", False))
        norm_api = _normalize_api_base(config.api_base)

        scope = f"merge:{config.protocol}:{norm_api}:{repo.casefold()}:{number}"
        fp = IdempotencyLedger.fingerprint({
            "repo": repo,
            "api_base": norm_api,
            "number": number,
            "method": method,
            "auto": eff_auto,
            "automerge_label": eff_label,
            "delete_branch": delete_branch,
        })
        ledger = IdempotencyLedger() if raw_key else None
        if is_dry:
            if ledger is not None:
                ledger.lookup(scope, raw_key, fp)
            pr_status = driver.get_status(repo, number, config=config)
            immediate_merge = not eff_auto and not eff_label
            consent_mode = bool(eff_auto or eff_label or explicit_consent)
            eligible, ineligible_reason, head_sha = _check_merge_eligibility(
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
                emit_error(
                    f"cannot merge {repo}#{number}: {ineligible_reason}",
                    json_mode=True,
                    repo=repo,
                    number=number,
                    dry_run=True,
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

        # Resolve keyed replay / reconciliation BEFORE live eligibility checks so
        # retrying a completed or remotely-merged key returns its stored success.
        token = ""
        if ledger is not None:
            token, cached = ledger.acquire_or_wait(
                scope,
                raw_key,
                fp,
                reconcile_fn=lambda: _reconcile_standalone_merge(
                    driver, repo, number, method=method, auto=eff_auto, config=config, raw_key=raw_key,
                ),
            )
            if cached is not None:
                if json_mode:
                    print(json.dumps(cached, indent=2, sort_keys=True))
                else:
                    print(cached.get("message", "replayed"))
                return 0

        # Policy-aware, current-head eligibility check before mutating.
        try:
            pr_status = driver.get_status(repo, number, config=config)
            eligible, ineligible_reason, head_sha = _check_merge_eligibility(
                pr_status,
                config=config,
                immediate_merge=not eff_auto and not eff_label,
                consent_mode=bool(eff_auto or eff_label or explicit_consent),
            )
            if not eligible:
                raise ValueError(f"cannot merge {repo}#{number}: {ineligible_reason}")
        except Exception:
            if ledger is not None:
                ledger.release_not_attempted(scope, raw_key, token)
            raise

        try:
            if ledger is not None:
                ledger.mark_dispatched(scope, raw_key, token)
            result = driver.merge_pull(
                repo,
                number,
                method=method,
                auto=eff_auto,
                delete_branch=delete_branch,
                expected_head_sha=head_sha,
                automerge_label=eff_label,
                config=config,
            )
        except Exception as exc:
            if ledger is not None:
                ledger.mark_uncertain(scope, raw_key, token, str(exc))
            raise

        result.setdefault("repo", repo)
        result.setdefault("number", number)
        result.setdefault("method", method)
        result.setdefault("auto", eff_auto)
        if eff_label:
            result.setdefault("automerge_label", eff_label)
        result.setdefault(
            "message",
            f"merged {repo}#{number}" if result.get("merged") else f"merge requested for {repo}#{number}",
        )

        if result.get("merged"):
            retired = retire_for_pr(repo, number, config=config, watch_request=watch_request, state_root=root)
            result["retired_subscriptions"] = retired
        else:
            sub_res = enroll_for_author_lifecycle(
                repo, number, config=config, watch_request=watch_request, state_root=root,
            )
            sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
            if isinstance(sub_obj, dict):
                result["subscription_id"] = sub_obj.get("subscription_id")
        notify_master_refresh_hint(repo, number, config=config, state_root=root)

        if ledger is not None:
            ledger.complete(scope, raw_key, token, result)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(
            str(exc),
            json_mode=json_mode or is_dry,
            repo=getattr(args, "repo", None),
            number=getattr(args, "number", None),
            exc=exc,
            dry_run=is_dry,
        )
        return 2 if isinstance(exc, ValueError) else 1

    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(str(result.get("message") or f"merged {repo}#{number}"))
    return 0
