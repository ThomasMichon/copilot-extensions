"""Independent process and file identity for a published migration fence."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import footprint_follow as follow


def read(fence: Path) -> dict[str, Any] | None:
    for link in follow.fence_witness_slots(fence):
        if not follow.same_fence_object(link, fence):
            continue
        record_path = link.with_suffix(".json")
        try:
            if follow.fence_file_id(record_path) is None:
                continue
            with record_path.open("rb") as stream:
                record = json.loads(stream.read(4096))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("version") != 1:
            continue
        pid, start = record.get("pid"), record.get("start")
        if (record.get("fileId") == list(follow.fence_file_id(link) or ())
                and type(pid) is int and 0 < pid <= follow._max_fence_pid()
                and isinstance(start, str) and start.isascii() and start.isdigit()
                and isinstance(record.get("migrationId"), str) and record["migrationId"]
                and isinstance(record.get("scope"), str) and record["scope"]):
            return record
    return None


def state(owner: dict[str, Any]) -> str:
    if owner["scope"] != follow.fence_process_scope():
        return "unknown"
    return process_state(owner["pid"], owner["start"])


def process_state(pid: int, start: str) -> str:
    """Whether the recorded incarnation has exited, not merely whether its TTL lapsed."""
    if not 0 < pid <= follow._max_fence_pid() or not start.isdigit():
        return "unknown"
    if sys.platform == "win32":
        from .footprint_fence_win32 import process_state as windows_state

        return windows_state(pid, start)
    if not sys.platform.startswith("linux"):
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "exited"
    except OSError:
        return "unknown"
    current = follow.started_token(pid)
    if current == "-":
        return "unknown"
    return "live" if current == start else "reused"
