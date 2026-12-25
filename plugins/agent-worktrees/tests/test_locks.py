"""Tests for the provable-liveness lock-file primitive (#4272).

The shared mechanism of the session-state lattice: a JSON lock file whose
liveness is proved by PID + process start-time, so a crash (no teardown) leaves
a detectably stale lock rather than a false "alive". Covers the round-trip, the
start-time reuse guard, fail-open on an unprovable-but-alive owner, and
best-effort I/O (torn/absent files never raise).
"""

from __future__ import annotations

import json
import os
import platform
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agent_worktrees import locks

# ── process_start_time / _pid_alive on the live test process ──

def test_start_time_of_self_is_stable_token() -> None:
    t1 = locks.process_start_time(os.getpid())
    t2 = locks.process_start_time(os.getpid())
    assert t1 is not None and t1 == t2  # stable within a process


def test_start_time_of_dead_pid_is_none() -> None:
    # A pid that is essentially never live. Best-effort: None (can't read).
    assert locks.process_start_time(999_999_999) is None


@pytest.mark.parametrize("outcome", ["ready", "short", "wrong-pid", "invalid-time", "denied"])
def test_darwin_start_time_uses_native_microsecond_identity(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    import ctypes

    class Query:
        def __call__(
            self, pid: int, flavor: int, argument: int, buffer: Any, size: int,
        ) -> int:
            assert (pid, flavor, argument, size) == (4242, 3, 0, 136)
            info = buffer._obj
            assert type(info).start_seconds.offset == 120
            assert type(info).start_microseconds.offset == 128
            info.pid = 1 if outcome == "wrong-pid" else pid
            info.start_seconds = 1234
            info.start_microseconds = 1_000_000 if outcome == "invalid-time" else 567
            return 0 if outcome == "denied" else size - 1 if outcome == "short" else size

    def library(path: str, **kwargs: Any) -> Any:
        assert path == "/usr/lib/libproc.dylib"
        return type("LibProc", (), {"proc_pidinfo": Query()})()

    monkeypatch.setattr(ctypes, "CDLL", library)
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(locks, "_start_time_posix", lambda pid: pytest.fail("macOS has no /proc"))
    assert locks.process_start_time(4242) == ("1234:567" if outcome == "ready" else None)


def test_darwin_identity_failure_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    def missing(*args: Any, **kwargs: Any) -> Any:
        raise OSError("libproc unavailable")

    monkeypatch.setattr(ctypes, "CDLL", missing)
    assert locks.process_start_time(4242) is None


def test_pid_alive_self_and_dead() -> None:
    assert locks._pid_alive(os.getpid()) is True
    assert locks._pid_alive(999_999_999) is False
    assert locks._pid_alive(0) is False
    assert locks._pid_alive(-1) is False


def test_pid_alive_is_public_alias() -> None:
    assert locks.pid_alive(os.getpid()) is True
    assert locks.pid_alive(999_999_999) is False


# ── delegates to the shared liveness primitive ──
#
# _pid_alive doubles as the launcher-shell reaper's parent-liveness veto, where a
# false "dead" gets a LIVE process killed. The actual OS-level probe (and its
# fail-open contract on an unprovable pid -- an access-denied answer proves the
# pid exists, so it must read alive) now lives in single_instance_lease, the
# same primitive the self-retire/reaper backstop uses (process-slot-ownership
# Phase 4, the downstream tracker); its own test suite covers that contract. This
# module's own guard is the ``pid <= 0`` short-circuit and the delegation itself.

def test_pid_alive_non_positive_short_circuits_without_delegating() -> None:
    with patch("single_instance_lease.pid_alive") as mocked:
        assert locks._pid_alive(0) is False
        assert locks._pid_alive(-1) is False
        mocked.assert_not_called()


def test_pid_alive_delegates_to_single_instance_lease() -> None:
    with patch(
        "single_instance_lease.pid_alive", return_value=True
    ) as mocked:
        assert locks._pid_alive(4242) is True
        mocked.assert_called_once_with(4242)
    with patch(
        "single_instance_lease.pid_alive", return_value=False
    ) as mocked:
        assert locks._pid_alive(4242) is False
        mocked.assert_called_once_with(4242)


@pytest.mark.parametrize("exited", [False, True])
def test_lock_is_running_warns_once_per_owner_until_success(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exited: bool,
) -> None:
    from zdd import process_exit

    monkeypatch.setattr(locks, "_EXIT_WARNED_OWNERS", {})
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "_pid_alive", lambda _: True)
    monkeypatch.setattr(locks, "process_start_time", lambda _: None)
    readable = False

    def observe(pid: int, birth: str) -> bool:
        if readable:
            return exited
        raise PermissionError(f"denied {pid}/{birth}")

    monkeypatch.setattr(process_exit, "observe_original_exit", observe)
    owner = {"pid": 42, "start_time": "1001"}
    for data in (owner, owner, {"pid": 42, "start_time": "1002"}, {"pid": 43, "start_time": "1001"}):
        assert locks.lock_is_running(data) is True
    readable = True
    assert locks.lock_is_running(owner) is not exited
    readable = False
    assert locks.lock_is_running(owner) is True
    assert [
        message.rsplit(": ", 1)[-1] for message in caplog.messages
        if message.startswith("Owner exit evidence unavailable; retaining liveness protection:")
    ] == ["denied 42/1001", "denied 42/1002", "denied 43/1001", "denied 42/1001"]


