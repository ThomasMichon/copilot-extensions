from __future__ import annotations

import json
import os
import platform
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent_worktrees import (
    activity,
    guarded_anchors,
    local_cache_refresh as lcr,
    local_cache_worker as worker,
    locks,
    reclaim,
    sessions,
)

if TYPE_CHECKING:
    from agent_worktrees import tracking


def _state(path: Path) -> dict[str, Any]:
    state = worker._read(path)
    assert state is not None
    return state


@pytest.mark.parametrize("kind", ["ordinary", "linked", "relative", "bare"])
def test_metadata_resolution_never_spawns_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    if kind == "bare":
        (root / "HEAD").write_text("ref: refs/heads/main\n")
        (root / "objects").mkdir()
        git_dir = root
    elif kind == "ordinary":
        git_dir = root / ".git"
        git_dir.mkdir()
    else:
        git_dir = tmp_path / "admin"
        git_dir.mkdir()
        target = str(git_dir) if kind == "linked" else "..\\admin" if os.name == "nt" else "../admin"
        (root / ".git").write_text(f"gitdir: {target}\n")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn Git"))
    assert lcr._worker_directory(root) == git_dir / "agent-worktrees-local-guidance"


def test_darwin_birth_identity_allows_queue_and_acknowledgement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    class Query:
        def __call__(self, pid: int, flavor: int, argument: int, buffer: Any, size: int) -> int:
            info = buffer._obj
            info.pid, info.start_seconds, info.start_microseconds = pid, 1234, 567
            return size

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(proc_pidinfo=Query()))
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: SimpleNamespace(pid=os.getpid(), wait=lambda: 0))
    monkeypatch.setattr(lcr, "refresh_local_cache", lambda root, **kwargs: lcr.RefreshResult("ready", changed=1))
    directory = tmp_path / "worker"
    assert worker.queue(tmp_path, directory).status == "queued"
    state = json.loads((directory / "request.json").read_text())
    assert state["owner"]["start_time"] == "1234:567"
    assert worker.run(tmp_path, directory, state["request_id"]) == 0
    assert json.loads((directory / "request.json").read_text())["phase"] == "done"


def test_dispatch_reservation_survives_the_pre_acknowledgement_gap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[list[str]] = []
    results: list[lcr.RefreshResult] = []
    errors: list[Exception] = []
    directory = tmp_path / "worker"
    monkeypatch.setattr(worker, "_owner", lambda pid: {"pid": pid, "start_time": "fixture"})
    monkeypatch.setattr(locks, "lock_is_live", lambda owner: True)
    monkeypatch.setattr(worker, "windowless_daemon_kwargs", lambda **kwargs: {})

    def spawn(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(pid=123, wait=lambda: 0)

    monkeypatch.setattr(subprocess, "Popen", spawn)

    def first() -> None:
        try:
            results.append(worker.queue(tmp_path, directory))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(5)
        blocked = worker.queue(tmp_path, directory)
        assert blocked.status == "failed"
        assert "reserved" in blocked.detail
        assert "not queued" in blocked.detail
    finally:
        release.set()
        thread.join(5)
    assert not errors
    assert len(calls) == 1
    assert results[0].status == "queued"
    still_pending = worker.queue(tmp_path, directory)
    assert still_pending.status == "queued"
    assert "already active" in still_pending.detail
    assert len(calls) == 1
    state = json.loads((directory / "request.json").read_text())
    assert state["owner"]["pid"] == 123
    assert state["request_id"] == calls[0][-1]


def test_rendering_keeps_no_administrative_lease_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    calls: list[Path] = []

    def prepare(root: Path) -> str:
        gate = worker._gate(directory)
        gate.acquire()
        gate.release()
        assert _state(directory / "request.json")["phase"] == "running"
        calls.append(root)
        return ""

    monkeypatch.setattr(guarded_anchors, "prepare", prepare)

    def refresh(root: Path, **kwargs: object) -> lcr.RefreshResult:
        gate = worker._gate(directory)
        gate.acquire()
        gate.release()
        state = json.loads((directory / "request.json").read_text())
        assert state["phase"] == "running"
        return lcr.RefreshResult("ready", changed=3)

    monkeypatch.setattr(lcr, "refresh_local_cache", refresh)
    assert worker.run(tmp_path, directory) == 0
    state = json.loads((directory / "request.json").read_text())
    assert state["phase"] == "done"
    assert state["result"]["installed"] == 3
    assert state["result"]["restart_required"] is True
    assert state["result"]["model_admission"] == "unknown"
    assert "3 installed" in (directory / "refresh.log").read_text()
    assert calls == [tmp_path]


def test_guard_preparation_failure_keeps_guidance_delivery_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    diagnostic = "[guarded-anchors] preparation failed; publication/withdrawal unconfirmed: fixture\n"
    monkeypatch.setattr(guarded_anchors, "prepare", lambda root: diagnostic)
    monkeypatch.setattr(lcr, "refresh_local_cache", lambda root, **kwargs: lcr.RefreshResult("ready", changed=1))

    assert worker.run(tmp_path, directory) == 1

    state = _state(directory / "request.json")
    assert state["result"]["status"] == "partial"
    assert state["result"]["installed"] == 1
    assert diagnostic.strip() in (directory / "refresh.log").read_text()


def test_overlapping_requests_coalesce_and_share_one_copy_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    clock = [0.0]
    timeouts: list[float] = []
    guard_calls: list[Path] = []

    def prepare(root: Path) -> str:
        guard_calls.append(root)
        return ""

    monkeypatch.setattr(guarded_anchors, "prepare", prepare)
    monkeypatch.setattr(lcr, "DEFAULT_TIMEOUT_S", 2.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=lambda: clock[0],
    ))

    def refresh(root: Path, *, timeout: float) -> lcr.RefreshResult:
        timeouts.append(timeout)
        if len(timeouts) < 3:
            for _ in range(3):
                assert worker.queue(root, directory).status == "queued"
        clock[0] += 0.5
        return lcr.RefreshResult("ready", removed=1 if len(timeouts) == 1 else 0)

    monkeypatch.setattr(lcr, "refresh_local_cache", refresh)
    assert worker.run(tmp_path, directory) == 0
    assert timeouts == [2.0, 1.5, 1.0]
    assert guard_calls == [tmp_path] * 3
    state = _state(directory / "request.json")
    assert state["phase"] == "done"
    assert state["pending_rerun"] is False
    assert state["result"]["restart_required"] is True


