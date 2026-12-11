"""Thin keyed supervisor over ``TaskStoreV2``, ``agent-bridge``, and ``agent-worktrees``.

Eliminates duplicate startup fencing, spawn-reservation custody, and remote
liveness/proof-of-death layers:

* Local atomic SQLite claims/leases live in :class:`TaskStoreV2`.
* Session creation, prompt delivery, and teardown call ``agent-bridge`` with
  stable per-task-attempt ``dedup_key`` values so duplicate/retried ticks
  converge on one session without duplicating workers.
* Workspace allocation and removal safety are delegated strictly to
  ``agent-worktrees`` via :class:`WorkspaceAuthority`.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .models import (
    BridgeAdapterError,
    BridgeSessionNotFoundError,
    InboxEntryV2,
    TaskStoreError,
    normalize_labels,
)
from .store import (
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    LeaseOwnershipError,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreV2,
)

log = logging.getLogger("agent-dispatch.core-v2.supervisor")

_LIVE_SESSION_STATES = frozenset({"created", "starting", "idle", "running", "disconnected"})
_NEEDS_RESUME_STATES = frozenset({"stopped", "disconnected"})
_STARTING_SESSION_STATES = frozenset({"created", "starting"})
_TERMINAL_BRIDGE_STATES = frozenset({"ended", "failed"})


@dataclass(frozen=True)
class BridgeSessionRef:
    """Handle returned by ``agent-bridge`` after keyed session creation/ensure."""

    session_id: str
    worktree_id: str | None = None


@dataclass(frozen=True)
class BridgeSessionStatus:
    """Observed status of a bridge session returned by ``agent-bridge``."""

    session_id: str
    state: str  # idle | running | disconnected | stopped | ended | failed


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


def _format_inbox_prompt(entries: Sequence[InboxEntryV2], fallback_prompt: str) -> str:
    parts = [entry.body.strip() for entry in entries if entry.body and entry.body.strip()]
    if parts:
        return "\n\n".join(parts)
    return fallback_prompt


class SupervisorV2:
    """Minimal poll-and-reconcile supervisor delegating sessions to ``agent-bridge``."""

    def __init__(
        self,
        *,
        store: TaskStoreV2,
        bridge: KeyedBridgeClient,
        supervisor_id: str,
        workspaces: WorkspaceAuthority | None = None,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
        max_concurrent: int = 4,
        lease_seconds: float = 900.0,
        paused: bool | Callable[[], bool] = False,
        auto_suspend_on_idle: bool = False,
        idle_suspend_grace_seconds: float = 10.0,
        pickup_timeout_seconds: float | None = None,
        review_timeout_seconds: float | None = None,
        max_attempts: int | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self._store = store
        self._bridge = bridge
        self._supervisor_id = supervisor_id
        self._workspaces = workspaces
        self._repo = repo
        self._target = target
        norm_labels = normalize_labels(labels)
        self._labels: tuple[str, ...] | None = norm_labels or None
        self._max_concurrent = max_concurrent
        self._lease_seconds = lease_seconds
        self._paused = paused
        self._auto_suspend_on_idle = bool(auto_suspend_on_idle)
        self._idle_suspend_grace_seconds = max(0.0, float(idle_suspend_grace_seconds))
        self._pickup_timeout_seconds = (
            float(pickup_timeout_seconds) if pickup_timeout_seconds is not None else None
        )
        self._review_timeout_seconds = (
            float(review_timeout_seconds) if review_timeout_seconds is not None else None
        )
        self._max_attempts = int(max_attempts) if max_attempts is not None else None

    def _is_paused(self) -> bool:
        return bool(self._paused()) if callable(self._paused) else bool(self._paused)

    def _active_held_count(self) -> int:
        return self._store.count_active_slots(
            owner=self._supervisor_id,
            repo=self._repo,
            target=self._target,
            labels=self._labels,
        )

    def _release_workspace_scoped(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None,
    ) -> bool:
        assert self._workspaces is not None
        fn = self._workspaces.release_workspace
        if "repo" in inspect.signature(fn).parameters:
            return bool(fn(worktree_id, task_id=task_id, repo=repo))  # type: ignore[call-arg]
        return bool(fn(worktree_id, task_id=task_id))

    def _release_workspace_by_key_scoped(
        self,
        dedup_key: str,
        *,
        task_id: str,
        repo: str | None,
    ) -> bool:
        assert self._workspaces is not None
        fn = self._workspaces.release_workspace_by_dedup_key
        if "repo" in inspect.signature(fn).parameters:
            return bool(fn(dedup_key, task_id=task_id, repo=repo))  # type: ignore[call-arg]
        return bool(fn(dedup_key, task_id=task_id))

    def _reconcile_suspended_attachment(
        self,
        task: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> None:
        try:
            status = self._bridge.get_session_status(bridge_session_id)
        except Exception as exc:
            log.debug("Suspended status probe deferred for %s: %s", task.id, exc)
            report.errors.append(f"probe:{task.id}:{exc}")
            return
        if status is None or status.state.lower() in _TERMINAL_BRIDGE_STATES:
            self._store.reconcile_lost_suspended_attachment(
                task.id,
                expected_attachment_id=att_id,
                expected_bridge_session_id=bridge_session_id,
                now=ts,
            )
            return
        if status.state.lower() in _LIVE_SESSION_STATES:
            park_fn = getattr(self._bridge, "park_session", None)
            if callable(park_fn):
                try:
                    park_fn(
                        bridge_session_id,
                        dedup_key=park_dedup_key_for(task.id, bridge_session_id, task.attempt),
                    )
                    report.parked_sessions.append(task.id)
                except Exception as exc:
                    log.warning("Failed to park suspended session %s for %s: %s", bridge_session_id, task.id, exc)
                    report.errors.append(f"park:{task.id}:{exc}")

    def _resume_claimed_attachment(
        self,
        claimed: TaskRecordV2,
        att_id: int,
        bridge_session_id: str,
        *,
        ts: float,
        report: CycleReport,
    ) -> bool:
        """Resume a woken task on its existing Bridge session without creating a second session/worktree.

        Returns ``True`` when the task resumed and started on the existing session (holding a slot).
        """
        pending_inbox = self._store.peek_unconsumed_inbox(claimed.id)
        wake_prompt = _format_inbox_prompt(pending_inbox, claimed.prompt)
        try:
            cur_status = self._bridge.get_session_status(bridge_session_id)
            if cur_status is None or cur_status.state.lower() in _TERMINAL_BRIDGE_STATES:
                self._store.detach_lost_resume_attachment(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    expected_attachment_id=att_id,
                    retry_after=0.0,
                    now=ts,
                )
                return False
            submit_fn = getattr(self._bridge, "submit_prompt", None)
            if not callable(submit_fn):
                raise BridgeAdapterError(
                    "bridge client does not support submit_prompt for multi-round task resume"
                )
            if cur_status.state.lower() in _NEEDS_RESUME_STATES:
                resume_fn = getattr(self._bridge, "resume_session", None)
                if callable(resume_fn):
                    resume_fn(bridge_session_id)
            submit_fn(
                bridge_session_id,
                wake_prompt,
                queue=True,
                caller_id=f"dispatch-resume:{claimed.id}:attempt:{claimed.attempt}",
            )
            self._store.start_resumed_task(
                claimed.id,
                self._supervisor_id,
                expected_attempt=claimed.attempt,
                expected_attachment_id=att_id,
                consumed_inbox_ids=[entry.id for entry in pending_inbox],
                now=ts,
            )
            report.dispatched.append(claimed.id)
            report.resumed_tasks.append(claimed.id)
            return True
        except BridgeSessionNotFoundError:
            self._store.detach_lost_resume_attachment(
                claimed.id,
                self._supervisor_id,
                expected_attempt=claimed.attempt,
                expected_attachment_id=att_id,
                retry_after=0.0,
                now=ts,
            )
            return False
        except LeaseOwnershipError as exc:
            log.warning("Delayed resume rejected after takeover for %s: %s", claimed.id, exc)
            report.errors.append(f"stale_launch:{claimed.id}:{exc}")
            return False
        except Exception as exc:
            log.warning("Resume failed for task %s on %s: %s", claimed.id, bridge_session_id, exc)
            report.errors.append(f"resume:{claimed.id}:{exc}")
            backoff = min(300.0, 15.0 * (2 ** min(max(claimed.attempt - 1, 0), 5)))
            self._store.yield_claimed_attempt(
                claimed.id,
                self._supervisor_id,
                expected_attempt=claimed.attempt,
                note=f"resume_error:{type(exc).__name__}",
                retry_after=backoff,
                preserve_pending=False,
                launch_attempted=False,
                now=ts,
            )
            return False

    def run_cycle(self, *, now: float | None = None) -> CycleReport:
        """Execute one idempotent reconcile + dispatch cycle."""
        ts = time.time() if now is None else float(now)
        report = CycleReport()

        # 1a. Drain deferred workspace-cleanup obligations in scope via agent-worktrees.
        if self._workspaces is not None:
            for wt_id, tid, cleanup_repo in self._store.list_workspace_cleanups_with_repo(
                repo=self._repo, target=self._target, labels=self._labels
            ):
                try:
                    if self._release_workspace_scoped(wt_id, task_id=tid, repo=cleanup_repo):
                        self._store.complete_workspace_cleanup(wt_id)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred workspace release failed for %s: %s", wt_id, exc)
                    report.errors.append(f"workspace_cleanup:{tid}:{exc}")
            for ws_dk, tid, cleanup_repo in self._store.list_workspace_key_cleanups_with_repo(
                repo=self._repo, target=self._target, labels=self._labels
            ):
                try:
                    if self._release_workspace_by_key_scoped(ws_dk, task_id=tid, repo=cleanup_repo):
                        self._store.complete_workspace_key_cleanup(ws_dk)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred keyed workspace release failed for %s: %s", ws_dk, exc)
                    report.errors.append(f"workspace_key_cleanup:{tid}:{exc}")

        # 1b. Drain deferred session-teardown obligations (e.g. task abandoned after
        # an uncertain ensure_session timeout, or yielded after attachment binding).
        for pending_dk, tid, known_sid in self._store.list_session_cleanups(
            repo=self._repo, target=self._target, labels=self._labels
        ):
            try:
                if known_sid is not None:
                    self._bridge.stop_session(
                        known_sid,
                        dedup_key=stop_dedup_key_for(tid, known_sid),
                    )
                    self._store.complete_session_cleanup(pending_dk)
                elif self._bridge.stop_session_by_dedup_key(
                    pending_dk,
                    stop_dedup_key=stop_dedup_key_for(tid, pending_dk),
                ):
                    self._store.complete_session_cleanup(pending_dk)
            except Exception as exc:
                log.warning("Deferred session teardown failed for %s: %s", pending_dk, exc)
                report.errors.append(f"session_cleanup:{tid}:{exc}")

        # 2. Reconcile active attachments in scope BEFORE expiring leases so a still-live
        # bridge session surviving a supervisor pause is adopted rather than duplicated.
        for att in self._store.list_active_attachments(
            repo=self._repo, target=self._target, labels=self._labels
        ):
            task = self._store.get_task(att.task_id)
            if task is None:
                if att.worktree_id is not None:
                    if self._workspaces is None:
                        continue
                    self._store.enqueue_workspace_cleanup(
                        att.worktree_id, task_id=att.task_id, now=ts
                    )
                self._store.detach_active_attachment(
                    att.task_id,
                    reason="task_missing",
                    expected_attachment_id=att.id,
                    now=ts,
                )
                continue

            if task.status in CONCLUDED_STATUSES:
                awaiting_verification = (
                    task.status is TaskStatusV2.SUBMITTED and task.require_verification
                )
                try:
                    self._bridge.stop_session(
                        att.bridge_session_id,
                        dedup_key=stop_dedup_key_for(task.id, att.bridge_session_id),
                    )
                    if awaiting_verification:
                        # Retain workspace & attachment until acceptance or abandonment.
                        continue
                    if att.worktree_id is not None:
                        if self._workspaces is None:
                            # Retain attachment until a workspace authority can adjudicate release.
                            continue
                        released = self._release_workspace_scoped(
                            att.worktree_id,
                            task_id=task.id,
                            repo=task.repo,
                        )
                        if not released:
                            continue
                    if self._store.detach_active_attachment(
                        task.id,
                        reason="concluded",
                        expected_attachment_id=att.id,
                        now=ts,
                    ):
                        report.cleaned_attachments.append(task.id)
                except Exception as exc:
                    log.warning("Cleanup failed for concluded task %s: %s", task.id, exc)
                    report.errors.append(f"cleanup:{task.id}:{exc}")
                continue

            if task.status is TaskStatusV2.SUSPENDED:
                self._reconcile_suspended_attachment(
                    task, att.id, att.bridge_session_id, ts=ts, report=report
                )
                continue

            if task.status in HELD_STATUSES:
                expired = task.lease_until is not None and task.lease_until <= ts
                if task.owner != self._supervisor_id and not expired:
                    continue
                try:
                    status = self._bridge.get_session_status(att.bridge_session_id)
                except Exception as exc:
                    log.debug("Status probe deferred for %s: %s", task.id, exc)
                    report.errors.append(f"probe:{task.id}:{exc}")
                    continue

                if status is None or status.state.lower() not in _LIVE_SESSION_STATES:
                    reconciled = self._store.reconcile_lost_attachment(
                        task.id,
                        supervisor_id=self._supervisor_id,
                        expected_attachment_id=att.id,
                        expected_bridge_session_id=att.bridge_session_id,
                        expected_attempt=task.attempt,
                        expected_owner=task.owner,
                        detach_reason="session_gone",
                        note="bridge_session_gone",
                        now=ts,
                    )
                    if reconciled:
                        report.requeued_lost_sessions.append(task.id)
                else:
                    bridge_state = status.state.lower()
                    timeout_reason: str | None = None
                    if (
                        self._pickup_timeout_seconds is not None
                        and task.status is TaskStatusV2.CLAIMED
                        and (ts - task.updated_at) >= self._pickup_timeout_seconds
                    ):
                        timeout_reason = "pickup_timeout"
                    elif task.status is TaskStatusV2.STARTED and task.round_started_at is not None:
                        round_elapsed = ts - task.round_started_at
                        if (
                            self._pickup_timeout_seconds is not None
                            and bridge_state in _STARTING_SESSION_STATES
                            and round_elapsed >= self._pickup_timeout_seconds
                        ):
                            timeout_reason = "pickup_timeout"
                        elif (
                            self._review_timeout_seconds is not None
                            and round_elapsed >= self._review_timeout_seconds
                        ):
                            timeout_reason = "review_timeout"
                    if timeout_reason is not None:
                        reclaimed = self._store.reclaim_timed_out_round(
                            task.id,
                            supervisor_id=self._supervisor_id,
                            expected_attachment_id=att.id,
                            expected_bridge_session_id=att.bridge_session_id,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            reason=timeout_reason,
                            max_attempts=self._max_attempts,
                            now=ts,
                        )
                        if reclaimed:
                            report.timed_out_rounds.append(task.id)
                        continue

                    # Adopt/renew the local lease only if attempt, owner, and attachment are unchanged.
                    with contextlib.suppress(LeaseOwnershipError):
                        self._store.adopt_or_renew_lease(
                            task.id,
                            self._supervisor_id,
                            lease_seconds=self._lease_seconds,
                            expected_attempt=task.attempt,
                            expected_owner=task.owner,
                            expected_attachment_id=att.id,
                            now=ts,
                        )

                    if task.status is TaskStatusV2.STARTED:
                        pending_inbox = self._store.peek_unconsumed_inbox(task.id)
                        if pending_inbox:
                            submit_fn = getattr(self._bridge, "submit_prompt", None)
                            if callable(submit_fn):
                                steer_text = _format_inbox_prompt(pending_inbox, "")
                                if steer_text:
                                    try:
                                        submit_fn(
                                            att.bridge_session_id,
                                            steer_text,
                                            queue=True,
                                            caller_id=f"dispatch-steer:{task.id}:{pending_inbox[-1].id}",
                                        )
                                        self._store.mark_inbox_consumed(
                                            task.id,
                                            self._supervisor_id,
                                            entry_ids=[entry.id for entry in pending_inbox],
                                            expected_attempt=task.attempt,
                                            now=ts,
                                        )
                                        report.delivered_steers.append(task.id)
                                    except Exception as exc:
                                        log.warning("Steer delivery failed for %s: %s", task.id, exc)
                                        report.errors.append(f"steer:{task.id}:{exc}")
                        elif (
                            self._auto_suspend_on_idle
                            and bridge_state == "idle"
                            and (
                                task.round_started_at is None
                                or (ts - task.round_started_at) >= self._idle_suspend_grace_seconds
                            )
                        ):
                            try:
                                self._store.suspend_task(
                                    task.id,
                                    self._supervisor_id,
                                    reason="idle_turn",
                                    expected_attempt=task.attempt,
                                    now=ts,
                                )
                                report.auto_suspended.append(task.id)
                                park_fn = getattr(self._bridge, "park_session", None)
                                if callable(park_fn):
                                    with contextlib.suppress(Exception):
                                        park_fn(
                                            att.bridge_session_id,
                                            dedup_key=park_dedup_key_for(
                                                task.id, att.bridge_session_id, task.attempt
                                            ),
                                        )
                                        report.parked_sessions.append(task.id)
                            except (LeaseOwnershipError, TaskStoreError):
                                pass

        # 3. Reclaim remaining unattached expired local leases in scope (attached tasks
        # are already reconciled in step 2, so an inconclusive probe never duplicates them).
        report.expired_leases.extend(
            self._store.release_expired_leases(
                repo=self._repo,
                target=self._target,
                labels=self._labels,
                exclude_attached=True,
                now=ts,
            )
        )

        # 4. Respect independent per-pool KillSwitch before admitting new or resumed work
        # (reconciliation, cleanup, and manual Bridge operations remain completely unaffected).
        if self._is_paused():
            report.paused = True
            return report

        # 4a. Retry due unresolved launches first (they already hold a concurrency slot).
        # 4b. Then dispatch fresh queued tasks (and woken suspended tasks) up to max_concurrent.
        active_count = self._active_held_count()
        retrying_pending = True
        while True:
            if retrying_pending:
                claimed = self._store.claim_next(
                    self._supervisor_id,
                    repo=self._repo,
                    target=self._target,
                    labels=self._labels,
                    lease_seconds=self._lease_seconds,
                    pending_only=True,
                    now=ts,
                )
                if claimed is None:
                    retrying_pending = False
                    continue
                consumes_new_slot = False
            else:
                if active_count >= self._max_concurrent:
                    break
                claimed = self._store.claim_next(
                    self._supervisor_id,
                    repo=self._repo,
                    target=self._target,
                    labels=self._labels,
                    lease_seconds=self._lease_seconds,
                    now=ts,
                )
                if claimed is None:
                    break
                consumes_new_slot = True

            existing_att = self._store.active_attachment(claimed.id)
            if existing_att is not None:
                resumed = self._resume_claimed_attachment(
                    claimed,
                    existing_att.id,
                    existing_att.bridge_session_id,
                    ts=ts,
                    report=report,
                )
                if resumed and consumes_new_slot:
                    active_count += 1
                continue
            dedup_key = claimed.pending_dedup_key or session_dedup_key_for(claimed)
            freshly_allocated_wt: str | None = None
            workspace_attempted = False
            launch_attempted = bool(claimed.pending_launch_attempted)
            try:
                worktree_id = claimed.pending_worktree_id
                if worktree_id is None and self._workspaces is not None:
                    workspace_attempted = True
                    worktree_id = self._workspaces.ensure_workspace(
                        repo=claimed.repo,
                        task_id=claimed.id,
                        dedup_key=dedup_key,
                    )
                    freshly_allocated_wt = worktree_id
                    # Persist workspace allocation BEFORE invoking agent-bridge so an
                    # uncertain failure or subsequent abandon still cleans it up.
                    self._store.record_pending_workspace(
                        claimed.id,
                        self._supervisor_id,
                        expected_attempt=claimed.attempt,
                        worktree_id=worktree_id,
                        now=ts,
                    )
                    freshly_allocated_wt = None
                workspace_project: str | None = None
                if self._workspaces is not None:
                    resolve_fn = getattr(self._workspaces, "resolve_project", None)
                    if callable(resolve_fn):
                        workspace_project = str(resolve_fn(claimed.repo))
                ensure_params = inspect.signature(self._bridge.ensure_session).parameters
                ensure_kwargs: dict[str, Any] = {}
                if "project" in ensure_params:
                    ensure_kwargs["project"] = workspace_project
                target_dir_override: str | None = None
                if worktree_id is None and "target_dir" in ensure_params:
                    raw_dir = claimed.payload.get("target_dir") if isinstance(claimed.payload, dict) else None
                    if isinstance(raw_dir, str) and raw_dir.strip():
                        target_dir_override = raw_dir.strip()
                        ensure_kwargs["target_dir"] = target_dir_override
                # Negotiate directory-keyed creation capability BEFORE recording a potentially
                # accepted launch so unsupported peers do not retain a concurrency slot.
                # On retry of a previously attempted launch, rollback replay capability suffices.
                if target_dir_override is not None:
                    check_dir = getattr(self._bridge, "require_directory_creation_support", None)
                    if callable(check_dir):
                        check_params = inspect.signature(check_dir).parameters
                        check_kw: dict[str, Any] = {}
                        if "replay_only" in check_params:
                            check_kw["replay_only"] = launch_attempted
                        if "remote_target" in check_params:
                            eff_target = claimed.target or self._target
                            check_kw["remote_target"] = bool(eff_target and eff_target != "local")
                        check_dir(**check_kw)
                    if launch_attempted and "replay_only" in ensure_params:
                        ensure_kwargs["replay_only"] = True
                self._store.record_pending_launch_attempted(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    now=ts,
                )
                launch_attempted = True
                ref = self._bridge.ensure_session(
                    dedup_key=dedup_key,
                    target=claimed.target or self._target,
                    worktree_id=worktree_id,
                    prompt=claimed.prompt,
                    task_id=claimed.id,
                    **ensure_kwargs,
                )
                self._store.bind_attachment_and_start(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    bridge_session_id=ref.session_id,
                    worktree_id=ref.worktree_id or worktree_id,
                    now=ts,
                )
                report.dispatched.append(claimed.id)
                if consumes_new_slot:
                    active_count += 1
            except LeaseOwnershipError as exc:
                log.warning("Delayed launch rejected after takeover for %s: %s", claimed.id, exc)
                report.errors.append(f"stale_launch:{claimed.id}:{exc}")
                if freshly_allocated_wt is not None:
                    self._store.enqueue_unadopted_workspace_cleanup(
                        freshly_allocated_wt,
                        task_id=claimed.id,
                        repo=claimed.repo,
                        target=claimed.target or self._target,
                        now=ts,
                    )
                continue
            except Exception as exc:
                log.warning("Keyed dispatch failed for task %s: %s", claimed.id, exc)
                report.errors.append(f"dispatch:{claimed.id}:{exc}")
                backoff = min(300.0, 15.0 * (2 ** min(max(claimed.attempt - 1, 0), 5)))
                preserve_key = launch_attempted or workspace_attempted
                yielded = self._store.yield_claimed_attempt(
                    claimed.id,
                    self._supervisor_id,
                    expected_attempt=claimed.attempt,
                    note=f"dispatch_error:{type(exc).__name__}",
                    retry_after=backoff,
                    preserve_pending=preserve_key,
                    launch_attempted=launch_attempted,
                    now=ts,
                )
                if yielded and (launch_attempted or claimed.pending_launch_attempted) and consumes_new_slot:
                    active_count += 1
                continue

        return report
