"""Regression tests for bounded roster wait on normal busy Windows observations."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import failure_telemetry, git_ops, push_timeout, worktrees_producer
from agent_worktrees.status_segment_cache import _StatusSegmentCache
from agent_worktrees.worktrees_projection_index import ProjectionUnavailable
from agent_worktrees.worktrees_runtime import WorktreesRuntime


class _RecordingRuntime(WorktreesRuntime):
    def __init__(self) -> None:
        self.failures: list[tuple[str, Exception]] = []
        self.store = cast(Any, None)

    def publication_epoch(
        self, project: str | None = None,
    ) -> tuple[str, int, int] | tuple[str, int, int, int]:
        return (project or "A", 1, 1)

    def snapshot_project_epochs(self) -> dict[str, int]:
        return {}

    def publication_failed(self, project: str, error: Exception) -> None:
        self.failures.append((project, error))


@pytest.fixture
def windows_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _StatusSegmentCache:
    anchor = tmp_path / "repo"
    anchor.mkdir()
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: True, raising=False)
    monkeypatch.setattr(cfg, "project_name", lambda: "A")
    monkeypatch.setattr(cfg, "project_dir", lambda project: tmp_path / project)
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *_a, **_k: SimpleNamespace(default_repo=SimpleNamespace(anchor=str(anchor))),
    )
    return _StatusSegmentCache(15)


def test_roster_waits_for_normal_inflight_observation_and_publishes(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    entered = threading.Event()
    release = threading.Event()
    telemetry: list[tuple[str, str]] = []
    published: list[str] = []

    def record_telemetry(stage: str, reason: str, **_k: object) -> bool:
        telemetry.append((stage, reason))
        return True

    def record_publish(_rt: object, project: str, **_k: object) -> int:
        published.append(project)
        return 4

    monkeypatch.setattr(failure_telemetry, "emit_daemon_failure", record_telemetry)
    monkeypatch.setattr(worktrees_producer, "_publish_active_project", record_publish)

    def inflight_fetch() -> str:
        entered.set()
        assert release.wait(5.0)
        return "done"

    wt1_path = str(tmp_path / "repo" / "wt1")
    worker = threading.Thread(
        target=lambda: windows_owner.run_observation("A", anchor, wt1_path, inflight_fetch),
    )
    worker.start()
    try:
        assert entered.wait(5.0)
        # Release the in-flight normal observation shortly after roster starts waiting.
        releaser = threading.Timer(0.08, release.set)
        releaser.start()
        runtime = _RecordingRuntime()
        count = worktrees_producer.publish_active_project(runtime, cleanup_owner=windows_owner)
        releaser.join(5.0)
    finally:
        release.set()
        worker.join(5.0)

    assert count == 4
    assert published == ["A"]
    assert runtime.failures == []
    assert telemetry == []
    assert windows_owner.observation_counts() == (0, 0)


def test_background_sweep_yields_to_waiting_priority_roster_publisher(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    wt1_entered = threading.Event()
    wt1_release = threading.Event()
    order: list[str] = []

    def record_roster(_rt: object, project: str, **_k: object) -> int:
        order.append("roster")
        return 1

    monkeypatch.setattr(worktrees_producer, "_publish_active_project", record_roster)

    def background_sweep() -> None:
        def wt1() -> None:
            order.append("wt1")
            wt1_entered.set()
            assert wt1_release.wait(5.0)

        windows_owner.run_observation("A", anchor, str(tmp_path / "repo" / "wt1"), wt1)
        # Second background worktree must observe priority waiter and yield before running.
        if not windows_owner.observation_blocked("A"):
            wt2_path = str(tmp_path / "repo" / "wt2")
            windows_owner.run_observation("A", anchor, wt2_path, lambda: order.append("wt2"))

    worker = threading.Thread(target=background_sweep)
    worker.start()
    try:
        assert wt1_entered.wait(5.0)
        # Wait until roster registers as a priority waiter, then release wt1.
        def release_when_waiting() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if windows_owner._has_priority_waiter("A"):
                    wt1_release.set()
                    return
                time.sleep(0.01)
            wt1_release.set()

        watcher = threading.Thread(target=release_when_waiting)
        watcher.start()
        runtime = _RecordingRuntime()
        assert worktrees_producer.publish_active_project(runtime, cleanup_owner=windows_owner) == 1
        watcher.join(5.0)
    finally:
        wt1_release.set()
        worker.join(5.0)

    assert order[:2] == ["wt1", "roster"]
    assert runtime.failures == []


def test_should_yield_runs_outside_cache_lock_while_priority_waiter_is_registered(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    monkeypatch.setattr(
        worktrees_producer,
        "_publish_active_project",
        lambda _rt, _project, **_k: 2,
    )
    ticket = windows_owner.begin_observation("A", anchor, str(tmp_path / "repo" / "wt1"))
    finished_during_recheck = threading.Event()
    saw_priority_waiter: list[bool] = []

    def recheck_releasing_ticket_from_other_thread() -> None:
        if finished_during_recheck.is_set():
            return
        # Acquire the cache lock from a separate thread while should_yield() is executing;
        # would deadlock if should_yield() ran while holding windows_owner._lock.
        def finisher() -> None:
            saw_priority_waiter.append(windows_owner.observation_blocked("A"))
            windows_owner.finish_observation(ticket)
            finished_during_recheck.set()

        t = threading.Thread(target=finisher)
        t.start()
        t.join(5.0)
        assert finished_during_recheck.is_set(), "should_yield held the shared cache lock"

    runtime = _RecordingRuntime()
    try:
        count = worktrees_producer.publish_active_project(
            runtime,
            cleanup_owner=windows_owner,
            publication_recheck=recheck_releasing_ticket_from_other_thread,
        )
    finally:
        windows_owner.finish_observation(ticket)

    assert count == 2
    assert saw_priority_waiter == [True]
    assert runtime.failures == []


def test_retained_cleanup_during_wait_wakes_immediately_as_project_cleanup_pending(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    entered = threading.Event()
    fail_now = threading.Event()
    telemetry: list[tuple[str, str]] = []
    worker_errors: list[BaseException] = []

    def record_telemetry(stage: str, reason: str, **_k: object) -> bool:
        telemetry.append((stage, reason))
        return True

    monkeypatch.setattr(failure_telemetry, "emit_daemon_failure", record_telemetry)
    monkeypatch.setattr(
        worktrees_producer,
        "_publish_active_project",
        lambda *_a, **_k: pytest.fail("must not gather after retained cleanup"),
    )

    class _UnsettledCleanup(push_timeout.ObservationCleanupError):
        def try_settle(self) -> bool:
            return False

    def failing_obs() -> NoReturn:
        entered.set()
        assert fail_now.wait(5.0)
        raise _UnsettledCleanup("observation cleanup was not confirmed")

    def run_worker() -> None:
        try:
            windows_owner.run_observation("A", anchor, str(tmp_path / "repo" / "wt1"), failing_obs)
        except push_timeout.ObservationCleanupError as exc:
            worker_errors.append(exc)

    worker = threading.Thread(target=run_worker)
    worker.start()
    try:
        assert entered.wait(5.0)
        trigger = threading.Timer(0.06, fail_now.set)
        trigger.start()
        started = time.monotonic()
        runtime = _RecordingRuntime()
        with pytest.raises(
            push_timeout.ObservationCleanupPending, match="project cleanup pending",
        ):
            worktrees_producer.publish_active_project(runtime, cleanup_owner=windows_owner)
        elapsed = time.monotonic() - started
        trigger.join(5.0)
    finally:
        fail_now.set()
        worker.join(5.0)

    assert elapsed < 3.0
    assert len(worker_errors) == 1
    assert telemetry == [("roster_publish", "project_cleanup_pending")]
    assert windows_owner.observation_counts() == (0, 1)


def test_stalled_normal_observation_times_out_as_lock_busy_not_cleanup_pending(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    telemetry: list[tuple[str, str]] = []
    monkeypatch.setattr(worktrees_producer, "_ROSTER_BUSY_WAIT_SECONDS", 0.08)
    def record_telemetry(stage: str, reason: str, **_k: object) -> bool:
        telemetry.append((stage, reason))
        return True

    monkeypatch.setattr(failure_telemetry, "emit_daemon_failure", record_telemetry)
    monkeypatch.setattr(
        worktrees_producer,
        "_publish_active_project",
        lambda *_a, **_k: pytest.fail("must not gather while scope stays busy"),
    )

    ticket = windows_owner.begin_observation("A", anchor, str(tmp_path / "repo" / "wt1"))
    try:
        runtime = _RecordingRuntime()
        with pytest.raises(push_timeout.ObservationCleanupPending, match="Git observation busy"):
            worktrees_producer.publish_active_project(runtime, cleanup_owner=windows_owner)
    finally:
        windows_owner.finish_observation(ticket)

    assert telemetry == [("roster_publish", "lock_busy")]
    assert len(runtime.failures) == 1
    assert windows_owner.observation_counts() == (0, 0)


def test_closing_admission_and_recheck_yield_wake_waiting_roster_promptly(
    windows_owner: _StatusSegmentCache, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = str(tmp_path / "repo")
    ticket = windows_owner.begin_observation("A", anchor, str(tmp_path / "repo" / "wt1"))
    try:
        # 1. Lifecycle priority via content_admitted interrupts wait promptly
        #    without repeatedly invoking full governance recheck every 250ms.
        recheck_calls = 0

        def count_recheck() -> None:
            nonlocal recheck_calls
            recheck_calls += 1

        admitted = threading.Event()
        admitted.set()
        trigger = threading.Timer(0.35, admitted.clear)
        trigger.start()
        runtime = _RecordingRuntime()
        started = time.monotonic()
        with pytest.raises(ProjectionUnavailable, match="lifecycle priority"):
            worktrees_producer.publish_active_project(
                runtime,
                cleanup_owner=windows_owner,
                content_admitted=admitted.is_set,
                publication_recheck=count_recheck,
            )
        elapsed = time.monotonic() - started
        trigger.join(5.0)
        assert elapsed < 2.0
        assert recheck_calls == 1

        # 2. Immediate publication_recheck deferral still interrupts before waiting.
        def yield_immediately() -> None:
            raise ProjectionUnavailable("current-roster publication yielded to lifecycle priority")

        started = time.monotonic()
        with pytest.raises(ProjectionUnavailable, match="lifecycle priority"):
            worktrees_producer.publish_active_project(
                runtime, cleanup_owner=windows_owner, publication_recheck=yield_immediately,
            )
        assert time.monotonic() - started < 2.0

        # 3. close_observation_admission wakes a waiting roster publisher promptly.
        closer = threading.Timer(0.06, windows_owner.close_observation_admission)
        closer.start()
        started = time.monotonic()
        with pytest.raises(
            push_timeout.ObservationCleanupPending, match="observation scope is not settled",
        ):
            worktrees_producer.publish_active_project(runtime, cleanup_owner=windows_owner)
        elapsed = time.monotonic() - started
        closer.join(5.0)
        assert elapsed < 2.0
    finally:
        windows_owner.finish_observation(ticket)
