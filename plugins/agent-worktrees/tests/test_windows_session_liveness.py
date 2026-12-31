"""Regression tests for Windows Copilot CLI session liveness image and birth proof."""

from __future__ import annotations

import ctypes
import json
import os
import platform
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    locks,
    process_table_cache,
    reclaim,
    session_liveness,
    sessions,
    tracking,
)

_EPOCH_DIFF_100NS = 116444736000000000


def _unix_to_filetime(unix_seconds: float) -> int:
    return int(unix_seconds * 10_000_000) + _EPOCH_DIFF_100NS


def _fake_kernel32(
    *,
    image_path: str,
    created_unix_s: float | None,
    exit_code_value: int = 259,
    open_ok: bool = True,
    exit_ok: bool = True,
    image_ok: bool = True,
    times_ok: bool = True,
) -> SimpleNamespace:
    def open_process(*_args: Any) -> int:
        return 1 if open_ok else 0

    def get_exit_code(_handle: Any, code_ptr: Any) -> int:
        code_ptr._obj.value = exit_code_value
        return 1 if exit_ok else 0

    def query_image(_handle: Any, _flags: int, buf: Any, _size_ptr: Any) -> int:
        buf.value = image_path
        return 1 if image_ok else 0

    def get_process_times(
        _handle: Any, created_ptr: Any, _exited: Any, _kernel: Any, _user: Any,
    ) -> int:
        if not times_ok or created_unix_s is None:
            return 0
        ft = _unix_to_filetime(created_unix_s)
        created_ptr._obj.dwLowDateTime = ft & 0xFFFFFFFF
        created_ptr._obj.dwHighDateTime = (ft >> 32) & 0xFFFFFFFF
        return 1

    return SimpleNamespace(
        OpenProcess=open_process,
        GetExitCodeProcess=get_exit_code,
        QueryFullProcessImageNameW=query_image,
        GetProcessTimes=get_process_times,
        CloseHandle=lambda _handle: 1,
    )


def _setup_session(
    tmp_path: Path, session_id: str, pid: int, lock_mtime: float, cwd: Path,
) -> Path:
    sdir = tmp_path / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    lock_file = sdir / f"inuse.{pid}.lock"
    lock_file.write_text(f"{pid}\n", encoding="utf-8")
    os.utime(lock_file, (lock_mtime, lock_mtime))
    (sdir / "workspace.yaml").write_text(json.dumps({"cwd": str(cwd)}), encoding="utf-8")
    return lock_file


@pytest.mark.parametrize(
    ("image_path", "cmdline"),
    [
        (r"C:\Program Files (x86)\Microsoft\Copilot\Application\copilotapp.exe", None),
        (
            r"C:\Program Files (x86)\Microsoft\Copilot\Application"
            r"\undocked_copilot\copilotapphost.exe",
            None,
        ),
        (r"C:\Program Files\WindowsApps\Microsoft.Copilot_1.0\Copilot.exe", None),
        (r"C:\Program Files\Microsoft\Copilot\copilot.exe", None),
        (
            r"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe",
            r'"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe" --type=renderer',
        ),
        (
            r"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe",
            r'"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe" --type="renderer"',
        ),
        (
            r"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe",
            r'"C:\Users\dev\AppData\Local\Programs\CopilotDesktop\copilot.exe"'
            r' --no-sandbox --type="gpu-process"',
        ),
        (
            r"C:\Program Files\Microsoft\Copilot\copilot.exe.old-1734720000",
            None,
        ),
        (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", None),
        (
            r"C:\Program Files\nodejs\node.exe",
            r'"C:\Program Files\nodejs\node.exe" C:\app\server.js',
        ),
    ],
)
def test_windows_desktop_or_foreign_reused_pid_is_dead_and_passive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_path: str,
    cmdline: str | None,
) -> None:
    """Stale lock whose PID was reused by Copilot Desktop or another app reports dead,
    never live (even when birth predates lock), and leaves the lock file untouched."""
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    lock_mtime = 1_700_000_000.0
    lock_file = _setup_session(tmp_path, "sess-desktop", 4242, lock_mtime, cwd)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        sessions,
        "_get_kernel32",
        lambda: _fake_kernel32(image_path=image_path, created_unix_s=lock_mtime - 2.0),
    )
    monkeypatch.setattr(session_liveness, "_windows_process_cmdline", lambda _pid: cmdline)

    assert session_liveness.copilot_pid_state(4242, lock_path=lock_file) is False
    assert session_liveness.session_liveness("sess-desktop") == "dead"
    assert sessions._is_copilot_process(4242, lock_path=lock_file) is False
    # Strictly passive: lock file must remain intact.
    assert lock_file.exists()

    rec = tracking.WorktreeRecord(
        worktree_id="wt-desktop", branch="worktree/wt-desktop", worktree_path=str(cwd),
        repo="demo", machine="host", platform="windows",
        started_at="2026-10-01T10:00:00", last_resumed_at="2026-10-01T10:00:00",
        resume_count=0, title=None, status="active", completed_at=None,
        sessions=[tracking.SessionEntry(session_id="sess-desktop", started_at="")],
    )
    ctx = sessions.scan_sessions_fast([rec])
    norm = sessions._normalize_path(str(cwd))
    assert norm not in ctx.active_sessions
    assert norm not in ctx.unavailable_paths
    assert ctx.stale_locks.get(norm) == [4242]
    assert lock_file.exists()


