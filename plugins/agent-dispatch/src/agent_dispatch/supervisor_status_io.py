"""Native-generation-fenced I/O for the supervisor's optional progress record."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any, cast


def write_runtime_status(scope: str, summary: Any) -> None:
    from . import __version__

    path = runtime_status_path(scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous, _error = read_status(path)
    payload = {
        "runtime_version": __version__,
        "updated_at": getattr(summary, "completed_at", time.time()),
        "cycle_started_at": (previous or {}).get("cycle_started_at"),
        "cycle_id": (previous or {}).get("cycle_id"),
        "generation": (previous or {}).get("generation"),
        "progress": getattr(summary, "progress", None),
        "running": summary.running,
        "backing_off": summary.backing_off,
        "dead": getattr(summary, "dead", []),
    }
    for key in ("owner", "lane_readiness"):
        if previous is not None and key in previous:
            payload[key] = previous[key]
    payload["completed_cycle"] = {
        "cycle_id": payload["cycle_id"], "started_at": payload["cycle_started_at"],
        "completed_at": payload["updated_at"], "generation": payload["generation"],
        "runtime_version": __version__,
    }
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, path)


def completed_cycle_ready(payload: dict[str, Any]) -> bool:
    cycle_value = payload.get("completed_cycle")
    if "completed_cycle" not in payload:
        cycle_data: dict[str, Any] = {
            "cycle_id": payload.get("cycle_id"), "started_at": payload.get("cycle_started_at"),
            "completed_at": payload.get("updated_at"),
        }
    elif not isinstance(cycle_value, dict):
        return False
    else:
        cycle_data = cast(dict[str, Any], cycle_value)
        if (
            cycle_data.get("generation") != payload.get("generation")
            or cycle_data.get("runtime_version") != payload.get("runtime_version")
        ):
            return False
    if "completed_cycle" in payload:
        current_cycle_id = payload.get("cycle_id")
        completed_cycle_id = cycle_data.get("cycle_id")
        updated_at = payload.get("updated_at")
        if (
            type(current_cycle_id) is not int or type(completed_cycle_id) is not int
            or current_cycle_id < completed_cycle_id
            or (
                updated_at is not None and (
                    not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool)
                    or not math.isfinite(updated_at)
                )
            )
        ):
            return False
    started, completed = cycle_data.get("started_at"), cycle_data.get("completed_at")
    return (
        type(cycle_data.get("cycle_id")) is int and cycle_data["cycle_id"] > 0
        and isinstance(started, (int, float)) and not isinstance(started, bool)
        and isinstance(completed, (int, float)) and not isinstance(completed, bool)
        and math.isfinite(started) and math.isfinite(completed)
        and started <= completed <= time.time()
    )


def first_cycle_pending(payload: dict[str, Any]) -> bool:
    if "completed_cycle" in payload:
        return False
    cycle_id = payload.get("cycle_id")
    started = payload.get("cycle_started_at")
    return (
        type(cycle_id) is int and cycle_id > 0
        and isinstance(started, (int, float)) and not isinstance(started, bool)
        and math.isfinite(started)
        and started <= time.time()
        and payload.get("updated_at") is None
    )


def runtime_status_path(scope: str, *, directory: Path | None = None) -> Path:
    from .config import run_dir
    from .single_instance import lock_path_for

    return lock_path_for(run_dir() if directory is None else directory, scope).with_suffix(".status.json")


def read_status(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "status-read-unavailable"
    except ValueError:
        return None, "status-json-invalid"
    if not isinstance(payload, dict):
        return None, "status-object-required"
    return cast(dict[str, Any], payload), None


def write_progress(
    path: Path, progress: dict[str, Any], *, pid: int, start_token: str | None,
) -> None:
    payload, error = read_status(path)
    if error is not None or payload is None:
        raise RuntimeError("supervisor progress snapshot is unavailable")
    if payload.get("cycle_id") != progress.get("cycle_id"):
        raise RuntimeError("supervisor progress cycle is superseded")
    generation = payload.get("generation")
    if (
        not isinstance(generation, dict) or generation.get("pid") != pid
        or not isinstance(start_token, str) or not start_token
        or generation.get("start_token") != start_token
    ):
        raise RuntimeError("supervisor progress generation is superseded")
    payload["progress"] = {**progress, "generation": generation}
    temporary = path.with_suffix(f".{pid}.tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, path)
