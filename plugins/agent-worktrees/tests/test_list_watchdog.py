"""Strict-typed unit and real-subprocess tests for list --json watchdog."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    git_ops,
    list_cli,
    list_watchdog,
    reclaim,
    sessions,
    tracking,
    worktrees_client,
)
from agent_worktrees.worktrees_projection_index import ProjectionUnavailable
from agent_worktrees.worktrees_runtime import CONTRACT_VERSION


def test_pipe_closed_detects_closed_reader_without_writing_bytes() -> None:
    r_fd, w_fd = os.pipe()
    try:
        with os.fdopen(w_fd, "wb", buffering=0) as writer:
            assert list_watchdog.pipe_closed(writer) is False
            os.close(r_fd)
            r_fd = -1
            assert list_watchdog.pipe_closed(writer) is True
    finally:
        if r_fd >= 0:
            os.close(r_fd)


def test_list_guard_aborts_on_hard_deadline_in_real_subprocess() -> None:
    code = (
        "import time\n"
        "from agent_worktrees.list_watchdog import list_guard\n"
        "with list_guard(deadline_seconds=0.1, hard_grace_seconds=0.15, "
        "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=False):\n"
        "    time.sleep(30)\n"
    )
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"},
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 124
    assert elapsed < 5.0


def test_list_guard_aborts_when_caller_closes_stdout_pipe_in_real_subprocess() -> None:
    code = (
        "import sys, time\n"
        "from agent_worktrees.list_watchdog import list_guard\n"
        "with list_guard(deadline_seconds=30.0, hard_grace_seconds=15.0, "
        "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=True):\n"
        "    sys.stdout.write('ready\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"},
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        started = time.monotonic()
        proc.stdout.close()
        rc = proc.wait(timeout=5)
        elapsed = time.monotonic() - started
        assert rc == 141
        assert elapsed < 4.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_wait_current_caps_recovery_attempts_and_honors_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import status_monitor_runtime as monitor

    clock = [100.0]
    ensure_calls: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += max(seconds, 5.0)

    def fake_ensure() -> bool:
        ensure_calls.append(clock[0])
        return True

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _s: False)
    monkeypatch.setattr(worktrees_client, "_resident", lambda _req: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(monitor, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(monitor, "_ensure_status_monitor", fake_ensure)

    req: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "project": "demo",
        "worktree_id": None,
        "codename": None,
        "status_filter": None,
        "platform_filter": None,
        "include_missing": False,
    }
    with pytest.raises(ProjectionUnavailable, match="timed out waiting for current roster"):
        worktrees_client._wait_current(req, recover=True, deadline_at=130.0)

    assert len(ensure_calls) == worktrees_client.MAX_WAIT_RECOVERY_ATTEMPTS
    assert clock[0] >= 130.0


def test_wait_current_aborts_immediately_when_stdout_pipe_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import status_monitor_runtime as monitor

    monkeypatch.setattr(list_watchdog, "pipe_closed", lambda _s: True)
    monkeypatch.setattr(
        monitor, "_ensure_status_monitor", lambda: pytest.fail("must not spawn monitor after pipe closed"),
    )

    req: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "project": "demo",
        "worktree_id": None,
        "codename": None,
        "status_filter": None,
        "platform_filter": None,
        "include_missing": False,
    }
    with pytest.raises(BrokenPipeError):
        worktrees_client._wait_current(req, recover=True)


def test_build_list_json_payload_degrades_when_deadline_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = tracking.WorktreeRecord(
        worktree_id="wt-dead-1234",
        branch="worktree/wt-dead-1234",
        worktree_path="/tmp/wt-dead-1234",
        repo="demo",
        machine="host",
        platform="windows",
        status="active",
        started_at="2026-12-18T00:00:00",
        last_resumed_at="2026-12-18T00:00:00",
        resume_count=0,
        title=None,
        completed_at=None,
    )
    args = argparse.Namespace(
        json=True,
        mux_details=True,
        classify=True,
        tracking_status="all",
        include_other_platforms=True,
        all=True,
        profile_assignment_history=False,
        not_final=False,
    )

    monkeypatch.setattr(sessions, "mux_status_for_display", lambda _ids: pytest.fail("mux probe should be skipped"))
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda _recs: pytest.fail("session scan should be skipped"))
    monkeypatch.setattr(list_cli, "_classify_records", lambda *a, **k: pytest.fail("git classify should be skipped"))
    monkeypatch.setattr(reclaim, "bare_orphan_worktree_ids", lambda: pytest.fail("reclaim should be skipped"))
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: pytest.fail("bridge probe should be skipped"))
    # Verify non-Windows platforms also skip stamping cached state on deadline degradation.
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    from agent_worktrees.picker_support import data_local

    monkeypatch.setattr(
        data_local, "_stamp_from_raw", lambda *_a, **_k: pytest.fail("must not stamp degraded rows"),
    )

    expired = list_watchdog.ListDeadline(deadline=time.monotonic() - 1.0)
    payload = list_cli._build_list_json_payload(args, [rec], deadline=expired)

    assert len(payload["worktrees"]) == 1
    row = payload["worktrees"][0]
    assert row["id"] == "wt-dead-1234"
    assert row["mux_observation_unavailable"] is True
    assert row["session_lock_live"] is None
    assert row["session_lock_observation_unavailable"] is True
    assert row["ff_eligible"] is False
    assert row["state"] == "unknown"


def _pid_alive(pid: int) -> bool:
    from agent_worktrees import locks

    return locks.pid_alive(pid)


@pytest.mark.parametrize("mode", ["hard-deadline", "pipe-close"])
def test_list_guard_terminates_owned_descendant_on_abort(mode: str) -> None:
    if mode == "hard-deadline":
        code = (
            "import subprocess, sys, time\n"
            "from agent_worktrees.list_watchdog import list_guard\n"
            "with list_guard(deadline_seconds=0.15, hard_grace_seconds=0.15, "
            "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=False):\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "    sys.stdout.write(f'{child.pid}\\n'); sys.stdout.flush()\n"
            "    time.sleep(30)\n"
        )
        expected_rc = 124
    else:
        code = (
            "import subprocess, sys, time\n"
            "from agent_worktrees.list_watchdog import list_guard\n"
            "with list_guard(deadline_seconds=30.0, hard_grace_seconds=15.0, "
            "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=True):\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "    sys.stdout.write(f'{child.pid}\\n'); sys.stdout.flush()\n"
            "    time.sleep(30)\n"
        )
        expected_rc = 141

    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"},
    )
    child_pid: int | None = None
    try:
        assert proc.stdout is not None
        child_pid = int(proc.stdout.readline().strip())
        if mode == "pipe-close":
            proc.stdout.close()
        rc = proc.wait(timeout=8)
        assert rc == expected_rc
        # Wait briefly for kernel exit reclamation of the terminated descendant.
        wait_until = time.monotonic() + 3.0
        while time.monotonic() < wait_until and _pid_alive(child_pid):
            time.sleep(0.05)
        assert not _pid_alive(child_pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None and _pid_alive(child_pid):
            from agent_worktrees import procs

            procs.terminate_pid(child_pid)


def test_bounded_batch_probes_stop_mid_roster_when_deadline_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform as _platform

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    # 1. POSIX mux fallback stops after the first probe exhausts the deadline.
    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda **_k: None)
    mux_seen: list[str] = []

    def fake_has_mux(wt_id: str, **_k: Any) -> bool:
        mux_seen.append(wt_id)
        clock[0] = 200.0
        return True

    monkeypatch.setattr(sessions, "has_mux_session", fake_has_mux)
    dl1 = list_watchdog.ListDeadline(deadline=110.0)
    mux_map, mux_degraded = list_cli._mux_status_bounded(["wt-1", "wt-2"], dl1)
    assert mux_seen == ["wt-1"]
    assert mux_degraded is True
    assert mux_map["wt-1"].exists is True
    assert mux_map["wt-2"].observed is False

    # 2. Classification loop stops after the first record exhausts the deadline.
    clock[0] = 100.0
    recs = [
        tracking.WorktreeRecord(
            worktree_id=f"wt-{i}", branch=f"worktree/wt-{i}", worktree_path=f"/tmp/wt-{i}",
            repo="demo", machine="host", platform="linux", status="active",
            started_at="2026-12-18T00:00:00", last_resumed_at="2026-12-18T00:00:00",
            resume_count=0, title=None, completed_at=None,
        )
        for i in (1, 2)
    ]
    classify_seen: list[str] = []
    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(list_cli, "_build_active_paths", lambda *_a, **_k: set())

    def fake_one(rec: tracking.WorktreeRecord, **_k: Any) -> Any:
        classify_seen.append(rec.worktree_id)
        clock[0] = 200.0
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.ACTIVE)

    monkeypatch.setattr(list_cli, "_classify_one_record", fake_one)
    dl2 = list_watchdog.ListDeadline(deadline=110.0)
    states, cls_degraded = list_cli._classify_records_bounded(
        recs, sessions.SessionContext(), daemon_filters={}, cleanup_owner=None, deadline=dl2,
    )
    assert classify_seen == ["wt-1"]
    assert cls_degraded is True
    assert states["wt-1"].state == git_ops.WorktreeState.ACTIVE
    assert states["wt-2"].state == git_ops.WorktreeState.UNKNOWN
