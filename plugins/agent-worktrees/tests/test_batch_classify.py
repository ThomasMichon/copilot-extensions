"""Regression tests for bounded parallel worktree classification (#17799)."""

from __future__ import annotations

import contextvars
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import batch_classify, config as cfg, git_ops, tracking
from agent_worktrees.observation_progress import observation_boundary, progress_scope


def _record(wid: str) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id=wid,
        branch=f"worktree/{wid}",
        worktree_path=f"/tmp/{wid}",
        repo="sample",
        machine="host",
        platform="linux",
        started_at="2026-12-29T00:00:00",
        last_resumed_at="2026-12-29T00:00:00",
        resume_count=0,
        title=None,
        status="active",
        completed_at=None,
    )


def _repo() -> cfg.RepoConfig:
    return cfg.RepoConfig(
        anchor="/tmp/anchor",
        worktree_root="/tmp/wt",
        remote="origin",
        default_branch="main",
    )


def test_configured_max_workers_clamps_and_handles_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(batch_classify.WORKERS_ENV, raising=False)
    assert batch_classify.configured_max_workers() == batch_classify.DEFAULT_MAX_WORKERS

    monkeypatch.setenv(batch_classify.WORKERS_ENV, "0")
    assert batch_classify.configured_max_workers() == 1

    monkeypatch.setenv(batch_classify.WORKERS_ENV, "99")
    assert batch_classify.configured_max_workers() == batch_classify.MAX_ALLOWED_WORKERS

    monkeypatch.setenv(batch_classify.WORKERS_ENV, "not-an-int")
    assert batch_classify.configured_max_workers() == batch_classify.DEFAULT_MAX_WORKERS


def test_parallel_classification_overlaps_preserves_order_context_and_main_thread_progress() -> None:
    records = [_record(f"wt-{i}") for i in range(6)]
    caller_tid = threading.get_ident()
    progress_tids: list[int] = []
    worker_tids: list[int] = []
    seen_context: list[str] = []
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()
    barrier = threading.Barrier(3, timeout=5.0)
    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_scope", default="unset")

    def fake_classify_one(
        rec: tracking.WorktreeRecord, **_kwargs: Any,
    ) -> git_ops.WorktreeStateInfo:
        nonlocal in_flight, max_in_flight
        # Calling observation_boundary() inside a worker must be a no-op because
        # progress_scope(None) shields non-thread-safe PresentationProgress.
        observation_boundary()
        with lock:
            worker_tids.append(threading.get_ident())
            seen_context.append(var.get())
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if rec.worktree_id in {"wt-0", "wt-1", "wt-2"}:
                barrier.wait()
            time.sleep(0.01)
            return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)
        finally:
            with lock:
                in_flight -= 1

    token = var.set("active-display-scope")
    try:
        with progress_scope(lambda: progress_tids.append(threading.get_ident())):
            result = batch_classify.classify_records_bounded(
                records,
                None,
                repo=_repo(),
                active_paths=set(),
                classify_one=fake_classify_one,
                max_workers=3,
            )
    finally:
        var.reset(token)

    assert list(result.keys()) == [r.worktree_id for r in records]
    assert all(info.state == git_ops.WorktreeState.WIP for info in result.values())
    assert max_in_flight >= 3
    assert seen_context == ["active-display-scope"] * len(records)
    assert progress_tids == [caller_tid] * len(records)


def test_parallel_classification_honors_expired_deadline_and_propagates_errors() -> None:
    class _AlwaysExpired:
        def expired(self) -> bool:
            return True

    records = [_record("wt-a"), _record("wt-b")]
    called: list[str] = []

    def should_not_run(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        called.append(rec.worktree_id)
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)

    out = batch_classify.classify_records_bounded(
        records,
        None,
        repo=_repo(),
        active_paths=set(),
        classify_one=should_not_run,
        deadline=_AlwaysExpired(),
        max_workers=2,
    )
    assert called == []
    assert [v.state for v in out.values()] == [
        git_ops.WorktreeState.UNKNOWN,
        git_ops.WorktreeState.UNKNOWN,
    ]

    def failing(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        if rec.worktree_id == "wt-b":
            raise RuntimeError("boom")
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)

    with pytest.raises(RuntimeError, match="boom"):
        batch_classify.classify_records_bounded(
            records,
            None,
            repo=_repo(),
            active_paths=set(),
            classify_one=failing,
            max_workers=2,
        )


