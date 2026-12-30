"""Read-only, versioned waiter-generation claim status for orphan reconciliation."""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING, Any

from .queue_records import Status

if TYPE_CHECKING:
    from .queue import TaskQueue

SCHEMA = "dispatch-waiter-claim-status"
VERSION = 1
_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_LOCAL_CONFIG_ENV_VARS: tuple[str, ...] = (
    "AGENT_DISPATCH_DB",
    "AGENT_DISPATCH_ENDPOINT",
    "AGENT_DISPATCH_PORT",
    "AGENT_DISPATCH_HOST",
    "AGENT_DISPATCH_RUN_DIR",
    "AGENT_DISPATCH_ROUTING_DIR",
    "AGENT_DISPATCH_URL",
    "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
    "AGENT_DISPATCH_WINDOWS_RUN_DIR",
)


def local_authority_positively_unconfigured() -> bool:
    """Return True only when this host is a clean central-only client with no local config or artifacts."""
    from .client_authority import default_authority
    from .config import default_db_path, has_live_local_coordinator, routing_dir, run_dir, shared_url

    if default_authority() != "central" or not shared_url():
        return False
    if any(os.environ.get(name, "").strip() for name in _LOCAL_CONFIG_ENV_VARS):
        return False
    try:
        artifacts = (
            default_db_path(),
            run_dir() / "endpoint.json",
            routing_dir() / "active.json",
        )
        if any(path.exists() for path in artifacts):
            return False
    except OSError:
        return False
    try:
        if has_live_local_coordinator():
            return False
    except Exception:
        return False
    return True
_SETTLED_WAITER_STATES = frozenset({"retired", "superseded"})
_REQUIRED_FIELDS = frozenset({
    "schema",
    "version",
    "task_id",
    "generation",
    "authority_configured",
    "task_exists",
    "task_state",
    "waiter_exists",
    "waiter_state",
    "resume_worktree",
    "host",
    "unsettled_wakes",
    "replay_unsettled",
    "released",
    "reason",
})


def _valid_text(value: object, *, max_len: int = 512) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_len
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def validate_subject(task_id: object, generation: object) -> tuple[str, int]:
    if not isinstance(task_id, str) or _TASK_ID_RE.fullmatch(task_id) is None:
        raise ValueError("waiter claim status requires a 32-hex task_id")
    if type(generation) is not int or not 1 <= generation < 2**63:
        raise ValueError("waiter claim status requires a positive integer generation")
    return task_id, generation


def unconfigured_snapshot(task_id: str, generation: int, *, authority: str) -> dict[str, Any]:
    """Structured negative evidence when an authority is positively not configured."""
    task_id, generation = validate_subject(task_id, generation)
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "task_id": task_id,
        "generation": generation,
        "authority": authority,
        "authority_configured": False,
        "task_exists": False,
        "task_state": None,
        "waiter_exists": False,
        "waiter_state": None,
        "resume_worktree": None,
        "host": None,
        "unsettled_wakes": False,
        "replay_unsettled": False,
        "released": False,
        "reason": "authority-not-configured",
    }


