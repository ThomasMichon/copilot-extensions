"""A retired Host is reaped only while its pid still names that Host.

``exited()`` also reports the Host gone when its pid now names another
process. Reaping that pid by number could consume another child's exit
status, so the reap must confirm the recorded identity first.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from agent_bridge import hosted_transport_launch as launch

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX zombie reaping")


def _has_exited(child: subprocess.Popen[bytes]) -> bool:
    """Whether ``child`` has exited, without reaping it."""
    if sys.platform == "win32":
        raise AssertionError("POSIX only")
    if sys.platform == "darwin":
        # macOS Pythons before 3.13 lack os.waitid.
        from agent_procutil._darwin_caller_owned import observe_unreaped

        return observe_unreaped(child) is not None
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _is_reaped(pid: int) -> bool:
    if sys.platform == "win32":
        raise AssertionError("POSIX only")
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return True
    return False


def _exited_child(code: int) -> tuple[subprocess.Popen[bytes], str]:
    from zdd.diagnostics import process_start_time

    child = subprocess.Popen(
        [sys.executable, "-c", f"import sys; sys.stdin.read(); sys.exit({code})"],
        stdin=subprocess.PIPE,
    )
    start = process_start_time(child.pid)
    assert start is not None
    assert child.stdin is not None
    child.stdin.close()
    deadline = time.monotonic() + 10
    while not _has_exited(child):
        assert time.monotonic() < deadline, "child did not exit"
        time.sleep(0.01)
    return child, start


def test_a_pid_now_naming_another_child_is_never_reaped() -> None:
    other, start = _exited_child(7)

    launch._reap_original_host(other.pid, f"{start}-original-host")

    _pid, status = os.waitpid(other.pid, 0)
    other.returncode = os.waitstatus_to_exitcode(status)
    assert other.returncode == 7


def test_the_original_hosts_zombie_is_reaped() -> None:
    host, start = _exited_child(0)

    launch._reap_original_host(host.pid, start)

    assert _is_reaped(host.pid)
    host.returncode = 0


def test_a_host_recorded_without_an_identity_is_left_to_its_parent() -> None:
    host, _start = _exited_child(3)

    launch._reap_original_host(host.pid, None)

    assert host.wait(timeout=10) == 3
