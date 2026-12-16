"""Regression tests for Windows-safe atomic replacement in supervisor_status_io."""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_dispatch import supervisor_status_io as status_io


def _win_lock_error(code: int) -> PermissionError:
    err = PermissionError(errno.EACCES, f"transient WinError {code}")
    cast(Any, err).winerror = code
    return err


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_all_four_status_writers_retry_transient_winerror_and_leave_no_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int,
) -> None:
    status_path = tmp_path / "supervisor-demo.status.json"
    monkeypatch.setattr(status_io, "runtime_status_path", lambda _scope: status_path)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    real_replace = os.replace
    failures_remaining = {"count": 0}
    calls = {"count": 0}

    def flaky_replace(src: Path, dst: Path) -> None:
        calls["count"] += 1
        if failures_remaining["count"] > 0:
            failures_remaining["count"] -= 1
            raise _win_lock_error(winerror)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    pid = os.getpid()
    now = time.time()

    # 1. write_cycle_start
    failures_remaining["count"] = 2
    status_io.write_cycle_start(
        status_path, 1, now, runtime_version="1.0.0", pid=pid, start_token="tok-1",
    )
    payload, err = status_io.read_status(status_path)
    assert err is None and payload is not None and payload["cycle_state"] == "running"

    # 2. write_progress
    failures_remaining["count"] = 2
    status_io.write_progress(
        status_path, {"phase": "reconciling", "cycle_id": 1, "observed_at": now},
        pid=pid, start_token="tok-1",
    )
    payload, err = status_io.read_status(status_path)
    assert err is None and payload is not None and payload["progress"]["phase"] == "reconciling"

    # 3. write_cycle_failure
    failures_remaining["count"] = 2
    status_io.write_cycle_failure("demo", 1, start_token="tok-1")
    payload, err = status_io.read_status(status_path)
    assert err is None and payload is not None and payload["cycle_state"] == "failed"

    # 4. write_runtime_status
    failures_remaining["count"] = 2
    summary = SimpleNamespace(completed_at=now + 1, progress=None, running=[], backing_off=[], dead=[])
    status_io.write_runtime_status("demo", summary, cycle_id=1, started_at=now)
    payload, err = status_io.read_status(status_path)
    assert err is None and payload is not None and payload["cycle_state"] == "completed"

    assert calls["count"] == 12  # 4 writers * (2 retries + 1 success)
    assert list(tmp_path.glob("*.tmp")) == []


def test_exhausted_winerror_propagates_and_cleans_up_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    status_path = tmp_path / "supervisor-demo.status.json"
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    attempts = {"count": 0}

    def always_denied(_src: Path, _dst: Path) -> None:
        attempts["count"] += 1
        raise _win_lock_error(5)

    monkeypatch.setattr(os, "replace", always_denied)
    with pytest.raises(PermissionError):
        status_io.write_cycle_start(
            status_path, 1, time.time(), runtime_version="1.0.0", pid=os.getpid(), start_token="tok-1",
        )
    assert attempts["count"] == status_io._STATUS_REPLACE_ATTEMPTS
    assert list(tmp_path.glob("*.tmp")) == []


def test_non_transient_error_does_not_retry_and_cleans_up_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    status_path = tmp_path / "supervisor-demo.status.json"
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    attempts = {"count": 0}

    def missing_parent(_src: Path, _dst: Path) -> None:
        attempts["count"] += 1
        raise FileNotFoundError(errno.ENOENT, "missing")

    monkeypatch.setattr(os, "replace", missing_parent)
    with pytest.raises(FileNotFoundError):
        status_io.write_cycle_start(
            status_path, 1, time.time(), runtime_version="1.0.0", pid=os.getpid(), start_token="tok-1",
        )
    assert attempts["count"] == 1
    assert slept == []
    assert list(tmp_path.glob("*.tmp")) == []


def test_concurrent_read_status_polling_does_not_crash_status_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real multi-threaded writer + rapid read_status() polling (Windows WinError 5 repro)."""
    status_path = tmp_path / "supervisor-concurrent.status.json"
    monkeypatch.setattr(status_io, "runtime_status_path", lambda _scope: status_path)
    stop = threading.Event()
    read_errors: list[str] = []
    reads = {"ok": 0}

    def poller() -> None:
        while not stop.is_set():
            payload, error = status_io.read_status(status_path)
            if error is not None and error != "status-read-unavailable":
                read_errors.append(error)
            elif payload is not None:
                reads["ok"] += 1

    thread = threading.Thread(target=poller, daemon=True)
    thread.start()
    pid = os.getpid()
    now = time.time()
    try:
        for cycle in range(1, 41):
            status_io.write_cycle_start(
                status_path, cycle, now, runtime_version="1.0.0", pid=pid, start_token="tok-1",
            )
            status_io.write_progress(
                status_path, {"phase": "tick", "cycle_id": cycle, "observed_at": now},
                pid=pid, start_token="tok-1",
            )
            summary = SimpleNamespace(
                completed_at=now + 1, progress=None, running=[], backing_off=[], dead=[],
            )
            status_io.write_runtime_status("concurrent", summary, cycle_id=cycle, started_at=now)
    finally:
        stop.set()
        thread.join(timeout=5)

    assert read_errors == []
    assert reads["ok"] > 0
    assert list(tmp_path.glob("*.tmp")) == []
