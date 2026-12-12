"""Regression tests for the supervisor startup singleton-lock race."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, NoReturn

import pytest

from agent_dispatch import supervisor_daemon
from agent_dispatch.single_instance import SingleInstance, is_locked, read_holder_pid
from agent_dispatch.supervisor_daemon import SupervisorDaemon


class _FakeLauncher:
    def __init__(self) -> None:
        self.launched: list[str] = []

    def launch(self, reg: dict[str, Any], cmd: list[str]) -> NoReturn:
        self.launched.append(str(reg["id"]))
        raise AssertionError("startup lock tests never launch")


class _FakeClient:
    def __init__(self, regs: list[dict[str, Any]]) -> None:
        self._regs = regs

    def list_registrations(self, **_kw: Any) -> list[dict[str, Any]]:
        return list(self._regs)


class _FakeLock:
    def acquire(self) -> bool:
        return False

    def release(self) -> None:
        pass


def _make_daemon(client: _FakeClient, launcher: _FakeLauncher, lock: object) -> SupervisorDaemon:
    return SupervisorDaemon(
        client, "anomalous-potato", "default",
        launcher=launcher, sleep=lambda _s: None, clock=lambda: 0.0, lock=lock,
    )


def _serve_in_child(lock_path: Path) -> subprocess.CompletedProcess[str]:
    """Run a real ``SupervisorDaemon.serve(once=True)`` in a child process."""
    child = (
        "import sys\n"
        "from agent_dispatch.single_instance import SingleInstance\n"
        "from tests.test_supervisor_startup_lock_race import _FakeClient, _FakeLauncher, _make_daemon\n"
        f"lock = SingleInstance({str(lock_path)!r})\n"
        "sys.exit(_make_daemon(_FakeClient([]), _FakeLauncher(), lock).serve(once=True))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", child],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
        capture_output=True, text=True, timeout=60,
    )


def test_is_locked_never_creates_a_missing_lock(tmp_path: Path) -> None:
    lp = tmp_path / "s.lock"
    assert is_locked(lp) is False
    assert not lp.exists()
    assert not lp.with_suffix(".lock.owner").exists()


@pytest.mark.parametrize("stale_owner", [False, True])
def test_is_locked_never_mutates_a_stale_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_owner: bool,
) -> None:
    # A dead holder (e.g. before a reboot) leaves an unlocked lock file behind.
    lp = tmp_path / "s.lock"
    owner = lp.with_suffix(".lock.owner")
    lp.write_bytes(b"999999")
    if stale_owner:
        owner.write_text("999999", encoding="ascii")
    os.utime(lp, ns=(1_000_000_000, 1_000_000_000))
    synced: list[int] = []
    monkeypatch.setattr(os, "fsync", synced.append)
    assert is_locked(lp) is False
    assert lp.read_bytes() == b"999999"
    assert lp.stat().st_mtime_ns == 1_000_000_000
    assert synced == []
    if stale_owner:
        assert owner.read_text(encoding="ascii") == "999999"
    else:
        assert not owner.exists()


def test_serve_stands_down_when_scope_already_held(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(supervisor_daemon, "_STARTUP_LOCK_WAIT_SECONDS", 0.05)
    launcher = _FakeLauncher()
    registration: dict[str, Any] = {"id": "a", "kind": "supervised-lane", "spec": {},
                                    "machine": "anomalous-potato", "env": "default",
                                    "status": "active"}
    daemon = _make_daemon(_FakeClient([registration]), launcher, _FakeLock())
    with caplog.at_level("INFO", logger="agent-dispatch.supervisor-daemon"):
        rc = daemon.serve(once=True)
    assert rc == 3
    assert "standing down" in caplog.text
    assert launcher.launched == []


def test_serve_waits_out_a_momentary_lock_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "supervisor.lock"
    holder = SingleInstance(lock_path)
    assert holder.acquire()
    timer = threading.Timer(0.15, holder.release)
    timer.start()
    lock = SingleInstance(lock_path)
    try:
        assert _make_daemon(_FakeClient([]), _FakeLauncher(), lock).serve(once=True) == 0
    finally:
        timer.join()
        lock.release()


def test_stale_lock_probe_never_blocks_a_real_daemon_start(tmp_path: Path) -> None:
    # Functional: a post-reboot stale lock plus a tight readiness probe loop in
    # this process must not stop a real daemon process from taking the lock.
    lock_path = tmp_path / "supervisor.lock"
    lock_path.write_bytes(b"999999")
    lock_path.with_suffix(".lock.owner").write_text("999999", encoding="ascii")
    stop = threading.Event()
    errors: list[BaseException] = []
    probes: list[bool] = []

    def probe() -> None:
        while not stop.is_set():
            try:
                probes.append(is_locked(lock_path))
            except BaseException as exc:  # surfaced by the assertion below
                errors.append(exc)
                return

    prober = threading.Thread(target=probe, daemon=True)
    prober.start()
    try:
        result = _serve_in_child(lock_path)
    finally:
        stop.set()
        prober.join()
    assert errors == []
    assert len(probes) > 0
    assert result.returncode == 0, result.stderr
    recorded = lock_path.read_bytes()
    assert recorded not in (b"999999", str(os.getpid()).encode("ascii"))


def test_live_lock_holder_stands_down_a_real_daemon_start(tmp_path: Path) -> None:
    # Functional: a live peer holding the real lock past the startup window
    # must still make a real second daemon stand down, leaving ownership intact.
    lock_path = tmp_path / "supervisor.lock"
    holder = SingleInstance(lock_path)
    assert holder.acquire()
    acquisition = holder.acquisition
    try:
        result = _serve_in_child(lock_path)
        assert result.returncode == 3, result.stderr
        assert holder.acquisition == acquisition
        assert read_holder_pid(lock_path) == os.getpid()
    finally:
        holder.release()
