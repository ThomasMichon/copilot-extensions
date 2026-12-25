"""Passive readiness probe; do not start or import the service owner."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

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


def ready(path: Path, *, now: float | None = None) -> bool:
    """Read a bounded-age local observation, never an activation/ownership receipt."""
    try:
        value = _read(path, LEGACY_STATUS_LIMIT)
        return _current(value, 1, now) and value.get("ready") is True
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False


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
