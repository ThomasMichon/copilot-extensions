"""Built-in ``agent-dispatch`` PR-service reviewer evaluator & retained-relevance checker."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..pr_service_client import (
    PRServiceClient,
    PRServiceScope,
    PRServiceUnavailableError,
    target_repo_for_identity,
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


@dataclass(frozen=True)
class TaskPRReference:
    pr_number: int
    repo: str | None = None
    provider: str | None = None
    endpoint: str | None = None
    target_repo: str | None = None


def parse_task_pr_reference(
    task: Mapping[str, Any], scope: PRServiceScope,
) -> TaskPRReference | None:
    """Extract an in-scope positive PR number + persisted repository identity from task metadata."""
    repo: str | None = None
    provider: str | None = None
    endpoint: str | None = None
    target_repo: str | None = None
    pr_number: int | None = None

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
                pr_number = pr_val
            if isinstance(source.get("repo"), str) and source["repo"].strip():
                repo = source["repo"].strip()
            if isinstance(source.get("provider"), str) and source["provider"].strip():
                provider = source["provider"].strip()
            if isinstance(source.get("endpoint"), str) and source["endpoint"].strip():
                endpoint = source["endpoint"].strip().rstrip("/")
            if isinstance(source.get("target_repo"), str) and source["target_repo"].strip():
                target_repo = source["target_repo"].strip()

    payload_ref = task.get("payload_ref")
    if isinstance(payload_ref, str) and "#" in payload_ref:
        prefix, _, tail = payload_ref.rpartition("#")
        clean_prefix = prefix.strip()
        if clean_prefix and target_repo is not None and clean_prefix.casefold() != target_repo.casefold():
            return None
        if tail.isascii() and tail.isdecimal() and 0 < int(tail) <= 2**63 - 1:
            ref_num = int(tail)
            if pr_number is not None and pr_number != ref_num:
                return None
            pr_number = ref_num
            if clean_prefix and target_repo is None:
                target_repo = clean_prefix

    if pr_number is None:
        return None
    if scope.expected_repo is not None:
        if repo is not None and repo.casefold() != scope.expected_repo.casefold():
            return None
        if (
            repo is None
            and target_repo is not None
            and not target_repo.casefold().endswith(scope.expected_repo.casefold())
        ):
            return None
    return TaskPRReference(
        pr_number=pr_number,
        repo=repo,
        provider=provider,
        endpoint=endpoint,
        target_repo=target_repo,
    )


def _verify_task_identity(
    audit_identity: Mapping[str, str],
    ref: TaskPRReference,
    scope: PRServiceScope,
) -> None:
    """Reject audit responses whose repository identity differs from the task's persisted identity."""
    if ref.repo is None and ref.target_repo is None and scope.expected_repo is None:
        raise PRServiceUnavailableError("task_missing_repository_identity")
    if ref.repo is not None and audit_identity["repo"].casefold() != ref.repo.casefold():
        raise PRServiceUnavailableError("audit_identity_repo_mismatch")
    if ref.provider is not None and audit_identity["provider"] != ref.provider:
        raise PRServiceUnavailableError("audit_identity_provider_mismatch")
    if ref.endpoint is not None and audit_identity["endpoint"] != ref.endpoint:
        raise PRServiceUnavailableError("audit_identity_endpoint_mismatch")
    if ref.target_repo is not None:
        audit_target_repo = target_repo_for_identity(audit_identity)
        if audit_target_repo.casefold() != ref.target_repo.casefold():
            if (
                "/" in ref.target_repo
                and ref.target_repo.count("/") == 1
                and audit_identity["repo"].casefold() == ref.target_repo.casefold()
            ):
                return
            raise PRServiceUnavailableError("audit_identity_target_repo_mismatch")


@dataclass(frozen=True)
class _AuditPRState:
    pr_state: str
    is_merged: bool
    in_inventory: bool
    head_sha: str
    base_sha: str
    observed_at: int