# ── write_lock / read_lock round-trip ──

def test_write_read_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "mux.aaaa.lock"
    assert locks.write_lock(p, extra={"worktree_id": "aaaa"}) is True
    data = locks.read_lock(p)
    assert data is not None
    assert data["pid"] == os.getpid()
    assert data["schema"] == locks.LOCK_SCHEMA
    assert data["worktree_id"] == "aaaa"
    assert data["start_time"] == locks.process_start_time(os.getpid())
    assert isinstance(data["created_at"], (int, float))


def test_write_lock_creates_parent_dir(tmp_path: Path) -> None:
    p = tmp_path / "nested" / "deep" / "bridge.sid.lock"
    assert locks.write_lock(p) is True
    assert p.exists()


def test_write_lock_atomic_replace_overwrites(tmp_path: Path) -> None:
    p = tmp_path / "mux.aaaa.lock"
    locks.write_lock(p, pid=111, extra={"v": 1})
    locks.write_lock(p, pid=222, extra={"v": 2})
    data = locks.read_lock(p)
    assert data is not None and data["pid"] == 222 and data["v"] == 2
    # No leftover temp files beside it.
    assert [f.name for f in tmp_path.iterdir()] == ["mux.aaaa.lock"]


def test_read_lock_absent_is_none(tmp_path: Path) -> None:
    assert locks.read_lock(tmp_path / "nope.lock") is None


def test_read_lock_torn_is_none(tmp_path: Path) -> None:
    p = tmp_path / "torn.lock"
    p.write_text("{not valid json", encoding="utf-8")
    assert locks.read_lock(p) is None


def test_read_lock_non_object_is_none(tmp_path: Path) -> None:
    p = tmp_path / "arr.lock"
    p.write_text("[1, 2, 3]", encoding="utf-8")
    assert locks.read_lock(p) is None


# ── lock_is_live: the provable-liveness core ──

def test_live_for_this_process(tmp_path: Path) -> None:
    p = tmp_path / "self.lock"
    locks.write_lock(p)
    assert locks.lock_is_live(locks.read_lock(p)) is True
    assert locks.lock_live(p) is True


def test_dead_pid_is_not_live() -> None:
    data = {"pid": 999_999_999, "start_time": "123"}
    assert locks.lock_is_live(data) is False


def test_start_time_mismatch_is_stale_pid_reuse() -> None:
    """A live pid whose recorded start-time DIFFERS from the current one is a
    reused pid -> stale, even though the pid is alive."""
    data = {"pid": os.getpid(), "start_time": "definitely-not-the-real-token"}
    assert locks.lock_is_live(data) is False


def test_missing_recorded_start_time_fails_open_when_alive() -> None:
    """No reuse guard recorded: a live pid can't be disproved -> treated live."""
    data = {"pid": os.getpid()}  # no start_time
    assert locks.lock_is_live(data) is True


def test_unreadable_current_start_time_fails_open_when_alive() -> None:
    """Alive pid but current start-time unreadable -> can't disprove -> live."""
    data = {"pid": os.getpid(), "start_time": "123"}
    with patch("agent_worktrees.locks.process_start_time", return_value=None):
        assert locks.lock_is_live(data) is True


def test_non_dict_and_bad_pid_are_not_live() -> None:
    assert locks.lock_is_live(None) is False
    assert locks.lock_is_live({}) is False
    assert locks.lock_is_live({"pid": "notint", "start_time": "1"}) is False


# ── remove_lock ──

def test_remove_lock(tmp_path: Path) -> None:
    p = tmp_path / "m.lock"
    locks.write_lock(p)
    assert p.exists()
    locks.remove_lock(p)
    assert not p.exists()
    locks.remove_lock(p)  # idempotent, no raise
    locks.remove_lock(tmp_path / "never.lock")  # absent, no raise


# ── crash simulation: a stale lock left by a dead owner reads not-live ──

def test_crashed_owner_leaves_detectably_stale_lock(tmp_path: Path) -> None:
    """The whole point: an owner that died without teardown leaves a file whose
    recorded pid is dead -> lock_is_live False. (Simulated with a dead pid +
    a start-time token.)"""
    p = tmp_path / "mux.crashed.lock"
    payload = {"schema": locks.LOCK_SCHEMA, "pid": 999_999_999,
               "start_time": "555", "created_at": 1.0, "worktree_id": "crashed"}
    p.write_text(json.dumps(payload), encoding="utf-8")
    assert locks.lock_live(p) is False


