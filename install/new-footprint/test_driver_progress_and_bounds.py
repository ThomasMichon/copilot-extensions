"""Regression tests for streaming progress, stage timeouts, and cleanup in driver.py."""
from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from unittest.mock import patch

import pytest

import driver


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid,
        )
        if not handle:
            return False
        try:
            WAIT_TIMEOUT = 0x00000102
            return bool(kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid: int, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def test_productive_slow_child_streams_progress_live_and_completes_past_idle_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A productive child that reports progress faster than idle_timeout must stream
    output live as it arrives and complete cleanly even when total duration exceeds
    idle_timeout."""
    arrivals: list[tuple[float, str]] = []

    class RecordingStream(io.StringIO):
        def write(self, text: str) -> int:
            if text:
                arrivals.append((time.monotonic(), text))
            return super().write(text)

    out_stream = RecordingStream()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import sys, time\n"
        "for i in range(1, 5):\n"
        "    print(f'step-{i}', flush=True)\n"
        "    time.sleep(0.22)\n"
        "print('done', flush=True)\n"
    )
    started = time.monotonic()
    driver.run(
        sys.executable, "-I", "-B", "-c", script,
        stage="onboarding",
        idle_timeout=0.55,
        wall_timeout=5.0,
        poll_interval=0.05,
    )
    finished = time.monotonic()

    combined = out_stream.getvalue()
    assert "step-1" in combined and "step-4" in combined and "done" in combined
    assert "[bootstrap] stage: onboarding" in err_stream.getvalue()
    # Total runtime (~0.88s) exceeded idle_timeout (0.55s), proving activity reset worked.
    assert finished - started >= 0.7
    # First progress line arrived well before the child exited (live streaming, not buffered).
    first_step_time = next(ts for ts, chunk in arrivals if "step-1" in chunk)
    assert finished - first_step_time >= 0.4


def test_stalled_child_terminates_process_tree_and_names_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that stops producing output hits idle_timeout, terminates its entire
    owned process tree (including grandchildren), and names the stalled stage."""
    grandchild_pid_file = tmp_path / "grandchild.pid"
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "gc = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=flags)\n"
        "Path(sys.argv[1]).write_text(str(gc.pid), encoding='ascii')\n"
        "print('started-before-stall', flush=True)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    with pytest.raises(driver.BootstrapStageTimeout) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script, str(grandchild_pid_file),
            stage="onboarding",
            idle_timeout=1.0,
            wall_timeout=10.0,
            poll_interval=0.05,
        )
    elapsed = time.monotonic() - started

    assert isinstance(caught.value, subprocess.TimeoutExpired)
    assert caught.value.stage == "onboarding"
    assert caught.value.reason == "stalled"
    assert "onboarding" in str(caught.value)
    assert "stalled" in str(caught.value)
    assert "started-before-stall" in out_stream.getvalue()
    assert "stage 'onboarding' stalled" in err_stream.getvalue()
    assert elapsed < 6.0
    if grandchild_pid_file.is_file():
        gc_pid = int(grandchild_pid_file.read_text(encoding="ascii").strip())
        assert _wait_pid_dead(gc_pid, timeout=5.0), f"grandchild {gc_pid} survived timeout cleanup"


def test_wall_clock_ceiling_terminates_chatty_runaway_child_and_names_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that keeps emitting output indefinitely is still bounded by wall_timeout."""
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import time\n"
        "i = 0\n"
        "while True:\n"
        "    i += 1\n"
        "    print(f'tick-{i}', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    started = time.monotonic()
    with pytest.raises(driver.BootstrapStageTimeout) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script,
            stage="onboarding",
            idle_timeout=5.0,
            wall_timeout=0.5,
            poll_interval=0.05,
        )
    elapsed = time.monotonic() - started

    assert caught.value.stage == "onboarding"
    assert caught.value.reason == "wall-clock"
    assert "onboarding" in str(caught.value)
    assert "wall-clock" in str(caught.value)
    assert "tick-1" in out_stream.getvalue()
    assert "stage 'onboarding' exceeded" in err_stream.getvalue()
    assert elapsed < 4.0


def test_failing_child_preserves_exact_exit_code_and_streams_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing child preserves its exact non-zero exit code and streamed output."""
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import sys\n"
        "print('partial-progress', flush=True)\n"
        "print('fatal-detail', file=sys.stderr, flush=True)\n"
        "raise SystemExit(17)\n"
    )
    with pytest.raises(subprocess.CalledProcessError) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script,
            stage="onboarding",
            idle_timeout=5.0,
            wall_timeout=10.0,
            poll_interval=0.05,
        )
    assert caught.value.returncode == 17
    assert "partial-progress" in out_stream.getvalue()
    assert "fatal-detail" in err_stream.getvalue()
    assert "stage 'onboarding' failed with exit code 17" in err_stream.getvalue()