def read_snapshot(queue: TaskQueue, task_id: str, generation: int) -> dict[str, Any]:
    """Read one exact waiter-generation lifecycle verdict under a single SQLite snapshot."""
    task_id, generation = validate_subject(task_id, generation)
    conn = queue._connect()
    try:
        conn.execute("BEGIN")
        task = conn.execute(
            "SELECT id, status FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if task is None:
            return {
                "schema": SCHEMA,
                "version": VERSION,
                "task_id": task_id,
                "generation": generation,
                "authority_configured": True,
                "task_exists": False,
                "task_state": None,
                "waiter_exists": False,
                "waiter_state": None,
                "resume_worktree": None,
                "host": None,
                "unsettled_wakes": False,
                "replay_unsettled": False,
                "released": False,
                "reason": "task-not-found",
            }
        rows = conn.execute(
            "SELECT state, host, resume_worktree, replay_scope, replay_settled"
            " FROM run_waiters WHERE task_id = ? AND generation = ? LIMIT 2",
            (task_id, generation),
        ).fetchall()
        task_state = str(task["status"])
        if not rows:
            return {
                "schema": SCHEMA,
                "version": VERSION,
                "task_id": task_id,
                "generation": generation,
                "authority_configured": True,
                "task_exists": True,
                "task_state": task_state,
                "waiter_exists": False,
                "waiter_state": None,
                "resume_worktree": None,
                "host": None,
                "unsettled_wakes": False,
                "replay_unsettled": False,
                "released": False,
                "reason": "waiter-generation-not-found",
            }
        if len(rows) > 1:
            return {
                "schema": SCHEMA,
                "version": VERSION,
                "task_id": task_id,
                "generation": generation,
                "authority_configured": True,
                "task_exists": True,
                "task_state": task_state,
                "waiter_exists": True,
                "waiter_state": "ambiguous",
                "resume_worktree": None,
                "host": None,
                "unsettled_wakes": False,
                "replay_unsettled": False,
                "released": False,
                "reason": "waiter-generation-ambiguous",
            }
        row = rows[0]
        waiter_state = str(row["state"])
        wake_rows = conn.execute(
            "SELECT status FROM run_waiter_wakes WHERE task_id = ? AND waiter_generation = ?",
            (task_id, generation),
        ).fetchall()
        unsettled_wakes = any(w["status"] != "delivered" for w in wake_rows)
        delivered_wakes = any(w["status"] == "delivered" for w in wake_rows)
        replay_unsettled = row["replay_scope"] is not None and not bool(row["replay_settled"])
        has_newer_generation = (
            conn.execute(
                "SELECT 1 FROM run_waiters WHERE task_id = ? AND generation > ? LIMIT 1",
                (task_id, generation),
            ).fetchone()
            is not None
        )
        if waiter_state not in _SETTLED_WAITER_STATES:
            released = False
            reason = "waiter-active"
        elif unsettled_wakes:
            released = False
            reason = "waiter-wake-unsettled"
        elif replay_unsettled:
            released = False
            reason = "waiter-replay-unsettled"
        elif (
            delivered_wakes
            or (waiter_state == "superseded" and has_newer_generation)
            or task_state != Status.SUSPENDED
        ):
            released = True
            reason = "waiter-released"
        else:
            released = False
            reason = "task-still-suspended-without-settlement"

        resume_worktree = row["resume_worktree"] if _valid_text(row["resume_worktree"]) else None
        host = row["host"] if _valid_text(row["host"]) else None
        return {
            "schema": SCHEMA,
            "version": VERSION,
            "task_id": task_id,
            "generation": generation,
            "authority_configured": True,
            "task_exists": True,
            "task_state": task_state,
            "waiter_exists": True,
            "waiter_state": waiter_state,
            "resume_worktree": resume_worktree,
            "host": host,
            "unsettled_wakes": unsettled_wakes,
            "replay_unsettled": replay_unsettled,
            "released": released,
            "reason": reason,
        }
    finally:
        conn.rollback()
        conn.close()


def valid_snapshot(value: object, *, task_id: str, generation: int) -> bool:
    """Reject missing, malformed, oversized, or self-contradictory waiter evidence."""
    if not isinstance(value, dict) or not _REQUIRED_FIELDS <= value.keys():
        return False
    if (
        value["schema"] != SCHEMA
        or type(value["version"]) is not int
        or value["version"] != VERSION
        or value["task_id"] != task_id
        or type(value["generation"]) is not int
        or value["generation"] != generation
        or not _valid_text(value["reason"])
    ):
        return False
    for flag in (
        "authority_configured",
        "task_exists",
        "waiter_exists",
        "unsettled_wakes",
        "replay_unsettled",
        "released",
    ):
        if type(value[flag]) is not bool:
            return False
    for opt_text in ("task_state", "waiter_state", "resume_worktree", "host"):
        raw = value[opt_text]
        if raw is not None and not _valid_text(raw):
            return False
    if "authority" in value and value["authority"] not in {"local", "central", "legacy", "pinned_url"}:
        return False
    if len(json.dumps(value, ensure_ascii=True).encode("utf-8")) > 8192:
        return False
    if value["released"] and (
        not value["authority_configured"]
        or not value["task_exists"]
        or not value["waiter_exists"]
        or value["waiter_state"] not in _SETTLED_WAITER_STATES
        or value["unsettled_wakes"]
        or value["replay_unsettled"]
    ):
        return False
    if not value["authority_configured"] and (value["task_exists"] or value["waiter_exists"]):
        return False
    if not value["task_exists"] and value["waiter_exists"]:
        return False
    return True
