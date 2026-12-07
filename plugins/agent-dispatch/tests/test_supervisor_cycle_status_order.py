from __future__ import annotations

import os
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from agent_dispatch.supervisor_daemon import SupervisorDaemon
from agent_dispatch.supervisor_reconcile import BoundedReconciliation


class StatusPublisher(BoundedReconciliation):
    _progress_executor: ThreadPoolExecutor | None
    _progress_future: Future[None] | None
    _progress_worker_active: bool
    _cycle_status_executor: ThreadPoolExecutor | None
    _cycle_status_future: Future[None] | None
    _cycle_status_worker_active: bool
    _runtime_status_latest: tuple[Any, Callable[[Any], None], int] | None
    _progress_latest: dict[str, Any] | None
    _progress_cache: dict[str, Any] | None
    _status_callback: Any
    _status_latest: Any
    _status_start_latest: Any
    _cycle_status_events: deque[
        tuple[int, Literal["start", "failure"], Callable[[int], None]]
    ]
    _cycle_count: int
    _cycle_start_latest: tuple[int, float] | None
    _first_cycle_failed: bool
    _first_cycle_completed: bool
    _probe_inflight: set[Future[Any]]
    _companion_controller: Any
    _progress_callback: Callable[[dict[str, Any]], None] | None
    _phase_name: str
    _progress_warning_after: dict[str, float]
    clock: Callable[[], float]

    def __init__(self) -> None:
        self._progress_lock = Lock()
        self._progress_executor: ThreadPoolExecutor | None = None
        self._progress_future: Future[None] | None = None
        self._progress_worker_active = False
        self._cycle_status_executor: ThreadPoolExecutor | None = None
        self._cycle_status_future: Future[None] | None = None
        self._cycle_status_worker_active = False
        self._progress_latest: dict[str, Any] | None = None
        self._progress_cache: dict[str, Any] | None = None
        self._status_callback = None
        self._status_latest = None
        self._runtime_status_latest = None
        self._status_start_latest = None
        self._cycle_status_events = deque(maxlen=2)
        self._cycle_count = 0
        self._cycle_start_latest = None
        self._first_cycle_failed = False
        self._first_cycle_completed = False
        self._probe_inflight: set[Future[Any]] = set()
        self._companion_controller = None
        self._progress_callback = None
        self._phase_name = "idle"
        self._progress_warning_after: dict[str, float] = {}
        self.clock: Callable[[], float] = time.time

    def shutdown_workers(self) -> None:
        for executor in (self._progress_executor, self._cycle_status_executor):
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)


def test_failure_publication_follows_its_queued_cycle_start() -> None:
    publisher = StatusPublisher()
    start_entered = Event()
    release_start = Event()
    events: list[tuple[str, int]] = []

    def publish_start(cycle_id: int, started_at: float) -> None:
        assert started_at == 1.0
        assert publisher.first_cycle_failed is False
        events.append(("start", cycle_id))
        start_entered.set()
        assert release_start.wait(2)

    def publish_failure(cycle_id: int) -> None:
        events.append(("failure", cycle_id))

    try:
        publisher.queue_cycle_start(1, 1.0, publish_start)
        assert start_entered.wait(1)
        publisher.queue_cycle_failure(1, publish_failure)
        release_start.set()
        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)
        assert events == [("start", 1), ("failure", 1)]
    finally:
        release_start.set()
        publisher.shutdown_workers()


def test_blocked_cycle_publication_is_bounded_and_pairs_latest_completion() -> None:
    publisher = StatusPublisher()
    start_entered = Event()
    release_start = Event()
    events: list[tuple[str, int, Any]] = []

    def publish_start(cycle_id: int, started_at: float) -> None:
        events.append(("start", cycle_id, (started_at, publisher.first_cycle_failed)))
        if cycle_id == 1:
            start_entered.set()
            assert release_start.wait(2)

    def publish_failure(cycle_id: int) -> None:
        events.append(("failure", cycle_id, None))

    def publish_completion(_summary: Any, cycle_id: int, started_at: float | None) -> None:
        events.append(("complete", cycle_id, started_at))

    try:
        publisher._cycle_count = 1
        publisher.queue_cycle_start(1, 1.0, publish_start)
        assert start_entered.wait(1)
        publisher.queue_cycle_failure(1, publish_failure)
        for cycle_id in range(2, 100):
            publisher._cycle_count = cycle_id
            publisher.queue_cycle_start(cycle_id, float(cycle_id), publish_start)
        with publisher._progress_lock:
            assert len(publisher._cycle_status_events) <= 2
        publisher.queue_final_runtime_status(
            SimpleNamespace(progress={"cycle_id": 99}), publish_completion,
        )
        release_start.set()
        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)
        assert events == [
            ("start", 1, (1.0, False)),
            ("start", 99, (99.0, True)),
            ("complete", 99, 99.0),
        ]
    finally:
        release_start.set()
        publisher.shutdown_workers()


