"""Record types, status constants, and exceptions for ``agent-dispatch`` core_v2."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any


class TaskStoreError(RuntimeError):
    """Raised on an illegal task state transition or store invariant violation."""


class LeaseOwnershipError(TaskStoreError):
    """Raised when a worker mutates a task it does not currently own."""


class DedupConflictError(TaskStoreError):
    """Raised when multiple active tasks occupy the same ``(repo, dedup_key)``."""


class IdempotencyConflictError(ValueError):
    """Raised when a ``request_id`` is reused with a different request payload."""


class TaskStatusV2(str, Enum):
    """Task lifecycle states (string values match legacy ``agent_dispatch.Status``)."""

    PROPOSED = "proposed"
    QUEUED = "queued"
    CLAIMED = "claimed"
    STARTED = "started"
    SUSPENDED = "suspended"
    SUBMITTED = "submitted"
    COMPLETED = "completed"
    ABANDONED = "abandoned"
    DEAD_LETTER = "dead_letter"


ACTIVE_DEDUP_STATUSES: frozenset[TaskStatusV2] = frozenset({
    TaskStatusV2.PROPOSED,
    TaskStatusV2.QUEUED,
    TaskStatusV2.CLAIMED,
    TaskStatusV2.STARTED,
    TaskStatusV2.SUSPENDED,
})
HELD_STATUSES: frozenset[TaskStatusV2] = frozenset({
    TaskStatusV2.CLAIMED,
    TaskStatusV2.STARTED,
})
TERMINAL_STATUSES: frozenset[TaskStatusV2] = frozenset({
    TaskStatusV2.COMPLETED,
    TaskStatusV2.ABANDONED,
    TaskStatusV2.DEAD_LETTER,
})
CONCLUDED_STATUSES: frozenset[TaskStatusV2] = frozenset({
    TaskStatusV2.SUBMITTED,
    TaskStatusV2.COMPLETED,
    TaskStatusV2.ABANDONED,
    TaskStatusV2.DEAD_LETTER,
})


@dataclass(frozen=True)
class TaskRecordV2:
    """Durable row for one dispatched task."""

    id: str
    repo: str
    dedup_key: str | None
    status: TaskStatusV2
    prompt: str
    payload: dict[str, Any]
    result: dict[str, Any] | None
    target: str | None
    owner: str | None
    lease_until: float | None
    require_verification: bool
    attempt: int
    created_at: float
    updated_at: float
    not_before: float | None = None
    pending_dedup_key: str | None = None
    pending_worktree_id: str | None = None
    pending_launch_attempted: bool = False
    execution_key: str | None = None


@dataclass(frozen=True)
class TaskEventV2:
    """Append-only lifecycle audit entry."""

    id: int
    task_id: str
    ts: float
    from_status: str | None
    to_status: str
    worker: str | None
    note: str | None


@dataclass(frozen=True)
class InboxEntryV2:
    """Card/steer inbox message attached to a task."""

    id: int
    task_id: str
    kind: str
    sender: str | None
    body: str
    created_at: float
    consumed_at: float | None
    consumed_by: str | None


@dataclass(frozen=True)
class AttachmentV2:
    """Bridge session / worktree attachment record for a task."""

    id: int
    task_id: str
    bridge_session_id: str
    worktree_id: str | None
    attached_at: float
    detached_at: float | None
    detach_reason: str | None


@dataclass(frozen=True)
class CreateTaskOutcome:
    """Result of ``TaskStoreV2.create_task()``."""

    task: TaskRecordV2
    created: bool
    deduplicated_by: str | None  # None | "active_work" | "request_idempotency"


def payload_hash(data: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 digest of a JSON-serializable payload."""
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {"raw": parsed}


def parse_optional_json_dict(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    return parse_json_dict(raw)