def test_pending_copy_at_budget_exhaustion_cannot_report_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    clock = [0.0]
    monkeypatch.setattr(lcr, "DEFAULT_TIMEOUT_S", 2.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(
        monotonic=lambda: clock[0], time=lambda: clock[0],
    ))

    def refresh(root: Path, *, timeout: float) -> lcr.RefreshResult:
        assert timeout == 2.0
        assert worker.queue(root, directory).status == "queued"
        clock[0] = 2.0
        return lcr.RefreshResult("ready", changed=1)

    monkeypatch.setattr(lcr, "refresh_local_cache", refresh)
    assert worker.run(tmp_path, directory) == 1
    state = _state(directory / "request.json")
    assert state["phase"] == "failed"
    assert state["result"]["status"] == "timeout"
    assert state["result"]["restart_required"] is True
    assert "another copy requested" in (directory / "refresh.log").read_text()


def test_completion_reservation_never_acknowledges_an_unrecorded_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    original = worker._save
    results: list[lcr.RefreshResult] = []

    def save(path: Path, state: dict[str, Any]) -> None:
        if state["phase"] == "done":
            results.append(worker.queue(tmp_path, directory))
        original(path, state)

    monkeypatch.setattr(worker, "_save", save)
    monkeypatch.setattr(lcr, "refresh_local_cache", lambda root, **kwargs: lcr.RefreshResult("ready"))
    assert worker.run(tmp_path, directory) == 0
    assert len(results) == 1
    assert results[0].status == "failed"
    assert "request not queued" in results[0].detail


@pytest.mark.parametrize("status,changed,phase,restart", [
    ("ready", 0, "done", False), ("partial", 1, "done", True),
    ("failed", 0, "failed", False), ("timeout", 0, "failed", False),
])
def test_completion_status_preserves_failure_and_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: lcr.RefreshStatus, changed: int, phase: str,
    restart: bool,
) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    monkeypatch.setattr(lcr, "refresh_local_cache", lambda root, **kwargs: lcr.RefreshResult(status, changed=changed))
    worker.run(tmp_path, directory)
    state = json.loads((directory / "request.json").read_text())
    assert state["phase"] == phase
    assert state["result"]["restart_required"] is restart
    assert state["result"]["model_admission"] == "unknown"


