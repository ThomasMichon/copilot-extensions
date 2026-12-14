"""Built-in ``agent-dispatch`` PR-service reviewer evaluator & retained-relevance checker."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import Any

from ..pr_service_client import (
    PRServiceClient,
    PRServiceScope,
    PRServiceUnavailableError,
    validate_audit_pr,
    validate_identity,
    validate_inventory,
)
from ..relevance_evaluation import RelevanceJudgment
from .evaluator import Abandon, Confirm, Decision, EvaluatorError, NoOp, Reject
from .pr_service_reviewer import (
    _client_from_config,
    _opt_int,
    _req_str,
    _scope_from_config,
    validate_emitter_config,
    validate_evaluator_config,
)


def parse_task_pr_number(task: Mapping[str, Any], scope: PRServiceScope) -> int | None:
    """Extract an in-scope positive PR number from ``payload_inline`` or ``payload_ref``."""
    raw_inline = task.get("payload_inline")
    if isinstance(raw_inline, str) and raw_inline.strip():
        try:
            doc = json.loads(raw_inline)
        except ValueError:
            doc = None
        if isinstance(doc, Mapping):
            nested = doc.get("reviewer_loop")
            source = nested if isinstance(nested, Mapping) else doc
            pr_val = source.get("pr_number") if "pr_number" in source else source.get("pr")
            if type(pr_val) is int and 0 < pr_val <= 2**63 - 1:
                if (
                    scope.expected_repo is not None
                    and isinstance(source.get("repo"), str)
                    and source["repo"].casefold() != scope.expected_repo.casefold()
                ):
                    return None
                return pr_val
    payload_ref = task.get("payload_ref")
    if isinstance(payload_ref, str) and "#" in payload_ref:
        prefix, _, tail = payload_ref.rpartition("#")
        if tail.isascii() and tail.isdecimal() and 0 < int(tail) <= 2**63 - 1:
            if scope.expected_repo is not None and not prefix.casefold().endswith(
                scope.expected_repo.casefold()
            ):
                return None
            return int(tail)
    return None


def _audit_pr_state(
    svc: PRServiceClient,
    cfg: Mapping[str, Any],
    pr_number: int,
    *,
    scope: PRServiceScope,
    now: int,
    cache: dict[int, tuple[str, bool, str, str, int]],
) -> tuple[str, bool, str, str, int]:
    if pr_number in cache:
        return cache[pr_number]
    target = _req_str(cfg, "target")
    reviewer = _req_str(cfg, "reviewer")
    max_age = _opt_int(cfg, "max_age_seconds", default=1800, minimum=1, maximum=86400)
    doc = svc.audit(target, number=pr_number, reviewer=reviewer, max_age_seconds=max_age)
    validate_identity(doc.get("identity"), scope)
    validate_inventory(doc.get("inventory"), now=now, max_age_seconds=max_age)
    pull_doc = doc.get("pull")
    if isinstance(pull_doc, Mapping) and pull_doc.get("outcome") not in (None, "observed"):
        raise PRServiceUnavailableError("pr_audit_unobserved")
    parsed = validate_audit_pr(pull_doc, now=now, max_age_seconds=max_age)
    cache[pr_number] = parsed
    return parsed


def check_retained_tasks(
    config: Mapping[str, Any],
    tasks: list[dict[str, Any]],
    *,
    clock: Callable[[], float] = time.time,
    pr_client: PRServiceClient | None = None,
) -> dict[str, dict[str, str]]:
    """In-process retained-task relevance observations for ``emitter_relevance``."""
    cfg = (
        validate_emitter_config(config)
        if ("task_label" in config or "dispatch_repo" in config)
        else validate_evaluator_config(config)
    )
    target = _req_str(cfg, "target")
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())
    audit_cache: dict[int, tuple[str, bool, str, str, int]] = {}
    observations: dict[str, dict[str, str]] = {}

    for item in tasks:
        snapshot = item.get("snapshot") if isinstance(item, Mapping) else None
        task_id = str((snapshot or {}).get("task_id") or "")
        if not task_id:
            continue
        pr_num = parse_task_pr_number(snapshot or {}, scope)
        if pr_num is None:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "unknown",
                "reason": "task snapshot missing in-scope PR number",
                "observation_ref": f"pr-service:{target}:unknown",
            }
            continue
        try:
            pr_state, is_merged, head_sha, _base, obs_at = _audit_pr_state(
                svc, cfg, pr_num, scope=scope, now=now, cache=audit_cache,
            )
        except PRServiceUnavailableError as exc:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "unknown",
                "reason": f"pr_service_unavailable:{exc.code}",
                "observation_ref": f"pr-service:{target}:pr:{pr_num}:unknown",
            }
            continue
        obs_ref = f"pr-service:{target}:pr:{pr_num}:{pr_state}:{obs_at}"
        if is_merged or pr_state == "closed":
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "obsolete",
                "reason": f"PR #{pr_num} is {pr_state} ({head_sha[:12]})",
                "observation_ref": obs_ref,
            }
        else:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "needed",
                "reason": f"PR #{pr_num} is still open at {head_sha[:12]}",
                "observation_ref": obs_ref,
            }
    return observations


class PRServiceReviewerEvaluator:
    """Built-in evaluator corroborating reviewer submissions & periodic relevance."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        clock: Callable[[], float] = time.time,
        pr_client: PRServiceClient | None = None,
    ) -> None:
        try:
            self.config = validate_evaluator_config(config)
        except ValueError as exc:
            raise EvaluatorError(str(exc)) from exc
        self._clock = clock
        self._pr_client = pr_client

    @classmethod
    def from_spec(
        cls,
        config: Mapping[str, Any],
        *,
        clock: Callable[[], float] = time.time,
        pr_client: PRServiceClient | None = None,
    ) -> PRServiceReviewerEvaluator:
        return cls(config, clock=clock, pr_client=pr_client)

    def evaluate(self, event: dict[str, Any]) -> list[Decision]:
        task = event.get("task")
        if not isinstance(task, Mapping):
            return [NoOp(reason="event missing task")]
        target = _req_str(self.config, "target")
        scope = _scope_from_config(self.config)
        pr_num = parse_task_pr_number(task, scope)
        etype = event.get("type")
        if pr_num is None:
            if etype == "task.reconsider":
                return [
                    RelevanceJudgment(
                        "unknown",
                        "task missing in-scope PR number",
                        f"pr-service:{target}:unknown",
                    )
                ]
            return [NoOp(reason="task missing in-scope PR number")]

        now = int(self._clock())
        try:
            svc = (
                self._pr_client
                if self._pr_client is not None
                else _client_from_config(self.config, clock=self._clock)
            )
            pr_state, is_merged, head_sha, base_sha, obs_at = _audit_pr_state(
                svc, self.config, pr_num, scope=scope, now=now, cache={},
            )
        except PRServiceUnavailableError as exc:
            if etype == "task.reconsider":
                return [
                    RelevanceJudgment(
                        "unknown",
                        f"pr_service_unavailable:{exc.code}",
                        f"pr-service:{target}:pr:{pr_num}:unknown",
                    )
                ]
            return [NoOp(reason=f"pr_service_unavailable:{exc.code}")]

        if etype == "task.reconsider":
            obs_ref = f"pr-service:{target}:pr:{pr_num}:{pr_state}:{obs_at}"
            if is_merged or pr_state == "closed":
                return [
                    RelevanceJudgment("obsolete", f"PR #{pr_num} is {pr_state}", obs_ref)
                ]
            return [
                RelevanceJudgment("needed", f"PR #{pr_num} is open at {head_sha[:12]}", obs_ref)
            ]

        if is_merged:
            return [Confirm(reason=f"PR #{pr_num} merged ({head_sha[:12]})")]
        if pr_state == "closed":
            return [Abandon(reason=f"PR #{pr_num} closed without merge")]
        return [
            Reject(
                reason=(
                    f"PR #{pr_num} is still open at head {head_sha[:12]}; "
                    "retain reviewer assignment until merged or closed"
                ),
                feedback={
                    "pr_number": pr_num,
                    "pr_state": "open",
                    "head_sha": head_sha,
                    "base_sha": base_sha,
                    "observed_at": obs_at,
                },
            )
        ]
