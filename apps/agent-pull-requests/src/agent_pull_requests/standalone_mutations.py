"""Standalone mutation, review, and lifecycle CLI verbs for ``agent-pull-requests``.

Executes PR updates, pushes, readiness, review requests, comments, reviews,
thread resolution, closes/abandons, completion, and local tracking updates
directly via standalone ``PRProtocolDriver`` implementations and automatic
dynamic subscriptions — zero fallback to ``agent-worktrees`` PR commands.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .cli_convergence import (
    build_mutation_dry_run,
    convergence_enabled,
    sanitize_outbound_mentions,
)
from .create_attribution import append_source_comment, source_comments
from .pr_state_cache_ops import invalidate_pr_state_cache
from .protocol_base import ProtocolError, enforce_driver_mutation
from .protocol_drivers import get_protocol_driver
from .protocol_review_writes import (
    load_review_comments_file,
    normalize_ado_thread_status,
    normalize_provider_review_event,
    validate_comment_target,
    validate_provider_thread_id,
)
from .repo_config import ResolvedRepoConfig
from .standalone_cli import (
    emit_error,
    resolve_cwd,
    resolve_pr_target_with_master,
    resolve_project,
    resolve_target,
    run_author_capabilities,
    run_bar,
    run_bundle,
    run_cursor,
    run_diff,
    run_file,
    run_research,
    run_rounds,
    run_threads,
)
from .standalone_dry_run import emit_create_or_merge_error
from .standalone_review_dry_run import (
    execute_comment_dry_run,
    execute_review_dry_run,
    execute_thread_resolution_dry_run,
)
from .standalone_create_merge import (
    create_via_driver as create_via_driver,
)
from .standalone_create_merge import (
    merge_via_driver as merge_via_driver,
)
from .standalone_create_merge import (
    read_text_input as _read_text_input,
)
from .standalone_create_merge import (
    run_create as run_create,
)
from .standalone_create_merge import (
    run_merge as run_merge,
)
from .standalone_create_merge import (
    validate_checkout_push_binding,
)
from .standalone_subscriptions import (
    WatchRequest,
    enroll_for_author_lifecycle,
    enroll_for_read,
    enroll_for_review_lifecycle,
    notify_master_refresh_hint,
    resolve_state_root,
    retire_for_pr,
)
from .standalone_worktree import (
    current_git_branch,
    git_push_branch,
    mark_local_tracked_pr_closed,
    resolve_active_tracked_pr_entry,
    update_local_tracked_pr,
)

def _preserve_source_marker(new_body: str, existing_body: str) -> str:
    """Preserve an existing ``agent-worktrees:source`` HTML marker when replacing PR body."""
    new_markers = source_comments(new_body)
    existing_markers = source_comments(existing_body)
    if not existing_markers:
        if new_markers:
            raise ValueError("cannot introduce source attribution on a description edit")
        return new_body
    if len(existing_markers) > 1:
        raise ValueError(
            "existing PR description contains multiple ambiguous agent-worktrees:source markers; "
            "refusing to overwrite description"
        )
    marker = existing_markers[0]
    if len(new_markers) > 1:
        raise ValueError("replacement PR description contains multiple agent-worktrees:source markers")
    if len(new_markers) == 1:
        if new_markers[0] != marker:
            raise ValueError(
                "replacement PR description alters the published agent-worktrees:source marker; "
                "omit the marker to preserve the original automatically"
            )
        return new_body
    return append_source_comment(new_body, marker)


def _verify_expected_head(
    driver: Any,
    repo: str,
    number: int,
    expected_head: str | None,
    *,
    config: ResolvedRepoConfig,
) -> str:
    if not expected_head:
        return ""
    snap = driver.get_snapshot(repo, number, config=config)
    observed = str(snap.head_sha or "")
    # Treat missing head_sha as a mismatch so guarded operations never run unfenced.
    if not observed or observed.lower() != expected_head.strip().lower():
        raise ValueError(
            f"head SHA mismatch on {repo}#{number}: expected {expected_head}, observed {observed or '<missing>'}"
        )
    return observed


def _reject_unsupported_config(args: argparse.Namespace) -> None:
    if getattr(args, "config", None) is not None:
        raise ValueError(
            f"--config delivered worker policy is not supported on standalone {args.command}; "
            "pass an explicit --worktrees-command"
        )


def dispatch_standalone_verb(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Dispatch any standalone author, reviewer, or inspection verb."""
    cmd = str(args.command)
    root = resolve_state_root(explicit=state_root)
    try:
        _reject_unsupported_config(args)
    except ValueError as exc:
        emit_error(
            str(exc),
            json_mode=bool(getattr(args, "json", False)),
            repo=getattr(args, "repo", None),
            number=getattr(args, "number", None),
        )
        return 2
    if cmd == "diff":
        return run_diff(args, watch_request=watch_request, state_root=root)
    if cmd == "file":
        return run_file(args, watch_request=watch_request, state_root=root)
    if cmd == "bundle":
        return run_bundle(args, watch_request=watch_request, state_root=root)
    if cmd == "threads":
        return run_threads(args, watch_request=watch_request, state_root=root)
    if cmd == "cursor":
        return run_cursor(args, watch_request=watch_request, state_root=root)
    if cmd == "bar":
        return run_bar(args, watch_request=watch_request, state_root=root)
    if cmd == "rounds":
        return run_rounds(args, watch_request=watch_request, state_root=root)
    if cmd == "research":
        return run_research(args)
    if cmd == "author-capabilities":
        return run_author_capabilities(args, state_root=root)
    if cmd == "push":
        return run_push(args, watch_request=watch_request, state_root=root)
    if cmd == "update":
        return run_update(args, watch_request=watch_request, state_root=root)
    if cmd == "ready":
        return run_ready(args, watch_request=watch_request, state_root=root)
    if cmd == "nudge":
        return run_nudge(args, watch_request=watch_request, state_root=root)
    if cmd == "comment":
        return run_comment(args, watch_request=watch_request, state_root=root)
    if cmd == "review":
        return run_review(args, watch_request=watch_request, state_root=root)
    if cmd == "resolve-thread":
        return run_thread_resolution(args, resolved=True, watch_request=watch_request, state_root=root)
    if cmd == "reopen-thread":
        return run_thread_resolution(args, resolved=False, watch_request=watch_request, state_root=root)
    if cmd in ("close", "abandon"):
        return run_close_or_abandon(args, watch_request=watch_request, state_root=root)
    if cmd == "complete":
        return run_complete(args, watch_request=watch_request, state_root=root)
    if cmd == "set":
        return run_set(args)
    raise ValueError(f"unsupported standalone verb: {cmd}")