@pytest.mark.parametrize(
    "cli_image",
    [
        r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe",
        r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe.old-1734720000",
    ],
)
def test_windows_same_image_cli_reused_pid_with_newer_or_mismatched_birth_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_image: str,
) -> None:
    """A reused PID running genuine copilot.exe (or retained copilot.exe.old-*) born
    after the stale lock or contradicting expected_birth is rejected as dead."""
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    lock_mtime = 1_700_000_000.0
    lock_file = _setup_session(tmp_path, "sess-reused-cli", 5150, lock_mtime, cwd)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(session_liveness, "_windows_process_cmdline", lambda _pid: None)

    # Case 1: New copilot.exe started 2 hours after the stale pre-reboot lock.
    monkeypatch.setattr(
        sessions,
        "_get_kernel32",
        lambda: _fake_kernel32(image_path=cli_image, created_unix_s=lock_mtime + 7200.0),
    )
    assert session_liveness.copilot_pid_state(5150, lock_path=lock_file) is False
    assert session_liveness.session_liveness("sess-reused-cli") == "dead"

    rec = tracking.WorktreeRecord(
        worktree_id="wt-reused", branch="worktree/wt-reused", worktree_path=str(cwd),
        repo="demo", machine="host", platform="windows",
        started_at="2026-10-01T10:00:00", last_resumed_at="2026-10-01T10:00:00",
        resume_count=0, title=None, status="active", completed_at=None,
        sessions=[tracking.SessionEntry(session_id="sess-reused-cli", started_at="")],
    )
    ctx = sessions.scan_sessions_fast([rec])
    norm = sessions._normalize_path(str(cwd))
    assert norm not in ctx.active_sessions
    assert ctx.stale_locks.get(norm) == [5150]
    assert lock_file.exists()

    # Case 2: Observed process predates lock_mtime, but contradicts exact expected_birth.
    actual_birth_s = lock_mtime - 10.0
    original_birth_ft = str(_unix_to_filetime(lock_mtime - 600.0))
    monkeypatch.setattr(
        sessions,
        "_get_kernel32",
        lambda: _fake_kernel32(image_path=cli_image, created_unix_s=actual_birth_s),
    )
    assert session_liveness.copilot_pid_state(
        5150, lock_path=lock_file, expected_birth=original_birth_ft,
    ) is False
    assert session_liveness.session_liveness(
        "sess-reused-cli", expected_births={5150: original_birth_ft},
    ) == "dead"


