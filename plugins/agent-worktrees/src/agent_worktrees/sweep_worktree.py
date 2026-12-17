"""Durable local safety evidence for finalized-then-pruned child worktrees.

When a child worktree's tracking ``.yaml`` record has been pruned
(``load_claim_child_record`` returns ``(None, True)``), ``sweep.safe_of()``
consults durable local evidence before sparing:
1. Durable ``claim_history`` entries recording a ``finalized`` or non-abandoned
   ``released`` transition for the child worktree ref (failing closed when the
   latest event is ``claimed``/``reassigned``/``abandoned``/``orphaned`` or
   carries a failure note).
2. Local upstream branch containment when ``refs/heads/worktree/<id>`` still
   exists in the child project's anchor repository.

Anything that cannot be positively proven returns ``None`` (fail closed).
"""

from __future__ import annotations

from typing import Any

from . import claim_history, config as cfg, git_ops, tracking_claims

_UNSAFE_HISTORY_NOTE_TOKENS = ("abandon", "orphan", "fail", "cancel", "error")


def _candidate_worktree_refs(ref: str) -> tuple[str, ...]:
    raw = (ref or "").strip()
    if not raw:
        return ()
    candidates: list[str] = [raw]
    bare = tracking_claims.decanonicalize_ref(
        raw, expected_kinds=frozenset({"worktree"}),
    )
    if bare and bare not in candidates:
        candidates.append(bare)
    parsed = tracking_claims.parse_claim_ref(bare)
    if parsed is not None and parsed.is_qualified:
        qualified = tracking_claims.format_claim_ref(
            parsed.machine, parsed.project, parsed.worktree_id,
        )
        if qualified not in candidates:
            candidates.append(qualified)
    return tuple(candidates)


def _history_proves_pruned_child_safe(ref: str) -> bool | None:
    """Return ``True`` if durable ``claim_history`` proves a finalized/released child."""
    events: list[tuple[str, int, dict[str, Any]]] = []
    seen_order = 0
    for candidate in _candidate_worktree_refs(ref):
        for entry in claim_history.history_for_ref(candidate):
            if not isinstance(entry, dict):
                continue
            if entry.get("kind") != "worktree":
                continue
            ts = str(entry.get("ts") or "")
            events.append((ts, seen_order, entry))
            seen_order += 1
    if not events:
        return None
    events.sort(key=lambda item: (item[0], item[1]))
    latest = events[-1][2]
    event = str(latest.get("event") or "").strip().lower()
    note = str(latest.get("note") or "").strip().lower()
    if any(token in note for token in _UNSAFE_HISTORY_NOTE_TOKENS):
        return None
    if event == "finalized":
        return True
    if event == "released" and "finalized" in note:
        return True
    return None


def _branch_proves_pruned_child_safe(
    ref: str, config: cfg.Config, *, repo_for_project: Any,
) -> bool | None:
    """Return ``True`` if the pruned child's local branch ref exists and is on upstream."""
    parsed = tracking_claims.parse_claim_ref(ref)
    if parsed is None:
        return None
    repo = repo_for_project(parsed.project, config)
    if repo is None:
        return None
    branch = f"refs/heads/worktree/{parsed.worktree_id}"
    upstream = f"{repo.remote}/{repo.default_branch}"
    try:
        verify = git_ops.git(
            "rev-parse", "--verify", "--quiet", branch,
            cwd=repo.anchor, check=False,
        )
        if verify.returncode != 0:
            return None
        from . import finalize as _finalize

        if _finalize._is_content_on_upstream(  # type: ignore[attr-defined]
            branch, upstream, cwd=repo.anchor,
        ):
            return True
    except Exception:
        return None
    return None


def pruned_child_safe(
    claim: tracking_claims.ResourceClaim,
    config: cfg.Config,
    *,
    repo_for_project: Any,
) -> bool | None:
    """Consult durable local evidence for an absent (pruned) same-machine child worktree."""
    if _history_proves_pruned_child_safe(claim.ref) is True:
        return True
    return _branch_proves_pruned_child_safe(
        claim.ref, config, repo_for_project=repo_for_project,
    )