def run_push(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        _reject_unsupported_config(args)
        if getattr(args, "title", None) is not None or getattr(args, "credential_command", None) is not None:
            raise ValueError(
                "--title and --credential-command on push require an explicit --worktrees-command; "
                "refusing to silently ignore commit creation or credentialed provider readback"
            )
        if getattr(args, "dry_run", False):
            if not convergence_enabled():
                raise ValueError("--dry-run is disabled for push")
            print(json.dumps(build_mutation_dry_run(args).to_dict(), indent=2, sort_keys=True))
            return 0
        cwd = Path(str(args.workspace)).resolve() if getattr(args, "workspace", None) else resolve_cwd(args)
        explicit_head = str(getattr(args, "head", None) or "").strip()
        tracked = resolve_active_tracked_pr_entry(cwd, project=resolve_project(args))
        if isinstance(tracked, dict):
            tracked_remote = str(tracked.get("remote") or "").strip()
            tracked_head_repo = str(tracked.get("head_repo") or "").strip()
            tracked_base_repo = str(tracked.get("repo") or "").strip()
            if (tracked_remote and tracked_remote != "origin") or (
                tracked_head_repo and tracked_base_repo
                and tracked_head_repo.casefold() != tracked_base_repo.casefold()
            ):
                raise ValueError(
                    f"refusing standalone push for fork-headed tracked PR "
                    f"(remote={tracked_remote!r}, head_repo={tracked_head_repo!r}); "
                    "push directly to the fork remote or pass an explicit --worktrees-command"
                )
        has_explicit_target = any(
            getattr(args, attr, None) is not None
            for attr in ("repo", "protocol", "api_base")
        )
        push_config: ResolvedRepoConfig | None = None
        if has_explicit_target:
            target_repo, _, push_config = resolve_target(args, verb="push", require_number=False)
            validate_checkout_push_binding(cwd, target_repo, push_config)
        elif isinstance(tracked, dict) and tracked.get("repo"):
            tracked_repo = str(tracked["repo"]).strip()
            _, _, push_config = resolve_target(
                argparse.Namespace(
                    repo=tracked_repo,
                    number=None,
                    claimant_dir=str(cwd),
                    project=resolve_project(args),
                    protocol=None,
                    perspective="author",
                    api_base=None,
                ),
                verb="push",
                require_number=False,
            )
            validate_checkout_push_binding(cwd, tracked_repo, push_config)
        else:
            # Always validate checkout push binding, protected branches, and role policy; fail closed on resolution errors.
            inferred_repo, _, push_config = resolve_target(
                argparse.Namespace(
                    repo=None,
                    number=None,
                    claimant_dir=str(cwd),
                    project=resolve_project(args),
                    protocol=None,
                    perspective="author",
                    api_base=None,
                ),
                verb="push",
                require_number=False,
            )
            validate_checkout_push_binding(cwd, inferred_repo, push_config)
        if push_config is not None and push_config.has_roles:
            raise ValueError(
                f"repository {push_config.repo!r} defines pr.roles overrides; "
                "refusing standalone push without actor role resolution (pass --worktrees-command)"
            )
        if explicit_head:
            branch = explicit_head
        else:
            tracked_branch = (
                str(tracked.get("branch") or "").strip()
                if isinstance(tracked, dict)
                and str(tracked.get("state") or "open").lower() not in {"merged", "closed", "abandoned"}
                else ""
            )
            branch = tracked_branch or current_git_branch(cwd)
        result = git_push_branch(
            branch,
            cwd=cwd,
            dry_run=False,
            expected_head=getattr(args, "expected_head", None),
            expected_remote_head=getattr(args, "expected_remote_head", None),
            protected_branches=push_config.protected_branches if push_config is not None else (),
            default_branch=push_config.default_branch if push_config is not None else "",
        )
        if push_config is not None:
            raw_num = getattr(args, "number", None)
            tracked_num = tracked.get("number") if isinstance(tracked, dict) else None
            tracked_repo = str(tracked.get("repo") or "").strip() if isinstance(tracked, dict) else ""
            pr_num: int | None = None
            if type(raw_num) is int and raw_num >= 1:
                pr_num = raw_num
            elif (
                type(tracked_num) is int
                and tracked_num >= 1
                and (not tracked_repo or tracked_repo.casefold() == push_config.repo.casefold())
            ):
                pr_num = tracked_num
            if pr_num is not None:
                invalidate_pr_state_cache(
                    push_config.repo, pr_num, config=push_config,
                    watch_request=watch_request, state_root=root,
                )
    except (ValueError, RuntimeError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"pushed {result['branch']} ({result.get('head_sha', '')[:12]})")
    return 0


def run_update(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    push_result: dict[str, Any] | None = None
    try:
        _reject_unsupported_config(args)
        if getattr(args, "work_item", None):
            raise ValueError(
                "--work-item links are not supported on standalone update; "
                "pass an explicit --worktrees-command"
            )
        if getattr(args, "dry_run", False):
            if not convergence_enabled():
                raise ValueError("--dry-run is disabled for update")
            print(json.dumps(build_mutation_dry_run(args).to_dict(), indent=2, sort_keys=True))
            return 0

        has_metadata = (
            getattr(args, "title", None) is not None
            or getattr(args, "body", None) is not None
            or getattr(args, "body_file", None) is not None
            or bool(getattr(args, "reviewer", None))
        )
        want_push = bool(getattr(args, "push", False))
        if not has_metadata and not want_push:
            raise ValueError("update requires at least one of --push, --title, --body, --body-file, or --reviewer")

        # Validate target PR, checkout remote binding, and metadata inputs BEFORE pushing.
        repo, number, config, mc = resolve_pr_target_with_master(args, verb="update", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        allow_mentions = bool(getattr(args, "allow_mentions", False))
        raw_title = getattr(args, "title", None)
        title = (
            (str(raw_title) if allow_mentions else sanitize_outbound_mentions(str(raw_title)))
            if raw_title is not None
            else None
        )
        body: str | None = None
        if getattr(args, "body", None) is not None or getattr(args, "body_file", None) is not None:
            body = _read_text_input(args, text_attr="body", file_attr="body_file", required=False)

        if has_metadata:
            enforce_driver_mutation(
                driver,
                config,
                "update_pull" if (title is not None or body is not None) else "request_review",
            )

        pr_status: dict[str, Any] | None = None
        if want_push or body is not None:
            pr_status = driver.get_status(repo, number, config=config)

        if body is not None and pr_status is not None:
            body = _preserve_source_marker(body, str(pr_status.get("body") or ""))

        if want_push:
            if config.has_roles:
                raise ValueError(
                    f"repository {config.repo!r} defines pr.roles overrides; "
                    "refusing standalone update --push without actor role resolution (pass --worktrees-command)"
                )
            cwd = resolve_cwd(args)
            if pr_status is not None:
                head_repo = str(pr_status.get("headRepository") or "").strip()
                if pr_status.get("isCrossRepository") is True or (
                    head_repo and head_repo.casefold() != repo.casefold()
                ):
                    raise ValueError(
                        f"refusing update --push for fork/cross-repository PR {repo}#{number} "
                        f"(head repository {head_repo or '<fork>'!r}); push directly to the fork remote"
                    )
            validate_checkout_push_binding(cwd, repo, config)
            target_branch = (
                str(pr_status.get("headRefName") or pr_status.get("head_branch") or "").strip()
                if pr_status is not None
                else ""
            ) or current_git_branch(cwd)
            push_result = git_push_branch(
                target_branch,
                cwd=cwd,
                dry_run=False,
                protected_branches=config.protected_branches,
                default_branch=config.default_branch,
            )
            invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)

        if not has_metadata:
            if push_result is None:
                raise RuntimeError("update --push did not produce a push result")
            notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
            out = {"ok": True, "repo": repo, "number": number, "push": push_result}
            if json_mode:
                print(json.dumps(out, indent=2, sort_keys=True))
            else:
                print(f"pushed {push_result['branch']}")
            return 0

        result: dict[str, Any] = {"ok": True, "repo": repo, "number": number, "provider": config.protocol}
        if title is not None or body is not None:
            updated = driver.update_pull(repo, number, title=title, body=body, config=config)
            invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
            result.update(updated)
        reviewers = list(getattr(args, "reviewer", None) or ())
        reviewer_failed = False
        if reviewers:
            requested: list[dict[str, Any]] = []
            errors: list[str] = []
            for rev in reviewers:
                req_res = driver.request_review(repo, number, reviewer=str(rev), config=config)
                requested.append(req_res)
                if req_res.get("supported") is False or req_res.get("requested") is False:
                    reviewer_failed = True
                    errors.append(str(req_res.get("error") or req_res.get("detail") or f"failed to request reviewer {rev!r}"))
                else:
                    invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
            result["reviewers_requested"] = requested
            if reviewer_failed:
                result["ok"] = False
                result["error"] = "; ".join(errors)
        if push_result is not None:
            result["push"] = push_result
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        if reviewer_failed:
            if json_mode:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                emit_error(str(result.get("error") or "reviewer request failed"), json_mode=False, repo=repo, number=number)
            return 1
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        if json_mode and push_result is not None:
            print(json.dumps({
                "error": str(exc),
                "repo": getattr(args, "repo", None),
                "number": getattr(args, "number", None),
                "push_applied": True,
                "push": push_result,
            }, indent=2, sort_keys=True))
        else:
            emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1

    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"updated {repo}#{number}")
    return 0


def run_ready(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        if getattr(args, "dry_run", False):
            if not convergence_enabled():
                raise ValueError("--dry-run is disabled for ready")
            print(json.dumps(build_mutation_dry_run(args).to_dict(), indent=2, sort_keys=True))
            return 0
        repo, number, config, mc = resolve_pr_target_with_master(args, verb="ready", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        enforce_driver_mutation(driver, config, "mark_ready")
        result = driver.mark_ready(repo, number, config=config)
        invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
        result.setdefault("ok", True)
        sub_res = enroll_for_author_lifecycle(
            repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc,
        )
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
        if isinstance(sub_obj, dict):
            result["subscription_id"] = sub_obj.get("subscription_id")
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"marked {repo}#{number} ready for review")
    return 0


def run_nudge(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        if getattr(args, "dry_run", False):
            if not convergence_enabled():
                raise ValueError("--dry-run is disabled for nudge")
            print(json.dumps(build_mutation_dry_run(args).to_dict(), indent=2, sort_keys=True))
            return 0
        repo, number, config, mc = resolve_pr_target_with_master(args, verb="nudge", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        enforce_driver_mutation(driver, config, "request_review")
        result = driver.request_review(repo, number, reviewer=config.reviewer, config=config)
        nudge_failed = result.get("supported") is False or result.get("requested") is False
        result["ok"] = not nudge_failed
        if not nudge_failed:
            invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
            sub_res = enroll_for_author_lifecycle(
                repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc,
            )
            notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
            sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
            if isinstance(sub_obj, dict):
                result["subscription_id"] = sub_obj.get("subscription_id")
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif nudge_failed:
        detail = str(result.get("error") or result.get("detail") or f"review request unsupported for {repo}#{number}")
        emit_error(detail, json_mode=False, repo=repo, number=number)
    else:
        print(f"requested review on {repo}#{number}")
    return 1 if nudge_failed else 0


def run_comment(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    is_dry = bool(getattr(args, "dry_run", False))
    root = resolve_state_root(explicit=state_root)
    try:
        if is_dry and not convergence_enabled():
            raise ValueError("--dry-run is disabled for comment")
        if getattr(args, "operation_id", None) is not None:
            raise ValueError(
                "--operation-id receipt reconciliation requires an explicit --worktrees-command; "
                "refusing to discard retry identity on standalone comment"
            )
        body = _read_text_input(args, text_attr="body", file_attr="body_file", required=True)
        mode, anchor, raw_tid = validate_comment_target(
            path=getattr(args, "path", None),
            line=getattr(args, "line", None),
            end_line=getattr(args, "end_line", None),
            side=getattr(args, "side", None),
            thread_id=getattr(args, "thread", None),
        )
        repo, number, config, mc = resolve_pr_target_with_master(args, verb="comment", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        if is_dry:
            return execute_comment_dry_run(
                args,
                driver=driver,
                repo=repo,
                number=number,
                body=body,
                mode=mode,
                anchor=anchor,
                thread_id=raw_tid,
                config=config,
            )
        validated_tid: str | None = None
        if mode == "reply":
            assert raw_tid is not None
            validated_tid = validate_provider_thread_id(raw_tid, protocol=config.protocol)
        enforce_driver_mutation(driver, config, "post_comment")
        observed_head = _verify_expected_head(
            driver, repo, number, getattr(args, "expected_head", None), config=config,
        )
        post_kwargs: dict[str, Any] = {}
        if mode == "reply" and validated_tid is not None:
            post_kwargs["thread_id"] = validated_tid
        elif mode == "inline" and anchor is not None:
            post_kwargs["path"] = anchor["path"]
            post_kwargs["line"] = anchor["line"]
            if anchor["end_line"] != anchor["line"]:
                post_kwargs["end_line"] = anchor["end_line"]
            if anchor["side"] != "RIGHT":
                post_kwargs["side"] = anchor["side"]
            if observed_head:
                post_kwargs["commit_sha"] = observed_head
        result = driver.post_comment(repo, number, body, config=config, **post_kwargs)
        invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
        result.setdefault("ok", True)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_create_or_merge_error(
            str(exc), json_mode=json_mode, is_dry=is_dry,
            repo=getattr(args, "repo", None), number=getattr(args, "number", None), exc=exc,
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif mode == "reply":
        print(f"replied to thread {validated_tid} on {repo}#{number}")
    elif mode == "inline" and anchor is not None:
        print(f"commented on {repo}#{number} at {anchor['path']}:{anchor['line']}")
    else:
        print(f"commented on {repo}#{number}")
    return 0


def run_review(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    is_dry = bool(getattr(args, "dry_run", False))
    root = resolve_state_root(explicit=state_root)
    try:
        if is_dry and not convergence_enabled():
            raise ValueError("--dry-run is disabled for review")
        if getattr(args, "operation_id", None) is not None:
            raise ValueError(
                "--operation-id receipt reconciliation requires an explicit --worktrees-command; "
                "refusing to discard retry identity on standalone review"
            )
        raw_event = getattr(args, "event", None)
        if not raw_event:
            raise ValueError(
                "review requires --approve, --request-changes, --comment, "
                "--approve-with-suggestions, --wait-for-author, --reject, --reset-vote, "
                "or --event <VERDICT>"
            )
        body = _read_text_input(args, text_attr="body", file_attr="body_file", required=False)
        comments_file = getattr(args, "comments_file", None)
        comments: tuple[dict[str, Any], ...] = (
            load_review_comments_file(
                str(comments_file),
                allow_mentions=bool(getattr(args, "allow_mentions", False)),
            )
            if comments_file is not None
            else ()
        )
        repo, number, config, mc = resolve_pr_target_with_master(args, verb="review", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        if is_dry:
            return execute_review_dry_run(
                args,
                driver=driver,
                repo=repo,
                number=number,
                raw_event=str(raw_event),
                body=body,
                comments=comments,
                config=config,
            )
        event, ado_vote = normalize_provider_review_event(str(raw_event), protocol=config.protocol)
        enforce_driver_mutation(
            driver,
            config,
            "submit_review",
            vote=ado_vote if config.protocol == "azure-devops" else None,
        )
        observed_head = _verify_expected_head(
            driver, repo, number, getattr(args, "expected_head", None), config=config,
        )
        review_kwargs: dict[str, Any] = {}
        if comments:
            review_kwargs["comments"] = comments
        try:
            result = driver.submit_review(
                repo, number, event=event, body=body, commit_sha=observed_head, config=config,
                **review_kwargs,
            )
        finally:
            invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
        result.setdefault("ok", True)
        # Automatically enroll single-PR reviewer lifetime subscription until merge/close/abandon.
        sub_res = enroll_for_review_lifecycle(
            repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc,
        )
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
        if isinstance(sub_obj, dict):
            result["subscription_id"] = sub_obj.get("subscription_id")
            result["subscription_scope"] = sub_obj.get("scope")
            result["subscription_perspective"] = sub_obj.get("perspective")
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_create_or_merge_error(
            str(exc), json_mode=json_mode, is_dry=is_dry,
            repo=getattr(args, "repo", None), number=getattr(args, "number", None), exc=exc,
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"submitted {event} review on {repo}#{number}")
    return 0


def run_thread_resolution(
    args: argparse.Namespace,
    *,
    resolved: bool,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    is_dry = bool(getattr(args, "dry_run", False))
    root = resolve_state_root(explicit=state_root)
    try:
        if is_dry and not convergence_enabled():
            raise ValueError(f"--dry-run is disabled for {args.command}")
        if (
            getattr(args, "expected_candidate", None) is not None
            or getattr(args, "expected_thread", None) is not None
            or getattr(args, "operation_id", None) is not None
        ):
            raise ValueError(
                f"guarded {args.command} (--expected-candidate/--expected-thread/--operation-id) "
                "requires an explicit --worktrees-command"
            )
        raw_status = getattr(args, "status", None)
        repo, number, config, mc = resolve_pr_target_with_master(args, verb=str(args.command), state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        if is_dry:
            return execute_thread_resolution_dry_run(
                args,
                driver=driver,
                repo=repo,
                number=number,
                thread_id=str(args.thread),
                resolved=resolved,
                resolution_status=raw_status,
                config=config,
            )
        validated_tid = validate_provider_thread_id(str(args.thread), protocol=config.protocol)
        if raw_status is not None:
            if config.protocol == "azure-devops":
                try:
                    normalize_ado_thread_status(raw_status, resolved=resolved)
                except ProtocolError as exc:
                    raise ValueError(str(exc)) from None
            elif raw_status.strip().lower() not in {"", "fixed"}:
                raise ValueError(
                    f"--status {raw_status!r} is only supported on Azure DevOps repositories; "
                    "GitHub thread resolution only supports resolved/unresolved"
                )
        res_kwargs: dict[str, Any] = {}
        if raw_status is not None:
            res_kwargs["resolution_status"] = raw_status
        enforce_driver_mutation(driver, config, "set_thread_resolved")
        result = driver.set_thread_resolved(
            repo, number, validated_tid, resolved=resolved, config=config, **res_kwargs,
        )
        invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
        result.setdefault("ok", True)
        sub_res = enroll_for_review_lifecycle(
            repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc,
        )
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        sub_obj = sub_res.get("subscription") if isinstance(sub_res, dict) else None
        if isinstance(sub_obj, dict):
            result["subscription_id"] = sub_obj.get("subscription_id")
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_create_or_merge_error(
            str(exc), json_mode=json_mode, is_dry=is_dry,
            repo=getattr(args, "repo", None), number=getattr(args, "number", None), exc=exc,
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        verb = "resolved" if resolved else "reopened"
        print(f"{verb} thread {args.thread} on {repo}#{number}")
    return 0


def run_close_or_abandon(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    is_abandon = str(args.command) == "abandon"
    try:
        if getattr(args, "dry_run", False):
            if not convergence_enabled():
                raise ValueError(f"--dry-run is disabled for {args.command}")
            print(json.dumps(build_mutation_dry_run(args).to_dict(), indent=2, sort_keys=True))
            return 0
        if is_abandon and (
            getattr(args, "creation", None) is not None
            or getattr(args, "expected_revision", None) is not None
        ):
            raise ValueError(
                "abandon --creation/--expected-revision targets an unpublished local Worktrees attempt "
                "and requires an explicit --worktrees-command"
            )
        if not is_abandon and getattr(args, "operation_id", None) is not None:
            raise ValueError(
                "--operation-id receipt reconciliation requires an explicit --worktrees-command; "
                "refusing to discard retry identity on standalone close"
            )
        if not getattr(args, "confirm", False):
            raise ValueError(
                f"{args.command} requires explicit --confirm to close the pull request without merging"
            )
        repo, number, config, mc = resolve_pr_target_with_master(args, verb=str(args.command), state_root=root)
        m_cfg = getattr(args, "master_config", None)
        driver = get_protocol_driver(config.protocol)
        enforce_driver_mutation(driver, config, "close_pull")
        _verify_expected_head(driver, repo, number, getattr(args, "expected_head", None), config=config)
        if is_abandon:
            raw_reason = str(getattr(args, "reason", "") or "").strip()
            comment = (
                raw_reason
                if getattr(args, "allow_mentions", False)
                else sanitize_outbound_mentions(raw_reason)
            )
        else:
            comment = _read_text_input(args, text_attr="comment", file_attr="comment_file", required=False)

        try:
            result = driver.close_pull(repo, number, comment=comment, config=config)
        finally:
            invalidate_pr_state_cache(repo, number, config=config, watch_request=watch_request, state_root=root)
        result.setdefault("ok", True)
        result.setdefault("repo", repo)
        result.setdefault("number", number)
        retired = retire_for_pr(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        notify_master_refresh_hint(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        result["retired_subscriptions"] = retired
        if mark_local_tracked_pr_closed(
            resolve_cwd(args),
            repo=repo,
            number=number,
            protocol=config.protocol,
            api_base=config.api_base,
            project=resolve_project(args),
        ):
            result["local_tracked_pr_closed"] = True
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None))
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"closed {repo}#{number}")
    return 0


def run_complete(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting a read-only PR status check for local source reconciliation."""
    del watch_request, state_root
    json_mode = bool(getattr(args, "json", False))
    msg = (
        "standalone complete cannot perform local worktree source reconciliation "
        "(rebase/fast-forward with recovery refs); pass an explicit --worktrees-command"
    )
    if json_mode:
        print(json.dumps({
            "ok": False,
            "status": "not-attempted",
            "repo": getattr(args, "repo", None),
            "error": msg,
        }, indent=2, sort_keys=True))
    else:
        emit_error(msg, json_mode=False, repo=getattr(args, "repo", None))
    return 2


def run_set(args: argparse.Namespace) -> int:
    json_mode = bool(getattr(args, "json", False))
    try:
        result = update_local_tracked_pr(
            resolve_cwd(args),
            url=getattr(args, "url", None),
            number=getattr(args, "number", None),
            state=getattr(args, "state", None),
            provider=getattr(args, "provider", None),
            branch=getattr(args, "branch", None),
            pr=getattr(args, "pr", None),
            select_branch=getattr(args, "select_branch", None),
            project=resolve_project(args),
        )
    except (ValueError, RuntimeError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode)
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"updated local worktree PR tracking: {result['worktree_record']}")
    return 0
