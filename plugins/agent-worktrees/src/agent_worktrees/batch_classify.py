"""Bounded parallel Git classification for multi-worktree status-monitor sweeps (#17799)."""

from __future__ import annotations

import contextvars
import os
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import Any, Protocol, TypeVar

from . import config as cfg, git_ops, sessions, tracking
from .observation_progress import observation_boundary, progress_scope

DEFAULT_MAX_WORKERS = 4
MAX_ALLOWED_WORKERS = 8
WORKERS_ENV = "AGENT_WORKTREES_CLASSIFY_WORKERS"

_T = TypeVar("_T")


class _Deadline(Protocol):
    def expired(self) -> bool: ...


def configured_max_workers(default: int = DEFAULT_MAX_WORKERS) -> int:
    """Return bounded worker count from ``AGENT_WORKTREES_CLASSIFY_WORKERS`` (1..8)."""
    raw = os.environ.get(WORKERS_ENV, "").strip()
    if not raw:
        return max(1, min(MAX_ALLOWED_WORKERS, default))
    try:
        parsed = int(raw)
    except ValueError:
        return max(1, min(MAX_ALLOWED_WORKERS, default))
    return max(1, min(MAX_ALLOWED_WORKERS, parsed))


def classify_records_bounded(
    records: Sequence[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None,
    *,
    repo: cfg.RepoConfig,
    active_paths: set[str],
    classify_one: Callable[..., git_ops.WorktreeStateInfo],
    deadline: _Deadline | None = None,
    max_workers: int | None = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Classify worktree records with bounded thread concurrency while keeping
    ``PresentationProgress`` callbacks strictly on the calling thread and
    propagating ``display_observation_memo`` context into each worker.
    """
    if not records:
        return {}
    workers = (
        max(1, min(MAX_ALLOWED_WORKERS, max_workers))
        if max_workers is not None
        else configured_max_workers()
    )
    if workers <= 1 or len(records) == 1:
        state_map: dict[str, git_ops.WorktreeStateInfo] = {}
        for rec in records:
            if deadline is not None and deadline.expired():
                state_map[rec.worktree_id] = git_ops.WorktreeStateInfo(
                    state=git_ops.WorktreeState.UNKNOWN
                )
                continue
            state_map[rec.worktree_id] = classify_one(
                rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx,
            )
        return state_map

    def _run_one(rec: tracking.WorktreeRecord) -> git_ops.WorktreeStateInfo:
        if deadline is not None and deadline.expired():
            return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
        # Keep non-thread-safe PresentationProgress callbacks off worker threads;
        # the calling monitor thread fires observation_boundary() as futures settle.
        with progress_scope(None):
            return classify_one(
                rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx,
            )

    results: dict[str, git_ops.WorktreeStateInfo] = {}
    worker_count = min(workers, len(records))
    first_error: BaseException | None = None

    with ThreadPoolExecutor(
        max_workers=worker_count, thread_name_prefix="aw-classify",
    ) as executor:
        pending: dict[Future[git_ops.WorktreeStateInfo], tracking.WorktreeRecord] = {}
        for rec in records:
            if deadline is not None and deadline.expired():
                results[rec.worktree_id] = git_ops.WorktreeStateInfo(
                    state=git_ops.WorktreeState.UNKNOWN
                )
                continue
            ctx = contextvars.copy_context()
            future = executor.submit(ctx.run, _run_one, rec)
            pending[future] = rec

        for done in as_completed(pending):
            rec = pending[done]
            try:
                results[rec.worktree_id] = done.result()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
                    for other in pending:
                        if other is not done:
                            other.cancel()
            else:
                if first_error is None:
                    observation_boundary()

    if first_error is not None:
        raise first_error

    # Preserve input record ordering in the returned mapping.
    return {
        rec.worktree_id: results[rec.worktree_id]
        for rec in records
        if rec.worktree_id in results
    }


_ORIGINAL_CLASSIFY_LIVE: object | None = None


def classify_records_for_producer(
    core: Any,
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None,
    *,
    repo: cfg.RepoConfig,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Use bounded parallel classification unless ``core._classify_records_live`` was patched."""
    global _ORIGINAL_CLASSIFY_LIVE
    if not records:
        return {}
    if _ORIGINAL_CLASSIFY_LIVE is None:
        _ORIGINAL_CLASSIFY_LIVE = core._classify_records_live
    if core._classify_records_live is not _ORIGINAL_CLASSIFY_LIVE:
        return core._classify_records_live(records, session_ctx, repo=repo)  # type: ignore[no-any-return]
    active_paths: set[str] = core._build_active_paths(records, session_ctx)
    return classify_records_bounded(
        records,
        session_ctx,
        repo=repo,
        active_paths=active_paths,
        classify_one=core._classify_one_record,
    )
