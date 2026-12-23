"""Tests for config-driven JSON analytics runner, post-compile triggers, and scheduling."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_logger.__main__ import main as cli_main
from agent_logger.analytics_runner import ANALYTICS_RUN_SCHEMA, run_configured_analytics
from agent_logger.analytics_schedule import (
    analytics_task_name_for_root,
    desired_analytics_task_action,
    is_owned_analytics_task_action,
    reconcile_analytics_scheduled_task,
    write_analytics_task_launcher,
)
from agent_logger.config import load_config
from agent_logger.config_analytics import (
    validate_analytics_on_complete,
    validate_analytics_schedule,
)
from agent_logger.scheduling import analytics_scheduled_task
from agent_logger.sync.lock import sync_lock


def _write_sample_corpus(corpus: Path) -> None:
    sdir = corpus / "host-a" / "session-state" / "sess-1"
    sdir.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "type": "session.start",
            "timestamp": "2026-12-20T10:00:00Z",
            "data": {"sessionId": "sess-1", "startTime": "2026-12-20T10:00:00Z"},
        },
        {
            "type": "user.message",
            "timestamp": "2026-12-20T10:00:01Z",
            "data": {"content": "hello"},
        },
        {
            "type": "assistant.turn_start",
            "timestamp": "2026-12-20T10:00:01Z",
            "data": {"turnId": "t1"},
        },
        {
            "type": "session.usage_record",
            "timestamp": "2026-12-20T10:00:05Z",
            "data": {
                "usage": {
                    "apiCallId": "c1",
                    "model": "model-alpha",
                    "inputTokens": 2000,
                    "outputTokens": 500,
                    "duration": 1000,
                }
            },
        },
        {
            "type": "assistant.turn_end",
            "timestamp": "2026-12-20T10:00:06Z",
            "data": {"turnId": "t1"},
        },
    ]
    with (sdir / "events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    (sdir / "workspace.yaml").write_text("id: sess-1\nsummary: demo\n", encoding="utf-8")


def _write_config(home: Path, data: dict[str, Any]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_analytics_config_validation_and_schedule_policy(tmp_path: Path) -> None:
    assert validate_analytics_schedule(None) == {
        "interval_hours": 6,
        "execution_time_limit_minutes": 180,
        "start_minute": 20,
    }
    with pytest.raises(ValueError, match="interval_hours"):
        validate_analytics_schedule({"interval_hours": 0})
    with pytest.raises(ValueError, match="execution_time_limit_minutes"):
        validate_analytics_schedule({"interval_hours": 6, "execution_time_limit_minutes": 360})
    with pytest.raises(ValueError, match="start_minute"):
        validate_analytics_schedule({"start_minute": 60})

    assert validate_analytics_on_complete(None)["mode"] == "none"
    with pytest.raises(ValueError, match="mode"):
        validate_analytics_on_complete({"mode": "shell"})
    with pytest.raises(ValueError, match="command"):
        validate_analytics_on_complete({"mode": "command", "command": []})
    with pytest.raises(ValueError, match="task_name"):
        validate_analytics_on_complete({"mode": "scheduled_task", "task_name": "bad;cmd"})

    assert analytics_scheduled_task(tmp_path) == "preserve"
    _write_config(tmp_path, {"analytics_scheduled_task": "enabled"})
    assert analytics_scheduled_task(tmp_path) == "enabled"
    _write_config(tmp_path, {"analytics_scheduled_task": "bogus"})
    with pytest.raises(ValueError, match="analytics_scheduled_task"):
        analytics_scheduled_task(tmp_path)


def test_run_configured_analytics_json_only_gates_and_command_trigger(tmp_path: Path) -> None:
    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    reports_dir = out_dir / "reports"
    _write_sample_corpus(corpus)

    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "writer_host": "host-writer",
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "reports_dir": str(reports_dir),
                "compare_cutoff": "2026-12-19T07:10:00Z",
                "min_turns": 1,
                "on_complete": {
                    "mode": "command",
                    "command": [
                        "render-tool",
                        "--analytics-dir",
                        "{out_dir}",
                        "--out",
                        "{reports_dir}",
                        "--latest",
                        "{latest_json}",
                        "--cutoff",
                        "{compare_cutoff}",
                        "--min-turns",
                        "{min_turns}",
                    ],
                    "timeout_seconds": 120,
                },
            }
        },
    )
    cfg = load_config(home=home, include_repo=False)

    # 0. analytics.enabled=false skips cleanly before lock/compile/trigger
    disabled_home = tmp_path / "disabled-home"
    _write_config(
        disabled_home,
        {
            "analytics": {
                "enabled": False,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {"mode": "command", "command": ["render-tool"]},
            }
        },
    )
    disabled_cfg = load_config(home=disabled_home, include_repo=False)
    dis = run_configured_analytics(disabled_cfg, machine_name="host-writer")
    assert dis["status"] == "skipped_disabled"
    assert not (reports_dir / "latest.json").exists()

    # 0b. dry_run plans outputs and expanded trigger argv without writing or invoking
    dry = run_configured_analytics(cfg, machine_name="host-writer", dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["dry_run"] is True
    assert dry["trigger_plan"]["status"] == "planned"
    assert dry["trigger_plan"]["command"][0] == "render-tool"
    assert dry["trigger_plan"]["command"][2] == str(out_dir.resolve())
    assert not (reports_dir / "latest.json").exists()
    assert not (home / "fleet-analytics.lock").exists()

    # 1. Wrong host skips cleanly without touching output or trigger
    skipped = run_configured_analytics(cfg, machine_name="host-other")
    assert skipped["schema"] == ANALYTICS_RUN_SCHEMA
    assert skipped["status"] == "skipped_wrong_host"
    assert not (reports_dir / "latest.json").exists()

    # 2. Busy single-writer lock skips cleanly
    with sync_lock(home / "fleet-analytics.lock", timeout=1, wait=False) as held:
        assert held
        busy = run_configured_analytics(cfg, machine_name="host-writer")
        assert busy["status"] == "skipped_busy"

    # 3. Normal run emits ONLY JSON data + fires headless command trigger
    seen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _ok_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="rendered", stderr="")

    res = run_configured_analytics(cfg, machine_name="host-writer", runner=_ok_runner)
    assert res["status"] == "ok"
    assert res["daily_summary"]["sessions_included"] == 1
    assert (reports_dir / "latest.json").is_file()
    # Strictly JSON data only -- no HTML or Markdown generated by agent-logger core!
    assert not (reports_dir / "latest.html").exists()
    assert not (reports_dir / "latest-report.md").exists()
    latest_doc = json.loads((reports_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest_doc["session_count"] == 1

    assert len(seen_calls) == 1
    trig_argv, trig_kw = seen_calls[0]
    assert trig_argv[0] == "render-tool"
    assert trig_argv[2] == str(out_dir.resolve())
    assert trig_argv[4] == str(reports_dir.resolve())
    assert trig_argv[6] == str((reports_dir / "latest.json").resolve())
    assert trig_argv[8] == "2026-12-19T07:10:00Z"
    assert trig_argv[10] == "1"
    assert trig_kw["stdin"] == subprocess.DEVNULL
    assert trig_kw["timeout"] == 120

    # 4. --skip-trigger skips post-compile trigger while keeping JSON compile
    seen_calls.clear()
    res_skip = run_configured_analytics(
        cfg, machine_name="host-other", force_host=True, skip_trigger=True, runner=_ok_runner
    )
    assert res_skip["status"] == "ok"
    assert res_skip["trigger"]["status"] == "skipped_by_flag"
    assert seen_calls == []

    # 5. Trigger failure preserves committed latest.json and reports trigger_failed
    def _fail_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 3, stdout="", stderr="render boom")

    res_fail = run_configured_analytics(cfg, machine_name="host-writer", runner=_fail_runner)
    assert res_fail["status"] == "trigger_failed"
    assert res_fail["trigger"]["returncode"] == 3
    assert "render boom" in res_fail["trigger"]["error"]
    assert (reports_dir / "latest.json").is_file()


def test_run_configured_analytics_scheduled_task_trigger_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    _write_sample_corpus(corpus)
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "scheduled_task",
                    "task_name": r"\Agent Logger Analytics Report",
                },
            }
        },
    )
    cfg = load_config(home=home, include_repo=False)

    # On non-Windows, scheduled_task trigger returns explicit error
    res_lin = run_configured_analytics(cfg, platform_name="linux")
    assert res_lin["status"] == "trigger_failed"
    assert "Windows-only" in res_lin["trigger"]["error"]

    # On Windows, calls schtasks.exe /Run /TN <task_name> headlessly
    calls: list[list[str]] = []

    def _win_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="SUCCESS", stderr="")

    res_win = run_configured_analytics(cfg, runner=_win_runner, platform_name="win32")
    assert res_win["status"] == "ok"
    assert calls == [["schtasks.exe", "/Run", "/TN", r"\Agent Logger Analytics Report"]]

    # CLI `analytics run -n` (dry-run), `analytics run --skip-trigger`, and `analytics schedule`
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(home))
    rc_dry = cli_main(["analytics", "run", "-n"])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["status"] == "dry_run"
    assert out_dry["trigger_plan"]["task_name"] == r"\Agent Logger Analytics Report"

    rc_run = cli_main(["analytics", "run", "--skip-trigger"])
    assert rc_run == 0
    out_run = json.loads(capsys.readouterr().out)
    assert out_run["status"] == "ok"

    rc_sched = cli_main(["analytics", "schedule"])
    assert rc_sched == 0
    out_sched = json.loads(capsys.readouterr().out)
    assert out_sched["policy"] == "preserve"
    assert out_sched["schedule"]["execution_time_limit_minutes"] == 180
    assert out_sched["outcome"] == "status-only"

    # CLI exits 0 when analytics.enabled is false
    _write_config(home, {"analytics": {"enabled": False}})
    assert cli_main(["analytics", "run"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "skipped_disabled"


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return bool(code.value == 259)  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_timed_out_trigger_terminates_wrapper_and_descendant_tree(tmp_path: Path) -> None:
    """Timeout kills both wrapper and spawned child before returning/releasing lock."""
    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    _write_sample_corpus(corpus)

    child_pid_file = tmp_path / "child.pid"
    child_script = tmp_path / "term_resistant_child.py"
    child_script.write_text(
        """\
