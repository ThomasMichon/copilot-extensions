"""Tests for ``local_cache_refresh``'s bounded subprocess helpers and the
pre-spawn launch-preparation step in ``session_host_connection.py``'s
``_connect_via_session_host``: it runs right after ``resolve_local_launch``
resolves the authoritative local ``work_dir`` and before ``spawner.spawn()``
launches the Copilot CLI process.
"""

from __future__ import annotations

import contextlib
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_bridge import local_cache_refresh as lcr
from agent_bridge.db import Database

# `_process_start_time` (below) has a Windows and a Linux (`/proc`) backend
# only -- macOS has neither, so it returns `None` there, which would make
# these tests' own `finally`-block safety net (an identity-checked force-
# kill) silently skip cleanup if the tree-kill under test ever regressed,
# leaking a real 60-second-sleeping process into the suite. Gate to the
# two platforms this facility's own CI actually runs (Windows, Linux)
# rather than claim unverified macOS coverage.
_descendant_safety_net_supported = sys.platform == "win32" or sys.platform.startswith(
    "linux"
)
_requires_descendant_safety_net = pytest.mark.skipif(
    not _descendant_safety_net_supported,
    reason=(
        "_process_start_time has no macOS backend; skip rather than risk "
        "leaking the test's own grandchild process if cleanup regresses"
    ),
)


class TestSessionHostConnectionLocalCacheOrdering:
    @pytest.fixture(autouse=True)
    def isolated_hosting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
        monkeypatch.setattr("agent_bridge.hosting_policy.require_path_hosting", lambda *_a: None)

    @pytest.mark.asyncio
    async def test_awaits_refresh_after_resolution_before_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_db: Database
    ) -> None:
        from agent_bridge.session_host_connection import _SessionHostConnectionMixin
        from agent_bridge.transport import SpawnTarget

        events: list[str] = []
        refreshing = asyncio.Event()
        release = asyncio.Event()

        async def resolve(*args: Any, **kwargs: Any) -> tuple[list[str], str, dict[str, str]]:
            events.append("resolve")
            return ["agent"], str(tmp_path), {}

        async def refresh(root: str) -> lcr.RefreshResult:
            assert root == str(tmp_path)
            events.append("refresh-start")
            refreshing.set()
            await release.wait()
            events.append("refresh-end")
            return lcr.RefreshResult("ready")

        class SpawnReached(Exception):
            pass

        async def spawn(*args: Any, **kwargs: Any) -> None:
            assert kwargs["cwd"] == str(tmp_path)
            events.append("spawn")
            raise SpawnReached

        monkeypatch.setattr("agent_bridge.transport.resolve_local_launch", resolve)
        monkeypatch.setattr("agent_bridge.local_static_preparation.prepare_for_launch", refresh)
        task = asyncio.create_task(_SessionHostConnectionMixin._connect_via_session_host(
            cast(_SessionHostConnectionMixin, SimpleNamespace(_db=tmp_db)),
            SpawnTarget(type="local", project="example", cwd=None),
            tracker=SimpleNamespace(stage=lambda *args: contextlib.nullcontext()),
            session_id="test-session",
            on_acp_event=None,
            permission_callback=None,
            spawner=SimpleNamespace(boundary="local", spawn=spawn),
        ))
        try:
            await asyncio.wait_for(refreshing.wait(), timeout=2)
            await asyncio.sleep(0)
            assert events == ["resolve", "refresh-start"]
            release.set()
            with pytest.raises(SpawnReached):
                await asyncio.wait_for(task, timeout=2)
            assert events == ["resolve", "refresh-start", "refresh-end", "spawn"]
        finally:
            release.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, SpawnReached):
                await task

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_refresh_error_logging_and_cancellation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture, cancelled: bool, tmp_db: Database,
    ) -> None:
        from agent_bridge.session_host_connection import _SessionHostConnectionMixin
        from agent_bridge.transport import SpawnTarget

        monkeypatch.setattr(
            "agent_bridge.transport.resolve_local_launch",
            AsyncMock(return_value=(["agent"], str(tmp_path), {})),
        )
        error = asyncio.CancelledError() if cancelled else RuntimeError("refresh defect")
        monkeypatch.setattr("agent_bridge.local_static_preparation.prepare_for_launch", AsyncMock(side_effect=error))
        spawn = AsyncMock(side_effect=RuntimeError("spawn reached"))
        with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
            await _SessionHostConnectionMixin._connect_via_session_host(
                cast(_SessionHostConnectionMixin, SimpleNamespace(_db=tmp_db)),
                SpawnTarget(type="local", cwd=str(tmp_path)),
                tracker=SimpleNamespace(stage=lambda *args: contextlib.nullcontext()),
                session_id="test-session",
                on_acp_event=None,
                permission_callback=None,
                spawner=SimpleNamespace(boundary="local", spawn=spawn),
            )
        if cancelled:
            spawn.assert_not_awaited()
        else:
            spawn.assert_awaited_once()
            assert "Local guidance refresh failed before spawn" in caplog.text