def _audit_pr_state(
    svc: PRServiceClient,
    cfg: Mapping[str, Any],
    ref: TaskPRReference,
    *,
    scope: PRServiceScope,
    now: int,
    cache: dict[int, tuple[dict[str, str], _AuditPRState]],
    deadline: float | None = None,
) -> _AuditPRState:
    cached = cache.get(ref.pr_number)
    if cached is not None:
        audit_identity, state = cached
        _verify_task_identity(audit_identity, ref, scope)
        return state
    target = _req_str(cfg, "target")
    reviewer = _req_str(cfg, "reviewer")
    max_age = _opt_int(cfg, "max_age_seconds", default=1800, minimum=1, maximum=86400)
    doc = svc.audit(
        target,
        number=ref.pr_number,
        reviewer=reviewer,
        max_age_seconds=max_age,
        deadline=deadline,
    )
    audit_identity = validate_identity(doc.get("identity"), scope)
    # Fail closed on partial/unavailable/stale inventory before inspecting pull state.
    inventory_doc = doc.get("inventory")
    inv_observed_at = validate_inventory(inventory_doc, now=now, max_age_seconds=max_age)
    raw_filter_rev = (
        inventory_doc.get("filter_revision") if isinstance(inventory_doc, Mapping) else None
    )
    has_filtered_inventory = (
        isinstance(raw_filter_rev, str)
        and bool(raw_filter_rev.strip())
        and isinstance(inventory_doc, Mapping)
        and inventory_doc.get("outcome") == "complete"
    )
    pull_doc = doc.get("pull")
    if isinstance(pull_doc, Mapping) and pull_doc.get("reconcile_pending") is True:
        raise PRServiceUnavailableError("pr_audit_reconcile_pending")
    if (
        has_filtered_inventory
        and isinstance(pull_doc, Mapping)
        and pull_doc.get("outcome") == "not_observed"
    ):
        state = _AuditPRState(
            pr_state="deselected",
            is_merged=False,
            in_inventory=False,
            head_sha="",
            base_sha="",
            observed_at=inv_observed_at,
        )
        cache[ref.pr_number] = (audit_identity, state)
        _verify_task_identity(audit_identity, ref, scope)
        return state
    if isinstance(pull_doc, Mapping) and pull_doc.get("outcome") not in (None, "observed"):
        raise PRServiceUnavailableError("pr_audit_unobserved")
    if (
        has_filtered_inventory
        and isinstance(pull_doc, Mapping)
        and pull_doc.get("member") is False
    ):
        if pull_doc.get("reconcile_pending") is True:
            raise PRServiceUnavailableError("pr_audit_reconcile_pending")
        facts = pull_doc.get("facts")
        head_sha = str(facts.get("head_sha") or "") if isinstance(facts, Mapping) else ""
        base_sha = str(facts.get("base_sha") or "") if isinstance(facts, Mapping) else ""
        try:
            pr_state, is_merged, head_sha, base_sha, obs_at = validate_audit_pr(
                pull_doc, now=now, max_age_seconds=max_age,
            )
        except PRServiceUnavailableError:
            state = _AuditPRState(
                pr_state="deselected",
                is_merged=False,
                in_inventory=False,
                head_sha=head_sha,
                base_sha=base_sha,
                observed_at=inv_observed_at,
            )
        else:
            if is_merged or pr_state == "closed":
                state = _AuditPRState(
                    pr_state=pr_state,
                    is_merged=is_merged,
                    in_inventory=False,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    observed_at=obs_at,
                )
            else:
                state = _AuditPRState(
                    pr_state="deselected",
                    is_merged=False,
                    in_inventory=False,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    observed_at=inv_observed_at,
                )
        cache[ref.pr_number] = (audit_identity, state)
        _verify_task_identity(audit_identity, ref, scope)
        return state
    pr_state, is_merged, head_sha, base_sha, obs_at = validate_audit_pr(
        pull_doc, now=now, max_age_seconds=max_age,
    )
    state = _AuditPRState(
        pr_state=pr_state,
        is_merged=is_merged,
        in_inventory=True,
        head_sha=head_sha,
        base_sha=base_sha,
        observed_at=obs_at,
    )
    cache[ref.pr_number] = (audit_identity, state)
    _verify_task_identity(audit_identity, ref, scope)
    return state


