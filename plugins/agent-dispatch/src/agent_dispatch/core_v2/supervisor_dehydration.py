"""Bounded >1h dehydration helpers for long-suspended ``SupervisorV2`` workspaces."""

from __future__ import annotations

import inspect
import logging
import sys
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from .models import TaskRecordV2
    from .supervisor import SupervisorV2

log = logging.getLogger("agent-dispatch.core-v2.supervisor")
DEFAULT_DEHYDRATION_CYCLE_BUDGET_SECONDS = 120.0 if sys.platform == "win32" else 15.0

_AttT = TypeVar("_AttT")


class _SupervisorDehydrationMixin:
    """Bounded, cursor-fair automatic dehydration of clean parked suspended workspaces."""

    _suspended_dehydrate_after_seconds: float | None
    _dehydrated_attachments: set[int]
    _dehydrate_failures: dict[int, int]
    _dehydrate_next_retry: dict[int, float]
    _max_dehydrations_per_cycle: int
    _dehydration_cycle_budget_s: float
    _dehydrate_cursor: int
    _dehydrate_cycle_attempts: int
    _dehydrate_cycle_deadline: float

    def _init_dehydration_state(
        self,
        *,
        suspended_dehydrate_after_seconds: float | None,
        max_dehydrations_per_cycle: int,
        dehydration_cycle_budget_seconds: float | None,
    ) -> None:
        sup = cast("SupervisorV2", self)
        sup._suspended_dehydrate_after_seconds = (
            max(0.0, float(suspended_dehydrate_after_seconds))
            if suspended_dehydrate_after_seconds is not None
            else None
        )
        sup._dehydrated_attachments = set()
        sup._dehydrate_failures = {}
        sup._dehydrate_next_retry = {}
        sup._max_dehydrations_per_cycle = max(1, int(max_dehydrations_per_cycle))
        budget = (
            DEFAULT_DEHYDRATION_CYCLE_BUDGET_SECONDS
            if dehydration_cycle_budget_seconds is None
            else float(dehydration_cycle_budget_seconds)
        )
        sup._dehydration_cycle_budget_s = max(1.0, budget)
        sup._dehydrate_cursor = 0
        sup._dehydrate_cycle_attempts = 0
        sup._dehydrate_cycle_deadline = 0.0

    def _begin_dehydration_cycle(self) -> None:
        sup = cast("SupervisorV2", self)
        sup._dehydrate_cycle_attempts = 0
        sup._dehydrate_cycle_deadline = sup._mono_clock() + sup._dehydration_cycle_budget_s

    def _order_attachments_for_dehydration(self, attachments: list[_AttT]) -> list[_AttT]:
        sup = cast("SupervisorV2", self)
        cursor = sup._dehydrate_cursor
        after = [att for att in attachments if getattr(att, "id", 0) > cursor]
        before = [att for att in attachments if getattr(att, "id", 0) <= cursor]
        return after + before

    def _clear_dehydration_state(self, att_id: int) -> None:
        sup = cast("SupervisorV2", self)
        sup._dehydrated_attachments.discard(att_id)
        sup._dehydrate_failures.pop(att_id, None)
        sup._dehydrate_next_retry.pop(att_id, None)

    def _dehydrate_workspace_scoped(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        sup = cast("SupervisorV2", self)
        if sup._workspaces is None:
            return False
        fn = getattr(sup._workspaces, "dehydrate_workspace", None)
        if not callable(fn):
            return False
        params = inspect.signature(fn).parameters
        kw: dict[str, Any] = {"task_id": task_id}
        if "repo" in params:
            kw["repo"] = repo
        if "timeout_budget_s" in params and timeout_budget_s is not None:
            kw["timeout_budget_s"] = timeout_budget_s
        return bool(fn(worktree_id, **kw))

    def _rehydrate_workspace_scoped(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        sup = cast("SupervisorV2", self)
        if sup._workspaces is None:
            return True
        fn = getattr(sup._workspaces, "rehydrate_workspace", None)
        if not callable(fn):
            return True
        params = inspect.signature(fn).parameters
        kw: dict[str, Any] = {"task_id": task_id}
        if "repo" in params:
            kw["repo"] = repo
        if "timeout_budget_s" in params and timeout_budget_s is not None:
            kw["timeout_budget_s"] = timeout_budget_s
        return bool(fn(worktree_id, **kw))

    def _ensure_workspace_hydrated_for_resume(
        self,
        claimed: TaskRecordV2,
        att_id: int,
        bridge_state: str,
        *,
        delivery_attempted: bool,
        ts: float,
    ) -> tuple[bool, bool] | None:
        """Restore a dehydrated paired workspace before resuming a parked/stopped Bridge session.

        Returns ``None`` when the workspace is ready for resume, or ``(False, holds_slot)``
        after yielding the attempt when rehydration fails so Bridge never launches in a
        missing checkout directory.
        """
        sup = cast("SupervisorV2", self)
        if sup._workspaces is None or not callable(
            getattr(sup._workspaces, "rehydrate_workspace", None)
        ):
            return None
        needs_check = (
            att_id in sup._dehydrated_attachments
            or claimed.parked_at is not None
            or bridge_state.lower() in {"stopped", "stopping", "disconnected"}
        )
        if not needs_check:
            return None
        active_att = sup._store.active_attachment(claimed.id)
        worktree_id = (
            active_att.worktree_id
            if active_att is not None and active_att.id == att_id
            else None
        )
        if not worktree_id:
            return None
        try:
            ok = self._rehydrate_workspace_scoped(
                worktree_id,
                task_id=claimed.id,
                repo=claimed.execution_project or claimed.repo,
            )
        except Exception as exc:
            ok = False
            log.warning(
                "Workspace rehydration raised before resuming %s (%s): %s",
                claimed.id,
                worktree_id,
                exc,
            )
        if ok:
            sup._dehydrated_attachments.discard(att_id)
            return None
        log.warning(
            "Deferring resume for %s (%s): workspace rehydration did not complete",
            claimed.id,
            worktree_id,
        )
        yielded = sup._store.yield_claimed_attempt(
            claimed.id,
            sup._supervisor_id,
            expected_attempt=claimed.attempt,
            note="workspace_rehydrate_failed",
            retry_after=5.0,
            preserve_pending=True,
            launch_attempted=delivery_attempted,
            count_failure=False,
            now=ts,
        )
        return False, bool(yielded)

    def _maybe_dehydrate_parked_workspace(
        self,
        task: TaskRecordV2,
        att_id: int,
        worktree_id: str | None,
        *,
        ts: float,
    ) -> None:
        """Aggressively dehydrate a clean parked workspace once suspended past the grace window."""
        sup = cast("SupervisorV2", self)
        threshold = sup._suspended_dehydrate_after_seconds
        if threshold is None or not worktree_id or att_id in sup._dehydrated_attachments:
            return
        if sup._workspaces is None or not callable(getattr(sup._workspaces, "dehydrate_workspace", None)):
            return
        anchor = (
            task.parked_at
            if task.parked_at is not None
            else (task.suspended_at if task.suspended_at is not None else None)
        )
        if anchor is None or (ts - anchor) < threshold:
            return
        if ts < sup._dehydrate_next_retry.get(att_id, 0.0):
            return
        if sup._dehydrate_cycle_attempts >= sup._max_dehydrations_per_cycle:
            return
        remaining = sup._dehydrate_cycle_deadline - sup._mono_clock()
        if remaining <= 0.0:
            return
        sup._dehydrate_cycle_attempts += 1
        sup._dehydrate_cursor = att_id
        try:
            ok = self._dehydrate_workspace_scoped(
                worktree_id,
                task_id=task.id,
                repo=task.execution_project or task.repo,
                timeout_budget_s=remaining,
            )
        except Exception as exc:
            ok = False
            log.debug(
                "Suspended workspace dehydration deferred for %s (%s): %s",
                task.id,
                worktree_id,
                exc,
            )
        if ok:
            sup._dehydrated_attachments.add(att_id)
            sup._dehydrate_failures.pop(att_id, None)
            sup._dehydrate_next_retry.pop(att_id, None)
            log.info(
                "Dehydrated long-suspended workspace %s for task %s (suspended %.0fs)",
                worktree_id,
                task.id,
                ts - anchor,
            )
        else:
            fails = sup._dehydrate_failures.get(att_id, 0) + 1
            sup._dehydrate_failures[att_id] = fails
            delay = min(1800.0, 60.0 * (2 ** min(fails - 1, 5)))
            sup._dehydrate_next_retry[att_id] = ts + delay