class TestRunBoundedTreeKill:
    @_requires_descendant_safety_net
    @pytest.mark.asyncio
    async def test_descendant_of_a_timed_out_child_does_not_survive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Real-subprocess regression: a bare ``proc.kill()`` on the direct
        child alone would leak a descendant the real CLI can spawn (an
        ``agent-worktrees`` lookup, Git subprocesses -- see
        ``scan_plugin_sources.py``). This proves ``_run_bounded`` is
        actually wired to the whole-tree kill (``_kill_tree``), not a bare
        kill of the direct child: a stand-in script spawns a grandchild and
        hangs, and the grandchild must not survive the bound -- within the
        documented hard ceiling (``timeout + _CLEANUP_GRACE_S``), asserted
        directly against elapsed wall time, not merely "eventually".

        A ``finally`` block force-kills the grandchild by PID, identity-
        checked against its start-time token (the same PID-reuse-proof
        pattern ``agent_worktrees/tests/test_git_ops.py`` uses), so a
        regression in the tree-kill path under test can never itself leak
        a live process into the suite."""
        import time

        monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)

        ready = tmp_path / "ready"
        pidfile = tmp_path / "grandchild.pid"
        grandchild_script = tmp_path / "grandchild.py"
        grandchild_script.write_text(
            f"import os, time\n"
            f"with open({str(pidfile) + '.new'!r}, 'w') as handle: handle.write(str(os.getpid()))\n"
            f"os.replace({str(pidfile) + '.new'!r}, {str(pidfile)!r})\n"
            f"time.sleep(60)\n"
        )
        script = tmp_path / "hangs.py"
        script.write_text(
            f"import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, {str(grandchild_script)!r}])\n"
            f"open({str(ready)!r}, 'w').write(str(p.pid))\n"
            f"time.sleep(60)\n"
        )

        grandchild_pid: int | None = None
        grandchild_start_time: str | None = None
        try:
            # Wide enough for a loaded host's interpreter startup to spawn the
            # grandchild before the timeout tree-kill fires.
            call_timeout = 5.0
            started = time.monotonic()
            result = await lcr._run_bounded(
                [sys.executable, str(script)], timeout=call_timeout,
            )
            elapsed = time.monotonic() - started
            assert result is None
            # The documented hard ceiling, plus a small scheduling margin
            # -- this must never silently balloon into the old ~13s
            # worst case `terminate_windows_tree`'s own SSH-tuned
            # defaults would have produced.
            assert elapsed <= call_timeout + lcr._CLEANUP_GRACE_S + 2.0, (
                f"tree-kill cleanup took {elapsed:.1f}s, past the "
                f"documented timeout + _CLEANUP_GRACE_S ceiling"
            )

            deadline = time.monotonic() + 10.0
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pidfile.exists(), "grandchild never started"
            grandchild_pid = int(pidfile.read_text().strip())
            grandchild_start_time = _process_start_time(grandchild_pid)

            deadline = time.monotonic() + 10.0
            while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _pid_alive(grandchild_pid), (
                "grandchild survived the timed-out child -- tree-kill did "
                "not reach it"
            )
        finally:
            if (
                grandchild_pid is not None
                and grandchild_start_time is not None
                and _pid_alive(grandchild_pid)
                and _process_start_time(grandchild_pid) == grandchild_start_time
            ):
                if sys.platform == "win32":
                    import subprocess as _subprocess

                    _subprocess.run(
                        ["taskkill", "/F", "/PID", str(grandchild_pid)],
                        capture_output=True, check=False,
                    )
                else:
                    import signal

                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(grandchild_pid, signal.SIGKILL)

    @_requires_descendant_safety_net
    @pytest.mark.asyncio
    @pytest.mark.parametrize("owner_exit", [False, True], ids=["legacy-budget", "owner-exit"])
    async def test_grandchild_does_not_survive_when_direct_child_exits_first(
        self, tmp_path: Path, owner_exit: bool,
    ) -> None:
        """A distinct, narrower failure mode than the above: the direct
        child exits quickly, but a grandchild it spawned inherited its
        stdout/stderr handles (the default when a child doesn't explicitly
        redirect them) and keeps them open, so ``proc.communicate()``
        still blocks -- and eventually times out -- waiting for EOF on
        those pipes. ``terminate_windows_tree``'s own "whole tree gone once
        the direct child's `proc.wait()` returns" heuristic is **wrong**
        here: the direct child already exited (its own `wait()` resolves
        near-instantly), so the old code never even attempted a forceful
        kill, leaving the real survivor -- the grandchild -- untouched.
        Closing the per-invocation kill-on-close Job Object (``_run_
        bounded``'s own ``finally``) is authoritative regardless of the
        direct child's own state, which this proves directly."""
        import time

        pidfile = tmp_path / "grandchild.pid"
        grandchild_script = tmp_path / "grandchild.py"
        grandchild_script.write_text(
            "import os, time\n"
            f"with open({str(pidfile) + '.new'!r}, 'w') as handle: handle.write(str(os.getpid()))\n"
            f"os.replace({str(pidfile) + '.new'!r}, {str(pidfile)!r})\n"
            "time.sleep(60)\n"
        )
        # No stdout/stderr redirection on the grandchild Popen call below --
        # it inherits the direct child's own (piped) handles, which is
        # exactly what keeps those pipes open after the direct child exits.
        script = tmp_path / "exits_fast.py"
        # The direct child waits (bounded) for the grandchild's pidfile before
        # exiting, so a loaded host's slow interpreter startup cannot let the
        # timeout tree-kill fire before the grandchild ever existed.
        script.write_text(
            "import os, subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(grandchild_script)!r}], "
            "stdout=sys.stdout,stderr=sys.stderr,"
            "creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))\n"
            "deadline = time.monotonic() + 4.0\n"
            f"while not os.path.exists({str(pidfile)!r}) "
            "and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
        )

        grandchild_pid: int | None = None
        grandchild_start_time: str | None = None
        try:
            call_timeout = 5.0
            started = time.monotonic()
            if owner_exit:
                result = await asyncio.wait_for(
                    lcr._run_bounded_result(
                        [sys.executable, str(script)], timeout=None, retire_group=True,
                    ),
                    timeout=call_timeout + lcr._CLEANUP_GRACE_S,
                )
                assert result.status == "completed" and result.returncode == 0
            else:
                output = await lcr._run_bounded(
                    [sys.executable, str(script)], timeout=call_timeout,
                )
                assert output is None
            elapsed = time.monotonic() - started
            assert elapsed <= call_timeout + lcr._CLEANUP_GRACE_S + 2.0, (
                f"tree-kill cleanup took {elapsed:.1f}s, past the "
                f"documented timeout + _CLEANUP_GRACE_S ceiling"
            )

            deadline = time.monotonic() + 10.0
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pidfile.exists(), "grandchild never started"
            grandchild_pid = int(pidfile.read_text().strip())
            grandchild_start_time = _process_start_time(grandchild_pid)

            deadline = time.monotonic() + 10.0
            while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _pid_alive(grandchild_pid), (
                "grandchild (inherited handles, direct child already "
                "exited) survived -- the Job Object close did not reach it"
            )
        finally:
            if (
                grandchild_pid is not None
                and grandchild_start_time is not None
                and _pid_alive(grandchild_pid)
                and _process_start_time(grandchild_pid) == grandchild_start_time
            ):
                if sys.platform == "win32":
                    import subprocess as _subprocess

                    _subprocess.run(
                        ["taskkill", "/F", "/PID", str(grandchild_pid)],
                        capture_output=True, check=False,
                    )
                else:
                    import signal

                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(grandchild_pid, signal.SIGKILL)

    @_requires_descendant_safety_net
    @pytest.mark.asyncio
    async def test_cancellation_during_communicate_still_kills_the_descendant(
        self, tmp_path: Path
    ) -> None:
        """Dedicated regression for the cancellation-safety claim
        (``_run_bounded``'s own ``except BaseException`` branch): cancel
        the awaiting task after the direct child and its grandchild have
        both started, assert ``asyncio.CancelledError`` propagates out of
        ``_run_bounded`` (never silently absorbed), and that the
        grandchild does not survive -- proving cleanup actually ran before
        the cancellation finished propagating, not just that the claim
        exists in a docstring."""
        import asyncio
        import time

        pidfile = tmp_path / "grandchild.pid"
        grandchild_script = tmp_path / "grandchild.py"
        grandchild_script.write_text(
            "import os, time\n"
            f"with open({str(pidfile) + '.new'!r}, 'w') as handle: handle.write(str(os.getpid()))\n"
            f"os.replace({str(pidfile) + '.new'!r}, {str(pidfile)!r})\n"
            "time.sleep(60)\n"
        )
        script = tmp_path / "hangs.py"
        script.write_text(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(grandchild_script)!r}])\n"
            "time.sleep(60)\n"
        )

        grandchild_pid: int | None = None
        grandchild_start_time: str | None = None
        try:
            task = asyncio.ensure_future(
                lcr._run_bounded([sys.executable, str(script)], timeout=30.0)
            )

            deadline = time.monotonic() + 10.0
            while not pidfile.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert pidfile.exists(), "grandchild never started"
            grandchild_pid = int(pidfile.read_text().strip())
            grandchild_start_time = _process_start_time(grandchild_pid)

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            deadline = time.monotonic() + 10.0
            while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _pid_alive(grandchild_pid), (
                "grandchild survived a cancelled _run_bounded call -- the "
                "cancellation-safety claim is not actually upheld"
            )
        finally:
            if (
                grandchild_pid is not None
                and grandchild_start_time is not None
                and _pid_alive(grandchild_pid)
                and _process_start_time(grandchild_pid) == grandchild_start_time
            ):
                if sys.platform == "win32":
                    import subprocess as _subprocess

                    _subprocess.run(
                        ["taskkill", "/F", "/PID", str(grandchild_pid)],
                        capture_output=True, check=False,
                    )
                else:
                    import signal

                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(grandchild_pid, signal.SIGKILL)