import signal, sys, time
if sys.platform != "win32":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(60)
""",
        encoding="utf-8",
    )
    wrapper_script = tmp_path / "slow_wrapper.py"
    wrapper_script.write_text(
        f"""\
import pathlib, subprocess, sys
child = subprocess.Popen(
    [sys.executable, {str(child_script)!r}],
    stdin=subprocess.DEVNULL,
)
pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
child.wait()
""",
        encoding="utf-8",
    )
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "command",
                    "command": [sys.executable, str(wrapper_script)],
                    "timeout_seconds": 1,
                },
            }
        },
    )
    cfg = load_config(home=home, include_repo=False)

    res = run_configured_analytics(cfg)
    assert res["status"] == "trigger_failed"
    assert res["trigger"]["status"] == "error"
    assert (out_dir / "reports" / "latest.json").is_file()
    if child_pid_file.is_file():
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while _pid_is_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_is_alive(child_pid), f"descendant pid={child_pid} survived timeout"


def test_early_exiting_wrapper_settles_descendant_before_releasing_lock(tmp_path: Path) -> None:
    """Fast child of an early-exiting wrapper completes; lingering child times out and dies."""
    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    _write_sample_corpus(corpus)

    # (a) Fast child with redirected stdout/stderr completes within timeout after wrapper exits 0
    fast_marker = tmp_path / "fast_child.done"
    fast_child = tmp_path / "fast_child.py"
    fast_child.write_text(
        f"import pathlib, time\ntime.sleep(0.3)\n"
        f"pathlib.Path({str(fast_marker)!r}).write_text('done', encoding='utf-8')\n",
        encoding="utf-8",
    )
    fast_wrapper = tmp_path / "fast_exit_wrapper.py"
    fast_wrapper.write_text(
        f"import subprocess, sys\n"
        f"subprocess.Popen(\n"
        f"    [sys.executable, {str(fast_child)!r}],\n"
        f"    stdin=subprocess.DEVNULL,\n"
        f"    stdout=subprocess.DEVNULL,\n"
        f"    stderr=subprocess.DEVNULL,\n"
        f")\n"
        f"sys.exit(0)\n",
        encoding="utf-8",
    )
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "command",
                    "command": [sys.executable, str(fast_wrapper)],
                    "timeout_seconds": 10,
                },
            }
        },
    )
    res_fast = run_configured_analytics(load_config(home=home, include_repo=False))
    assert res_fast["status"] == "ok"
    assert fast_marker.is_file() and fast_marker.read_text(encoding="utf-8") == "done"

    # (b) Lingering child that outlives timeout is terminated and reported as trigger_failed
    child_pid_file = tmp_path / "orphan_child.pid"
    early_wrapper = tmp_path / "early_exit_wrapper.py"
    early_wrapper.write_text(
        f"""\
