"""Standalone PR inspection verbs (diff, threads, bar, rounds, research, capabilities)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .protocol_base import ProtocolError
from .protocol_file_helpers import (
    DEFAULT_FILE_MAX_BYTES,
    normalize_diff_path_filters,
    normalize_file_path,
    validate_file_bounds,
    validate_file_ref,
)
from .standalone_subscriptions import (
    WatchRequest,
    enroll_for_read,
    enroll_for_review_lifecycle,
    resolve_state_root,
)


def run_diff(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        raw_paths = tuple(getattr(args, "path", None) or ())
        path_filters = normalize_diff_path_filters(raw_paths) if raw_paths else ()
        repo, number, config = standalone_cli.resolve_pr_target(args, verb="diff", state_root=root)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        driver = standalone_cli.get_protocol_driver(config.protocol)
        if path_filters:
            payload = driver.get_diff(repo, number, paths=path_filters, config=config)
        else:
            payload = driver.get_diff(repo, number, config=config)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    unsupported = payload.get("supported") is False or bool(payload.get("error"))
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif unsupported:
        print(
            f"agent-pull-requests: {payload.get('error') or f'diff acquisition is not supported for {config.protocol}'}",
            file=sys.stderr,
        )
    else:
        print(str(payload.get("diff") or ""))
        omitted = payload.get("omitted_files") or []
        is_truncated = bool(payload.get("truncated"))
        if is_truncated or omitted:
            parts: list[str] = []
            if omitted:
                parts.append(f"{len(omitted)} file(s) omitted")
            if is_truncated:
                parts.append("diff truncated")
            print(
                f"agent-pull-requests: warning: incomplete diff for {repo}#{number} "
                f"({', '.join(parts)}); pass --json for omitted_files details or --path to inspect specific files",
                file=sys.stderr,
            )
    return 1 if unsupported else 0


def run_file(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        rel_path = normalize_file_path(str(getattr(args, "path", "") or ""))
        norm_ref, is_sha = validate_file_ref(str(getattr(args, "ref", "head") or "head"))
        max_bytes, start_line, end_line = validate_file_bounds(
            max_bytes=getattr(args, "max_bytes", None),
            start_line=getattr(args, "start_line", None),
            end_line=getattr(args, "end_line", None),
        )
        repo, number, config = standalone_cli.resolve_target(
            args, verb="file", require_number=not is_sha, state_root=root,
        )
        if number is not None:
            enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        driver = standalone_cli.get_protocol_driver(config.protocol)
        payload = driver.get_file(
            repo,
            number,
            rel_path,
            ref=norm_ref,
            start_line=start_line,
            end_line=end_line,
            max_bytes=max_bytes or DEFAULT_FILE_MAX_BYTES,
            config=config,
        )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if payload.get("binary"):
        print(
            f"agent-pull-requests: {payload.get('path') or rel_path} is binary ({payload.get('size_bytes', 0)} bytes)",
            file=sys.stderr,
        )
        return 1
    content = str(payload.get("content") or "")
    if content:
        sys.stdout.write(content)
        if not content.endswith("\n"):
            sys.stdout.write("\n")
    return 0


def run_threads(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config = standalone_cli.resolve_pr_target(args, verb="threads", state_root=root)
        enroll_for_review_lifecycle(repo, number, config=config, watch_request=watch_request, state_root=root)
        payload = standalone_cli.get_protocol_driver(config.protocol).get_threads(repo, number, config=config)
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"{len(payload.get('threads') or [])} thread(s) on {repo}#{number}")
    return 0


def run_bar(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting a partial readiness check without current-head reviewer clauses."""
    from .standalone_cli import emit_error

    del watch_request, state_root
    emit_error(
        "standalone merge-bar evaluation requires current-head reviewer-evidence and finding clauses "
        "(--worktrees-command); refusing to report a partial check as PASS",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
        number=getattr(args, "number", None),
    )
    return 2


def run_rounds(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting thread counts for review-round convergence telemetry."""
    from .standalone_cli import emit_error

    del watch_request, state_root
    emit_error(
        "standalone rounds convergence evaluation is not supported without --worktrees-command; "
        "refusing to report unrelated thread counts as round convergence",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
        number=getattr(args, "number", None),
    )
    return 2


def run_research(args: argparse.Namespace) -> int:
    """Fail closed rather than presenting static local config defaults as live provider research."""
    from .standalone_cli import emit_error

    emit_error(
        "standalone live provider branch-protection research is not supported without --worktrees-command; "
        "use `agent-pull-requests subscriptions resolve-config` to inspect resolved local PR configuration",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
    )
    return 2


def run_author_capabilities(args: argparse.Namespace, *, state_root: Path | None = None) -> int:
    from .standalone_cli import emit_error, resolve_target

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, _, config = resolve_target(
            args, verb="author-capabilities", require_number=False, state_root=root,
        )
        payload: dict[str, Any] = {
            "schema": "agent-pull-requests.standalone-capabilities",
            "version": 1,
            "standalone": True,
            "repo": repo,
            "provider": config.protocol,
            "api_base": config.api_base,
            "perspective": config.perspective,
            "operations": {
                "qualified-create": True,
                "metadata-update": True,
                "draft-ready": True,
                "reviewer-request": True,
                "comment-post": True,
                "review-submit": True,
                "thread-resolve": config.protocol in {"github", "azure-devops"},
                "thread-reopen": config.protocol in {"github", "azure-devops"},
                "pr-close": True,
                "source-push": True,
            },
        }
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0
