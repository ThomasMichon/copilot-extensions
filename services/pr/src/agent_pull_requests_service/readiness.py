"""Passive readiness probe; do not start or import the service owner."""

from __future__ import annotations

import time
from pathlib import Path

from agent_pull_requests.watch_replay_types import json_object


def ready(path: Path, *, now: float | None = None) -> bool:
    """Read a bounded-age local observation, never an activation/ownership receipt."""
    try:
        if not path.is_absolute() or path.is_symlink():
            return False
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return False
        value = json_object(raw)
        instant = time.time() if now is None else now
        return bool(
            value.get("schema") == "agent-pull-requests.service-status"
            and type(value.get("version")) is int and value["version"] == 1
            and value.get("ready") is True
            and type(value.get("observed_at")) is int
            and type(value.get("expires_at")) is int
            and value["observed_at"] <= instant < value["expires_at"]
            and 0 < value["expires_at"] - value["observed_at"] <= 3
        )
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False