def test_producer_helper_handles_first_patched_call_and_subsequent_restoration() -> None:
    from agent_worktrees import __main__ as core

    records = [_record("wt-1"), _record("wt-2")]
    patched_calls: list[list[str]] = []
    parallel_calls: list[str] = []

    def patched_live(
        recs: list[tracking.WorktreeRecord], *_args: Any, **_kwargs: Any,
    ) -> dict[str, git_ops.WorktreeStateInfo]:
        patched_calls.append([r.worktree_id for r in recs])
        return {r.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED) for r in recs}

    def fake_one(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        parallel_calls.append(rec.worktree_id)
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)

    # First call sees a monkeypatched _classify_records_live -> must call the patch.
    patched_core = SimpleNamespace(
        _classify_records_live=patched_live,
        _build_active_paths=lambda *_: set(),
        _classify_one_record=fake_one,
    )
    out_patched = batch_classify.classify_records_for_producer(
        patched_core, records, None, repo=_repo(),
    )
    assert patched_calls == [["wt-1", "wt-2"]]
    assert out_patched["wt-1"].state == git_ops.WorktreeState.COMPLETED

    # Subsequent call with restored real _classify_records_live -> must use parallel path.
    restored_core = SimpleNamespace(
        _classify_records_live=core._classify_records_live,
        _build_active_paths=lambda *_: set(),
        _classify_one_record=fake_one,
    )
    out_restored = batch_classify.classify_records_for_producer(
        restored_core, records, None, repo=_repo(),
    )
    assert sorted(parallel_calls) == ["wt-1", "wt-2"]
    assert out_restored["wt-1"].state == git_ops.WorktreeState.WIP

    # Module-entry launch (`python -m agent_worktrees`) gives __module__ == "__main__".
    import types

    main_launched = types.FunctionType(
        core._classify_records_live.__code__,
        core._classify_records_live.__globals__,
        name="_classify_records_live",
    )
    main_launched.__module__ = "__main__"
    assert batch_classify._is_unpatched_classify_records_live(main_launched)