import pathlib, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
)
pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
sys.exit(0)
""",
        encoding="utf-8",
    )
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "command",
                    "command": [sys.executable, str(early_wrapper)],
                    "timeout_seconds": 1,
                },
            }
        },
    )
    cfg = load_config(home=home, include_repo=False)

    res = run_configured_analytics(cfg)
    assert res["status"] == "trigger_failed"
    assert (out_dir / "reports" / "latest.json").is_file()
    assert child_pid_file.is_file()
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 2.0
    while _pid_is_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_is_alive(child_pid), f"early-exit descendant pid={child_pid} survived"


def test_owned_cleanup_error_retries_settlement_and_reraises_when_unconfirmed(
    tmp_path: Path,
) -> None:
    """OwnedCleanupError must be settled via retry_cleanup() or re-raised (never swallowed)."""
    from agent_procutil.owned_process import OwnedCleanupError

    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    _write_sample_corpus(corpus)
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {"mode": "command", "command": ["render-tool"]},
            }
        },
    )
    cfg = load_config(home=home, include_repo=False)

    # 1. When retry_cleanup succeeds, trigger reports error cleanly after settlement
    settled_calls = 0

    def _succeed_retry(_deadline: float) -> None:
        nonlocal settled_calls
        settled_calls += 1

    def _raise_recoverable(argv: list[str], **kwargs: Any) -> Any:
        raise OwnedCleanupError(None, cleanup_retry=_succeed_retry, phase="job-retire")

    res = run_configured_analytics(cfg, runner=_raise_recoverable)
    assert settled_calls == 1
    assert res["status"] == "trigger_failed"
    assert "settled on retry" in res["trigger"]["error"]

    # 2. When retry_cleanup fails (or is absent), OwnedCleanupError propagates unswallowed
    def _raise_unconfirmed(argv: list[str], **kwargs: Any) -> Any:
        raise OwnedCleanupError(None, phase="job-retire")

    with pytest.raises(OwnedCleanupError):
        run_configured_analytics(cfg, runner=_raise_unconfirmed)

    # 3. Same guarantee applies to scheduled_task trigger mode
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "scheduled_task",
                    "task_name": r"\Agent Logger Analytics Report",
                },
            }
        },
    )
    cfg_st = load_config(home=home, include_repo=False)
    with pytest.raises(OwnedCleanupError):
        run_configured_analytics(cfg_st, runner=_raise_unconfirmed, platform_name="win32")


def test_windows_job_cleanup_failure_retains_handle_and_exit0_command_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit-0 command succeeds on both Linux and Windows; Job terminate failure retains handle."""
    from agent_procutil.owned_process import OwnedCleanupError

    from agent_logger.analytics_runner import _run_windows_job_tree

    # 1. Real exit-0 command succeeds end-to-end (exercises Linux /proc group check on Linux CI)
    home = tmp_path / "home"
    corpus = tmp_path / "sessions"
    out_dir = tmp_path / "analytics"
    _write_sample_corpus(corpus)
    ok_marker = tmp_path / "exit0.ok"
    ok_script = tmp_path / "ok_trigger.py"
    ok_script.write_text(
        f"import pathlib\npathlib.Path({str(ok_marker)!r}).write_text('ok', encoding='utf-8')\n",
        encoding="utf-8",
    )
    _write_config(
        home,
        {
            "analytics": {
                "enabled": True,
                "corpus_root": str(corpus),
                "out_dir": str(out_dir),
                "on_complete": {
                    "mode": "command",
                    "command": [sys.executable, str(ok_script)],
                    "timeout_seconds": 15,
                },
            }
        },
    )
    res = run_configured_analytics(load_config(home=home, include_repo=False))
    assert res["status"] == "ok"
    assert res["trigger"]["status"] == "ok"
    assert ok_marker.read_text(encoding="utf-8") == "ok"

    # 2. Failed Job terminate_and_wait() preserves Job handle in OwnedCleanupError without closing
    class _FakeProc:
        pid = 99999
        returncode: int | None = None

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(["fake"], 1)

    class _FailingJob:
        def __init__(self) -> None:
            self.handle = 12345
            self.closed = False
            self.terminate_calls = 0

        def terminate_and_wait(self, timeout_seconds: float) -> None:
            self.terminate_calls += 1
            raise TimeoutError("still active")

        def close(self) -> None:
            self.closed = True
            self.handle = 0

    fake_proc = _FakeProc()
    fake_job = _FailingJob()
    monkeypatch.setattr(
        "agent_logger.analytics_runner.spawn_sync_in_kill_on_close_job",
        lambda *a, **kw: (fake_proc, fake_job),
    )
    with pytest.raises(OwnedCleanupError) as exc_info:
        _run_windows_job_tree(["fake"], timeout=1)
    assert exc_info.value.job is fake_job
    assert fake_job.closed is False
    assert fake_job.terminate_calls == 1
    with pytest.raises(TimeoutError):
        exc_info.value.retry_cleanup(deadline=time.monotonic() + 2.0)
    assert fake_job.terminate_calls == 2
    assert fake_job.closed is False


