"""Periodic re-check wake filtering and legitimate-blocking state detection.

Supports two layers before waking an idle task worker on its re-check interval:

1. **Built-in legitimate-blocking detection** (:func:`legitimate_blocking_reason`):
   skips obvious waiting states where waking the agent is counterproductive
   (unanswered operator steering card, explicit hold, submitted awaiting
   verification, intentionally suspended without a pending resume).
2. **Optional pool/emitter wake-filter hook** (:func:`make_command_wake_filter`):
   invokes a configured command argv with ``{"version": 1, "task": ...,
   "reservation": ..., "default_message": ...}`` on stdin and reads a JSON
   decision ``{"wake": bool, "reason": str, "message"?: str}`` from stdout.
   When no filter is configured, eligible idle tasks wake on the interval with
   the default reminder; when a filter is configured, ``wake: false`` suppresses
   the nudge until the next re-check interval, and ``message`` optionally
   customizes the wake prompt.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .procutil import run_background_capture
from .queue_records import Status

log = logging.getLogger("agent-dispatch.supervisor")

DEFAULT_WAKE_FILTER_TIMEOUT = 15.0
DEFAULT_WAKE_FILTER_CYCLE_BUDGET = 15.0


@dataclass(frozen=True)
class WakeDecision:
    """Result of evaluating whether an idle task should be woken now."""

    wake: bool
    reason: str = ""
    message: str | None = None


WakeFilterFn = Callable[[dict[str, Any], dict[str, Any]], WakeDecision]


def validate_wake_filter_command(value: object, *, field: str = "wake_filter") -> tuple[str, ...]:
    """Validate a command argv sequence for a pool/emitter wake filter."""
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f"{field} must be a non-empty list of non-empty strings")
    parts: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} entries must be non-empty strings")
        parts.append(item)
    return tuple(parts)


def parse_wake_filter_flag(raw: str) -> tuple[str, ...]:
    """Parse a JSON-encoded ``--wake-filter-command`` CLI argument."""
    try:
        decoded = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid --wake-filter-command JSON: {exc}") from exc
    return validate_wake_filter_command(decoded, field="--wake-filter-command")


def validate_idle_nudge_interval(
    value: object, *, field: str = "--idle-nudge-interval"
) -> float:
    """Validate that an idle re-check interval is a finite number >= 1 second."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 1.0
    ):
        raise ValueError(f"{field} must be a finite number >= 1")
    return float(value)


def apply_cli_lane_preferences_to_spec(args: Any, spec: dict[str, Any]) -> None:
    """Copy ``--model``, ``--reasoning-effort``, ``--idle-nudge-interval``, and ``--wake-filter-command`` into ``spec``."""
    if getattr(args, "idle_nudge_interval", None) is not None:
        spec["idle_nudge_interval"] = validate_idle_nudge_interval(args.idle_nudge_interval)
    if getattr(args, "wake_filter_command", None):
        spec["wake_filter"] = list(parse_wake_filter_flag(args.wake_filter_command))
    if getattr(args, "model", None):
        spec["model"] = str(args.model).strip()
    if getattr(args, "reasoning_effort", None):
        spec["reasoning_effort"] = str(args.reasoning_effort).strip()


def validate_headless_only_overrides(
    args: Any, *, backend: str, cli_labels: Sequence[str], script_labels: Sequence[str],
    context: str,
) -> None:
    """Reject ``--model``/``--reasoning-effort`` on any non-headless or specialized lane."""
    if not (getattr(args, "model", None) or getattr(args, "reasoning_effort", None)):
        return
    if backend in ("cli", "script") or cli_labels or script_labels:
        raise ValueError(
            f"{context}: --model/--reasoning-effort are only supported for a fully "
            "headless lane today -- drop --embody-backend cli/script and any "
            "--cli-label/--script-label, or drop --model/--reasoning-effort."
        )
    if getattr(args, "restricted_worker", None) or getattr(args, "ci_repair_bindings", None):
        raise ValueError(
            f"{context}: --model/--reasoning-effort are not supported with "
            "--restricted-worker or --ci-repair-bindings."
        )


def wake_filter_from_args(args: Any) -> WakeFilterFn | None:
    """Build a command wake filter from parsed ``supervise`` args when configured."""
    raw = getattr(args, "wake_filter_command", None)
    return make_command_wake_filter(parse_wake_filter_flag(raw)) if raw else None


def legitimate_blocking_reason(
    task: Mapping[str, Any],
    reservation: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a short reason if ``task`` is in an obvious legit-blocking state.

    Returns ``None`` when no built-in blocking condition suppresses a periodic
    re-check wake.
    """
    _ = reservation
    resume_requested = bool(task.get("resume_requested"))
    if task.get("hold_reason"):
        return "held"
    if task.get("awaiting_steer") and not resume_requested:
        return "awaiting_steer"
    status = task.get("status")
    if status == Status.SUBMITTED:
        return "awaiting_verification"
    if status == Status.SUSPENDED and not resume_requested:
        return "suspended"
    card = task.get("card")
    if (
        isinstance(card, Mapping)
        and card.get("kind") == "request_input"
        and not card.get("answered_at")
        and not resume_requested
    ):
        return "pending_steering_card"
    return None


def _parse_filter_output(stdout: str) -> WakeDecision:
    text = (stdout or "").strip()
    if not text:
        raise ValueError("wake filter produced empty stdout")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("wake filter output must be a JSON object")
    wake = payload.get("wake")
    if type(wake) is not bool:
        raise ValueError("wake filter output requires boolean 'wake'")
    raw_reason = payload.get("reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
    raw_message = payload.get("message")
    message: str | None = None
    if raw_message is not None:
        if not isinstance(raw_message, str):
            raise ValueError("wake filter 'message' must be a string when provided")
        stripped = raw_message.strip()
        if stripped:
            message = stripped
    return WakeDecision(wake=wake, reason=reason, message=message)


def make_command_wake_filter(
    command: Sequence[str],
    *,
    timeout: float = DEFAULT_WAKE_FILTER_TIMEOUT,
) -> WakeFilterFn:
    """Build a :data:`WakeFilterFn` backed by an external command argv."""
    argv = list(validate_wake_filter_command(list(command)))

    def filter_wake(task: dict[str, Any], reservation: dict[str, Any]) -> WakeDecision:
        from .idle_confirm import idle_confirm_message

        request = {
            "version": 1,
            "task": task,
            "reservation": reservation,
            "default_message": idle_confirm_message(task),
        }
        # Use owned process-tree capture so a timed-out filter (including venv
        # launchers and child processes) is terminated cleanly; OwnedCleanupError
        # propagates intentionally rather than being masked as a timeout.
        proc = run_background_capture(
            argv,
            timeout=timeout,
            input_text=json.dumps(request, default=str),
        )
        if proc is None:
            log.warning(
                "wake filter command failed or timed out for task %s; suppressing wake this interval",
                task.get("id"),
            )
            return WakeDecision(wake=False, reason="wake_filter_error")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:200]
            log.warning(
                "wake filter command exited %d for task %s (%s); suppressing wake this interval",
                proc.returncode,
                task.get("id"),
                detail,
            )
            return WakeDecision(wake=False, reason="wake_filter_nonzero_exit")
        try:
            return _parse_filter_output(proc.stdout)
        except (ValueError, TypeError) as exc:
            log.warning(
                "wake filter returned invalid output for task %s (%s); suppressing wake this interval",
                task.get("id"),
                exc,
            )
            return WakeDecision(wake=False, reason="wake_filter_invalid_output")

    return filter_wake
