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

import json
from typing import Any

from . import claim_history, config as cfg, git_ops, tracking_claims

_UNSAFE_HISTORY_NOTE_TOKENS = ("abandon", "orphan", "fail", "cancel", "error")
_DEFAULT_HISTORY_FOR_REF = claim_history.history_for_ref


def _candidate_worktree_refs(
    ref: str, config: cfg.Config | None = None,
) -> tuple[str, ...]:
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
    if parsed is not None:
        machine = parsed.machine or (getattr(config, "machine", "") if config is not None else "")
        project = parsed.project or (getattr(config, "repo_name", "") if config is not None else "")
        if machine and project and parsed.worktree_id:
            qualified = tracking_claims.format_claim_ref(
                machine, project, parsed.worktree_id,
            )
            if qualified not in candidates:
                candidates.append(qualified)
    return tuple(candidates)


class WorktreeHistoryIndex:
    """Single-pass per-sweep index of ``kind='worktree'`` claim-history entries."""

    def __init__(self) -> None:
        self._loaded = False
        self._latest_by_ref: dict[str, tuple[str, int, dict[str, Any]]] = {}
        self._patched_cache: dict[str, list[dict[str, Any]]] = {}

    def _load_once(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        path = claim_history.history_path()
        if not path.exists():
            return
        order = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(entry, dict) or entry.get("kind") != "worktree":
                        continue
                    entry_ref = entry.get("ref")
                    if not isinstance(entry_ref, str) or not entry_ref:
                        continue
                    ts = str(entry.get("ts") or "")
                    prev = self._latest_by_ref.get(entry_ref)
                    if prev is None or (ts, order) >= (prev[0], prev[1]):
                        self._latest_by_ref[entry_ref] = (ts, order, entry)
                    order += 1
        except OSError:
            return

    def latest_for_candidates(
        self, candidates: tuple[str, ...],
    ) -> dict[str, Any] | None:
        if claim_history.history_for_ref is _DEFAULT_HISTORY_FOR_REF:
            self._load_once()
            best: tuple[str, int, dict[str, Any]] | None = None
            for candidate in candidates:
                found = self._latest_by_ref.get(candidate)
                if found is not None and (best is None or (found[0], found[1]) >= (best[0], best[1])):
                    best = found
            return best[2] if best is not None else None

        # Fallback when a test monkeypatches claim_history.history_for_ref directly.
        events: list[tuple[str, int, dict[str, Any]]] = []
        seen_order = 0
        for candidate in candidates:
            if candidate not in self._patched_cache:
                self._patched_cache[candidate] = list(claim_history.history_for_ref(candidate))
            for entry in self._patched_cache[candidate]:
                if not isinstance(entry, dict) or entry.get("kind") != "worktree":
                    continue
                events.append((str(entry.get("ts") or ""), seen_order, entry))
                seen_order += 1
        if not events:
            return None
        events.sort(key=lambda item: (item[0], item[1]))
        return events[-1][2]


def _history_proves_pruned_child_safe(
    ref: str,
    config: cfg.Config | None = None,
    *,
    history_index: WorktreeHistoryIndex | None = None,
) -> bool | None:
    """Return ``True`` if durable ``claim_history`` proves a finalized child."""
    candidates = _candidate_worktree_refs(ref, config)
    if not candidates:
        return None
    index = history_index if history_index is not None else WorktreeHistoryIndex()
    latest = index.latest_for_candidates(candidates)
    if latest is None:
        return None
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
    history_index: WorktreeHistoryIndex | None = None,
) -> bool | None:
    """Consult durable local evidence for an absent (pruned) same-machine child worktree."""
    if _history_proves_pruned_child_safe(
        claim.ref, config, history_index=history_index,
    ) is True:
        return True
    return _branch_proves_pruned_child_safe(
        claim.ref, config, repo_for_project=repo_for_project,
    )
