"""Record types, status constants, and exceptions for ``agent-dispatch`` core_v2."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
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


class BridgeAdapterError(RuntimeError):
    """Raised when ``agent-bridge`` HTTP discovery, auth, or an RPC fails."""


class BridgeSessionNotFoundError(BridgeAdapterError):
    """Raised when ``agent-bridge`` confirms a target session ID no longer exists (404)."""


class BridgeSessionBusyError(BridgeAdapterError):
    """Raised when ``agent-bridge`` refuses a conditional stop/park because the session is not quiescent (409)."""


class BridgeSessionResumeRequiredError(BridgeAdapterError):
    """Raised when ``agent-bridge`` rejects a send because the session is ``stopped`` or ``stopping``."""

    def __init__(self, message: str, *, state: str) -> None:
        super().__init__(message)
        self.state = state


class BridgeSessionResumePendingError(BridgeAdapterError):
    """Raised when a Resume was queued behind an active stop and delivery should resume next cycle."""

    def __init__(self, message: str, *, session_id: str) -> None:
        super().__init__(message)
        self.session_id = session_id


class BridgeDeliveryTerminalError(BridgeAdapterError):
    """Raised when a Bridge managed-message receipt reports a terminal-undelivered state."""


class BridgePreAdmissionError(BridgeAdapterError):
    """Raised when Bridge definitively rejected or never received a creation request before spawning."""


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
    pending_launch_prompt: str | None = None
    pending_launch_copilot_args: tuple[str, ...] | None = None
    pending_launch_worktree_dir: str | None = None
    failure_count: int = 0
    execution_project: str | None = None
    execution_key: str | None = None
    title: str = ""
    labels: tuple[str, ...] = ()
    source: str | None = None
    exclusive_key: str | None = None
    evaluator_ref: str | None = None
    suspended_at: float | None = None
    round_started_at: float | None = None
    suspend_reason: str | None = None
    claimed_at: float | None = None
    pending_delivery_key: str | None = None
    pending_delivery_prompt: str | None = None
    pending_delivery_inbox_ids: tuple[int, ...] = ()
    parked_at: float | None = None
    recovery_prompt: str | None = None
    resume_started_at: float | None = None
    pickup_confirmed_at: float | None = None
    target_machine: str | None = None
    pending_closeout_delivery_key: str | None = None
    pending_closeout_delivery_prompt: str | None = None
    pending_closeout_delivery_inbox_ids: tuple[int, ...] = ()
    hold_reason: str | None = None
    monitor_kind: str | None = None


@dataclass(frozen=True)
class RefreshRequestV2:
    """Durable cooperative/forced runtime & guidance refresh request for one V2 task."""

    task_id: str
    request_id: str
    attachment_id: int
    bridge_session_id: str
    worktree_id: str | None
    attempt: int
    pass_num: int
    phase: str  # nudge_pending | nudge_sent | awaiting_park | syncing_worktree | resuming | completed | expired | held | cancelled
    reason: str
    requested_at: float
    grace_seconds: float
    grace_deadline_at: float | None
    nudge_inbox_id: int | None
    nudge_delivered_at: float | None
    acked_at: float | None
    parked_at: float | None
    sync_result_json: str | None
    resume_inbox_id: int | None
    hold_detail: str | None
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "request_id": self.request_id,
            "attachment_id": self.attachment_id,
            "bridge_session_id": self.bridge_session_id,
            "worktree_id": self.worktree_id,
            "attempt": self.attempt,
            "pass_num": self.pass_num,
            "phase": self.phase,
            "reason": self.reason,
            "requested_at": self.requested_at,
            "grace_seconds": self.grace_seconds,
            "grace_deadline_at": self.grace_deadline_at,
            "nudge_inbox_id": self.nudge_inbox_id,
            "nudge_delivered_at": self.nudge_delivered_at,
            "acked_at": self.acked_at,
            "parked_at": self.parked_at,
            "sync_result": parse_optional_json_dict(self.sync_result_json),
            "resume_inbox_id": self.resume_inbox_id,
            "hold_detail": self.hold_detail,
            "updated_at": self.updated_at,
        }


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


@dataclass(frozen=True)
class WakeOrUpdateOutcome:
    """Result of ``TaskStoreV2.update_or_wake_task()``."""

    task: TaskRecordV2
    action: str  # "updated_queued" | "woke_suspended" | "steered_active" | "unchanged"
    inbox_entry: InboxEntryV2 | None = None
    bridge_session_id: str | None = None


@dataclass(frozen=True)
class CloseoutOutcome:
    """Result of ``TaskStoreV2.wake_or_abandon_obsolete()``."""

    task: TaskRecordV2
    action: str  # "abandoned_untouched" | "woke_for_closeout" | "steered_for_closeout" | "already_concluded"
    inbox_entry: InboxEntryV2 | None = None
    bridge_session_id: str | None = None


def payload_hash(data: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 digest of a JSON-serializable payload."""
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_labels(labels: Sequence[str] | None) -> tuple[str, ...]:
    """Return deduplicated, stripped non-empty label strings preserving order."""
    if not labels:
        return ()
    seen: set[str] = set()
    result: list[str] = []
    for item in labels:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    return tuple(result)


