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
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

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


def session_dedup_key_for(task: TaskRecordV2) -> str:
    """Deterministic bridge session dedup key for one task attempt."""
    return f"dispatch:{task.id}:attempt:{task.attempt}"


def stop_dedup_key_for(task_id: str, bridge_session_id: str) -> str:
    """Deterministic bridge stop dedup key for concluding an attached session."""
    return f"dispatch-stop:{task_id}:{bridge_session_id}"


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
        max_concurrent: int = 4,
        lease_seconds: float = 900.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self._store = store
        self._bridge = bridge
        self._supervisor_id = supervisor_id
        self._workspaces = workspaces
        self._repo = repo
        self._target = target
        self._max_concurrent = max_concurrent
        self._lease_seconds = lease_seconds

    def _active_held_count(self) -> int:
        return self._store.count_active_slots(
            owner=self._supervisor_id,
            repo=self._repo,
            target=self._target,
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

    def run_cycle(self, *, now: float | None = None) -> CycleReport:
        """Execute one idempotent reconcile + dispatch cycle."""
        ts = time.time() if now is None else float(now)
        report = CycleReport()

        # 1a. Drain deferred workspace-cleanup obligations in scope via agent-worktrees.
        if self._workspaces is not None:
            for wt_id, tid, cleanup_repo in self._store.list_workspace_cleanups_with_repo(
                repo=self._repo, target=self._target
            ):
                try:
                    if self._release_workspace_scoped(wt_id, task_id=tid, repo=cleanup_repo):
                        self._store.complete_workspace_cleanup(wt_id)
                        report.cleaned_attachments.append(tid)
                except Exception as exc:
                    log.warning("Deferred workspace release failed for %s: %s", wt_id, exc)
                    report.errors.append(f"workspace_cleanup:{tid}:{exc}")
            for ws_dk, tid, cleanup_repo in self._store.list_workspace_key_cleanups_with_repo(
                repo=self._repo, target=self._target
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
            repo=self._repo, target=self._target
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
        for att in self._store.list_active_attachments(repo=self._repo, target=self._target):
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

        # 3. Reclaim remaining unattached expired local leases in scope (attached tasks
        # are already reconciled in step 2, so an inconclusive probe never duplicates them).
        report.expired_leases.extend(
            self._store.release_expired_leases(
                repo=self._repo,
                target=self._target,
                exclude_attached=True,
                now=ts,
            )
        )

        # 4a. Retry due unresolved launches first (they already hold a concurrency slot).
        # 4b. Then dispatch fresh queued tasks up to max_concurrent.
        active_count = self._active_held_count()
        retrying_pending = True
        while True:
            if retrying_pending:
                claimed = self._store.claim_next(
                    self._supervisor_id,
                    repo=self._repo,
                    target=self._target,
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
                    lease_seconds=self._lease_seconds,
                    now=ts,
                )
                if claimed is None:
                    break
                consumes_new_slot = True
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