@pytest.mark.skipif(
    sys.platform == "win32", reason="this guard is POSIX-only code in _kill_tree"
)
class TestKillTreeIdentityGuard:
    """Direct, mocked tests of ``_kill_tree``'s POSIX identity-verification
    gate -- the repository's PID-destruction rule requires a dedicated
    mismatch/refusal unit test, not just the real end-to-end descendant
    regressions above (which only prove the happy identity path)."""

    @pytest.mark.asyncio
    async def test_refuses_to_signal_without_an_established_baseline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``expected_group_identity is None`` must fail closed -- this is
        the universal case on any POSIX platform with no identity backend
        at all (macOS: ``process_start_time`` always returns ``None``
        there), not just a transient miss. Never trust an unverified
        numeric pid."""
        from unittest.mock import AsyncMock as _AsyncMock
        from unittest.mock import MagicMock as _MagicMock

        killpg_calls: list[int] = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append(pgid))
        monkeypatch.setattr(
            "zdd.diagnostics.process_start_time", lambda pid: None
        )

        proc = _MagicMock()
        proc.pid = 4321
        proc.kill = _MagicMock()
        proc.wait = _AsyncMock(return_value=0)

        await lcr._kill_tree(proc, None, None)

        assert killpg_calls == [], (
            "os.killpg was called with no established identity baseline -- "
            "the fail-closed guard did not hold"
        )
        proc.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_refuses_to_signal_on_a_confirmed_identity_mismatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live, differing identity at the same numeric pid means the
        PID has been recycled by an unrelated process -- refuse the
        signal outright."""
        from unittest.mock import AsyncMock as _AsyncMock
        from unittest.mock import MagicMock as _MagicMock

        killpg_calls: list[int] = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append(pgid))
        monkeypatch.setattr(
            "zdd.diagnostics.process_start_time", lambda pid: "a-different-identity"
        )

        proc = _MagicMock()
        proc.pid = 4321
        proc.kill = _MagicMock()
        proc.wait = _AsyncMock(return_value=0)

        await lcr._kill_tree(proc, None, "the-original-identity")

        assert killpg_calls == [], (
            "os.killpg was called despite a confirmed identity mismatch"
        )

    @pytest.mark.asyncio
    async def test_signals_when_identity_is_established_and_not_contradicted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The common, expected-to-succeed case: a real baseline was
        captured, and the current reading either matches it or is
        ``None`` (the leader already reaped) -- the signal must proceed."""
        from unittest.mock import AsyncMock as _AsyncMock
        from unittest.mock import MagicMock as _MagicMock

        killpg_calls: list[int] = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append(pgid))
        monkeypatch.setattr(os, "getpgid", lambda pid: 1 if pid == 0 else pid)
        monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: None)

        proc = _MagicMock()
        proc.pid = 4321
        proc.kill = _MagicMock()
        proc.wait = _AsyncMock(return_value=0)

        await lcr._kill_tree(proc, None, "the-original-identity")

        assert killpg_calls == [4321]


def _process_start_time(pid: int) -> str | None:
    """A stable, per-process start-time identity token for ``pid`` -- only
    needs to be stable for the process's life and differ when the pid is
    later reused; compared for equality, never interpreted as a wall
    clock. Mirrors ``agent_worktrees.locks.process_start_time``."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            ok = k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            )
            if not ok:
                return None
            return f"{creation.dwHighDateTime}:{creation.dwLowDateTime}"
        finally:
            k32.CloseHandle(handle)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            fields = fh.read().split(")")[-1].split()
        return fields[19]  # starttime, field 22 overall (1-indexed)
    except OSError:
        return None


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        STILL_ACTIVE = 259
        return exit_code.value == STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
