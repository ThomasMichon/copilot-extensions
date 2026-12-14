"""Retained-task relevance and lifecycle verification over an upstream PR master.

Implements the companion ``agent-dispatch`` seams for ``agent-pull-requests
master emit-reviewer`` so any repository can declare a complete, charter-backed
``reviewer-loop`` without forge-specific harness scripts:

- ``check_retained_tasks()`` speaks the ``agent-dispatch`` ``emitter.relevance``
  v1 stdin/stdout protocol (``{"version": 1, "tasks": [...]}`` ->
  ``{"version": 1, "observations": [...]}``).
- ``evaluate_reviewer_event()`` speaks the ``agent-dispatch`` trusted
  ``ScriptEvaluator`` stdin/stdout protocol (``{"type": ..., "task": {...}}`` ->
  ``{"decision": "confirm"|"abandon"|"reject"|"noop", "reason": "..."}``).

Both fail closed: incomplete, stale, unreachable, or scope-mismatched master
state never marks a task obsolete or confirms/abandons a live review assignment.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .master_emitter import (
    ReviewerEmitterConfig,
    _nonneg_int,
    _validate_identity,
)
from .master_federation import MasterUnavailableError


class QuerySource(Protocol):
    def query(self, target: str, payload: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ReviewerLifecycleScope:
    """Target identity and freshness bounds shared by relevance & evaluation."""

    target: str
    reviewer: str
    max_age_seconds: int = 1800
    expected_repo: str | None = None
    expected_provider: str | None = None
    expected_endpoint: str | None = None
    expected_account: str | None = None
    expected_namespace: str | None = None

    def as_emitter_config(self) -> ReviewerEmitterConfig:
        # Placeholder canonical lane/label satisfy ReviewerEmitterConfig validation;
        # lifecycle checks validate only target/reviewer/identity/freshness.
        return ReviewerEmitterConfig(
            target=self.target,
            reviewer=self.reviewer,
            task_label="pr-review",
            dispatch_repo="example.invalid/owner/repo",
            max_age_seconds=self.max_age_seconds,
            expected_repo=self.expected_repo,
            expected_provider=self.expected_provider,
            expected_endpoint=self.expected_endpoint,
            expected_account=self.expected_account,
            expected_namespace=self.expected_namespace,
        )


def _extract_descriptor(
    task: dict[str, Any],
    scope: ReviewerLifecycleScope,
) -> tuple[int | None, dict[str, str] | None, str | None]:
    """Return ``(pr_number, identity, error_reason)`` from a task's payload_inline."""
    raw = task.get("payload_inline")
    if not isinstance(raw, str) or not raw.strip():
        return None, None, "missing_payload_inline"
    try:
        desc = json.loads(raw)
    except ValueError:
        return None, None, "malformed_payload_inline"
    if not isinstance(desc, dict) or desc.get("kind") != "pr-reviewer-action":
        return None, None, "unsupported_task_payload"
    pr_number = desc.get("pr_number")
    if type(pr_number) is not int or not 0 < pr_number <= 2**63 - 1:
        return None, None, "invalid_pr_number"
    reviewer = desc.get("reviewer")
    if not isinstance(reviewer, str) or reviewer.casefold() != scope.reviewer.casefold():
        return None, None, "reviewer_scope_mismatch"
    try:
        identity = _validate_identity(desc.get("identity"), scope.as_emitter_config())
    except MasterUnavailableError:
        return None, None, "identity_scope_mismatch"
    return pr_number, identity, None


def _query_pr_state(
    source: QuerySource,
    scope: ReviewerLifecycleScope,
    pr_number: int,
    *,
    clock: Callable[[], float] = time.time,
) -> tuple[dict[str, str], dict[str, Any] | None, int]:
    """Fetch a single PR entry from the master, enforcing complete fresh inventory."""
    page = source.query(scope.target, {"number": pr_number})
    if not isinstance(page, dict):
        raise MasterUnavailableError("master_query_invalid")
    now = int(clock())
    identity = _validate_identity(page.get("identity"), scope.as_emitter_config())
    inventory = page.get("inventory")
    if not isinstance(inventory, dict) or inventory.get("outcome") != "complete":
        raise MasterUnavailableError("master_inventory_incomplete")
    inv_observed = _nonneg_int(inventory.get("observed_at"))
    if not 0 <= now - inv_observed <= scope.max_age_seconds:
        raise MasterUnavailableError("master_inventory_stale")
    pulls = page.get("pulls")
    if not isinstance(pulls, list):
        raise MasterUnavailableError("master_query_invalid")
    entry = next(
        (item for item in pulls if isinstance(item, dict) and item.get("number") == pr_number),
        None,
    )
    return identity, entry, inv_observed


def _classify_pr_entry(
    entry: dict[str, Any] | None,
    *,
    now: int,
    max_age_seconds: int,
) -> tuple[str, str]:
    """Return ``(state_class, detail)`` in ``('merged', 'closed', 'open', 'unknown')``.

    Mirrors ``master_federation.py``: reject errored PR entries, treat merged PRs
    as irreversibly terminal, and require fresh per-PR ``observed_at`` timestamps
    for all non-merged PRs (open or closed-unmerged, which can still reopen).
    """
    if not isinstance(entry, dict):
        return "unknown", "pr_not_in_master_cache"
    if entry.get("error"):
        return "unknown", "pr_observation_error"
    facts = entry.get("facts")
    if not isinstance(facts, dict):
        return "unknown", "pr_facts_unavailable"
    if facts.get("merged") is True:
        return "merged", "pr_merged"
    pr_observed = entry.get("observed_at")
    if (
        not isinstance(pr_observed, (int, float))
        or isinstance(pr_observed, bool)
        or not 0 <= now - float(pr_observed) <= max_age_seconds
    ):
        return "unknown", "pr_observation_stale"
    pr_state = str(facts.get("pr_state") or "").casefold()
    if pr_state == "closed":
        return "closed", "pr_closed_unmerged"
    if pr_state == "open":
        return "open", "pr_open"
    return "unknown", "pr_state_unrecognized"