def test_completed_first_cycle_is_published_before_the_next_start() -> None:
    publisher = StatusPublisher()
    start_entered = Event()
    release_start = Event()
    events: list[tuple[str, int, Any]] = []

    def publish_start(cycle_id: int, started_at: float) -> None:
        events.append(("start", cycle_id, started_at))
        if cycle_id == 1:
            start_entered.set()
            assert release_start.wait(2)

    def publish_completion(_summary: Any, cycle_id: int, started_at: float | None) -> None:
        events.append(("complete", cycle_id, started_at))

    try:
        publisher._cycle_count = 1
        publisher.queue_cycle_start(1, 1.0, publish_start)
        assert start_entered.wait(1)
        publisher.queue_final_runtime_status(
            SimpleNamespace(progress={"cycle_id": 1}), publish_completion,
        )
        publisher._cycle_count = 2
        publisher.queue_cycle_start(2, 2.0, publish_start)
        release_start.set()

        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)
        assert events == [
            ("start", 1, 1.0),
            ("complete", 1, 1.0),
            ("start", 2, 2.0),
        ]
        assert publisher._first_cycle_completed is True
        assert publisher.first_cycle_failed is False
    finally:
        release_start.set()
        publisher.shutdown_workers()


def test_cycle_failure_publication_is_independent_of_receipt_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, supervise_cli, supervisor_status_io

    class BlockingController:
        def receipt_operation_progress(self) -> list[dict[str, Any]]:
            receipt_scan_entered.set()
            assert release_receipt_scan.wait(2)
            return []

    monkeypatch.setattr(config, "run_dir", lambda: tmp_path)
    scope = "receipt-progress-failure-publication"
    publisher = StatusPublisher()
    publisher._cycle_count = 1
    publisher.queue_cycle_start(
        1, 1.0,
        lambda cycle_id, started_at: supervise_cli._write_supervisor_cycle_start(
            scope, cycle_id, started_at,
        ),
    )
    status_future = publisher._cycle_status_future
    assert status_future is not None
    status_future.result(timeout=2)

    receipt_scan_entered = Event()
    release_receipt_scan = Event()
    publisher._companion_controller = BlockingController()
    publisher._progress_callback = lambda _snapshot: None
    try:
        publisher._phase("receipt-progress-blocked")
        assert receipt_scan_entered.wait(1)
        publisher.queue_cycle_failure(
            1, lambda cycle_id: supervise_cli._write_supervisor_cycle_failure(scope, cycle_id),
        )
        status_future = publisher._cycle_status_future
        assert status_future is not None
        status_future.result(timeout=1)

        payload, error = supervisor_status_io.read_status(
            supervisor_status_io.runtime_status_path(scope),
        )
        assert error is None and payload is not None
        assert payload["cycle_state"] == "failed"
        assert payload["first_cycle_failed"] is True
        assert supervisor_status_io.first_cycle_pending(payload) is False
        progress_future = publisher._progress_future
        assert progress_future is not None and not progress_future.done()
    finally:
        release_receipt_scan.set()
        publisher.shutdown_workers()