@pytest.mark.parametrize(
    ("image_path", "cmdline"),
    [
        (r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe", None),
        (r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe.old-1734720000", None),
        (
            r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe",
            r'"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe" -p "--type=renderer"',
        ),
        (
            r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe",
            r'"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe"'
            r' --prompt "--type=gpu-process"',
        ),
        (
            r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe",
            r'"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe" -sp "--type=utility"',
        ),
        (
            r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe",
            r'"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe" -- --type=renderer',
        ),
        (r"C:\Program Files\Microsoft VS Code\bin\copilot-shim\copilot.exe", None),
        (
            r"C:\Program Files\nodejs\node.exe",
            r'"C:\Program Files\nodejs\node.exe" '
            r'"C:\Users\dev\AppData\Roaming\npm\node_modules\@github\copilot\npm-loader.js"',
        ),
    ],
)
def test_windows_genuine_matching_live_cli_process_is_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_path: str,
    cmdline: str | None,
) -> None:
    """Genuine Copilot CLI (native copilot.exe or node npm-loader.js) born before its
    inuse.<pid>.lock reports live in both session_liveness and scan_sessions_fast."""
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    lock_mtime = 1_700_000_000.0
    proc_birth_s = lock_mtime - 4.0
    proc_birth_ft = str(_unix_to_filetime(proc_birth_s))
    lock_file = _setup_session(tmp_path, "sess-live-cli", 6161, lock_mtime, cwd)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        sessions,
        "_get_kernel32",
        lambda: _fake_kernel32(image_path=image_path, created_unix_s=proc_birth_s),
    )
    monkeypatch.setattr(session_liveness, "_windows_process_cmdline", lambda _pid: cmdline)

    assert session_liveness.copilot_pid_state(
        6161, lock_path=lock_file, expected_birth=proc_birth_ft,
    ) is True
    assert session_liveness.session_liveness(
        "sess-live-cli", expected_births={6161: proc_birth_ft},
    ) == "live"

    rec = tracking.WorktreeRecord(
        worktree_id="wt-live", branch="worktree/wt-live", worktree_path=str(cwd),
        repo="demo", machine="host", platform="windows",
        started_at="2026-10-01T10:00:00", last_resumed_at="2026-10-01T10:00:00",
        resume_count=0, title=None, status="active", completed_at=None,
        sessions=[tracking.SessionEntry(session_id="sess-live-cli", started_at="")],
    )
    ctx = sessions.scan_sessions_fast([rec])
    norm = sessions._normalize_path(str(cwd))
    assert ctx.active_sessions.get(norm) == ["sess-live-cli"]
    assert norm not in ctx.unavailable_paths
    assert norm not in ctx.stale_locks


@pytest.mark.parametrize(
    "fault",
    [
        "access-denied",
        "exit-unavailable",
        "image-unavailable",
        "times-unavailable",
        "node-cmdline-unreadable",
    ],
)
def test_windows_uncertain_process_observation_stays_unknown_never_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """Inconclusive Windows OS probes (access denied, failed GetProcessTimes,
    unreadable node cmdline) must remain unknown, never dead or live."""
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    lock_mtime = 1_700_000_000.0
    lock_file = _setup_session(tmp_path, "sess-unknown", 7171, lock_mtime, cwd)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    image = (
        r"C:\Program Files\nodejs\node.exe"
        if fault == "node-cmdline-unreadable"
        else r"C:\Users\dev\AppData\Local\GitHubCopilotCLI\copilot.exe"
    )
    monkeypatch.setattr(
        sessions,
        "_get_kernel32",
        lambda: _fake_kernel32(
            image_path=image,
            created_unix_s=lock_mtime - 5.0,
            open_ok=(fault != "access-denied"),
            exit_ok=(fault != "exit-unavailable"),
            image_ok=(fault != "image-unavailable"),
            times_ok=(fault != "times-unavailable"),
        ),
    )
    monkeypatch.setattr(session_liveness, "_windows_process_cmdline", lambda _pid: None)

    assert session_liveness.copilot_pid_state(7171, lock_path=lock_file) is None
    assert session_liveness.session_liveness("sess-unknown") == "unknown"

    rec = tracking.WorktreeRecord(
        worktree_id="wt-unknown", branch="worktree/wt-unknown", worktree_path=str(cwd),
        repo="demo", machine="host", platform="windows",
        started_at="2026-10-01T10:00:00", last_resumed_at="2026-10-01T10:00:00",
        resume_count=0, title=None, status="active", completed_at=None,
        sessions=[tracking.SessionEntry(session_id="sess-unknown", started_at="")],
    )
    ctx = sessions.scan_sessions_fast([rec])
    norm = sessions._normalize_path(str(cwd))
    assert norm not in ctx.active_sessions
    assert norm not in ctx.stale_locks
    assert norm in ctx.unavailable_paths
    # Keep reclaim_binding & locks imports referenced for strict-typing parity check.
    assert locks is not None and process_table_cache is not None and reclaim is not None
