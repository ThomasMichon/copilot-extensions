"""Regression coverage for cycle-status barriers during self-update."""

import threading
import time
from pathlib import Path

import pytest

from agent_dispatch import supervisor_daemon
from agent_dispatch.supervisor_daemon import SupervisorDaemon
from tests.test_supervisor_daemon import FakeClient, FakeLauncher, FakeLock, _reg


@pytest.mark.parametrize("native_restart", [False, True])
def test_cycle_status_barrier_keeps_singleton_for_both_handoffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_restart: bool,
) -> None:
    entered, release = threading.Event(), threading.Event()
    launcher = FakeLauncher()  # type: ignore[no-untyped-call]
    lock = FakeLock(granted=True)
    client = FakeClient([_reg("unit", machine="host")])
    spawned: list[tuple[object, ...]] = []
    restarted: list[str] = []
    native_unit = "fixture-native-unit" if native_restart else None

    def spawn(*args: object) -> None:
        spawned.append(args)

    daemon = SupervisorDaemon(
        client, "host", launcher=launcher, lock=lock,
        self_update_enabled=True,
        self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path,
        self_update_stale_target=lambda *_: tmp_path / "next",
        self_update_spawn=spawn,
    )

    def request_restart(_daemon: SupervisorDaemon, unit: str) -> None:
        restarted.append(unit)

    monkeypatch.setattr(supervisor_daemon, "native_restart_unit", lambda: native_unit)
    monkeypatch.setattr(supervisor_daemon, "request_native_restart", request_restart)
    monkeypatch.setattr(supervisor_daemon, "_SHUTDOWN_GRACE_SECONDS", 0.05)
    daemon._progress_callback = lambda _frame: None

    def publish_cycle_start(_cycle_id: int, _started_at: float) -> None:
        entered.set()
        assert release.wait(3)

    try:
        assert daemon.acquire_singleton()
        assert daemon.reconcile_once().started == ["unit"]
        process = launcher.proc_for("unit")
        daemon._cycle_count = 1
        daemon.queue_cycle_start(1, time.time(), publish_cycle_start)
        assert entered.wait(1)
        status_future = daemon._cycle_status_future
        assert status_future is not None and not status_future.done()

        assert daemon._maybe_self_update() is False
        assert not process.terminated
        assert "unit" in daemon._units
        assert not lock.released
        assert spawned == [] and restarted == []
        assert daemon._self_update_last_spawn is None

        release.set()
        status_future.result(timeout=2)
        daemon._self_update_last_check = 0
        assert daemon._maybe_self_update() is True
        assert process.terminated and lock.released
        assert daemon._self_update_last_spawn is not None
        if native_restart:
            assert spawned == [] and restarted == [native_unit]
        else:
            assert len(spawned) == 1 and restarted == []
    finally:
        release.set()
        daemon.shutdown()
