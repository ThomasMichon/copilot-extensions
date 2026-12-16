"""Deprecation notices for legacy ``agent-worktrees`` PR authorship commands.

Author-side PR workflows have moved to ``agent-pull-requests`` (and the
``<repo> pull-requests <verb>`` front-door namespace). Legacy ``agent-worktrees``
PR verbs remain available for backward compatibility and emit a one-line
deprecation notice on ``stderr`` (never ``stdout``, preserving ``--json``
cleanliness) unless suppressed by an internal peer call
(``AGENT_WORKTREES_INTERNAL_PR_PEER=1``) or explicit quiet override
(``AGENT_WORKTREES_QUIET_DEPRECATION=1``).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any, TextIO

INTERNAL_PR_PEER_ENV = "AGENT_WORKTREES_INTERNAL_PR_PEER"
QUIET_DEPRECATION_ENV = "AGENT_WORKTREES_QUIET_DEPRECATION"
_TRUTHY = frozenset({"1", "true", "yes"})

#: Legacy top-level author PR verbs -> ``(display_old, agent_pull_requests_verb)``.
DEPRECATED_TOP_LEVEL_VERBS: dict[str, tuple[str, str]] = {
    "create-pr": ("create-pr", "create"),
    "pr-create": ("pr-create", "create"),
    "pr-status": ("pr-status", "status"),
    "pr-merge": ("pr-merge", "merge"),
    "pr-ready": ("pr-ready", "ready"),
    "pr-complete": ("pr-complete", "complete"),
    "pr-nudge": ("pr-nudge", "nudge"),
    "pr-abandon": ("pr-abandon", "abandon"),
    "pr-diff": ("pr-diff", "diff"),
    "pr-comment": ("pr-comment", "comment"),
    "pr-review": ("pr-review", "review"),
    "pr-research": ("pr-research", "research"),
    "set-pr": ("set-pr", "set"),
}

#: Author-facing ``pr-watch`` subverbs only; internal peer/fleet subverbs
#: (``snapshot``, ``snapshot-batch``, ``population``, ``inventory``, ``checks``,
#: ``reply``, ``requeue``, ``subscribe``, ``stop``, ``ownerstatus``) stay quiet.
DEPRECATED_PR_WATCH_SUBVERBS: dict[str, tuple[str, str]] = {
    "wait": ("pr-watch wait", "wait"),
    "cursor": ("pr-watch cursor", "cursor"),
    "status": ("pr-watch status", "status"),
    "threads": ("pr-watch threads", "threads"),
    "diff": ("pr-watch diff", "diff"),
}

#: ``pr <subverb>`` namespace -> ``(display_old, agent_pull_requests_verb)``.
#: ``pr watch`` is handled separately so its nested subverb resolves through
#: :data:`DEPRECATED_PR_WATCH_SUBVERBS`.
DEPRECATED_PR_NAMESPACE_SUBVERBS: dict[str, tuple[str, str]] = {
    "create": ("pr create", "create"),
    "status": ("pr status", "status"),
    "merge": ("pr merge", "merge"),
    "complete": ("pr complete", "complete"),
    "ready": ("pr ready", "ready"),
    "research": ("pr research", "research"),
    "bar": ("pr bar", "bar"),
    "rounds": ("pr rounds", "rounds"),
}


def is_suppressed(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when deprecation notices should be silenced for this process."""
    env = os.environ if environ is None else environ
    for key in (INTERNAL_PR_PEER_ENV, QUIET_DEPRECATION_ENV):
        if env.get(key, "").strip().lower() in _TRUTHY:
            return True
    return False


def format_deprecation_notice(old_command: str, replacement: str) -> str:
    """Build the single-line stderr deprecation notice."""
    return (
        f"[DEPRECATED] 'agent-worktrees {old_command}' is deprecated; "
        f"use 'agent-pull-requests {replacement}' "
        f"(or '<repo> pull-requests {replacement}')."
    )


def resolve_deprecated_pr_command(args: Sequence[str]) -> tuple[str, str] | None:
    """Return ``(old_command, replacement)`` if *args* invokes a deprecated PR verb."""
    if not args:
        return None
    if any(tok in ("-h", "--help") for tok in args):
        return None
    head = args[0]
    if head in DEPRECATED_TOP_LEVEL_VERBS:
        return DEPRECATED_TOP_LEVEL_VERBS[head]
    if head == "pr-watch" and len(args) >= 2:
        return DEPRECATED_PR_WATCH_SUBVERBS.get(args[1])
    if head == "pr" and len(args) >= 2:
        if args[1] == "watch":
            if len(args) >= 3 and args[2] in DEPRECATED_PR_WATCH_SUBVERBS:
                _, replacement = DEPRECATED_PR_WATCH_SUBVERBS[args[2]]
                return f"pr watch {args[2]}", replacement
            return None
        return DEPRECATED_PR_NAMESPACE_SUBVERBS.get(args[1])
    return None


def emit_deprecation(
    old_command: str,
    replacement: str,
    *,
    environ: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> bool:
    """Emit one deprecation notice to stderr unless suppressed. Returns True if emitted."""
    if is_suppressed(environ):
        return False
    target = sys.stderr if stream is None else stream
    print(format_deprecation_notice(old_command, replacement), file=target)
    return True


def maybe_warn(
    args: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> bool:
    """Emit a deprecation notice on stderr when *args* hits a deprecated PR command."""
    resolved = resolve_deprecated_pr_command(args)
    if resolved is None:
        return False
    old_command, replacement = resolved
    return emit_deprecation(old_command, replacement, environ=environ, stream=stream)


def maybe_warn_push_changes_pr_mode(
    config: Any,
    worktree_id: str,
    *,
    explicit_rewrite: bool = False,
    environ: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> bool:
    """Emit a deprecation notice for ``push-changes`` only when operating in PR mode."""
    if is_suppressed(environ):
        return False
    repo = getattr(config, "default_repo", None)
    pr_cfg = getattr(repo, "pr", None)
    if not getattr(pr_cfg, "enabled", False):
        return False
    in_pr_mode = bool(explicit_rewrite or getattr(pr_cfg, "required", False))
    if not in_pr_mode:
        from . import config as cfg
        from . import tracking

        tracking_root = cfg.tracking_dir(config.repo_name) if explicit_rewrite else cfg.tracking_dir()
        yaml_path = tracking_root / f"{worktree_id}.yaml"
        if yaml_path.exists():
            try:
                record = tracking.load_record(yaml_path)
                in_pr_mode = bool(record.pr and record.pr.branch)
            except Exception:
                in_pr_mode = False
    if not in_pr_mode:
        return False
    return emit_deprecation("push-changes", "push", environ=environ, stream=stream)