def check_retained_tasks(
    config: Mapping[str, Any],
    tasks: list[dict[str, Any]],
    *,
    timeout_seconds: float | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    pr_client: PRServiceClient | None = None,
) -> dict[str, dict[str, str]]:
    """In-process retained-task relevance observations bounded by a shared monotonic deadline."""
    cfg = (
        validate_emitter_config(config)
        if ("task_label" in config or "dispatch_repo" in config)
        else validate_evaluator_config(config)
    )
    target = _req_str(cfg, "target")
    scope = _scope_from_config(cfg)
    svc = pr_client if pr_client is not None else _client_from_config(cfg, clock=clock)
    now = int(clock())
    eff_budget = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(cfg.get("timeout_seconds") or 30.0)
    )
    deadline = monotonic() + eff_budget
    audit_cache: dict[int, tuple[dict[str, str], _AuditPRState]] = {}
    observations: dict[str, dict[str, str]] = {}

    for item in tasks:
        snapshot = item.get("snapshot") if isinstance(item, Mapping) else None
        task_id = str((snapshot or {}).get("task_id") or "")
        if not task_id:
            continue
        ref = parse_task_pr_reference(snapshot or {}, scope)
        if ref is None:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "unknown",
                "reason": "task snapshot missing in-scope PR number",
                "observation_ref": f"pr-service:{target}:unknown",
            }
            continue
        if monotonic() >= deadline:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "unknown",
                "reason": "pr_service_unavailable:pr_service_deadline_exceeded",
                "observation_ref": f"pr-service:{target}:pr:{ref.pr_number}:unknown",
            }
            continue
        try:
            state = _audit_pr_state(
                svc, cfg, ref, scope=scope, now=now, cache=audit_cache, deadline=deadline,
            )
        except PRServiceUnavailableError as exc:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "unknown",
                "reason": f"pr_service_unavailable:{exc.code}",
                "observation_ref": f"pr-service:{target}:pr:{ref.pr_number}:unknown",
            }
            continue
        obs_ref = f"pr-service:{target}:pr:{ref.pr_number}:{state.pr_state}:{state.observed_at}"
        if state.is_merged or state.pr_state == "closed":
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "obsolete",
                "reason": f"PR #{ref.pr_number} is {state.pr_state} ({state.head_sha[:12]})",
                "observation_ref": obs_ref,
            }
        elif not state.in_inventory:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "obsolete",
                "reason": f"PR #{ref.pr_number} deselected from complete inventory",
                "observation_ref": obs_ref,
            }
        else:
            observations[task_id] = {
                "task_id": task_id,
                "verdict": "needed",
                "reason": f"PR #{ref.pr_number} is still open at {state.head_sha[:12]}",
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
        monotonic: Callable[[], float] = time.monotonic,
        pr_client: PRServiceClient | None = None,
    ) -> None:
        try:
            self.config = validate_evaluator_config(config)
        except ValueError as exc:
            raise EvaluatorError(str(exc)) from exc
        self._clock = clock
        self._monotonic = monotonic
        self._pr_client = pr_client

    @classmethod
    def from_spec(
        cls,
        config: Mapping[str, Any],
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        pr_client: PRServiceClient | None = None,
    ) -> PRServiceReviewerEvaluator:
        return cls(config, clock=clock, monotonic=monotonic, pr_client=pr_client)

    def evaluate(self, event: dict[str, Any]) -> list[Decision]:
        task = event.get("task")
        if not isinstance(task, Mapping):
            return [NoOp(reason="event missing task")]
        target = _req_str(self.config, "target")
        scope = _scope_from_config(self.config)
        ref = parse_task_pr_reference(task, scope)
        etype = event.get("type")
        if ref is None:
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
        deadline = self._monotonic() + float(self.config.get("timeout_seconds") or 30.0)
        try:
            svc = (
                self._pr_client
                if self._pr_client is not None
                else _client_from_config(self.config, clock=self._clock)
            )
            state = _audit_pr_state(
                svc, self.config, ref, scope=scope, now=now, cache={}, deadline=deadline,
            )
        except PRServiceUnavailableError as exc:
            if etype == "task.reconsider":
                return [
                    RelevanceJudgment(
                        "unknown",
                        f"pr_service_unavailable:{exc.code}",
                        f"pr-service:{target}:pr:{ref.pr_number}:unknown",
                    )
                ]
            return [NoOp(reason=f"pr_service_unavailable:{exc.code}")]

        if etype == "task.reconsider":
            obs_ref = f"pr-service:{target}:pr:{ref.pr_number}:{state.pr_state}:{state.observed_at}"
            if state.is_merged or state.pr_state == "closed":
                return [
                    RelevanceJudgment("obsolete", f"PR #{ref.pr_number} is {state.pr_state}", obs_ref)
                ]
            if not state.in_inventory:
                return [
                    RelevanceJudgment(
                        "obsolete",
                        f"PR #{ref.pr_number} deselected from complete inventory",
                        obs_ref,
                    )
                ]
            return [
                RelevanceJudgment(
                    "needed", f"PR #{ref.pr_number} is open at {state.head_sha[:12]}", obs_ref,
                )
            ]

        if state.is_merged:
            return [Confirm(reason=f"PR #{ref.pr_number} merged ({state.head_sha[:12]})")]
        if state.pr_state == "closed":
            return [Abandon(reason=f"PR #{ref.pr_number} closed without merge")]
        if not state.in_inventory:
            return [Abandon(reason=f"PR #{ref.pr_number} deselected from complete inventory")]
        return [
            Reject(
                reason=(
                    f"PR #{ref.pr_number} is still open at head {state.head_sha[:12]}; "
                    "retain reviewer assignment until merged or closed"
                ),
                feedback={
                    "pr_number": ref.pr_number,
                    "pr_state": "open",
                    "head_sha": state.head_sha,
                    "base_sha": state.base_sha,
                    "observed_at": state.observed_at,
                },
            )
        ]
