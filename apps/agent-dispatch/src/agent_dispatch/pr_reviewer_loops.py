"""Registrar core for ``agent-pull-requests``-backed charter reviewer loops.

Lets any repository declare a charter-backed PR reviewer subscribed to an
``agent-pull-requests`` HTTP master service via ``extends: global:pr-reviewer``
and a compact ``pr_service:`` block. ``agent-pull-requests`` remains strictly
dispatch-unaware; the synthesized ``agent-dispatch`` emitter and evaluator
subscribe directly to its HTTP endpoint and handle task creation, retained-task
steering, relevance checks, and verification.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from .producers.pr_service_reviewer import (
    validate_emitter_config,
    validate_evaluator_config,
)
from .registrar import RegistrarError

_PR_SERVICE_KEYS = frozenset(
    {
        "target",
        "reviewer",
        "url",
        "provider",
        "endpoint",
        "expected_repo",
        "account",
        "namespace",
        "max_age_seconds",
        "interval_seconds",
        "timeout_seconds",
        "relevance_batch_size",
        "steer_retained",
        "subscription_ttl_seconds",
        "require_subscription",
        "baseline_interval_seconds",
    }
)


def _req_str(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a non-empty string")
    return value.strip()


def _opt_int(
    mapping: Mapping[str, Any], key: str, *, default: int, minimum: int, maximum: int,
) -> int:
    if key not in mapping or mapping[key] is None:
        return default
    value = mapping[key]
    if type(value) is not int or not minimum <= value <= maximum:
        raise RegistrarError(
            f"reviewer-loop pr_service.{key}: expected integer in {minimum}..{maximum}"
        )
    return value


def _opt_timeout(mapping: Mapping[str, Any], key: str, *, default: float) -> float:
    if key not in mapping or mapping[key] is None:
        return default
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a positive number")
    result = float(value)
    if not math.isfinite(result) or not 0.5 <= result <= 120.0:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a number in 0.5..120")
    return result


def synthesize_pr_service_reviewer_loop(data: Mapping[str, Any]) -> dict[str, Any]:
    """Expand a ``pr_service:`` block into built-in ``pr_service_reviewer`` emitter/evaluator/pool."""
    raw_pr = data.get("pr_service")
    if not isinstance(raw_pr, Mapping):
        raise RegistrarError(
            f"reviewer-loop pr_service: expected a mapping, got {type(raw_pr).__name__}"
        )
    unknown = sorted(set(raw_pr) - _PR_SERVICE_KEYS)
    if unknown:
        raise RegistrarError(
            f"reviewer-loop pr_service: unknown key(s) {unknown}; known: {sorted(_PR_SERVICE_KEYS)}"
        )

    _req_str(data, "name")
    repo = _req_str(data, "repo")
    task_label = _req_str(data, "task_label")
    interval_seconds = _opt_int(
        raw_pr, "interval_seconds", default=30, minimum=5, maximum=86400,
    )
    timeout_seconds = _opt_timeout(raw_pr, "timeout_seconds", default=30.0)
    relevance_batch = _opt_int(
        raw_pr, "relevance_batch_size", default=25, minimum=1, maximum=100,
    )

    common_cfg: dict[str, Any] = {
        "target": _req_str(raw_pr, "target"),
        "reviewer": _req_str(raw_pr, "reviewer"),
        "max_age_seconds": _opt_int(
            raw_pr, "max_age_seconds", default=1800, minimum=1, maximum=86400,
        ),
        "timeout_seconds": timeout_seconds,
    }
    for key in (
        "url",
        "provider",
        "endpoint",
        "expected_repo",
        "account",
        "namespace",
    ):
        if raw_pr.get(key) is not None:
            common_cfg[key] = raw_pr[key]

    emitter_cfg: dict[str, Any] = {
        **common_cfg,
        "task_label": task_label,
        "dispatch_repo": repo,
        "steer_retained": raw_pr.get("steer_retained", True),
        "subscription_ttl_seconds": _opt_int(
            raw_pr, "subscription_ttl_seconds", default=86400, minimum=14400, maximum=86400,
        ),
        "require_subscription": raw_pr.get("require_subscription", False),
        "baseline_interval_seconds": _opt_int(
            raw_pr, "baseline_interval_seconds", default=300, minimum=30, maximum=86400,
        ),
    }
    try:
        validated_emitter = validate_emitter_config(emitter_cfg)
        validated_evaluator = validate_evaluator_config(common_cfg)
    except ValueError as exc:
        raise RegistrarError(str(exc)) from exc

    raw_emitter = data.get("emitter")
    if raw_emitter is not None and not isinstance(raw_emitter, Mapping):
        raise RegistrarError("reviewer-loop emitter: expected a mapping")
    emitter: dict[str, Any] = dict(raw_emitter) if isinstance(raw_emitter, Mapping) else {}
    emitter.setdefault("pr_service_reviewer", validated_emitter)
    emitter.setdefault("interval_seconds", interval_seconds)
    emitter.setdefault("timeout_seconds", timeout_seconds)
    emitter.setdefault("source", "pr-service")
    emitter.setdefault("require_verification", True)
    emitter.setdefault(
        "relevance",
        {
            "builtin": "pr_service_reviewer",
            "batch_size": relevance_batch,
            "timeout_seconds": timeout_seconds,
        },
    )

    raw_eval = data.get("evaluator")
    if raw_eval is not None and not isinstance(raw_eval, Mapping):
        raise RegistrarError("reviewer-loop evaluator: expected a mapping")
    evaluator: dict[str, Any] = dict(raw_eval) if isinstance(raw_eval, Mapping) else {}
    if "evaluator_spec" not in evaluator and "evaluator" not in evaluator:
        evaluator["evaluator_spec"] = {"pr_service_reviewer": validated_evaluator}

    raw_pool = data.get("pool")
    if raw_pool is not None and not isinstance(raw_pool, Mapping):
        raise RegistrarError("reviewer-loop pool: expected a mapping")
    pool: dict[str, Any] = dict(raw_pool) if isinstance(raw_pool, Mapping) else {}
    raw_body = pool.get("body")
    if raw_body is not None and not isinstance(raw_body, Mapping):
        raise RegistrarError("reviewer-loop pool.body: expected a mapping")
    body: dict[str, Any] = dict(raw_body) if isinstance(raw_body, Mapping) else {}
    body.setdefault("type", "headless")
    if "charter" in body and not isinstance(body["charter"], str):
        raise RegistrarError("reviewer-loop pool.body.charter: expected a string")
    if "model" in body and (not isinstance(body["model"], str) or not body["model"].strip()):
        raise RegistrarError("reviewer-loop pool.body.model: expected a non-empty string")
    if "reasoning_effort" in body and (
        not isinstance(body["reasoning_effort"], str) or not body["reasoning_effort"].strip()
    ):
        raise RegistrarError(
            "reviewer-loop pool.body.reasoning_effort: expected a non-empty string"
        )
    if "wake_filter" in emitter and "wake_filter" not in body:
        body["wake_filter"] = emitter.pop("wake_filter")
    elif "wake_filter" in emitter:
        emitter.pop("wake_filter")
    pool["body"] = body
    pool.setdefault("concurrency", 1)

    merged = dict(data)
    merged.pop("pr_service", None)
    merged["emitter"] = emitter
    merged["evaluator"] = evaluator
    merged["pool"] = pool
    return merged
