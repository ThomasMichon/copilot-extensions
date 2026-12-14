"""Registrar core for ``agent-pull-requests``-backed charter reviewer loops.

Lets any repository declare a charter-backed PR reviewer subscribed to a
webhook-powered ``agent-pull-requests`` master service via
``extends: global:pr-reviewer`` + a compact ``pr_service:`` block, without
hand-authoring emitter, retained-relevance, side-load, or lifecycle-evaluator
command wiring.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .registrar import RegistrarError

_PR_SERVICE_KEYS = frozenset(
    {
        "target",
        "reviewer",
        "provider",
        "endpoint",
        "expected_repo",
        "account",
        "namespace",
        "master_config",
        "max_age_seconds",
        "interval_seconds",
        "timeout_seconds",
        "relevance_batch_size",
        "steer_retained",
        "steer_state_file",
        "apr_command",
        "dispatch_command",
    }
)


def _req_str(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a non-empty string")
    return value.strip()


def _opt_str(mapping: Mapping[str, Any], key: str) -> str | None:
    if key not in mapping or mapping[key] is None:
        return None
    return _req_str(mapping, key)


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
    if not math.isfinite(result) or not 1.0 <= result <= 300.0:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a number in 1..300")
    return result


def _validate_https_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if (
        endpoint.endswith("/")
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise RegistrarError(
            "reviewer-loop pr_service.endpoint: expected a clean https:// base URL without trailing slash"
        )
    return endpoint


def _common_scope_args(pr_service: Mapping[str, Any]) -> list[str]:
    args: list[str] = [
        "--target",
        _req_str(pr_service, "target"),
        "--reviewer",
        _req_str(pr_service, "reviewer"),
    ]
    max_age = _opt_int(
        pr_service, "max_age_seconds", default=1800, minimum=1, maximum=86400,
    )
    args.extend(["--max-age-seconds", str(max_age)])

    provider = _opt_str(pr_service, "provider")
    if provider is not None:
        if provider not in {"github", "gitea"}:
            raise RegistrarError(
                "reviewer-loop pr_service.provider: expected 'github' or 'gitea'"
            )
        args.extend(["--provider", provider])

    endpoint = _opt_str(pr_service, "endpoint")
    if endpoint is not None:
        args.extend(["--endpoint", _validate_https_endpoint(endpoint)])

    for key, flag in (
        ("expected_repo", "--repo"),
        ("account", "--account"),
        ("namespace", "--namespace"),
        ("master_config", "--master-config"),
    ):
        val = _opt_str(pr_service, key)
        if val is not None:
            args.extend([flag, val])
    return args


def synthesize_pr_service_reviewer_loop(data: Mapping[str, Any]) -> dict[str, Any]:
    """Expand a ``pr_service:`` block into standard ``reviewer-loop`` emitter/evaluator/pool."""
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

    name = _req_str(data, "name")
    repo = _req_str(data, "repo")
    task_label = _req_str(data, "task_label")

    apr_cmd = _opt_str(raw_pr, "apr_command") or "agent-pull-requests"
    interval_seconds = _opt_int(
        raw_pr, "interval_seconds", default=30, minimum=5, maximum=86400,
    )
    timeout_seconds = _opt_timeout(raw_pr, "timeout_seconds", default=30.0)
    relevance_batch = _opt_int(
        raw_pr, "relevance_batch_size", default=25, minimum=1, maximum=100,
    )
    steer_retained = raw_pr.get("steer_retained", True)
    if not isinstance(steer_retained, bool):
        raise RegistrarError("reviewer-loop pr_service.steer_retained: expected true/false")
    dispatch_cmd = _opt_str(raw_pr, "dispatch_command")
    steer_state_file = _opt_str(raw_pr, "steer_state_file")

    scope_args = _common_scope_args(raw_pr)

    emit_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        *scope_args,
        "--task-label",
        task_label,
        "--dispatch-repo",
        repo,
    ]
    if dispatch_cmd is not None:
        emit_command.extend(["--dispatch-command", dispatch_cmd])
    elif steer_retained:
        emit_command.append("--steer-retained")
    if steer_state_file is not None:
        emit_command.extend(["--steer-state-file", steer_state_file])

    relevance_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        "--check-retained",
        *scope_args,
    ]
    side_load_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        *scope_args,
        "--task-label",
        task_label,
        "--dispatch-repo",
        repo,
        "--change-ref",
        "{change_ref}",
    ]
    if dispatch_cmd is not None:
        side_load_command.extend(["--dispatch-command", dispatch_cmd])
    elif steer_retained:
        side_load_command.append("--steer-retained")

    eval_command: list[str] = [
        apr_cmd,
        "master",
        "evaluate-reviewer",
        *scope_args,
    ]

    raw_emitter = data.get("emitter")
    emitter: dict[str, Any] = dict(raw_emitter) if isinstance(raw_emitter, Mapping) else {}
    if raw_emitter is not None and not isinstance(raw_emitter, Mapping):
        raise RegistrarError("reviewer-loop emitter: expected a mapping")
    if "command" in emitter:
        raise RegistrarError(
            "reviewer-loop pr_service: cannot combine pr_service with a manual emitter.command"
        )
    emitter = {
        "command": emit_command,
        "interval_seconds": interval_seconds,
        "timeout_seconds": timeout_seconds,
        "task_output": "json",
        "source": "pr-service",
        "require_verification": True,
        "relevance": {
            "command": relevance_command,
            "batch_size": relevance_batch,
            "timeout_seconds": timeout_seconds,
        },
        "side_load": {
            "command": side_load_command,
        },
        **emitter,
    }

    raw_evaluator = data.get("evaluator")
    evaluator: dict[str, Any] = dict(raw_evaluator) if isinstance(raw_evaluator, Mapping) else {}
    if raw_evaluator is not None and not isinstance(raw_evaluator, Mapping):
        raise RegistrarError("reviewer-loop evaluator: expected a mapping")
    evaluator_ref = (
        str(evaluator["evaluator_ref"]).strip()
        if isinstance(evaluator.get("evaluator_ref"), str) and evaluator["evaluator_ref"].strip()
        else f"{name}-lifecycle"
    )
    if "evaluator_spec" not in evaluator:
        evaluator = {
            "name": evaluator.get("name") or f"{name}-verification",
            "evaluator_ref": evaluator_ref,
            "evaluator_spec": {
                "scripts": {evaluator_ref: eval_command},
                "timeout_seconds": timeout_seconds,
            },
            "timeout_seconds": timeout_seconds,
            **evaluator,
        }

    raw_pool = data.get("pool")
    if not isinstance(raw_pool, Mapping):
        raise RegistrarError("reviewer-loop pool: expected a mapping")
    pool = dict(raw_pool)
    raw_body = pool.get("body")
    body: dict[str, Any] = dict(raw_body) if isinstance(raw_body, Mapping) else {}
    if raw_body is not None and not isinstance(raw_body, Mapping):
        raise RegistrarError("reviewer-loop pool.body: expected a mapping")
    body.setdefault("type", "headless")
    for label_key in (
        "disposable_cli_labels",
        "idle_nudge_exempt_labels",
        "steering_disallowed_labels",
    ):
        body.setdefault(label_key, [task_label])
    pool["body"] = body

    expanded = dict(data)
    expanded.pop("pr_service", None)
    expanded["emitter"] = emitter
    expanded["evaluator"] = evaluator
    expanded["pool"] = pool
    return expanded