def test_driver_main_configures_distinct_stage_and_onboarding_budgets(tmp_path: Path) -> None:
    """driver.main() passes distinct stage labels and uses the extended onboarding
    wall-clock budget (7200s) with bounded idle stall detection (1800s)."""
    root = tmp_path / "root"
    root.mkdir()
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_run(*args: str, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    argv = ["driver", "--root", str(root), "--srcroot", str(tmp_path)]
    with patch("sys.argv", argv), \
            patch("shutil.which", return_value="/usr/bin/uv"), \
            patch.object(driver, "run", side_effect=fake_run):
        driver.main()

    assert [kwargs["stage"] for _, kwargs in calls] == [
        "tooling-venv", "tooling-install", "onboarding",
    ]
    onboarding_kwargs = calls[-1][1]
    assert onboarding_kwargs["idle_timeout"] == driver.ONBOARDING_IDLE_TIMEOUT_S == 1800.0
    assert onboarding_kwargs["wall_timeout"] == driver.ONBOARDING_WALL_TIMEOUT_S == 7200.0


def test_nonzero_child_exit_cleans_up_surviving_worker_descendant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an onboarding wrapper exits nonzero while a spawned worker is still
    running, driver.run() must settle the surviving worker before propagating
    the wrapper's real exit status."""
    worker_pid_file = tmp_path / "worker.pid"
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "worker = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=flags)\n"
        "Path(sys.argv[1]).write_text(str(worker.pid), encoding='ascii')\n"
        "time.sleep(0.1)\n"
        "raise SystemExit(19)\n"
    )
    with pytest.raises(subprocess.CalledProcessError) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script, str(worker_pid_file),
            stage="onboarding",
            idle_timeout=5.0,
            wall_timeout=10.0,
            poll_interval=0.05,
        )

    assert caught.value.returncode == 19
    assert worker_pid_file.is_file()
    worker_pid = int(worker_pid_file.read_text(encoding="ascii").strip())
    assert _wait_pid_dead(worker_pid, timeout=5.0), f"worker {worker_pid} survived wrapper failure"


