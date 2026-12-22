"""Regression tests for startup indeterminate cycle retry backoff."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from agent_dispatch.companion import CompanionIndeterminate
from agent_dispatch.pool_source_snapshot import DeclarationRead
from agent_dispatch.supervisor_daemon import SupervisorDaemon


class _Lock:
    def __init__(self, granted: bool = True) -> None:
        self.granted = granted
        self.released = False

    def acquire(self) -> bool:
        return self.granted

    def release(self) -> None:
        self.released = True


class _NoopLauncher:
    def launch(self, _reg: dict[str, Any], _cmd: list[str]) -> Any:
        raise AssertionError("no unit should be launched in this fixture")


class _StubClient:
    def __init__(self) -> None:
        self.closed = False

    def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def list_pool_overrides(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def close(self) -> None:
        self.closed = True


def test_serve_retries_startup_indeterminate_cycle_promptly_then_restores_poll_interval(
    tmp_path: Path,
) -> None:
    """Pre-readiness CompanionIndeterminate retries promptly (1s) so cycle 2
    finishes inside the readiness window, while post-readiness indeterminate
    cycles preserve steady-state poll_interval."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    cycles = [0]
    completed: list[int] = []
    failed: list[int] = []

    class _StartupIndeterminateClient(_StubClient):
        def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
            cycles[0] += 1
            if cycles[0] == 1:
                raise CompanionIndeterminate("declaration discovery pending")
            if cycles[0] == 2:
                return []
            raise CompanionIndeterminate("post-readiness transient blip")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0

    def on_cycle(_summary: Any) -> None:
        completed.append(cycles[0])

    def on_cycle_failure(cycle_id: int) -> None:
        failed.append(cycle_id)

    def stop_on_fourth_cycle(duration: float) -> None:
        current_sleep[0] += duration
        if cycles[0] >= 3 and current_sleep[0] >= 30.0:
            cycle_sleeps.append(current_sleep[0])
            raise KeyboardInterrupt()

    daemon = SupervisorDaemon(
        _StartupIndeterminateClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=30.0,
        sleep=stop_on_fourth_cycle,
    )
    assert daemon.serve(
        once=False,
        on_cycle_start=on_cycle_start,
        on_cycle=on_cycle,
        on_cycle_failure=on_cycle_failure,
    ) == 0
    assert failed == [1, 3]
    assert completed == [2]
    assert cycle_sleeps == [1.0, 30.0, 30.0]


def test_serve_backs_off_repeated_startup_indeterminate_cycles_to_poll_interval(
    tmp_path: Path,
) -> None:
    """Persistent startup CompanionIndeterminate cycles back off exponentially
    (1s, 2s, 4s, 8s, 16s, 30s) rather than spinning indefinitely."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    cycles = [0]

    class _AlwaysIndeterminateClient(_StubClient):
        def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
            cycles[0] += 1
            raise CompanionIndeterminate("persistent discovery pending")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if cycles[0] >= 6:
            raise KeyboardInterrupt()

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _AlwaysIndeterminateClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=30.0,
        sleep=track_sleep,
    )
    assert daemon.serve(once=False, on_cycle_start=on_cycle_start) == 0
    assert cycle_sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_cold_start_declaration_timeout_harvests_on_cycle_two_without_30s_stall(
    tmp_path: Path,
) -> None:
    """End-to-end cold-start sequence: cycle 1 hits declarations:pending at the
    bounded call budget, retries after 1s (not 30s), and cycle 2 harvests the
    in-flight declaration future and completes readiness."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    release_declarations = threading.Event()
    declared_finished = threading.Event()
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    failed: list[int] = []
    completed: list[int] = []

    def slow_cold_declarations() -> DeclarationRead:
        release_declarations.wait(timeout=5.0)
        declared_finished.set()
        return DeclarationRead(declarations=(), complete=True)

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0

    def on_cycle_failure(cycle_id: int) -> None:
        failed.append(cycle_id)
        # Allow the cold-start declaration read to finish right after cycle 1 times out.
        release_declarations.set()

    def on_cycle(_summary: Any) -> None:
        completed.append(daemon._cycle_count)

    def bounded_sleep(duration: float) -> None:
        current_sleep[0] += duration
        if failed and not completed:
            declared_finished.wait(timeout=5.0)
            time.sleep(0.02)
        if completed:
            cycle_sleeps.append(current_sleep[0])
            raise KeyboardInterrupt()

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        declared_source=slow_cold_declarations,
        overrides_source=lambda: {},
        poll_interval=30.0,
        reconcile_call_budget=0.5,
        sleep=bounded_sleep,
    )
    assert daemon.serve(
        once=False,
        on_cycle_start=on_cycle_start,
        on_cycle=on_cycle,
        on_cycle_failure=on_cycle_failure,
    ) == 0
    assert failed == [1]
    assert completed == [2]
    assert cycle_sleeps[0] == 1.0


