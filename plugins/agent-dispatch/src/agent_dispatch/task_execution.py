"""Durable task intent, independent of routing, ownership and lifecycle."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

from .queue_records import Status, TaskError

if TYPE_CHECKING:
    from .queue_common import Task

ExecutionMode = Literal["legacy", "coordination", "delegated"]
EXECUTION_MODES = ("legacy", "coordination", "delegated")


def execution_mode(value: object) -> ExecutionMode:
    if value not in EXECUTION_MODES:
        raise TaskError("execution_mode must be legacy, coordination or delegated")
    return cast(ExecutionMode, value)


def permits_allocation(task: Mapping[str, object]) -> bool:
    return task.get("execution_mode", "legacy") in ("legacy", "delegated")


def require_spawn_intent(conn: sqlite3.Connection, task: Task) -> None:
    from .core_v2.bridge_sync import (
        conflicting_core_v2_exclusive_holder,
        has_retained_core_v2_resources,
    )
    from .queue_standing_schema import require_finite_execution_admission

    require_finite_execution_admission(conn, task)
    if task.execution_mode == "coordination":
        raise TaskError("coordination task cannot allocate a worker")
    if has_retained_core_v2_resources(conn, task.id):
        raise TaskError(
            f"task {task.id!r} retains active core_v2 session or cleanup resources; "
            "cannot allocate a conflicting legacy spawn reservation"
        )
    holder = conflicting_core_v2_exclusive_holder(conn, task.id, task.exclusive_key)
    if holder is not None:
        raise TaskError(
            f"exclusive_key {task.exclusive_key!r} is currently held by core_v2 task {holder!r}"
        )


def require_matching_execution_intent(task: Task | None, mode: str) -> None:
    if task is not None and mode != "legacy" and task.execution_mode != mode:
        raise TaskError("dedup_key belongs to a task with different execution intent")


def creation_contract_fields(
    *, category: str, execution_mode: str, standing_parent_id: str | None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if category != "work":
        fields["category"] = category
    if execution_mode != "legacy":
        fields["execution_mode"] = execution_mode
    if standing_parent_id is not None:
        fields["standing_parent_id"] = standing_parent_id
    return fields


def validate_create_scalars(
    *,
    status: str,
    standing_parent_id: str | None,
    category: str,
    execution_mode_val: str,
    require_verification: bool,
    exclusive_key: str | None,
    supersede_exclusive_key: bool,
) -> str | None:
    if status not in (Status.QUEUED, Status.PROPOSED):
        raise TaskError(f"new task must be 'queued' or 'proposed', not {status!r}")
    if standing_parent_id is not None and (
        not isinstance(standing_parent_id, str)
        or not standing_parent_id
        or standing_parent_id != standing_parent_id.strip()
        or len(standing_parent_id) > 1024
    ):
        raise TaskError("standing_parent_id must be a bounded task id")
    from .task_categories import category_value

    category_value(category)
    execution_mode(execution_mode_val)
    if not isinstance(require_verification, bool):
        raise TaskError("require_verification must be true/false")
    if exclusive_key is not None:
        exclusive_key = exclusive_key.strip() or None
    if supersede_exclusive_key and exclusive_key is None:
        raise TaskError("supersede_exclusive_key requires a non-empty exclusive_key")
    return exclusive_key


class KeyedCreateConflictError(TaskError):
    """A ``--key`` create collided with an existing task having different parameters."""

    def __init__(self, repo: str, idem_key: str, task_id: str) -> None:
        self.repo = repo
        self.idem_key = idem_key
        self.task_id = task_id
        super().__init__(
            f"idempotency key {idem_key!r} in repo {repo!r} was already used "
            f"with different parameters (task {task_id!r})"
        )

    def detail(self) -> dict[str, object]:
        return {
            "code": "idempotency_key_conflict",
            "message": str(self),
            "repo": self.repo,
            "idem_key": self.idem_key,
            "task_id": self.task_id,
        }


def _normalized_spawn_config(extra: Mapping[str, object] | None) -> dict[str, object] | None:
    if not isinstance(extra, Mapping) or not bool(extra.get("spawn", False)):
        return None
    raw = extra.get("spawn_config")
    if not isinstance(raw, Mapping):
        return {"agent": "task-worker", "backend": "bridge", "charter": None}
    return {
        "agent": str(raw.get("agent") or "task-worker"),
        "backend": str(raw.get("backend") or "bridge"),
        "charter": raw.get("charter") or None,
    }


def build_keyed_fingerprint(
    *,
    repo: str,
    title: str,
    prompt: str,
    category: str,
    execution_mode: str,
    status: str,
    requires: Sequence[str],
    excludes: Sequence[str],
    affinity: Mapping[str, str] | None,
    labels: Sequence[str] | None,
    payload_ref: str | None,
    payload_inline: str | None,
    target_machine: str | None,
    target_worktree: str | None,
    target_repo: str | None,
    source: str | None,
    origin_ref: str | None,
    evaluator_ref: str | None,
    exclusive_key: str | None,
    supersede_exclusive_key: bool,
    goal: str | None,
    done_criteria: str | None,
    require_verification: bool,
    standing_parent_id: str | None,
    not_before: float,
    claim_as: str | None,
    creation_intent: Mapping[str, object] | None,
) -> str:
    payload_digest = (
        hashlib.sha256(payload_inline.encode("utf-8")).hexdigest()
        if payload_inline is not None
        else None
    )
    basis: dict[str, object] = {
        "repo": repo,
        "title": title,
        "prompt": prompt,
        "category": category,
        "execution_mode": execution_mode,
        "proposed": status == Status.PROPOSED,
        "requires": list(requires),
        "excludes": list(excludes),
        "affinity": dict(affinity or {}),
        "labels": list(labels or ()),
        "payload_ref": payload_ref,
        "payload_sha256": payload_digest,
        "target_machine": target_machine,
        "target_worktree": target_worktree,
        "target_repo": target_repo,
        "source": source,
        "origin_ref": origin_ref,
        "evaluator_ref": evaluator_ref,
        "exclusive_key": exclusive_key,
        "supersede_exclusive_key": bool(supersede_exclusive_key),
        "goal": goal,
        "done_criteria": done_criteria,
        "require_verification": bool(require_verification),
        "standing_parent_id": standing_parent_id,
        "not_before": round(float(not_before or 0.0), 6),
        "claim": bool(claim_as and status == Status.QUEUED),
        "claim_as": claim_as if (claim_as and status == Status.QUEUED) else None,
        "spawn": bool(creation_intent.get("spawn", False))
        if isinstance(creation_intent, Mapping)
        else False,
    }
    spawn_cfg = _normalized_spawn_config(creation_intent)
    if spawn_cfg is not None:
        basis["spawn_config"] = spawn_cfg
    encoded = json.dumps(basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def encode_creation_intent(
    *,
    status: str,
    claim_as: str | None,
    supersede_exclusive_key: bool,
    extra: Mapping[str, object] | None = None,
    coord_fingerprint: str | None = None,
) -> str:
    """Serialize normalized creation-mode options for cross-machine reconciliation."""
    stored: dict[str, object] = {
        "proposed": status == Status.PROPOSED,
        "claim": bool(claim_as and status == Status.QUEUED),
        "claim_as": claim_as if (claim_as and status == Status.QUEUED) else None,
        "supersede_exclusive_key": bool(supersede_exclusive_key),
        "spawn": bool(extra.get("spawn", False)) if isinstance(extra, Mapping) else False,
    }
    spawn_cfg = _normalized_spawn_config(extra)
    if spawn_cfg is not None:
        stored["spawn_config"] = spawn_cfg
    if coord_fingerprint:
        stored["coordinator_fingerprint"] = coord_fingerprint
    if isinstance(extra, Mapping):
        req_fp = extra.get("request_fingerprint")
        if isinstance(req_fp, str) and req_fp:
            stored["request_fingerprint"] = req_fp
    return json.dumps(stored, sort_keys=True)


def resolve_keyed_create_in_txn(
    conn: sqlite3.Connection,
    *,
    repo: str,
    dedup_key: str | None,
    creation_intent: Mapping[str, object] | None,
    coord_fp: str,
) -> tuple[Task | None, bool]:
    """Enforce all-state keyed identity and parameter matching inside ``BEGIN IMMEDIATE``."""
    from .queue_common import _TASK_SELECT, Task

    if not isinstance(creation_intent, Mapping) or not bool(creation_intent.get("keyed", False)):
        return None, False
    if not dedup_key:
        raise TaskError("keyed create requires a non-empty dedup_key")
    client_fp = str(creation_intent.get("request_fingerprint") or "")
    rec = conn.execute(
        "SELECT coord_fingerprint, client_fingerprint, task_id "
        "FROM keyed_create_requests WHERE repo = ? AND idem_key = ?",
        (repo, dedup_key),
    ).fetchone()
    if rec is not None:
        stored_coord = str(rec["coord_fingerprint"] or "")
        stored_client = str(rec["client_fingerprint"] or "")
        tid = str(rec["task_id"])
        t_row = conn.execute(
            f"SELECT {_TASK_SELECT} FROM tasks WHERE id = ?",  # noqa: S608
            (tid,),
        ).fetchone()
        if t_row is None:
            raise KeyedCreateConflictError(repo, dedup_key, tid)
        bound_task = Task._from_row(t_row)
        bound_ci = bound_task.creation_intent if isinstance(bound_task.creation_intent, Mapping) else {}
        task_client = str(bound_ci.get("request_fingerprint") or "")
        if stored_client and task_client and stored_client != task_client:
            raise KeyedCreateConflictError(repo, dedup_key, tid)
        eff_stored_client = stored_client or task_client
        client_mismatch = bool(eff_stored_client and client_fp and eff_stored_client != client_fp)
        if stored_coord != coord_fp or client_mismatch:
            raise KeyedCreateConflictError(repo, dedup_key, tid)
        return bound_task, True

    any_row = conn.execute(
        f"SELECT {_TASK_SELECT} FROM tasks "  # noqa: S608
        "WHERE repo = ? AND dedup_key = ? ORDER BY created_at DESC LIMIT 1",
        (repo, dedup_key),
    ).fetchone()
    if any_row is not None:
        existing = Task._from_row(any_row)
        ex_ci = existing.creation_intent
        ex_coord = ex_ci.get("coordinator_fingerprint") if isinstance(ex_ci, Mapping) else None
        ex_client = ex_ci.get("request_fingerprint") if isinstance(ex_ci, Mapping) else None
        if ex_coord != coord_fp or (
            isinstance(ex_client, str) and ex_client and client_fp and ex_client != client_fp
        ):
            raise KeyedCreateConflictError(repo, dedup_key, existing.id)
        return existing, True
    return None, False


def record_keyed_create_in_txn(
    conn: sqlite3.Connection,
    *,
    repo: str,
    dedup_key: str | None,
    creation_intent: Mapping[str, object] | None,
    coord_fp: str,
    task_id: str,
    ts: float,
) -> None:
    if not isinstance(creation_intent, Mapping) or not bool(creation_intent.get("keyed", False)):
        return
    if not dedup_key:
        return
    client_fp = str(creation_intent.get("request_fingerprint") or "")
    conn.execute(
        "INSERT OR IGNORE INTO keyed_create_requests "
        "(repo, idem_key, coord_fingerprint, client_fingerprint, task_id, accepted_at) "
        "VALUES (?,?,?,?,?,?)",
        (repo, dedup_key, coord_fp, client_fp, task_id, ts),
    )
    if client_fp:
        conn.execute(
            "UPDATE keyed_create_requests SET client_fingerprint = ? "
            "WHERE repo = ? AND idem_key = ? AND task_id = ? AND client_fingerprint = ''",
            (client_fp, repo, dedup_key, task_id),
        )
        row = conn.execute("SELECT creation_intent FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is not None and row[0]:
            with contextlib.suppress(ValueError, TypeError):
                ci_obj = json.loads(str(row[0]))
                if isinstance(ci_obj, dict) and not ci_obj.get("request_fingerprint"):
                    ci_obj["request_fingerprint"] = client_fp
                    conn.execute(
                        "UPDATE tasks SET creation_intent = ? WHERE id = ?",
                        (json.dumps(ci_obj, sort_keys=True), task_id),
                    )


def migrate_execution_intent(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS keyed_create_requests ("
        "repo TEXT NOT NULL, idem_key TEXT NOT NULL,"
        " coord_fingerprint TEXT NOT NULL, client_fingerprint TEXT NOT NULL DEFAULT '',"
        " task_id TEXT NOT NULL, accepted_at REAL NOT NULL,"
        " PRIMARY KEY (repo, idem_key))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_all_dedup "
        "ON tasks(repo, dedup_key, created_at DESC)"
    )
    # These row-scoped fences survive rollback to a provider that omits the
    # new field. Manual ownership/lifecycle writes remain available there.
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS task_execution_intent_retained"
        " BEFORE UPDATE OF execution_mode ON tasks"
        " WHEN NEW.execution_mode IS NOT OLD.execution_mode"
        " BEGIN SELECT RAISE(ABORT, 'task execution intent is immutable'); END"
    )
    for operation in ("INSERT", "UPDATE OF task_id"):
        suffix = "insert" if operation == "INSERT" else "retarget"
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS coordination_reservation_{suffix}"
            f" BEFORE {operation} ON spawn_reservations"
            " WHEN EXISTS (SELECT 1 FROM tasks WHERE id=NEW.task_id"
            " AND execution_mode='coordination')"
            " BEGIN SELECT RAISE(ABORT, 'coordination task cannot allocate a worker'); END"
        )
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS coordination_handoff_{suffix}"
            f" BEFORE {operation} ON handoff_fallback_attempts"
            " WHEN EXISTS (SELECT 1 FROM tasks WHERE id=NEW.task_id"
            " AND execution_mode='coordination')"
            " BEGIN SELECT RAISE(ABORT, 'coordination task cannot allocate a worker'); END"
        )