def test_timeout_kills_sigterm_resistant_descendant_after_leader_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if the group leader exits immediately on SIGTERM while a grandchild
    ignores SIGTERM, timeout cleanup must still terminate the surviving grandchild."""
    grandchild_pid_file = tmp_path / "term_resistant_gc.pid"
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    gc_code = (
        "import signal, time\n"
        "if hasattr(signal, 'SIGTERM'):\n"
        "    try:\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    except (OSError, ValueError):\n"
        "        pass\n"
        "time.sleep(60)\n"
    )
    script = (
        "import signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        f"gc = subprocess.Popen([sys.executable, '-I', '-B', '-c', {gc_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=flags)\n"
        "Path(sys.argv[1]).write_text(str(gc.pid), encoding='ascii')\n"
        "if hasattr(signal, 'SIGTERM'):\n"
        "    try:\n"
        "        signal.signal(signal.SIGTERM, lambda *_a: sys.exit(0))\n"
        "    except (OSError, ValueError):\n"
        "        pass\n"
        "print('leader-ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(driver.BootstrapStageTimeout) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script, str(grandchild_pid_file),
            stage="onboarding",
            idle_timeout=1.0,
            wall_timeout=10.0,
            poll_interval=0.05,
        )

    assert caught.value.stage == "onboarding"
    assert caught.value.reason == "stalled"
    assert grandchild_pid_file.is_file()
    gc_pid = int(grandchild_pid_file.read_text(encoding="ascii").strip())
    assert _wait_pid_dead(gc_pid, timeout=5.0), f"TERM-resistant grandchild {gc_pid} survived timeout"


def test_blocked_unread_stderr_pipe_still_enforces_wall_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When redirected stderr is a full, unread OS pipe, driver.run() must still
    enforce wall_timeout and raise BootstrapStageTimeout without hanging on a
    blocked stderr lock."""
    read_fd, write_fd = os.pipe()
    write_stream = os.fdopen(write_fd, "w", encoding="utf-8", errors="replace")
    out_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", write_stream)

    # Flood stderr with >512 KiB (exceeding OS pipe buffer) and loop forever.
    script = (
        "import sys, time\n"
        "chunk = 'X' * 16384 + '\\n'\n"
        "for _ in range(40):\n"
        "    sys.stderr.write(chunk)\n"
        "    sys.stderr.flush()\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    try:
        with pytest.raises(driver.BootstrapStageTimeout) as caught:
            driver.run(
                sys.executable, "-I", "-B", "-c", script,
                stage="onboarding",
                idle_timeout=5.0,
                wall_timeout=0.6,
                poll_interval=0.05,
            )
        elapsed = time.monotonic() - started
        assert caught.value.stage == "onboarding"
        assert caught.value.reason == "wall-clock"
        assert elapsed < 4.5
    finally:
        # Drain/close read end first so any blocked daemon writer thread unblocks cleanly.
        try:
            os.close(read_fd)
        except OSError:
            pass
        try:
            write_stream.close()
        except OSError:
            pass


def test_posix_cleanup_refuses_to_signal_already_reaped_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a POSIX leader has already been reaped (returncode is not None),
    _ProcessScope.terminate() must refuse to call os.killpg on the numeric PGID
    so a reused process-group ID can never be signaled."""
    killpg_calls: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))

    class ReapedProc:
        pid = 424242
        returncode: int | None = 0

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "killpg", fake_killpg, raising=False)
    scope = driver._ProcessScope(ReapedProc())  # type: ignore[arg-type]
    scope.terminate()
    assert killpg_calls == []


def test_startup_time_worker_before_immediate_failure_is_terminated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that spawns a background worker immediately at startup (with no
    delay) and exits nonzero must still have that worker terminated by the
    pre-resume Windows Job Object / unreaped POSIX process group."""
    worker_pid_file = tmp_path / "startup_worker.pid"
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    script = (
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        "w = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=flags)\n"
        "Path(sys.argv[1]).write_text(str(w.pid), encoding='ascii')\n"
        "raise SystemExit(23)\n"
    )
    with pytest.raises(subprocess.CalledProcessError) as caught:
        driver.run(
            sys.executable, "-I", "-B", "-c", script, str(worker_pid_file),
            stage="onboarding",
            idle_timeout=5.0,
            wall_timeout=10.0,
            poll_interval=0.05,
        )

    assert caught.value.returncode == 23
    assert worker_pid_file.is_file()
    worker_pid = int(worker_pid_file.read_text(encoding="ascii").strip())
    assert _wait_pid_dead(worker_pid, timeout=5.0), f"startup worker {worker_pid} escaped containment"


def test_subprocess_driver_exits_124_cleanly_with_unread_full_stderr_pipe() -> None:
    """When a real driver subprocess has its stderr redirected to an unread full
    OS pipe, interpreter shutdown must not deadlock on Python's BufferedWriter
    lock and must exit cleanly with status 124."""
    driver_dir = str(Path(driver.__file__).resolve().parent)
    runner_script = (
        "import sys\n"
        f"sys.path.insert(0, {driver_dir!r})\n"
        "import driver\n"
        "flood = (\n"
        "    'import sys, time\\n'\n"
        "    'chunk = \"E\" * 16384 + \"\\\\n\"\\n'\n"
        "    'for _ in range(40):\\n'\n"
        "    '    sys.stderr.write(chunk)\\n'\n"
        "    '    sys.stderr.flush()\\n'\n"
        "    'time.sleep(60)\\n'\n"
        ")\n"
        "try:\n"
        "    driver.run(sys.executable, '-I', '-B', '-c', flood,\n"
        "               stage='onboarding', idle_timeout=5.0, wall_timeout=0.6, poll_interval=0.05)\n"
        "except driver.BootstrapStageTimeout:\n"
        "    raise SystemExit(124)\n"
    )
    started = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", runner_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        # Deliberately NEVER read proc.stdout or proc.stderr while waiting for exit.
        rc = proc.wait(timeout=6.0)
        elapsed = time.monotonic() - started
        assert rc == 124
        assert elapsed < 5.5
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def test_regular_file_output_redirection_preserves_progress_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redirecting stdout/stderr to regular files (e.g. >bootstrap.log 2>&1 on
    Linux where epoll rejects regular files) must preserve all progress and
    failure diagnostics."""
    out_file = tmp_path / "stdout.log"
    err_file = tmp_path / "stderr.log"
    with out_file.open("w", encoding="utf-8") as out_fh, err_file.open("w", encoding="utf-8") as err_fh:
        monkeypatch.setattr(sys, "stdout", out_fh)
        monkeypatch.setattr(sys, "stderr", err_fh)
        with pytest.raises(subprocess.CalledProcessError) as caught:
            driver.run(
                sys.executable, "-I", "-B", "-c",
                "import sys; print('file-progress-line', flush=True); "
                "print('file-error-detail', file=sys.stderr, flush=True); raise SystemExit(9)",
                stage="onboarding",
                idle_timeout=5.0,
                wall_timeout=10.0,
                poll_interval=0.05,
            )
    assert caught.value.returncode == 9
    assert "file-progress-line" in out_file.read_text(encoding="utf-8")
    err_text = err_file.read_text(encoding="utf-8")
    assert "[bootstrap] stage: onboarding" in err_text
    assert "file-error-detail" in err_text
    assert "stage 'onboarding' failed with exit code 9" in err_text


def test_terminating_driver_subprocess_cleans_up_active_stage_child(tmp_path: Path) -> None:
    """Terminating the driver subprocess itself (SIGTERM on POSIX; TerminateProcess
    closing the KILL_ON_JOB_CLOSE Job on Windows) must terminate its active stage
    child rather than leaving an orphaned stage mutating the footprint."""
    child_pid_file = tmp_path / "stage_child.pid"
    driver_dir = str(Path(driver.__file__).resolve().parent)
    runner_script = (
        "import sys\n"
        f"sys.path.insert(0, {driver_dir!r})\n"
        "import driver\n"
        "stage_code = (\n"
        "    'import os, sys, time\\n'\n"
        "    'from pathlib import Path\\n'\n"
        "    'Path(sys.argv[1]).write_text(str(os.getpid()), encoding=\"ascii\")\\n'\n"
        "    'print(\"stage-live\", flush=True)\\n'\n"
        "    'time.sleep(60)\\n'\n"
        ")\n"
        "driver.run(sys.executable, '-I', '-B', '-c', stage_code, sys.argv[1],\n"
        "           stage='onboarding', idle_timeout=30.0, wall_timeout=60.0, poll_interval=0.05)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", runner_script, str(child_pid_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if child_pid_file.is_file() and child_pid_file.read_text(encoding="ascii").strip():
                break
            assert proc.poll() is None, "driver exited before stage child started"
            time.sleep(0.05)
        assert child_pid_file.is_file()
        stage_pid = int(child_pid_file.read_text(encoding="ascii").strip())
        assert _pid_alive(stage_pid)

        proc.terminate()
        proc.wait(timeout=10.0)
        assert _wait_pid_dead(stage_pid, timeout=5.0), f"stage child {stage_pid} survived driver termination"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