def test_reconcile_analytics_scheduled_task_lifecycle_and_legacy_migration(
    tmp_path: Path,
) -> None:
    home = tmp_path / "custom-home"
    pythonw = home / "versions" / "0.9.12" / ".venv" / "Scripts" / "pythonw.exe"
    pythonw.parent.mkdir(parents=True, exist_ok=True)
    pythonw.write_bytes(b"")

    # 1. Default policy is preserve -> no-op
    assert reconcile_analytics_scheduled_task(home, pythonw=pythonw) == "preserved"

    # 2. Enabled -> registers pythonw.exe launcher with PT6H / PT3H / IgnoreNew
    _write_config(
        home,
        {
            "analytics_scheduled_task": "enabled",
            "analytics": {
                "schedule": {
                    "interval_hours": 6,
                    "execution_time_limit_minutes": 180,
                    "start_minute": 20,
                }
            },
        },
    )
    registered_scripts: list[str] = []
    task_name = analytics_task_name_for_root(home)
    desired_exec, desired_args = desired_analytics_task_action(home, pythonw=pythonw)
    existing_state: dict[str, Any] = {"task": None}

    def _fake_ps(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        script = argv[-1]
        if "Get-ScheduledTask" in script:
            payload = json.dumps(existing_state["task"]) if existing_state["task"] else "null"
            return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")
        if "Register-ScheduledTask" in script:
            registered_scripts.append(script)
            minute_match = (
                40 if "AddMinutes(40)" in script else 20
            )
            existing_state["task"] = {
                "task_name": task_name,
                "task_path": "\\",
                "state": "Ready",
                "enabled": True,
                "logon_type": "Interactive",
                "execution_time_limit": "PT3H",
                "repetition_interval": "PT6H",
                "start_boundary": f"2026-12-23T00:{minute_match:02d}:00",
                "actions": [{"execute": desired_exec, "arguments": desired_args}],
            }
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "Unregister-ScheduledTask" in script:
            existing_state["task"] = None
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected")

    # 2a. Dry-run preview before registration writes zero launcher and calls zero Register
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, dry_run=True, runner=_fake_ps)
        == "would-register"
    )
    assert not (home / "bin" / "fleet-analytics-task.py").exists()
    assert registered_scripts == []

    # 2b. Actual registration
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "registered"
    )
    launcher = home / "bin" / "fleet-analytics-task.py"
    assert launcher.is_file()
    launcher_text = launcher.read_text(encoding="utf-8")
    assert '"agent_logger", "analytics", "run"' in launcher_text
    assert "_WORK_TIMEOUT_SECONDS: float = 10500.0" in launcher_text  # (180 - 5) * 60
    assert "-ExecutionTimeLimit (New-TimeSpan -Minutes 180)" in registered_scripts[-1]
    assert "-RepetitionInterval (New-TimeSpan -Hours 6)" in registered_scripts[-1]
    assert "-MultipleInstances IgnoreNew" in registered_scripts[-1]

    # 3. Second call is idempotent -> unchanged AND refreshes missing launcher
    launcher.unlink()
    assert not launcher.exists()
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "unchanged"
    )
    assert launcher.is_file()

    # 3b. Changing ONLY start_minute (20 -> 40) detects drift (dry-run & apply)
    _write_config(
        home,
        {
            "analytics_scheduled_task": "enabled",
            "analytics": {
                "schedule": {
                    "interval_hours": 6,
                    "execution_time_limit_minutes": 180,
                    "start_minute": 40,
                }
            },
        },
    )
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, dry_run=True, runner=_fake_ps)
        == "would-update"
    )
    assert reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "updated"
    assert "AddMinutes(40)" in registered_scripts[-1]
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "unchanged"
    )

    # 4. Legacy conhost.exe + fleet-analytics-task.ps1 + PT30M migrates to pythonw.exe + PT3H
    legacy_ps1 = home / "bin" / "fleet-analytics-task.ps1"
    legacy_args = (
        '--headless "C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
        "-NoProfile -NonInteractive -WindowStyle Hidden "
        f'-ExecutionPolicy Bypass -File "{legacy_ps1}"'
    )
    assert is_owned_analytics_task_action("conhost.exe", legacy_args, home=home) is True
    # Negative check: foreign wrapper passing our launcher path only as a later argument
    foreign_wrapper_args = (
        '--headless "C:\\Program Files\\PowerShell\\7\\pwsh.exe" '
        f'-File "C:\\other\\wrapper.ps1" -File "{legacy_ps1}"'
    )
    assert is_owned_analytics_task_action("conhost.exe", foreign_wrapper_args, home=home) is False
    existing_state["task"] = {
        "task_name": task_name,
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "execution_time_limit": "PT30M",
        "repetition_interval": "PT6H",
        "actions": [{"execute": "conhost.exe", "arguments": legacy_args}],
    }
    assert reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "updated"

    # 5. Foreign task action is preserved untouched
    existing_state["task"] = {
        "task_name": task_name,
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "execution_time_limit": "PT3H",
        "repetition_interval": "PT6H",
        "actions": [{"execute": "C:\\other\\tool.exe", "arguments": "--run"}],
    }
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps)
        == "foreign-preserved"
    )

    # 6. Absent policy removes owned task cleanly
    existing_state["task"] = {
        "task_name": task_name,
        "task_path": "\\",
        "state": "Ready",
        "enabled": True,
        "logon_type": "Interactive",
        "execution_time_limit": "PT3H",
        "repetition_interval": "PT6H",
        "actions": [{"execute": desired_exec, "arguments": desired_args}],
    }
    _write_config(home, {"analytics_scheduled_task": "absent"})
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, dry_run=True, runner=_fake_ps)
        == "would-remove"
    )
    assert existing_state["task"] is not None
    assert reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps) == "removed"
    assert (
        reconcile_analytics_scheduled_task(home, pythonw=pythonw, runner=_fake_ps)
        == "already-absent"
    )

    # 7. Launcher timeout clamps to >= 60s
    clamped = write_analytics_task_launcher(home, work_timeout_seconds=10)
    assert "_WORK_TIMEOUT_SECONDS: float = 60.0" in clamped.read_text(encoding="utf-8")
