"""Public protocols, dataclasses, and key helpers for ``SupervisorV2``."""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .models import InboxEntryV2, TaskRecordV2


@dataclass(frozen=True)
class BridgeSessionRef:
    """Handle returned by ``agent-bridge`` after keyed session creation/ensure/resume."""

    session_id: str
    worktree_id: str | None = None
    resume_queued: bool = False
    state: str | None = None


@dataclass(frozen=True)
class BridgeSessionStatus:
    """Observed status of a bridge session returned by ``agent-bridge``."""

    session_id: str
    state: str  # idle | running | disconnected | stopped | ended | failed
    pending_queue_count: int | None = None
    quiescent: bool | None = None
    reattach_pending: bool = False
    active_background_tasks: tuple[str, ...] = ()
    active_background_shells: tuple[str, ...] = ()
    active_schedules: tuple[str, ...] = ()
    active_subscriptions: tuple[str, ...] = ()
    busy_reasons: tuple[str, ...] = ()

    @property
    def is_quiescent_for_suspend(self) -> bool:
        """True only when the session is turn-idle and holds no active async obligations."""
        if self.state.lower() != "idle":
            return False
        if self.reattach_pending or self.quiescent is False:
            return False
        if self.pending_queue_count is not None and self.pending_queue_count > 0:
            return False
        return not (
            self.active_background_tasks
            or self.active_background_shells
            or self.active_schedules
            or self.active_subscriptions
            or self.busy_reasons
        )


@runtime_checkable
class KeyedBridgeClient(Protocol):
    """Narrow keyed idempotent boundary onto ``agent-bridge``."""

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef: ...

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None: ...

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None: ...

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool: ...


@runtime_checkable
class WorkspaceAuthority(Protocol):
    """Narrow boundary delegating workspace allocation and removal safety to ``agent-worktrees``."""

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str: ...

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool: ...

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool: ...


@dataclass
class CycleReport:
    """Summary of one ``SupervisorV2.run_cycle()`` pass."""

    expired_leases: list[str] = field(default_factory=list)
    requeued_lost_sessions: list[str] = field(default_factory=list)
    cleaned_attachments: list[str] = field(default_factory=list)
    dispatched: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    parked_sessions: list[str] = field(default_factory=list)
    resumed_tasks: list[str] = field(default_factory=list)
    delivered_steers: list[str] = field(default_factory=list)
    auto_suspended: list[str] = field(default_factory=list)
    timed_out_rounds: list[str] = field(default_factory=list)
    superseded_dead_letters: list[str] = field(default_factory=list)
    recovered_dead_letters: list[str] = field(default_factory=list)
    rearmed_closeouts: list[str] = field(default_factory=list)
    refreshed_tasks: list[str] = field(default_factory=list)
    paused: bool = False


def session_dedup_key_for(task: TaskRecordV2) -> str:
    """Deterministic bridge session dedup key for one task attempt."""
    return f"dispatch:{task.id}:attempt:{task.attempt}"


def stop_dedup_key_for(task_id: str, bridge_session_id: str) -> str:
    """Deterministic bridge stop dedup key for concluding an attached session."""
    return f"dispatch-stop:{task_id}:{bridge_session_id}"


def park_dedup_key_for(task_id: str, bridge_session_id: str, attempt: int) -> str:
    """Deterministic bridge park dedup key for suspending an attached session."""
    return f"dispatch-park:{task_id}:{bridge_session_id}:attempt:{attempt}"


def format_inbox_prompt(entries: Sequence[InboxEntryV2], fallback_prompt: str) -> str:
    parts = [entry.body.strip() for entry in entries if entry.body and entry.body.strip()]
    if parts:
        return "\n\n".join(parts)
    return fallback_prompt


def bridge_supports_idempotent_delivery(bridge: Any) -> bool:
    """Return whether ``bridge.submit_prompt`` accepts ``idempotency_key`` (explicitly or via ``**kwargs``)."""
    submit_fn = getattr(bridge, "submit_prompt", None)
    if not callable(submit_fn):
        return False
    params = inspect.signature(submit_fn).parameters
    if "idempotency_key" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