def test_serve_resets_startup_indeterminate_streak_on_non_indeterminate_error(
    tmp_path: Path,
) -> None:
    """A startup CompanionIndeterminate followed by non-connection errors must
    reset the startup streak and restore the configured poll_interval."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    cycles = [0]

    class _MixedFailureClient(_StubClient):
        def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
            cycles[0] += 1
            if cycles[0] == 1:
                raise CompanionIndeterminate("declaration discovery pending")
            raise RuntimeError("persistent non-connection failure")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if cycles[0] >= 3:
            raise KeyboardInterrupt()

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _MixedFailureClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=30.0,
        sleep=track_sleep,
    )
    assert daemon.serve(once=False, on_cycle_start=on_cycle_start) == 0
    assert cycle_sleeps == [1.0, 30.0, 30.0]


def test_serve_startup_indeterminate_backoff_reaches_poll_interval_above_64s(
    tmp_path: Path,
) -> None:
    """Startup indeterminate backoff must reach configured intervals > 64s (e.g. 120s)."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    cycles = [0]

    class _AlwaysIndeterminateClient(_StubClient):
        def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
            cycles[0] += 1
            raise CompanionIndeterminate("persistent discovery pending")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if cycles[0] >= 9:
            raise KeyboardInterrupt()

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _AlwaysIndeterminateClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        poll_interval=120.0,
        sleep=track_sleep,
    )
    assert daemon.serve(once=False, on_cycle_start=on_cycle_start) == 0
    assert cycle_sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 120.0, 120.0]


def test_serve_clears_reconnect_streak_before_startup_indeterminate_backoff(
    tmp_path: Path,
) -> None:
    """A startup connection error that reconnects followed by repeated
    CompanionIndeterminate cycles must clear stale reconnect_streak so
    startup-indeterminate exponential backoff is not pinned at 1s."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    cycles = [0]

    class _ReconnectThenIndeterminateClient(_StubClient):
        def list_registrations(self, **_kwargs: Any) -> list[dict[str, Any]]:
            cycles[0] += 1
            if cycles[0] == 1:
                raise ConnectionRefusedError("transient cutover blip")
            raise CompanionIndeterminate("persistent discovery pending")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if cycles[0] >= 5:
            raise KeyboardInterrupt()

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _ReconnectThenIndeterminateClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        client_factory=_ReconnectThenIndeterminateClient,
        poll_interval=30.0,
        sleep=track_sleep,
    )
    assert daemon.serve(once=False, on_cycle_start=on_cycle_start) == 0
    # Cycle 1 reconnects (1s); Cycles 2..5 back off 1s, 2s, 4s, 8s instead of sticking at 1s.
    assert cycle_sleeps == [1.0, 1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize("watching", [False, True])
def test_serve_wakes_promptly_from_long_startup_backoff_when_inflight_discovery_completes(
    tmp_path: Path,
    watching: bool,
) -> None:
    """When cold declaration discovery finishes partway through a long startup
    indeterminate backoff (e.g. 8s/16s/31s), serve() wakes promptly to harvest
    the completed future instead of sleeping past ensure_supervisor's deadline,
    both in _sleep_checking_retire (watching=False) and in wait_or_handoff's
    self-update watcher loop (watching=True), without spinning on an
    already-completed prefetched overrides future."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    release_declarations = threading.Event()
    released_at: list[float] = []
    failed: list[int] = []
    completed: list[int] = []
    completed_at: list[float] = []

    def slow_cold_declarations() -> DeclarationRead:
        release_declarations.wait(timeout=15.0)
        return DeclarationRead(declarations=(), complete=True)

    def on_cycle_failure(cycle_id: int) -> None:
        failed.append(cycle_id)
        if cycle_id == 4:
            # Release cold declarations 0.2s into Cycle 4's 8.0s backoff sleep.
            def _release_later() -> None:
                time.sleep(0.2)
                released_at.append(time.monotonic())
                release_declarations.set()

            threading.Thread(target=_release_later, daemon=True).start()

    def on_cycle(_summary: Any) -> None:
        completed.append(daemon._cycle_count)
        completed_at.append(time.monotonic())
        raise KeyboardInterrupt()

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        declared_source=slow_cold_declarations,
        overrides_source=lambda: {},
        poll_interval=30.0,
        reconcile_call_budget=0.15,
        self_update_enabled=watching,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_a: None,
    )
    assert daemon.self_update_enabled is watching
    try:
        assert daemon.serve(
            once=False,
            on_cycle=on_cycle,
            on_cycle_failure=on_cycle_failure,
        ) == 0
    finally:
        release_declarations.set()

    assert failed == [1, 2, 3, 4]
    assert completed == [5]
    assert len(released_at) == 1 and len(completed_at) == 1
    # Woke promptly on discovery completion rather than sleeping the full 8.0s backoff.
    assert completed_at[0] - released_at[0] < 2.0