def parse_json_str_tuple(raw: Any) -> tuple[str, ...]:
    """Parse a JSON list column or sequence of strings into a normalized tuple."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            parsed = json.loads(text)
        except ValueError:
            return ()
        if not isinstance(parsed, list):
            return ()
        return normalize_labels([str(item) for item in parsed if isinstance(item, str)])
    if isinstance(raw, (list, tuple)):
        return normalize_labels([item for item in raw if isinstance(item, str)])
    return ()


def parse_json_int_tuple(raw: Any) -> tuple[int, ...]:
    """Parse a JSON list column or sequence of ints into a tuple of ints."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            parsed = json.loads(text)
        except ValueError:
            return ()
        if not isinstance(parsed, list):
            return ()
        return tuple(int(item) for item in parsed if isinstance(item, int) and not isinstance(item, bool))
    if isinstance(raw, (list, tuple)):
        return tuple(int(item) for item in raw if isinstance(item, int) and not isinstance(item, bool))
    return ()


def build_label_filter_sql(
    labels: Sequence[str] | None,
    *,
    reject_labels: Sequence[str] | None = None,
    allow_owner: str | None = None,
    owner_requires_attachment: bool = False,
    table_alias: str = "tasks",
    require_task_row: bool = False,
    match_any: bool = False,
) -> tuple[str, list[Any]]:
    """Build parameterized SQL clauses matching tasks containing all (or any) labels and none of ``reject_labels``.

    When ``allow_owner`` is supplied alongside ``reject_labels``, tasks currently owned by
    ``allow_owner`` (or owner-cleared tasks whose latest ``claimed``/``started`` event belongs to
    ``allow_owner``) remain visible so retained attachments, uncertain pre-STARTED launches,
    suspended sessions, and deferred cleanups stay managed across restarts without admitting fresh
    rejected work. Setting ``owner_requires_attachment=True`` further restricts that exception to
    tasks that still hold an active attachment (for capacity-gated wake-after-park claims).
    """
    norm = normalize_labels(labels)
    norm_reject = normalize_labels(reject_labels)
    if not norm and not norm_reject:
        return "", []
    clauses: list[str] = []
    params: list[Any] = []
    if norm:
        label_clauses = [
            f"EXISTS (SELECT 1 FROM json_each("
            f"CASE WHEN json_valid({table_alias}.labels) THEN {table_alias}.labels ELSE '[]' END"
            f") WHERE json_each.value = ?)"
            for _ in norm
        ]
        joiner = " OR " if match_any else " AND "
        combined = (
            f"({joiner.join(label_clauses)})"
            if match_any and len(label_clauses) > 1
            else joiner.join(label_clauses)
        )
        clauses.append(combined)
        params.extend(norm)
    if norm_reject:
        placeholders = ", ".join("?" for _ in norm_reject)
        reject_check = (
            f"({table_alias}.labels IS NULL OR TRIM({table_alias}.labels) = '' "
            f"OR (json_valid({table_alias}.labels) AND NOT EXISTS ("
            f"SELECT 1 FROM json_each({table_alias}.labels) WHERE json_each.value IN ({placeholders}))))"
        )
        if allow_owner:
            owner_clause = (
                f"({table_alias}.owner = ? "
                f"OR (({table_alias}.owner IS NULL OR {table_alias}.owner = '') "
                f"AND (SELECT te.worker FROM task_events te "
                f"WHERE te.task_id = {table_alias}.id "
                f"AND te.to_status IN ('claimed', 'started') "
                f"AND te.worker IS NOT NULL "
                f"ORDER BY te.id DESC LIMIT 1) = ?))"
            )
            if owner_requires_attachment:
                owner_clause = (
                    f"({owner_clause} "
                    f"AND EXISTS (SELECT 1 FROM task_attachments a "
                    f"WHERE a.task_id = {table_alias}.id AND a.detached_at IS NULL))"
                )
            clauses.append(f"({owner_clause} OR {reject_check})")
            params.extend((allow_owner, allow_owner))
        else:
            clauses.append(reject_check)
        params.extend(norm_reject)
    prefix = f" AND {table_alias}.id IS NOT NULL AND " if (require_task_row and norm) else " AND "
    return prefix + " AND ".join(clauses), params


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
