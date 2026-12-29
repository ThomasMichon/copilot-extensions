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


def test_producer_helper_respects_monkeypatched_classify_records_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [_record("wt-1"), _record("wt-2")]
    patched_calls: list[list[str]] = []

    def original_live(*_args: Any, **_kwargs: Any) -> dict[str, git_ops.WorktreeStateInfo]:
        raise AssertionError("should have used parallel path when unpatched")

    def patched_live(
        recs: list[tracking.WorktreeRecord], *_args: Any, **_kwargs: Any,
    ) -> dict[str, git_ops.WorktreeStateInfo]:
        patched_calls.append([r.worktree_id for r in recs])
        return {r.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED) for r in recs}

    monkeypatch.setattr(batch_classify, "_ORIGINAL_CLASSIFY_LIVE", original_live)
    fake_core = SimpleNamespace(
        _classify_records_live=patched_live,
        _build_active_paths=lambda *_: set(),
        _classify_one_record=lambda *_, **__: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP),
    )

    out = batch_classify.classify_records_for_producer(
        fake_core, records, None, repo=_repo(),
    )
    assert patched_calls == [["wt-1", "wt-2"]]
    assert out["wt-1"].state == git_ops.WorktreeState.COMPLETED
