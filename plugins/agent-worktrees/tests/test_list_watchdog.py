"""Strict-typed unit and real-subprocess tests for list --json watchdog."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as core,
    classify_daemon,
    config as cfg,
    git_ops,
    list_cli,
    list_watchdog,
    locks,
    procs,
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


def _same_process_alive(pid: int, expected_start_time: str) -> bool:
    if platform.system() == "Linux":
        try:
            text = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
        except OSError:
            return False
        rparen = text.rfind(")")
        if rparen == -1:
            return False
        rest = text[rparen + 1 :].split()
        if len(rest) < 20 or rest[19] != expected_start_time:
            return False
        return rest[0] not in {"Z", "X", "x"}
    return bool(locks.process_start_time(pid) == expected_start_time)


@pytest.mark.skipif(
    os.name != "nt" and platform.system() != "Linux",
    reason="identity-bound descendant termination requires Windows handles or Linux pidfd",
)
@pytest.mark.parametrize("mode", ["hard-deadline", "pipe-close"])
def test_list_guard_terminates_owned_descendant_on_abort(mode: str) -> None:
    if mode == "hard-deadline":
        code = (
            "import subprocess, sys, time\n"
            "from agent_worktrees import locks\n"
            "from agent_worktrees.list_watchdog import list_guard\n"
            "with list_guard(deadline_seconds=0.15, hard_grace_seconds=0.15, "
            "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=False):\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "    start = locks.process_start_time(child.pid) or ''\n"
            "    sys.stdout.write(f'{child.pid} {start}\\n'); sys.stdout.flush()\n"
            "    time.sleep(30)\n"
        )
        expected_rc = 124
    else:
        code = (
            "import subprocess, sys, time\n"
            "from agent_worktrees import locks\n"
            "from agent_worktrees.list_watchdog import list_guard\n"
            "with list_guard(deadline_seconds=30.0, hard_grace_seconds=15.0, "
            "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=True):\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "    start = locks.process_start_time(child.pid) or ''\n"
            "    sys.stdout.write(f'{child.pid} {start}\\n'); sys.stdout.flush()\n"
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
    child_start: str = ""
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip().split()
        assert len(line) == 2 and line[1]
        child_pid = int(line[0])
        child_start = line[1]
        if mode == "pipe-close":
            proc.stdout.close()
        rc = proc.wait(timeout=8)
        assert rc == expected_rc
        # Wait briefly for kernel exit reclamation of the exact fixture descendant.
        wait_until = time.monotonic() + 3.0
        while time.monotonic() < wait_until and _same_process_alive(child_pid, child_start):
            time.sleep(0.05)
        assert not _same_process_alive(child_pid, child_start)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None and child_start and _same_process_alive(child_pid, child_start):
            procs.terminate_pid_if_identity(child_pid, child_start)


def test_windows_descendant_termination_checks_identity_and_rejects_reused_pids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, str | None]] = []
    monkeypatch.setattr(
        locks,
        "windows_process_table",
        lambda: {
            100: {"ppid": 1, "name": "python.exe", "start_time": "1000"},
            200: {"ppid": 100, "name": "git.exe", "start_time": "2000"},
            201: {"ppid": 200, "name": "ssh.exe", "start_time": "2500"},
            # Older than root_pid -> parent PID was recycled; must never be targeted.
            300: {"ppid": 100, "name": "unrelated.exe", "start_time": "500"},
            # Missing start_time -> fail closed.
            301: {"ppid": 100, "name": "unknown.exe", "start_time": None},
            # Excluded resident status-monitor PID -> must never be targeted.
            302: {"ppid": 100, "name": "python.exe", "start_time": "2600"},
        },
    )
    def fake_terminate(pid: int, start: str | None) -> dict[str, Any]:
        calls.append((pid, start))
        return {"killed": True, "identity_verified": True}

    monkeypatch.setattr(procs, "terminate_pid_if_identity", fake_terminate)

    list_watchdog._terminate_windows_descendants(100, excluded={302})

    assert calls == [(201, "2500"), (200, "2000")]


@pytest.mark.skipif(os.name != "nt", reason="live Windows handle identity verification")
def test_windows_terminate_pid_if_identity_refuses_reused_pid_and_kills_matching() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    real_start = locks.process_start_time(child.pid)
    assert real_start
    try:
        wrong = procs.terminate_pid_if_identity(child.pid, str(int(real_start) + 1))
        assert wrong["killed"] is False
        assert wrong["identity_verified"] is False
        assert child.poll() is None

        right = procs.terminate_pid_if_identity(child.pid, real_start)
        assert right["killed"] is True
        assert right["identity_verified"] is True
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            procs.terminate_pid_if_identity(child.pid, real_start)
            child.wait(timeout=5)


def test_linux_descendant_termination_uses_pidfd_and_refuses_mismatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[int] = []
    closed: list[int] = []
    signaled: list[tuple[int, int]] = []
    live_starts = {200: "2000", 201: "9999", 202: "2200", 203: "2300"}
    live_uids = {200: 1000, 201: 1000, 202: 2000, 203: 1000}
    live_sids = {200: 42, 201: 42, 202: 42, 203: 99}

    monkeypatch.setattr(
        list_watchdog,
        "_linux_process_table",
        lambda: {
            100: {"ppid": 1, "start_time": "1000", "sid": 42},
            200: {"ppid": 100, "start_time": "2000", "sid": 42},  # exact match -> kill
            201: {"ppid": 100, "start_time": "2100", "sid": 42},  # reused PID (start changed) -> refuse
            202: {"ppid": 100, "start_time": "2200", "sid": 42},  # UID mismatch -> refuse
            203: {"ppid": 100, "start_time": "2300", "sid": 99},  # detached session -> refuse
            204: {"ppid": 100, "start_time": "500", "sid": 42},   # older than root -> skip
        },
    )
    def fake_pidfd_open(pid: int) -> int:
        opened.append(pid)
        return 9000 + pid

    def fake_pidfd_send(fd: int, sig: int) -> None:
        signaled.append((fd, sig))

    monkeypatch.setattr(
        list_watchdog,
        "_resolve_linux_pidfd",
        lambda: (fake_pidfd_open, fake_pidfd_send),
    )
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(os, "getsid", lambda pid: 42 if pid == 0 else live_sids[pid], raising=False)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(locks, "process_start_time", lambda pid: live_starts.get(pid))
    monkeypatch.setattr(list_watchdog, "_linux_process_uid", lambda pid: live_uids.get(pid))
    monkeypatch.setattr(os, "kill", lambda *_a, **_k: pytest.fail("must not fall back to bare os.kill"))

    list_watchdog._terminate_linux_descendants(100, excluded=set())

    assert opened == [200, 201, 202, 203]
    assert closed == [9200, 9201, 9202, 9203]
    assert len(signaled) == 1
    assert signaled[0][0] == 9200

    # Fail closed when pidfd is unavailable: never fall back to bare os.kill.
    monkeypatch.setattr(list_watchdog, "_resolve_linux_pidfd", lambda: None)
    assert list_watchdog._terminate_linux_descendant_if_identity(
        200, "2000", expected_sid=42, expected_uid=1000,
    ) is False


def test_classify_with_boot_passes_total_completion_timeouts_when_deadline_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from work_coalescing_singleton import client as wcs_client

    req_kwargs: dict[str, Any] = {}
    rel_kwargs: dict[str, Any] = {}

    def fake_request(*_a: Any, **kw: Any) -> dict[str, Any]:
        req_kwargs.update(kw)
        return {"wt-1": {"state": git_ops.WorktreeState.ACTIVE.value}}

    def fake_release(*_a: Any, **kw: Any) -> None:
        rel_kwargs.update(kw)

    monkeypatch.setattr(wcs_client, "request", fake_request)
    monkeypatch.setattr(wcs_client, "release", fake_release)

    dl = list_watchdog.ListDeadline(deadline=time.monotonic() + 2.0)
    out = classify_daemon.classify_with_boot(
        read_lock_data=lambda: {"classify_endpoint": "127.0.0.1:9999", "classify_token": "tok"},
        ensure_monitor=None,
        key="k",
        payload={"project": "demo"},
        fallback=lambda: pytest.fail("should not fall back on daemon hit"),
        deadline=dl,
    )
    assert out == {"wt-1": {"state": git_ops.WorktreeState.ACTIVE.value}}
    assert 0.0 < float(req_kwargs["completion_timeout_s"]) <= 2.1
    assert 0.0 < float(rel_kwargs["completion_timeout_s"]) <= 2.1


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

    # 2. Live classification selects Config.default_repo (RepoConfig) and stops mid-roster.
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
    real_repo = cfg.RepoConfig(
        anchor="/tmp/demo",
        worktree_root="/tmp/demo.worktrees",
        default_branch="main",
        remote="origin",
    )
    real_cfg = cfg.Config(
        srcroot="/tmp",
        machine="host",
        platform="linux",
        repo_name="demo",
        repos={"demo": real_repo},
    )
    classify_seen: list[tuple[str, str, str]] = []
    monkeypatch.setattr(cfg, "load_config", lambda: real_cfg)
    monkeypatch.setattr(cfg, "project_name", lambda: "")
    monkeypatch.setattr(cfg, "project_dir", lambda *_a, **_k: None)
    monkeypatch.setattr(core, "_build_active_paths", lambda *_a, **_k: set())

    def fake_one(rec: tracking.WorktreeRecord, *, repo: cfg.RepoConfig, **_k: Any) -> Any:
        assert isinstance(repo, cfg.RepoConfig)
        classify_seen.append((rec.worktree_id, repo.remote, repo.default_branch))
        clock[0] = 200.0
        return git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.ACTIVE)

    monkeypatch.setattr(core, "_classify_one_record", fake_one)
    dl2 = list_watchdog.ListDeadline(deadline=110.0)
    states, cls_degraded = list_cli._classify_records_bounded(
        recs, sessions.SessionContext(), daemon_filters={}, cleanup_owner=None, deadline=dl2,
    )
    assert classify_seen == [("wt-1", "origin", "main")]
    assert cls_degraded is True
    assert states["wt-1"].state == git_ops.WorktreeState.ACTIVE
    assert states["wt-2"].state == git_ops.WorktreeState.UNKNOWN


def test_deadline_classification_preserves_resident_coalescing_and_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    rec = tracking.WorktreeRecord(
        worktree_id="wt-1", branch="worktree/wt-1", worktree_path="/tmp/wt-1",
        repo="demo", machine="host", platform="linux", status="active",
        started_at="2026-12-18T00:00:00", last_resumed_at="2026-12-18T00:00:00",
        resume_count=0, title=None, completed_at=None,
    )
    dl = list_watchdog.ListDeadline(deadline=time.monotonic() + 20.0)
    monkeypatch.setattr(cfg, "project_name", lambda: "demo")

    # 1. Resident coalescing path is used and receives the deadline without running local live classification.
    daemon_deadlines: list[Any] = []

    def fake_classify_with_boot(**kwargs: Any) -> dict[str, Any]:
        daemon_deadlines.append(kwargs.get("deadline"))
        return {"wt-1": {"state": git_ops.WorktreeState.ACTIVE.value}}

    monkeypatch.setattr(classify_daemon, "classify_with_boot", fake_classify_with_boot)
    monkeypatch.setattr(
        core, "_classify_records_lease_guarded",
        lambda *_a, **_k: pytest.fail("coalesced daemon hit must not fall back to local pass"),
    )
    states, degraded = list_cli._classify_records_bounded(
        [rec],
        sessions.SessionContext(),
        daemon_filters={"status_filter": None, "platform_filter": None, "all": True},
        cleanup_owner=None,
        deadline=dl,
    )
    assert daemon_deadlines == [dl]
    assert degraded is False
    assert states["wt-1"].state == git_ops.WorktreeState.ACTIVE

    # 2. Lease contention routes through wait-then-cache with a deadline-capped timeout.
    monkeypatch.undo()
    monkeypatch.setattr(cfg, "project_name", lambda: "")
    monkeypatch.setattr(cfg, "project_dir", lambda *_a, **_k: tmp_path)
    monkeypatch.setattr(
        core, "_classify_records_live",
        lambda *_a, **_k: pytest.fail("contended caller must not run competing live pass"),
    )
    from single_instance_lease import SingleInstance

    holder = SingleInstance(tmp_path, service="classify")
    holder.acquire()
    wait_timeouts: list[float] = []
    try:
        def fake_wait(
            recs: list[tracking.WorktreeRecord],
            _ctx: Any,
            _lease: Any,
            *,
            timeout: float = 15.0,
        ) -> dict[str, git_ops.WorktreeStateInfo]:
            wait_timeouts.append(timeout)
            return {r.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.WIP) for r in recs}

        monkeypatch.setattr(core, "_classify_records_wait_then_cache", fake_wait)
        short_dl = list_watchdog.ListDeadline(deadline=time.monotonic() + 2.0)
        states2, degraded2 = list_cli._classify_records_bounded(
            [rec], sessions.SessionContext(), daemon_filters={}, cleanup_owner=None, deadline=short_dl,
        )
        assert len(wait_timeouts) == 1
        assert 0.0 < wait_timeouts[0] <= 2.1
        assert degraded2 is False
        assert states2["wt-1"].state == git_ops.WorktreeState.WIP
    finally:
        holder.release()


def test_resolve_windows_ancestor_chain_walks_trampolines_and_detects_dead_caller(
    tmp_path: Path,
) -> None:
    venv = tmp_path / ".venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = C:\\Python312\n", encoding="utf-8")
    venv_python = str(scripts / "python.exe")
    venv_cli = str(scripts / "agent-worktrees.exe")
    uv_exe = str(tmp_path / "bin" / "uv.exe")
    real_caller = str(tmp_path / "bin" / "pwsh.exe")

    assert list_watchdog._is_windows_venv_trampoline(venv_python) is True
    assert list_watchdog._is_windows_venv_trampoline(venv_cli) is True
    assert list_watchdog._is_windows_venv_trampoline(uv_exe) is True
    assert list_watchdog._is_windows_venv_trampoline(real_caller) is False

    # 1. Single venv python trampoline resolves through to the real caller.
    table = {
        300: {"ppid": 200, "start_time": "3000"},
        200: {"ppid": 100, "start_time": "2000"},
        100: {"ppid": 50, "start_time": "1000"},
    }
    images = {200: venv_python, 100: real_caller}
    entries, dead = list_watchdog._resolve_windows_ancestor_chain(
        300, 200, table=table, get_image_path=images.get,
    )
    assert dead is False
    assert entries == [(200, "2000"), (100, "1000")]

    # 2. Multi-hop uv.exe -> Scripts\agent-worktrees.exe -> Scripts\python.exe -> worker.
    table_multi = {
        400: {"ppid": 300, "start_time": "4000"},
        300: {"ppid": 200, "start_time": "3000"},
        200: {"ppid": 150, "start_time": "2000"},
        150: {"ppid": 100, "start_time": "1500"},
        100: {"ppid": 50, "start_time": "1000"},
    }
    images_multi = {300: venv_python, 200: venv_cli, 150: uv_exe, 100: real_caller}
    entries_m, dead_m = list_watchdog._resolve_windows_ancestor_chain(
        400, 300, table=table_multi, get_image_path=images_multi.get,
    )
    assert dead_m is False
    assert entries_m == [(300, "3000"), (200, "2000"), (150, "1500"), (100, "1000")]

    # 3. Already-dead real caller (absent from process table) behind live trampoline.
    table_dead = {
        300: {"ppid": 200, "start_time": "3000"},
        200: {"ppid": 100, "start_time": "2000"},
    }
    entries_d, dead_d = list_watchdog._resolve_windows_ancestor_chain(
        300, 200, table=table_dead, get_image_path=images.get,
    )
    assert dead_d is True
    assert entries_d == [(200, "2000")]

    # 4. Already-dead real caller whose PID was recycled by a newer process.
    table_reused = {
        300: {"ppid": 200, "start_time": "3000"},
        200: {"ppid": 100, "start_time": "2000"},
        100: {"ppid": 50, "start_time": "9999"},
    }
    entries_r, dead_r = list_watchdog._resolve_windows_ancestor_chain(
        300, 200, table=table_reused, get_image_path=images.get,
    )
    assert dead_r is True
    assert entries_r == [(200, "2000")]


@pytest.mark.skipif(os.name != "nt", reason="Windows anonymous pipe FILE_OBJECT lock semantics")
def test_list_guard_hard_deadline_fires_while_main_thread_blocked_on_full_pipe() -> None:
    """When the main thread blocks inside synchronous WriteFile on a full Windows
    stdout pipe whose reader stopped draining, hard_deadline must still fire and
    terminate the process instead of deadlocking inside _windows_pipe_closed()."""
    code = (
        "import sys\n"
        "from agent_worktrees.list_watchdog import list_guard\n"
        "with list_guard(deadline_seconds=0.2, hard_grace_seconds=0.25, "
        "enabled=True, poll_interval=0.05, check_parent=False, check_pipes=True):\n"
        "    # Exceed Windows anonymous pipe buffer (~4-64 KiB) with an undrained reader.\n"
        "    sys.stdout.buffer.write(b'x' * (512 * 1024))\n"
        "    sys.stdout.buffer.flush()\n"
    )
    started = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"},
    )
    try:
        # Intentionally keep proc.stdout open WITHOUT reading so WriteFile blocks.
        rc = proc.wait(timeout=8)
        elapsed = time.monotonic() - started
        assert rc == 124
        assert elapsed < 6.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows venv trampoline parent resolution")
@pytest.mark.parametrize("already_dead", [False, True], ids=["caller-exits", "caller-already-dead"])
def test_parent_monitor_aborts_when_real_caller_behind_trampoline_exits(
    tmp_path: Path, already_dead: bool,
) -> None:
    """When an owned caller spawns a worker through the Windows venv trampoline
    (.venv\\Scripts\\python.exe -> cpython\\python.exe) and exits while the
    trampoline stays alive waiting on the worker (or is already dead before
    list_guard starts), list_guard must resolve past the trampoline and exit 141."""
    worker_info = tmp_path / "worker.info"
    worker_ready = tmp_path / "worker.ready"
    worker_started = tmp_path / "worker.started"
    worker_abort = tmp_path / "worker.abort"
    go_flag = tmp_path / "go.flag"

    wait_for_dead = (
        f"deadline = time.monotonic() + 10.0\n"
        f"while not Path({str(go_flag)!r}).exists() and time.monotonic() < deadline:\n"
        f"    time.sleep(0.05)\n"
        f"if not Path({str(go_flag)!r}).exists():\n"
        f"    raise SystemExit(2)\n"
        if already_dead else ""
    )
    worker_code = (
        "import os, time\n"
        "from pathlib import Path\n"
        "from agent_worktrees import list_watchdog, locks\n"
        "def _record_abort(reason: str) -> None:\n"
        f"    Path({str(worker_abort)!r}).write_text(reason, encoding='utf-8')\n"
        "    os._exit(141)\n"
        "birth = locks.process_start_time(os.getpid()) or ''\n"
        f"Path({str(worker_info)!r}).write_text(f'{{os.getpid()}}:{{birth}}', encoding='utf-8')\n"
        f"Path({str(worker_started)!r}).write_text('started', encoding='utf-8')\n"
        + wait_for_dead
        + "with list_watchdog.list_guard(deadline_seconds=30.0, hard_grace_seconds=15.0, "
        "enabled=True, poll_interval=0.05, check_parent=True, check_pipes=False, "
        "on_abort=_record_abort):\n"
        f"    Path({str(worker_ready)!r}).write_text('ready', encoding='utf-8')\n"
        "    time.sleep(30)\n"
    )
    wait_target = worker_started if already_dead else worker_ready
    caller_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "env = {k: v for k, v in __import__('os').environ.items() if k != 'PYTEST_CURRENT_TEST'}\n"
        f"subprocess.Popen([sys.executable, '-c', {worker_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), env=env)\n"
        "deadline = time.monotonic() + 10.0\n"
        f"while not Path({str(wait_target)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        f"if not Path({str(wait_target)!r}).exists():\n"
        "    raise SystemExit(2)\n"
        "# Caller exits immediately while the venv trampoline stays alive waiting on worker.\n"
    )
    caller = subprocess.Popen(
        [sys.executable, "-c", caller_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"},
    )
    w_pid: int | None = None
    w_birth: str | None = None
    try:
        assert caller.wait(timeout=15) == 0, "caller timed out waiting for worker readiness"
        assert worker_info.exists(), "worker did not start"
        if not already_dead:
            assert worker_ready.exists(), "worker did not reach list_guard before caller exited"
        pid_s, birth_s = worker_info.read_text(encoding="utf-8").strip().split(":", 1)
        w_pid, w_birth = int(pid_s), birth_s
        assert w_birth
        if already_dead:
            # Release worker into list_guard AFTER caller has definitely exited.
            go_flag.write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 8.0
        while locks.process_start_time(w_pid) == w_birth and time.monotonic() < deadline:
            time.sleep(0.05)
        assert locks.process_start_time(w_pid) != w_birth, (
            "worker stayed alive after real caller behind venv trampoline exited"
        )
        assert worker_abort.exists(), "worker exited without triggering list_guard on_abort"
        assert worker_abort.read_text(encoding="utf-8").strip() == "parent-exited"
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait(timeout=5)
        if w_pid and w_birth and locks.process_start_time(w_pid) == w_birth:
            procs.terminate_pid_if_identity(w_pid, w_birth)
