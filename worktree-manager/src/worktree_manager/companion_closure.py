"""Plain-language display of a worktree's closure and Git state."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .companion_observations import downstream_explanation

# Blocker vocabulary mirrors agent_worktrees.prune without importing the engine.
_BLOCKER_REASONS: Mapping[object, str] = {
    "finalizing": "a finalize is currently in progress",
    "held-claims": "one or more held resource claims",
    "open-follow-ups": "one or more open follow-ups",
    "open-pr": "its pull request is still open",
    "closed-unmerged": "its pull request closed without merging",
    "unmerged": "commits not yet on the default branch",
    "dirty": "uncommitted changes",
    "wip": "commits ahead not yet pushed upstream",
    "claimed-live": "a live claimant process",
    "paired-pending": "a paired sibling worktree is not yet settled",
}

_STATE_EXPLAINERS: dict[str, str] = {
    "dirty": "Uncommitted changes are present in the working tree.",
    "wip": "Clean; ahead with commits not yet on the default branch.",
    "unused": "Clean; no commits and no conversation since the fork point.",
    "convo": "Clean; no commits, but the session held conversation turns.",
    "orphan": "No merge base with the upstream default branch.",
    "gone": "The worktree directory is missing.",
    "active": "A live Copilot session currently owns this worktree.",
}


def fallback_label(row: Mapping[str, object]) -> str:
    """A best-effort label for an older engine or an untracked worktree."""
    state = str(row.get("state") or "").lower()
    status = str(row.get("status") or "").lower()
    if state == "completed" or status == "finalized":
        return "MERGED"
    return (state or status or "unknown").upper()


def closure_explanation(row: Mapping[str, Any]) -> list[str]:
    """Plain-language lines explaining the worktree's current status."""
    closure = row.get("closure") or {}
    state = str(row.get("state") or "").lower()
    label = closure.get("label") or fallback_label(row)
    lines: list[str] = []

    if label == "FINAL":
        lines.append(
            "FINAL \u2014 refreshed evidence confirms this worktree is fully "
            "landed on the default branch, with no held claims or open "
            "follow-ups. Safe to clean up."
        )
    elif label == "MERGED":
        lines.append(
            "MERGED \u2014 its content has landed on the default branch, but "
            "it is not yet proven safe to clean up:"
        )
        lines.extend(downstream_explanation(closure))
        if closure.get("evidence_mode") == "cached":
            lines.append(
                "  \u2022 the evidence is cached/fetch-free (a fresh --fetch "
                "is required to prove FINAL)"
            )
        blockers = closure.get("blockers")
        if isinstance(blockers, list):
            for blocker in blockers:
                if not isinstance(blocker, dict):
                    continue
                code = blocker.get("code")
                count = blocker.get("count")
                reason = _BLOCKER_REASONS.get(code, str(code or "an unrecognized blocker"))
                if isinstance(count, int) and count > 1:
                    lines.append(f"  \u2022 {reason} ({count})")
                else:
                    lines.append(f"  \u2022 {reason}")
    elif state in _STATE_EXPLAINERS:
        lines.append(_STATE_EXPLAINERS[state])
    else:
        lines.append(f"State: {label or state or 'unknown'}")

    ahead = row.get("ahead") or 0
    behind = row.get("behind") or 0
    if ahead or behind:
        tags = []
        if ahead:
            tags.append(f"{ahead} ahead")
        if behind:
            tags.append(f"{behind} behind")
        lines.append(f"Sync vs. upstream: {', '.join(tags)}.")
    return lines