def test_cleanup_handler_exception_still_drains_and_retains_remaining_cleanup_errors() -> None:
    from agent_worktrees import push_timeout

    def _make_err(label: str) -> push_timeout.ObservationCleanupError:
        err = push_timeout.ObservationCleanupError(label)
        err.job = None
        err.process = None
        err.cleanup_resources = ()
        err.operation_error = None
        err.cleanup_error = RuntimeError(label)
        err.attachment_error = None
        err.creation_root = None
        err.creation_refused = False
        err.observation_deadline = 0.0
        err.observation_path = label
        err._job_empty_confirmed = False
        err._settled = False
        return err

    err_a = _make_err("drain-a")
    err_b = _make_err("drain-b")
    barrier = threading.Barrier(2, timeout=5.0)
    seen: list[push_timeout.ObservationCleanupError] = []

    def classify_two(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        barrier.wait()
        raise err_a if rec.worktree_id == "wt-0" else err_b

    def raising_handler(err: push_timeout.ObservationCleanupError) -> None:
        seen.append(err)
        if len(seen) == 1:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        with batch_classify.cleanup_error_scope(raising_handler):
            batch_classify.classify_records_bounded(
                [_record("wt-0"), _record("wt-1")],
                None,
                repo=_repo(),
                active_paths=set(),
                classify_one=classify_two,
                max_workers=2,
            )

    assert set(seen) == {err_a, err_b}


def test_simultaneous_cleanup_errors_and_ordinary_error_retain_all_cleanup_ownership() -> None:
    from agent_worktrees import push_timeout

    def _make_cleanup_error(label: str) -> push_timeout.ObservationCleanupError:
        err = push_timeout.ObservationCleanupError(label)
        err.job = None
        err.process = None
        err.cleanup_resources = ()
        err.operation_error = None
        err.cleanup_error = RuntimeError(label)
        err.attachment_error = None
        err.creation_root = None
        err.creation_refused = False
        err.observation_deadline = 0.0
        err.observation_path = label
        err._job_empty_confirmed = False
        err._settled = False
        return err

    err_a = _make_cleanup_error("cleanup-a")
    err_b = _make_cleanup_error("cleanup-b")
    barrier = threading.Barrier(3, timeout=5.0)
    retained: list[push_timeout.ObservationCleanupError] = []

    def classify_fail(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        barrier.wait()
        if rec.worktree_id == "wt-0":
            raise RuntimeError("ordinary-first")
        if rec.worktree_id == "wt-1":
            time.sleep(0.02)
            raise err_a
        time.sleep(0.02)
        raise err_b

    records = [_record("wt-0"), _record("wt-1"), _record("wt-2")]
    with pytest.raises(push_timeout.ObservationCleanupError) as exc_info:
        with batch_classify.cleanup_error_scope(retained.append):
            batch_classify.classify_records_bounded(
                records,
                None,
                repo=_repo(),
                active_paths=set(),
                classify_one=classify_fail,
                max_workers=3,
            )

    assert exc_info.value in (err_a, err_b)
    assert set(retained) == {err_a, err_b}


def test_observation_boundary_exception_cancels_queued_work() -> None:
    class _Deferred(Exception):
        pass

    records = [_record(f"wt-{i}") for i in range(8)]
    started: list[str] = []
    release = threading.Event()

    def slow_one(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        started.append(rec.worktree_id)
        if rec.worktree_id == "wt-0":
            return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)
        release.wait(timeout=1.0)
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP)

    def failing_boundary() -> None:
        release.set()
        raise _Deferred("governance-deferred")

    with pytest.raises(_Deferred, match="governance-deferred"):
        with progress_scope(failing_boundary):
            batch_classify.classify_records_bounded(
                records,
                None,
                repo=_repo(),
                active_paths=set(),
                classify_one=slow_one,
                max_workers=2,
            )

    # Queued records beyond the 2 active workers must have been cancelled, not all 8 run.
    assert len(started) < len(records)


def test_interrupted_wait_and_submit_failure_cancel_and_retain_worker_cleanup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from agent_worktrees import push_timeout

    def _make_err(label: str) -> push_timeout.ObservationCleanupError:
        err = push_timeout.ObservationCleanupError(label)
        err.job = None
        err.process = None
        err.cleanup_resources = ()
        err.operation_error = None
        err.cleanup_error = RuntimeError(label)
        err.attachment_error = None
        err.creation_root = None
        err.creation_refused = False
        err.observation_deadline = 0.0
        err.observation_path = label
        err._job_empty_confirmed = False
        err._settled = False
        return err

    # 1. Interrupted while waiting in as_completed() still cancels queued work and retains cleanup errors.
    err_wait = _make_err("wait-interrupt")
    retained_wait: list[push_timeout.ObservationCleanupError] = []

    def interrupted_as_completed(_fs: Any) -> Any:
        raise KeyboardInterrupt

    def failing_worker(_rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        time.sleep(0.02)
        raise err_wait

    with monkeypatch.context() as scoped:
        scoped.setattr(batch_classify, "as_completed", interrupted_as_completed)
        with pytest.raises(push_timeout.ObservationCleanupError) as exc_info:
            with batch_classify.cleanup_error_scope(retained_wait.append):
                batch_classify.classify_records_bounded(
                    [_record("wt-0"), _record("wt-1")],
                    None,
                    repo=_repo(),
                    active_paths=set(),
                    classify_one=failing_worker,
                    max_workers=2,
                )
    assert exc_info.value is err_wait
    assert err_wait in retained_wait

    # 2. Failure during executor.submit() AFTER the work item was already queued
    # (without its Future ever entering `pending`) still retains its cleanup error.
    err_first = _make_err("submit-first")
    err_unreturned = _make_err("submit-queued-before-raise")
    retained_submit: list[push_timeout.ObservationCleanupError] = []
    orig_submit = ThreadPoolExecutor.submit
    submit_count = 0
    wt0_entered = threading.Event()
    wt1_entered = threading.Event()
    release_workers = threading.Event()

    def flaky_submit(self: ThreadPoolExecutor, fn: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal submit_count
        submit_count += 1
        fut = orig_submit(self, fn, *args, **kwargs)
        if submit_count == 2:
            # Wait deterministically until both workers have entered submit_worker
            # so shutdown(cancel_futures=True) cannot race ahead of wt-1 starting.
            assert wt0_entered.wait(timeout=5.0)
            assert wt1_entered.wait(timeout=5.0)
            release_workers.set()
            raise RuntimeError("thread-start-failed")
        return fut

    def submit_worker(rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        if rec.worktree_id == "wt-0":
            wt0_entered.set()
        else:
            wt1_entered.set()
        assert release_workers.wait(timeout=5.0)
        raise err_first if rec.worktree_id == "wt-0" else err_unreturned

    with monkeypatch.context() as scoped:
        scoped.setattr(ThreadPoolExecutor, "submit", flaky_submit)
        with pytest.raises(push_timeout.ObservationCleanupError) as exc_info2:
            with batch_classify.cleanup_error_scope(retained_submit.append):
                batch_classify.classify_records_bounded(
                    [_record("wt-0"), _record("wt-1"), _record("wt-2")],
                    None,
                    repo=_repo(),
                    active_paths=set(),
                    classify_one=submit_worker,
                    max_workers=2,
                )
    assert exc_info2.value in (err_first, err_unreturned)
    assert set(retained_submit) == {err_first, err_unreturned}

    # 3. KeyboardInterrupt during executor.shutdown() join still finishes joining
    # the active worker and hands off its ObservationCleanupError before escaping.
    err_join = _make_err("shutdown-join-interrupt")
    retained_join: list[push_timeout.ObservationCleanupError] = []
    orig_shutdown = ThreadPoolExecutor.shutdown
    shutdown_calls = 0

    def interrupted_shutdown(
        self: ThreadPoolExecutor, wait: bool = True, *, cancel_futures: bool = False,
    ) -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        if shutdown_calls == 1:
            raise KeyboardInterrupt
        orig_shutdown(self, wait=wait, cancel_futures=cancel_futures)

    def join_worker(_rec: tracking.WorktreeRecord, **_kwargs: Any) -> git_ops.WorktreeStateInfo:
        time.sleep(0.02)
        raise err_join

    with monkeypatch.context() as scoped:
        scoped.setattr(ThreadPoolExecutor, "shutdown", interrupted_shutdown)
        with pytest.raises(push_timeout.ObservationCleanupError) as exc_info3:
            with batch_classify.cleanup_error_scope(retained_join.append):
                batch_classify.classify_records_bounded(
                    [_record("wt-0"), _record("wt-1")],
                    None,
                    repo=_repo(),
                    active_paths=set(),
                    classify_one=join_worker,
                    max_workers=2,
                )
    assert shutdown_calls == 2
    assert exc_info3.value is err_join
    assert retained_join == [err_join]