def check_retained_tasks(
    source: QuerySource,
    scope: ReviewerLifecycleScope,
    payload: Any,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Evaluate a batch of retained ``agent-dispatch`` reviewer tasks against the master."""
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload.get("version") != 1
        or not isinstance(payload.get("tasks"), list)
    ):
        raise MasterUnavailableError("invalid_retained_relevance_input")

    pr_cache: dict[int, tuple[dict[str, str], dict[str, Any] | None, int]] = {}
    master_error: str | None = None
    observations: list[dict[str, str]] = []

    for item in payload["tasks"]:
        if not isinstance(item, dict) or not isinstance(item.get("snapshot"), dict):
            raise MasterUnavailableError("invalid_retained_relevance_task")
        snapshot = item["snapshot"]
        task_id = snapshot.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise MasterUnavailableError("invalid_retained_relevance_task")

        pr_source: dict[str, Any] = snapshot
        if not snapshot.get("payload_inline") and isinstance(item.get("receipt"), dict):
            pr_source = item["receipt"]
        pr_number, task_identity, desc_error = _extract_descriptor(pr_source, scope)
        if desc_error is not None or pr_number is None or task_identity is None:
            observations.append(
                {
                    "task_id": task_id,
                    "verdict": "unknown",
                    "reason": desc_error or "invalid_task_descriptor",
                    "observation_ref": f"pr-master:{scope.target}:invalid-task",
                }
            )
            continue

        if master_error is not None:
            observations.append(
                {
                    "task_id": task_id,
                    "verdict": "unknown",
                    "reason": master_error,
                    "observation_ref": f"pr-master:{scope.target}#{pr_number}:unavailable",
                }
            )
            continue

        if pr_number not in pr_cache:
            try:
                pr_cache[pr_number] = _query_pr_state(source, scope, pr_number, clock=clock)
            except (MasterUnavailableError, ValueError, OSError) as exc:
                master_error = getattr(exc, "code", None) or "master_unavailable"
                observations.append(
                    {
                        "task_id": task_id,
                        "verdict": "unknown",
                        "reason": master_error,
                        "observation_ref": f"pr-master:{scope.target}#{pr_number}:unavailable",
                    }
                )
                continue

        live_identity, entry, inv_observed = pr_cache[pr_number]
        if live_identity != task_identity:
            observations.append(
                {
                    "task_id": task_id,
                    "verdict": "unknown",
                    "reason": "master_identity_changed",
                    "observation_ref": f"pr-master:{scope.target}#{pr_number}@{inv_observed}",
                }
            )
            continue

        state_class, detail = _classify_pr_entry(
            entry, now=int(clock()), max_age_seconds=scope.max_age_seconds,
        )
        repo = live_identity["repo"]
        ref = f"pr-master:{scope.target}#{pr_number}@{inv_observed}"
        if state_class in ("merged", "closed"):
            verdict = "obsolete"
        elif state_class == "open":
            verdict = "needed"
        else:
            verdict = "unknown"
        observations.append(
            {
                "task_id": task_id,
                "verdict": verdict,
                "reason": f"{detail}: {repo}#{pr_number}",
                "observation_ref": ref,
            }
        )

    return {"version": 1, "observations": observations}


def evaluate_reviewer_event(
    source: QuerySource,
    scope: ReviewerLifecycleScope,
    event: Any,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, str]:
    """Produce one ``agent-dispatch`` ``Decision`` JSON dict for a reviewer task event."""
    if not isinstance(event, dict) or not isinstance(event.get("task"), dict):
        return {"decision": "noop", "reason": "malformed_evaluator_event"}
    task = event["task"]
    pr_number, task_identity, desc_error = _extract_descriptor(task, scope)
    if desc_error is not None or pr_number is None or task_identity is None:
        return {"decision": "noop", "reason": desc_error or "invalid_task_descriptor"}
    try:
        live_identity, entry, _inv_observed = _query_pr_state(
            source, scope, pr_number, clock=clock,
        )
    except (MasterUnavailableError, ValueError, OSError) as exc:
        code = getattr(exc, "code", None) or "master_unavailable"
        return {"decision": "noop", "reason": f"master_unavailable: {code}"}
    if live_identity != task_identity:
        return {"decision": "noop", "reason": "master_identity_changed"}

    state_class, detail = _classify_pr_entry(
        entry, now=int(clock()), max_age_seconds=scope.max_age_seconds,
    )
    repo = live_identity["repo"]
    if state_class == "merged":
        return {"decision": "confirm", "reason": f"pr_merged: {repo}#{pr_number}"}
    if state_class == "closed":
        return {"decision": "abandon", "reason": f"pr_closed_unmerged: {repo}#{pr_number}"}
    if state_class == "open":
        return {
            "decision": "reject",
            "reason": (
                f"pr_still_open: {repo}#{pr_number} "
                "(verdict suspends assignment; completion requires merge or close)"
            ),
        }
    return {"decision": "noop", "reason": f"{detail}: {repo}#{pr_number}"}
