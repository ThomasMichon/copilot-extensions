"""Native integration tests for stdout_fd streaming under run_caller_owned."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_procutil._linux_pidfd import open_pidfd
from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OutputLimitExceeded, run_caller_owned


def test_run_caller_owned_stdout_fd_streams_binary_with_stdin_and_stderr(
    tmp_path: Path,
) -> None:
    """stdout_fd writes directly to the file descriptor while preserving stdin and stderr."""
    target = tmp_path / "stream.bin"
    script = (
        "import sys; "
        "prefix = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(prefix + b'\\x01\\x02\\x03\\x04' * (512 * 1024)); "
        "sys.stderr.buffer.write(b'diag-ok\\n')"
    )
    with target.open("wb") as output:
        result = run_caller_owned(
            [sys.executable, "-c", script],
            timeout=30.0,
            max_stdout_bytes=1,
            max_stderr_bytes=65536,
            binary=True,
            input_bytes=b"HDR:",
            budget=OwnedExecutionBudget(time.monotonic() + 30.0, 5.0),
            stdout_fd=output.fileno(),
        )
    assert result.returncode == 0
    assert result.stdout is None
    assert result.stderr == b"diag-ok\n"
    data = target.read_bytes()
    assert data == b"HDR:" + b"\x01\x02\x03\x04" * (512 * 1024)


def test_run_caller_owned_stdout_fd_enforces_stderr_output_limit(
    tmp_path: Path,
) -> None:
    """Streaming stdout_fd still raises OutputLimitExceeded when stderr exceeds max_stderr_bytes."""
    target = tmp_path / "stderr-limit.bin"
    script = "import sys; sys.stdout.buffer.write(b'ok'); sys.stderr.buffer.write(b'E' * 4096)"
    with target.open("wb") as output, pytest.raises(OutputLimitExceeded) as exc_info:
        run_caller_owned(
            [sys.executable, "-c", script],
            timeout=30.0,
            max_stdout_bytes=1,
            max_stderr_bytes=256,
            binary=True,
            budget=OwnedExecutionBudget(time.monotonic() + 30.0, 5.0),
            stdout_fd=output.fileno(),
        )
    assert exc_info.value.stream == "stderr"
    assert exc_info.value.limit == 256


def _linux_birth(pid: int) -> str:
    stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    return stat_text.rpartition(")")[2].split()[19]


def _pidfd_exited(fd: int) -> bool:
    poller: Any = getattr(select, "poll")()
    poller.register(fd, getattr(select, "POLLIN"))
    return bool(poller.poll(0))


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux pidfd observer required for identity-bound caller-death test",
)
def test_run_caller_owned_stdout_fd_retires_descendant_on_caller_death(
    tmp_path: Path,
) -> None:
    """Killing the caller retires the child writing to stdout_fd via POSIX lifetime pipe."""
    id_file = tmp_path / "child.json"
    out_file = tmp_path / "child.out"
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    child_code = (
        "import json, os, pathlib, sys, time; "
        "pid = os.getpid(); "
        "birth = pathlib.Path(f'/proc/{pid}/stat').read_text('ascii').rpartition(')')[2].split()[19]; "
        f"pathlib.Path({str(id_file)!r}).write_text(json.dumps({{'pid': pid, 'birth': birth}})); "
        "sys.stdout.buffer.write(b'alive'); sys.stdout.buffer.flush(); time.sleep(60)"
    )
    caller_code = (
        f"import sys; sys.path.insert(0, {src_root!r}); "
        "from agent_procutil.owned_process import run_caller_owned; "
        f"f = open({str(out_file)!r}, 'wb'); "
        f"run_caller_owned([sys.executable, '-c', {child_code!r}], timeout=60.0, "
        "max_stdout_bytes=1, max_stderr_bytes=4096, binary=True, stdout_fd=f.fileno())"
    )
    caller = subprocess.Popen(
        [sys.executable, "-c", caller_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    child_fd: int | None = None
    sigkill: int = getattr(signal, "SIGKILL")
    try:
        deadline = time.monotonic() + 10.0
        while not id_file.exists() or not id_file.read_text().strip():
            if caller.poll() is not None:
                err_bytes = caller.stderr.read() if caller.stderr else b""
                pytest.fail(f"caller exited early: {err_bytes!r}")
            assert time.monotonic() < deadline, "timed out waiting for child identity"
            time.sleep(0.05)
        recorded = json.loads(id_file.read_text(encoding="utf-8"))
        child_pid = int(recorded["pid"])
        candidate_fd = open_pidfd(child_pid)
        try:
            assert _linux_birth(child_pid) == recorded["birth"]
        except BaseException:
            os.close(candidate_fd)
            raise
        child_fd = candidate_fd

        caller.send_signal(sigkill)
        caller.wait(timeout=5.0)
        retire_deadline = time.monotonic() + 5.0
        while time.monotonic() < retire_deadline:
            if _pidfd_exited(child_fd):
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"child {child_pid} survived caller SIGKILL")
    finally:
        if child_fd is not None:
            try:
                if not _pidfd_exited(child_fd):
                    getattr(signal, "pidfd_send_signal")(child_fd, sigkill)
            except OSError:
                pass
            os.close(child_fd)
        if caller.poll() is None:
            caller.kill()
            caller.wait(timeout=5.0)
