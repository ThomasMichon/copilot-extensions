"""Standalone PR inspection verbs (diff, threads, bar, rounds, research, capabilities)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .protocol_base import ProtocolError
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
        repo, number, config = standalone_cli.resolve_pr_target(args, verb="diff", state_root=root)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root)
        payload = standalone_cli.get_protocol_driver(config.protocol).get_diff(repo, number, config=config)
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
    return 1 if unsupported else 0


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
