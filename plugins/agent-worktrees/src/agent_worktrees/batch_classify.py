"""Bounded parallel Git classification for multi-worktree status-monitor sweeps (#17799)."""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Protocol, TypeVar

from . import config as cfg, git_ops, push_timeout, sessions, tracking
from .observation_progress import observation_boundary, progress_scope

DEFAULT_MAX_WORKERS = 4
MAX_ALLOWED_WORKERS = 8
WORKERS_ENV = "AGENT_WORKTREES_CLASSIFY_WORKERS"

_T = TypeVar("_T")

_CleanupHandler = Callable[[push_timeout.ObservationCleanupError], None]
_CLEANUP_HANDLER: contextvars.ContextVar[_CleanupHandler | None] = contextvars.ContextVar(
    "worktrees_batch_classify_cleanup_handler", default=None,
)


@contextlib.contextmanager
def cleanup_error_scope(handler: _CleanupHandler | None) -> Iterator[None]:
    """Bind a per-sweep handler that retains every ``ObservationCleanupError``."""
    token = _CLEANUP_HANDLER.set(handler)
    try:
        yield
    finally:
        _CLEANUP_HANDLER.reset(token)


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


def _cancel_others(
    pending: dict[Future[git_ops.WorktreeStateInfo], tracking.WorktreeRecord],
    done: Future[git_ops.WorktreeStateInfo],
) -> None:
    for other in pending:
        if other is not done:
            other.cancel()


def classify_records_bounded(
    records: Sequence[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None,
    *,
    repo: cfg.RepoConfig,
    active_paths: set[str],
    classify_one: Callable[..., git_ops.WorktreeStateInfo],
    deadline: _Deadline | None = None,
    max_workers: int | None = None,
    on_cleanup_error: _CleanupHandler | None = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Classify worktree records with bounded thread concurrency while keeping
    ``PresentationProgress`` callbacks strictly on the calling thread and
    propagating ``display_observation_memo`` context into each worker.
    """
    if not records:
        return {}
    cleanup_handler = on_cleanup_error if on_cleanup_error is not None else _CLEANUP_HANDLER.get()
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

    results: dict[str, git_ops.WorktreeStateInfo] = {}
    worker_count = min(workers, len(records))
    first_error: BaseException | None = None
    cleanup_lock = threading.Lock()
    cleanup_errors: list[push_timeout.ObservationCleanupError] = []

    def _record_cleanup_error(exc: push_timeout.ObservationCleanupError) -> None:
        with cleanup_lock:
            if not any(existing is exc for existing in cleanup_errors):
                cleanup_errors.append(exc)

    def _run_one(rec: tracking.WorktreeRecord) -> git_ops.WorktreeStateInfo:
        if deadline is not None and deadline.expired():
            return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
        # Keep non-thread-safe PresentationProgress callbacks off worker threads;
        # the calling monitor thread fires observation_boundary() as futures settle.
        # Record cleanup ownership directly inside the worker so even work queued
        # by a failing submit() before a Future is returned never loses ownership.
        try:
            with progress_scope(None):
                return classify_one(
                    rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx,
                )
        except push_timeout.ObservationCleanupError as cleanup_exc:
            _record_cleanup_error(cleanup_exc)
            raise

    executor = ThreadPoolExecutor(
        max_workers=worker_count, thread_name_prefix="aw-classify",
    )
    pending: dict[Future[git_ops.WorktreeStateInfo], tracking.WorktreeRecord] = {}
    drained: set[Future[git_ops.WorktreeStateInfo]] = set()
    interrupt_during_shutdown: BaseException | None = None
    try:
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
            drained.add(done)
            rec = pending[done]
            try:
                results[rec.worktree_id] = done.result()
            except push_timeout.ObservationCleanupError as cleanup_exc:
                _record_cleanup_error(cleanup_exc)
                if first_error is None:
                    first_error = cleanup_exc
                _cancel_others(pending, done)
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
                _cancel_others(pending, done)
            else:
                if first_error is None and not cleanup_errors:
                    try:
                        observation_boundary()
                    except BaseException as cb_exc:
                        first_error = cb_exc
                        _cancel_others(pending, done)
    except BaseException as outer_exc:
        if first_error is None:
            first_error = outer_exc
        for fut in pending:
            fut.cancel()
    finally:
        # Defer KeyboardInterrupt while joining active workers so no running
        # worker outlives the roster observation ticket or loses cleanup ownership.
        while True:
            try:
                executor.shutdown(wait=True, cancel_futures=True)
                break
            except KeyboardInterrupt as ki:
                if interrupt_during_shutdown is None:
                    interrupt_during_shutdown = ki
        for fut in pending:
            if fut in drained or fut.cancelled():
                continue
            try:
                fut.result()
            except push_timeout.ObservationCleanupError as cleanup_exc:
                _record_cleanup_error(cleanup_exc)
            except BaseException:
                pass

    if cleanup_errors:
        handler_error: BaseException | None = None
        if cleanup_handler is not None:
            for err in cleanup_errors:
                try:
                    cleanup_handler(err)
                except BaseException as exc:
                    if handler_error is None:
                        handler_error = exc
        if handler_error is not None:
            raise handler_error
        raise cleanup_errors[0]
    if interrupt_during_shutdown is not None:
        raise interrupt_during_shutdown
    if first_error is not None:
        raise first_error

    # Preserve input record ordering in the returned mapping.
    return {
        rec.worktree_id: results[rec.worktree_id]
        for rec in records
        if rec.worktree_id in results
    }


def _is_unpatched_classify_records_live(fn: object) -> bool:
    code = getattr(fn, "__code__", None)
    filename = getattr(code, "co_filename", "")
    return (
        callable(fn)
        and getattr(fn, "__module__", None) in {"agent_worktrees.__main__", "__main__"}
        and getattr(fn, "__qualname__", None) == "_classify_records_live"
        and isinstance(filename, str)
        and Path(filename).name == "__main__.py"
    )


def classify_records_for_producer(
    core: Any,
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None,
    *,
    repo: cfg.RepoConfig,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Use bounded parallel classification unless ``core._classify_records_live`` was patched."""
    if not records:
        return {}
    if not _is_unpatched_classify_records_live(core._classify_records_live):
        return core._classify_records_live(records, session_ctx, repo=repo)  # type: ignore[no-any-return]
    active_paths: set[str] = core._build_active_paths(records, session_ctx)
    return classify_records_bounded(
        records,
        session_ctx,
        repo=repo,
        active_paths=active_paths,
        classify_one=core._classify_one_record,
    )