def test_failed_cycle_write_remains_sticky_until_successful_completion() -> None:
    publisher = StatusPublisher()
    start_written = Event()
    failure_attempted = Event()
    events: list[tuple[str, int, Any]] = []

    def publish_start(cycle_id: int, started_at: float) -> None:
        events.append(("start", cycle_id, (started_at, publisher.first_cycle_failed)))
        if cycle_id == 1:
            start_written.set()

    def fail_write(cycle_id: int) -> None:
        failure_attempted.set()
        raise OSError("fixture failure")

    def publish_completion(_summary: Any, cycle_id: int, started_at: float | None) -> None:
        events.append(("complete", cycle_id, started_at))

    try:
        publisher._cycle_count = 1
        publisher.queue_cycle_start(1, 1.0, publish_start)
        assert start_written.wait(1)
        publisher.queue_cycle_failure(1, fail_write)
        assert failure_attempted.wait(1)
        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)

        publisher._cycle_count = 2
        publisher.queue_cycle_start(2, 2.0, publish_start)
        publisher.queue_final_runtime_status(
            SimpleNamespace(progress={"cycle_id": 2}), publish_completion,
        )
        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)
        assert events == [
            ("start", 1, (1.0, False)),
            ("start", 2, (2.0, True)),
            ("complete", 2, 2.0),
        ]
        assert publisher._first_cycle_completed is True
        assert publisher._first_cycle_failed is False
    finally:
        publisher.shutdown_workers()


def test_failure_status_write_retries_once_after_io_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import config, supervise_cli, supervisor_status_io

    monkeypatch.setattr(config, "run_dir", lambda: tmp_path)
    scope = "failure-status-retry"
    supervise_cli._write_supervisor_cycle_start(scope, 1, 1.0)
    status_path = supervisor_status_io.runtime_status_path(scope)
    original_replace = os.replace
    replace_calls = 0

    def fail_first_replace(source: Any, destination: Any) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            raise OSError("transient status replacement failure")
        original_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_first_replace)
    publisher = StatusPublisher()
    publisher._cycle_count = 1

    def publish_failure(cycle_id: int) -> None:
        supervise_cli._write_supervisor_cycle_failure(scope, cycle_id)

    try:
        publisher.queue_cycle_failure(1, publish_failure)
        future = publisher._cycle_status_future
        assert future is not None
        future.result(timeout=2)
        payload, error = supervisor_status_io.read_status(status_path)
        assert error is None and payload is not None
        assert payload["first_cycle_failed"] is True
        assert replace_calls == 2
    finally:
        publisher.shutdown_workers()


def test_supervisor_daemon_passes_the_failed_cycle_id_to_its_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import diagnostic_logs, supervisor_retirement

    daemon = SupervisorDaemon(SimpleNamespace(), "fixture")

    def clear_governance(_checkpoint: str) -> None:
        return None

    def fail_reconcile() -> Any:
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(diagnostic_logs, "maintain_file_logging", lambda: None)
    monkeypatch.setattr(daemon, "_recheck_governance", clear_governance)
    monkeypatch.setattr(daemon, "reconcile_once", fail_reconcile)
    monkeypatch.setattr(supervisor_retirement, "finish_serving", lambda *_args, **_kwargs: None)
    failures: list[int] = []

    def record_failure(cycle_id: int) -> None:
        failures.append(cycle_id)

    assert daemon.serve(
        once=True, single_instance=False, on_cycle_failure=record_failure,
    ) == 0
    assert failures == [1]


def test_failure_callback_error_does_not_prevent_connection_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import diagnostic_logs, supervisor_retirement

    daemon = SupervisorDaemon(SimpleNamespace(), "fixture")
    reconnected: list[bool] = []
    failures: list[int] = []

    def clear_governance(_checkpoint: str) -> None:
        return None

    def fail_reconcile() -> Any:
        raise ConnectionResetError("fixture connection failure")

    def reconnect() -> bool:
        reconnected.append(True)
        return True

    def fail_status(cycle_id: int) -> None:
        failures.append(cycle_id)
        raise OSError("fixture status write failure")

    monkeypatch.setattr(diagnostic_logs, "maintain_file_logging", lambda: None)
    monkeypatch.setattr(daemon, "_recheck_governance", clear_governance)
    monkeypatch.setattr(daemon, "reconcile_once", fail_reconcile)
    monkeypatch.setattr(daemon, "_reconnect", reconnect)
    monkeypatch.setattr(supervisor_retirement, "finish_serving", lambda *_args, **_kwargs: None)

    assert daemon.serve(
        once=True, single_instance=False, on_cycle_failure=fail_status,
    ) == 0
    assert failures == [1]
    assert reconnected == [True]
