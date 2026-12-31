"""Regression tests for the discovery poller's process-group teardown (#4439).

A timed-out ``list --json --mux-details`` must reap the WHOLE child subtree, not
just the direct child, so a per-worktree mux probe grandchild can never orphan
and keep pinning a core (the #4439 accumulation failure mode).
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path
from typing import cast

import pytest

from agent_bridge.routes import _worktree_exec_cleanup, worktrees
from agent_bridge.routes.worktree_refresh import WORKTREE_TIMEOUT_SENTINEL

# The process-group teardown path (os.killpg/getpgid + signal.SIGKILL) is
# POSIX-only; the source guards on hasattr(os, "killpg") and falls back to a
# direct child kill on Windows. These tests exercise that POSIX path directly
# (and reference signal.SIGKILL, which does not exist on Windows), so they are
# only meaningful where process groups are available.
_posix_groups_only = pytest.mark.skipif(
    not hasattr(os, "getpgid") or not hasattr(signal, "SIGKILL"),
    reason="process groups / SIGKILL unavailable on this platform (Windows)",
)


class _FakeProc:
    def __init__(self, pid: int = 4321, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.killed = False

    def kill(self) -> None:
        self.killed = True


def test_none_and_finished_are_noops() -> None:
    worktrees._kill_process_tree(None)  # must not raise
    worktrees._kill_process_tree(cast(asyncio.subprocess.Process, _FakeProc(returncode=0)))


@_posix_groups_only
def test_kills_process_group_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: calls.append((pgid, sig)), raising=False)

    proc = _FakeProc(pid=4321)
    worktrees._kill_process_tree(cast(asyncio.subprocess.Process, proc))

    # The whole group (pgid == pid here) gets SIGKILL; not a mere direct kill().
    assert calls == [(4321, getattr(signal, "SIGKILL", 9))]
    assert proc.killed is False


def test_falls_back_to_direct_kill_when_group_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_pid: int) -> int:
        raise OSError("no pgid")

    win_calls: list[int] = []
    monkeypatch.setattr(os, "getpgid", _boom, raising=False)
    monkeypatch.setattr(
        _worktree_exec_cleanup,
        "kill_windows_process_tree",
        win_calls.append,
    )
    proc = _FakeProc(pid=4321)
    worktrees._kill_process_tree(cast(asyncio.subprocess.Process, proc))
    if sys.platform == "win32":
        assert win_calls == [4321]
    else:
        assert win_calls == []
    assert proc.killed is True


@_posix_groups_only
def test_never_raises_on_dead_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def _gone(_pid: int) -> int:
        raise ProcessLookupError

    monkeypatch.setattr(os, "getpgid", _gone, raising=False)
    proc = _FakeProc(pid=4321)
    worktrees._kill_process_tree(cast(asyncio.subprocess.Process, proc))
    assert proc.killed is False


def test_collect_verified_descendants_leaf_first_and_skips_recycled_older_pids() -> None:
    census = {
        10: (1, "2000"),
        20: (10, "2100"),
        30: (20, "2200"),
        40: (10, "1500"),  # recycled PID older than parent 10 -> must be excluded
    }
    descendants = _worktree_exec_cleanup.collect_verified_descendants(10, census)
    assert descendants == [(30, "2200"), (20, "2100")]


def test_kill_windows_process_tree_retains_snapshot_birth_across_pid_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a descendant PID is recycled after the atomic census, cleanup must pass
    the snapshot's original birth token (never re-querying the replacement's birth),
    so terminate_pid_if_identity fails closed without killing the replacement."""
    import zdd.diagnostics as zdd_diag

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        _worktree_exec_cleanup,
        "_windows_process_census",
        lambda: {10: (1, "2000"), 20: (10, "2100"), 30: (20, "2200")},
    )
    # Live PID 30 has been recycled to a brand-new unrelated process ("9999").
    live_births = {20: "2100", 30: "9999"}
    monkeypatch.setattr(zdd_diag, "process_start_time", lambda pid: live_births.get(pid))
    attempted: list[tuple[int, str | None, bool]] = []

    def fake_terminate(pid: int, expected: str | None, **_k: object) -> dict[str, object]:
        matched = expected == live_births.get(pid)
        attempted.append((pid, expected, matched))
        return {"killed": matched, "identity_verified": matched}

    monkeypatch.setattr(zdd_diag, "terminate_pid_if_identity", fake_terminate)

    _worktree_exec_cleanup.kill_windows_process_tree(10)
    assert attempted == [(30, "2200", False), (20, "2100", True)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job + child-tree cleanup")
@pytest.mark.asyncio
async def test_windows_exec_ex_timeout_kills_full_owned_grandchild_tree(tmp_path: Path) -> None:
    """When _exec_ex times out on Windows, closing the Job Object and tearing down
    the tree must terminate both the direct child and owned grandchildren."""
    from zdd.diagnostics import process_start_time, terminate_pid_if_identity

    grandchild_info = tmp_path / "grandchild.txt"
    child_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from zdd.diagnostics import process_start_time\n"
        "gc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        "    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),\n"
        ")\n"
        "birth = process_start_time(gc.pid) or ''\n"
        f"Path({str(grandchild_info)!r}).write_text(f'{{gc.pid}}:{{birth}}', encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    gc_pid: int | None = None
    gc_birth: str | None = None
    try:
        stdout, stderr = await worktrees._exec_ex(
            [sys.executable, "-c", child_code], timeout=1.2,
        )
        assert stdout is None
        assert stderr == WORKTREE_TIMEOUT_SENTINEL
        assert grandchild_info.exists(), "fixture child did not spawn grandchild before timeout"
        pid_s, birth_s = grandchild_info.read_text(encoding="utf-8").strip().split(":", 1)
        gc_pid, gc_birth = int(pid_s), birth_s
        assert gc_birth
        deadline = time.monotonic() + 5.0
        while process_start_time(gc_pid) == gc_birth and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert process_start_time(gc_pid) != gc_birth
    finally:
        if gc_pid and gc_birth and process_start_time(gc_pid) == gc_birth:
            terminate_pid_if_identity(gc_pid, gc_birth)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows direct _kill_process_tree cleanup")