def test_reaper_preserves_completed_partial_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "log_event", lambda *a, **kw: None)
    state = {
        "version": 1, "root": str(tmp_path), "request_id": "finished",
        "phase": "done", "owner": worker._owner(os.getpid()),
        "completed_at": 1.0, "result": {"status": "partial", "installed": 2},
    }
    worker._save(tmp_path, state)
    worker._log(tmp_path, "original partial result")
    worker._reap(cast("subprocess.Popen[Any]", SimpleNamespace(wait=lambda: 1)), tmp_path, tmp_path, "finished")
    assert _state(tmp_path / "request.json") == state
    assert (tmp_path / "refresh.log").read_text() == "original partial result\n"


def test_latest_result_is_a_bounded_utf8_snapshot(tmp_path: Path) -> None:
    worker._log(tmp_path, chr(233) * 20_000)
    path = tmp_path / "refresh.log"
    assert len(path.read_bytes()) <= worker._MAX_LOG_BYTES
    assert "[truncated]" in path.read_text(encoding="utf-8")
    worker._log(tmp_path, "new result")
    assert path.read_text() == "new result\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows readers deny file replacement while open")
@pytest.mark.parametrize("filename", ["request.json", "refresh.log"])
def test_snapshot_publication_waits_for_a_transient_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str) -> None:
    path = tmp_path / filename
    path.write_text("old")
    opened = threading.Event()
    release = threading.Event()

    def reader() -> None:
        with path.open("rb"):
            opened.set()
            assert release.wait(5)

    thread = threading.Thread(target=reader)
    thread.start()
    replace = os.replace
    attempts: list[bool] = []

    def observed_replace(source: str, destination: str) -> None:
        attempts.append(True)
        try:
            return replace(source, destination)
        finally:
            release.set()

    monkeypatch.setattr(os, "replace", observed_replace)
    try:
        assert opened.wait(5)
        worker._write(path, "new")
    finally:
        release.set()
        thread.join(5)
    assert path.read_text() == "new"
    assert len(attempts) >= 2


def test_snapshot_publication_surfaces_persistent_denial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "request.json"
    path.write_text("old")
    calls: list[bool] = []

    def denied(source: str, destination: str) -> None:
        calls.append(True)
        raise PermissionError("persistent denial")

    monkeypatch.setattr(os, "replace", denied)
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    with pytest.raises(PermissionError, match="persistent denial"):
        worker._write(path, "new")
    assert len(calls) == 5
    assert path.read_text() == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_queued_worker_protects_finalize_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees import __main__ as main, finalize

    root = tmp_path / "checkout"
    directory = root / ".git" / "agent-worktrees-local-guidance"
    directory.mkdir(parents=True)
    worker._save(directory, {
        "version": 1, "root": str(root.resolve()), "request_id": "fixture",
        "phase": "queued", "owner": worker._owner(os.getpid()),
    })
    record = cast("tracking.WorktreeRecord", SimpleNamespace(worktree_path=str(root), worktree_id="fixture"))
    assert finalize._has_live_session(record)
    monkeypatch.setattr(main, "_hosted_session_blocks_cleanup", lambda rec: False)
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(main, "_fresh_bound_live_hint", lambda rec: False)
    monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
    active = main._build_active_paths([record], cast("sessions.SessionContext", SimpleNamespace(active_sessions={})))
    assert sessions._normalize_path(str(root)) in active
    monkeypatch.setattr(locks, "lock_is_live", lambda owner: False)
    assert not worker.is_active(root)


def test_unconfirmed_admission_lock_remains_active_without_request(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    directory = root / ".git" / "agent-worktrees-local-guidance"
    directory.mkdir(parents=True)
    (directory / "local-guidance.lock").write_text("", encoding="utf-8")
    assert worker.is_active(root)


def test_wrong_request_cannot_claim_an_existing_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "worker"
    directory.mkdir()
    worker._save(directory, {
        "version": 1, "root": str(tmp_path), "request_id": "current",
        "phase": "queued", "owner": worker._owner(os.getpid()),
    })
    def forbidden(root: Path) -> None:
        raise AssertionError("must not render")

    monkeypatch.setattr(lcr, "refresh_local_cache", forbidden)
    try:
        worker.run(tmp_path, directory, "wrong")
    except ValueError as exc:
        assert "not confirmed" in str(exc)
    else:
        raise AssertionError("foreign request was admitted")