def test_serve_keeps_exponential_backoff_when_inflight_discovery_remains_stuck(
    tmp_path: Path,
) -> None:
    """When cold declaration discovery never finishes (genuinely stuck) even
    while prefetched overrides completes immediately, serve() preserves full
    exponential backoff (1s, 2s, 4s, 8s, 16s, 30s) without spinning."""
    import threading

    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    release_stuck = threading.Event()
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    failed: list[int] = []

    def stuck_declarations() -> DeclarationRead:
        release_stuck.wait(timeout=10.0)
        return DeclarationRead(declarations=(), complete=True)

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if len(failed) >= 6:
            raise KeyboardInterrupt()

    def on_cycle_failure(cycle_id: int) -> None:
        failed.append(cycle_id)

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        declared_source=stuck_declarations,
        overrides_source=lambda: {},
        poll_interval=30.0,
        reconcile_call_budget=0.05,
        sleep=track_sleep,
    )
    try:
        assert daemon.serve(
            once=False,
            on_cycle_start=on_cycle_start,
            on_cycle_failure=on_cycle_failure,
        ) == 0
    finally:
        release_stuck.set()

    assert failed == [1, 2, 3, 4, 5, 6]
    assert cycle_sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_serve_keeps_exponential_backoff_when_discovery_reader_raises_timeout_error(
    tmp_path: Path,
) -> None:
    """When a discovery reader itself raises TimeoutError immediately, the
    completed future carries that exception and must NOT be added to
    _timed_out_discovery_futures, preserving full exponential backoff."""
    (tmp_path / "daemon-instances").mkdir(exist_ok=True)
    cycle_sleeps: list[float] = []
    current_sleep = [0.0]
    failed: list[int] = []
    observed_wake_sets: list[int] = []

    def failing_declarations() -> DeclarationRead:
        raise TimeoutError("internal reader timeout")

    def on_cycle_start(_cycle_id: int, _started_at: float) -> None:
        if current_sleep[0] > 0:
            cycle_sleeps.append(current_sleep[0])
            current_sleep[0] = 0.0
        if len(failed) >= 4:
            raise KeyboardInterrupt()

    def on_cycle_failure(cycle_id: int) -> None:
        failed.append(cycle_id)
        observed_wake_sets.append(len(daemon._timed_out_discovery_futures))

    def track_sleep(duration: float) -> None:
        current_sleep[0] += duration

    daemon = SupervisorDaemon(
        _StubClient(),
        "host",
        launcher=_NoopLauncher(),
        lock=_Lock(granted=True),
        declared_source=failing_declarations,
        overrides_source=lambda: {},
        poll_interval=30.0,
        reconcile_call_budget=1.0,
        sleep=track_sleep,
    )
    assert daemon.serve(
        once=False,
        on_cycle_start=on_cycle_start,
        on_cycle_failure=on_cycle_failure,
    ) == 0
    assert failed == [1, 2, 3, 4]
    assert observed_wake_sets == [0, 0, 0, 0]
    assert cycle_sleeps == [1.0, 2.0, 4.0, 8.0]