# ── Windows atomic lock replacement and concurrent readers ──

def _win_sharing_error(code: int = 32) -> OSError:
    err = PermissionError(f"sharing violation ({code})")
    setattr(err, "winerror", code)
    return err


def test_write_lock_windows_falls_back_to_replace_file_on_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = tmp_path / "status-monitor.lock"
    real_replace = os.replace
    replace_calls: list[tuple[str, str]] = []
    win_replace_calls: list[tuple[Path, Path]] = []

    def fail_os_replace(src: str, dst: str) -> None:
        replace_calls.append((src, dst))
        raise _win_sharing_error(5)

    def fake_windows_replace(source: Path, target: Path) -> int:
        win_replace_calls.append((source, target))
        real_replace(str(source), str(target))
        return 0

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(os, "replace", fail_os_replace)
    monkeypatch.setattr(locks, "_windows_replace_file", fake_windows_replace)

    assert locks.write_lock(p, extra={"v": 7}) is True
    assert len(replace_calls) == 1
    assert len(win_replace_calls) == 1
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["v"] == 7
    assert [f.name for f in tmp_path.iterdir()] == ["status-monitor.lock"]


def test_write_lock_windows_retries_transient_sharing_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = tmp_path / "status-monitor.lock"
    real_replace = os.replace
    attempts = {"count": 0}
    sleeps: list[float] = []

    def flaky_replace(src: str, dst: str) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise _win_sharing_error(32)
        real_replace(src, dst)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(locks, "_windows_replace_file", lambda _s, _t: 32)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    assert locks.write_lock(p, extra={"v": 9}) is True
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert json.loads(p.read_text(encoding="utf-8"))["v"] == 9


def test_write_lock_windows_backs_off_when_replace_file_reports_missing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First publication against a missing target must still back off when a
    scanner transiently holds the temp source file (ReplaceFileW returns 2)."""
    p = tmp_path / "status-monitor.lock"
    real_replace = os.replace
    attempts = {"count": 0}
    sleeps: list[float] = []

    def flaky_first_publish(src: str, dst: str) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise _win_sharing_error(32)
        real_replace(src, dst)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(os, "replace", flaky_first_publish)
    monkeypatch.setattr(locks, "_windows_replace_file", lambda _s, _t: 2)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    assert not p.exists()
    assert locks.write_lock(p, extra={"v": 11}) is True
    assert attempts["count"] == 3
    assert sleeps == [locks._WINDOWS_REPLACE_DELAY_S, locks._WINDOWS_REPLACE_DELAY_S]
    assert json.loads(p.read_text(encoding="utf-8"))["v"] == 11


def test_write_lock_windows_cleans_up_temp_when_retries_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    p = tmp_path / "status-monitor.lock"

    def always_contended(_src: str, _dst: str) -> None:
        raise _win_sharing_error(32)

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(locks, "_WINDOWS_REPLACE_ATTEMPTS", 3)
    monkeypatch.setattr(os, "replace", always_contended)
    monkeypatch.setattr(locks, "_windows_replace_file", lambda _s, _t: 32)
    monkeypatch.setattr(time, "sleep", lambda _d: None)
    monkeypatch.setattr(ctypes, "WinError", lambda code: _win_sharing_error(code), raising=False)

    assert locks.write_lock(p, extra={"v": 1}) is False
    assert list(tmp_path.iterdir()) == []


def test_write_lock_windows_does_not_retry_non_sharing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = tmp_path / "status-monitor.lock"
    calls: list[tuple[str, str]] = []

    def fail_other(src: str, dst: str) -> None:
        calls.append((src, dst))
        err = OSError("disk full")
        setattr(err, "winerror", 112)
        raise err

    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(os, "replace", fail_other)
    monkeypatch.setattr(
        locks,
        "_windows_replace_file",
        lambda _s, _t: pytest.fail("non-sharing error should not invoke ReplaceFileW"),
    )

    assert locks.write_lock(p, extra={"v": 1}) is False
    assert len(calls) == 1
    assert list(tmp_path.iterdir()) == []


def test_write_lock_succeeds_under_concurrent_readers(tmp_path: Path) -> None:
    """Concurrent lock reads (including non-delete-sharing legacy readers) must
    not break atomic lock publication."""
    import threading

    p = tmp_path / "status-monitor.lock"
    assert locks.write_lock(p, extra={"v": 0}) is True
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            locks.read_lock(p)
            try:
                p.read_text(encoding="utf-8")
            except OSError:
                pass

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        for idx in range(1, 51):
            assert locks.write_lock(p, extra={"v": idx}) is True
    finally:
        stop.set()
        thread.join(timeout=5)
    data = locks.read_lock(p)
    assert data is not None and data["v"] == 50
    assert [f.name for f in tmp_path.iterdir()] == ["status-monitor.lock"]