@pytest.mark.asyncio
async def test_windows_kill_process_tree_kills_owned_grandchild_without_job(
    tmp_path: Path,
) -> None:
    """Even when _kill_process_tree(proc) is called without a Job Object, it must
    terminate verified Windows descendants leaf-first before killing the root child."""
    from zdd.diagnostics import process_start_time, terminate_pid_if_identity

    grandchild_info = tmp_path / "grandchild-nojob.txt"
    child_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from zdd.diagnostics import process_start_time\n"
        "gc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        "    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),\n"
        ")\n"
        "birth = process_start_time(gc.pid) or ''\n"
        f"Path({str(grandchild_info)!r}).write_text(f'{{gc.pid}}:{{birth}}', encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", child_code,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        creationflags=getattr(os, "CREATE_NO_WINDOW", 0x08000000),
    )
    gc_pid: int | None = None
    gc_birth: str | None = None
    try:
        wait_deadline = time.monotonic() + 8.0
        while not grandchild_info.exists() and time.monotonic() < wait_deadline:
            await asyncio.sleep(0.05)
        assert grandchild_info.exists()
        pid_s, birth_s = grandchild_info.read_text(encoding="utf-8").strip().split(":", 1)
        gc_pid, gc_birth = int(pid_s), birth_s
        assert gc_birth
        assert process_start_time(gc_pid) == gc_birth

        worktrees._kill_process_tree(proc)
        await asyncio.wait_for(proc.wait(), timeout=5)
        deadline = time.monotonic() + 5.0
        while process_start_time(gc_pid) == gc_birth and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert process_start_time(gc_pid) != gc_birth
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if gc_pid and gc_birth and process_start_time(gc_pid) == gc_birth:
            terminate_pid_if_identity(gc_pid, gc_birth)
