"""Passive readiness probe; do not start or import the service owner."""

from __future__ import annotations

import math
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal, TypedDict

from agent_pull_requests.watch_replay_types import json_object

PASSIVE_STATUS_NAME = "service-status.v2.json"
PASSIVE_STATUS_LIMIT = 256 * 1024
LEGACY_STATUS_LIMIT = 4096
SCHEMA = "agent-pull-requests.service-status"


def _read(path: Path, limit: int) -> dict[str, Any]:
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return {}
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    return json_object(raw) if len(raw) <= limit else {}


def _current(value: dict[str, Any], version: int, now: float | None) -> bool:
    instant = time.time() if now is None else now
    observed_at, expires_at = value.get("observed_at"), value.get("expires_at")
    return (
        value.get("schema") == SCHEMA
        and type(value.get("version")) is int and value["version"] == version
        and type(observed_at) is int and type(expires_at) is int
        and observed_at <= instant < expires_at
        and 0 < expires_at - observed_at <= 3
    )


def _legacy_status(path: Path, *, now: float | None = None) -> dict[str, Any] | None:
    try:
        value = _read(path, LEGACY_STATUS_LIMIT)
        return value if _current(value, 1, now) else None
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def ready(path: Path, *, now: float | None = None) -> bool:
    """Read a bounded-age local observation, never an activation/ownership receipt."""
    value = _legacy_status(path, now=now)
    return value is not None and value.get("ready") is True


def passive_status(path: Path, *, now: float | None = None) -> dict[str, Any] | None:
    """Read only the v2 heartbeat; never substitute legacy or expired evidence."""
    try:
        value = _read(path, PASSIVE_STATUS_LIMIT)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    generation = value.get("generation")
    if (
        not _current(value, 2, now) or not isinstance(generation, str)
        or len(generation) != 32 or any(ch not in "0123456789abcdef" for ch in generation)
        or "coverage" not in value or value["coverage"] is not None and not isinstance(value["coverage"], list)
        or any(type(value.get(key)) is not bool for key in ("live", "serve_ready", "adoption_ready", "draining"))
        or value["serve_ready"] and (
            not value["live"] or value["draining"] or not value["coverage"]
            or type(value.get("coverage_observed_at")) is not int
            or not 0 <= value["observed_at"] - value["coverage_observed_at"] <= 10
        )
    ):
        return None
    return value


def _expected_keys(keys: Iterable[str]) -> set[str]:
    try:
        candidates = iter(keys)
    except TypeError as exc:
        raise ValueError("expected repository keys must be iterable") from exc
    result: set[str] = set()
    for key in candidates:
        if not isinstance(key, str) or not key:
            raise ValueError("expected repository keys must be non-empty strings")
        result.add(key)
    if not result:
        raise ValueError("expected repository keys must not be empty")
    return result


def fresh_coverage(
    value: Mapping[str, Any], *, expected_repository_keys: Iterable[str] | None = None,
) -> bool:
    """Verify complete observation coverage from a current passive status."""
    expected = _expected_keys(expected_repository_keys) if expected_repository_keys is not None else set()
    observed_at, coverage_observed_at = value.get("observed_at"), value.get("coverage_observed_at")
    if (
        value.get("live") is not True or value.get("serve_ready") is not True
        or value.get("adoption_ready") is not True or value.get("draining") is not False
        or type(observed_at) is not int or type(coverage_observed_at) is not int
        or not 0 <= observed_at - coverage_observed_at <= 10
    ):
        return False
    coverage = value.get("coverage")
    if not isinstance(coverage, list) or not coverage:
        return False
    observed: set[str] = set()
    for row in coverage:
        watermark, last_success = row.get("watermark") if isinstance(row, dict) else None, (
            row.get("last_success") if isinstance(row, dict) else None
        )
        if (
            not isinstance(row, dict) or row.get("complete") is not True or row.get("outcome") != "complete"
            or type(watermark) is not int or watermark < 0
            or type(last_success) is not int or last_success < 0
            or any(not isinstance(row.get(key), str) or not row[key] for key in ("provider", "repo", "repository_key"))
        ):
            return False
        observed.add(row["repository_key"])
    return expected <= observed


class ReplacementAssessment(TypedDict):
    state: Literal["warming_up", "ready_for_adoption", "terminal_failure"]
    reason: str
    running: bool
    ready: bool
    coverage_verified: bool
    elapsed_seconds: float
    warmup_timeout_seconds: float


def _finite_seconds(value: float) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def assess_replacement(
    *,
    running: bool,
    elapsed_seconds: float,
    warmup_timeout_seconds: float,
    status_path: Path | None = None,
    passive_status_path: Path | None = None,
    expected_repository_keys: Iterable[str] | None = None,
    now: float | None = None,
) -> ReplacementAssessment:
    """Classify startup using process state and current passive evidence."""
    if type(running) is not bool:
        raise ValueError("running must be a bool")
    if not _finite_seconds(elapsed_seconds) or elapsed_seconds < 0:
        raise ValueError("elapsed_seconds must be finite and non-negative")
    if not _finite_seconds(warmup_timeout_seconds) or warmup_timeout_seconds <= 0:
        raise ValueError("warmup_timeout_seconds must be finite and positive")
    if status_path is None and passive_status_path is None:
        raise ValueError("a status path is required")
    expected = None
    if expected_repository_keys is not None:
        if passive_status_path is None:
            raise ValueError("expected repository keys require a passive status path")
        expected = _expected_keys(expected_repository_keys)

    assessment: ReplacementAssessment = {
        "state": "terminal_failure", "reason": "process_not_running", "running": running,
        "ready": False, "coverage_verified": False,
        "elapsed_seconds": elapsed_seconds, "warmup_timeout_seconds": warmup_timeout_seconds,
    }
    if not running:
        return assessment
    instant = time.time() if now is None else now
    legacy = _legacy_status(status_path, now=instant) if status_path is not None else None
    v2 = passive_status(passive_status_path, now=instant) if passive_status_path is not None else None
    if (
        legacy is not None and (legacy.get("draining") is True or legacy.get("closed") is True)
        or v2 is not None and v2["draining"] is True
    ):
        assessment["reason"] = "service_draining"
        return assessment

    legacy_ready = legacy is not None and legacy.get("ready") is True
    coverage_ok = v2 is not None and fresh_coverage(v2, expected_repository_keys=expected)
    assessment["ready"], assessment["coverage_verified"] = legacy_ready, coverage_ok
    if passive_status_path is not None and coverage_ok and (status_path is None or legacy_ready):
        assessment["state"] = "ready_for_adoption"
        assessment["reason"] = "fresh_observation_coverage_verified"
        assessment["ready"] = True
    elif passive_status_path is None and legacy_ready:
        assessment["state"] = "ready_for_adoption"
        assessment["reason"] = "legacy_readiness_verified"
    elif elapsed_seconds >= warmup_timeout_seconds:
        assessment["reason"] = "warmup_timeout_exceeded"
    else:
        assessment["state"] = "warming_up"
        if legacy is None and v2 is None:
            assessment["reason"] = "awaiting_status"
        elif v2 is not None and not v2["live"]:
            assessment["reason"] = "awaiting_live"
        elif passive_status_path is not None and not coverage_ok:
            assessment["reason"] = "awaiting_fresh_coverage"
        else:
            assessment["reason"] = "awaiting_readiness"
    return assessment
