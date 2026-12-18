"""Verify Linux passive-monitor collision handling without touching the live monitor."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from zdd import breadcrumb, routing
from zdd.cutover_lock import CutoverLock

from agent_worktrees import locks
from agent_worktrees import runtime_monitor_preparation as preparation
from agent_worktrees import runtime_monitor_replacement as replacement
from agent_worktrees import status_monitor_cutover as cutover
from agent_worktrees import status_monitor_runtime as runtime
from agent_worktrees.runtime_monitor_retirements import CAPABILITY as RETIREMENT
from agent_worktrees.status_monitor_recovery_contract import CAPABILITY as RECOVERY
from agent_worktrees.status_monitor_startup import PREPARED_PORT_BUSY_EXIT


@pytest.mark.skipif(sys.platform != "linux", reason="Linux passive bind-collision exit contract")
def test_prepared_successor_reports_occupied_control_port(tmp_path: Path) -> None:
    directory = tmp_path / ".agent-worktrees" / "status-monitor-routing"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    mux = fake_bin / "tmux"
    mux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mux.chmod(0o700)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "AGENT_HOME": str(tmp_path),
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "AGENT_WORKTREES_STATUS_MONITOR": "1",
        "AGENT_WORKTREES_STATUS_MONITOR_ROUTING_DIR": str(directory),
    }

    with socket.socket() as incumbent:
        incumbent.bind(("127.0.0.1", 0))
        incumbent.listen()
        port = incumbent.getsockname()[1]
        witness = routing.publication_witness(directory, deadline=time.monotonic() + 3)
        breadcrumb.write_breadcrumb(
            directory, state="started", new_port=port, publication_witness=witness, self_retirement=True,
        )
        launch = cast(Callable[[Path, dict[str, str]], None], preparation.launch_environment)
        launch(directory, env)
        completed = subprocess.run(
            [sys.executable, "-m", "agent_worktrees", "status-monitor", "--passive", "--control-port", str(port)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        assert completed.returncode == PREPARED_PORT_BUSY_EXIT, completed.stderr
        assert "could not bind" in completed.stderr
        assert not (routing.read_table(directory) or {}).get("active")


@pytest.mark.parametrize("outcome", ["retry-succeeds", "retry-collides", "other-exit", "deadline-exhausted"])
def test_installer_retry_is_not_blocked_by_silent_occupied_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    directory = tmp_path / "status-monitor-routing"
    monkeypatch.setattr(cutover, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setattr(cutover, "routing_dir", lambda runtime_home=None: directory)
    monkeypatch.setattr(runtime, "_aw_runtime_home", lambda: tmp_path)
    monkeypatch.setattr(runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(replacement, "active", lambda *args, **kwargs: None)
    monkeypatch.setattr(locks, "read_lock", lambda _path: {"pid": 101})
    monkeypatch.setattr(cutover, "load_or_create_control_token", lambda: "test-token")
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda _pid: "1001")

    def prepare(
        _root: Path, _predecessor: dict[str, Any] | None, *, incumbent_expected: bool,
        custody: ExitStack, timeout: float,
    ) -> tuple[CutoverLock, None, dict[str, Any], bool]:
        assert incumbent_expected
        lock = CutoverLock(directory)
        lock.acquire(timeout=timeout)
        custody.callback(lock.release)
        return lock, None, {}, False

    monkeypatch.setattr(replacement, "prepare", prepare)
    attempts: list[int] = []
    terminated: list[int] = []
    clock_offset = 0.0
    monkeypatch.setattr(cutover, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + clock_offset))
    with socket.socket() as occupied, ExitStack() as servers:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        occupied.settimeout(1)
        occupied_port = occupied.getsockname()[1]
        next_port = cutover.pick_free_port()
        monkeypatch.setattr(
            cutover, "pick_free_port",
            lambda: next_port if attempts and outcome in {"retry-succeeds", "deadline-exhausted"} else occupied_port,
        )

        def spawn(_python: str, *, port: int) -> SimpleNamespace:
            nonlocal clock_offset
            attempts.append(port)
            pid = 200 + len(attempts)
            if port == occupied_port:
                reads = 0

                def poll() -> int | None:
                    nonlocal reads
                    reads += 1
                    if reads <= 2:
                        return None
                    return 1 if outcome == "other-exit" else PREPARED_PORT_BUSY_EXIT

                return SimpleNamespace(pid=pid, poll=poll, terminate=lambda: None)

            if outcome == "deadline-exhausted":
                clock_offset = 60.0
                return SimpleNamespace(pid=pid, poll=lambda: None, terminate=lambda: terminated.append(pid))

            published = False

            def control(action: str, _payload: dict[str, Any]) -> dict[str, Any]:
                nonlocal published
                if action == "promote":
                    published = True
                    return {"adopted": True}
                assert action == "health"
                return {
                    "status": "ready", "capabilities": [RETIREMENT, RECOVERY], "pid": pid,
                    "process_start_time": "1001", "runtime_generation": "a" * 32,
                    "published": published, "worktrees": {"status": "ready" if published else "unready"},
                    "repositories": {"admitting": published},
                }

            server = cutover.ControlServer(control, port=port, token="test-token")
            server.start()
            stopped = False

            def terminate() -> None:
                nonlocal stopped
                if not stopped:
                    stopped = True
                    server.close()

            servers.callback(terminate)
            return SimpleNamespace(pid=pid, poll=lambda: 0 if stopped else None, terminate=terminate)

        monkeypatch.setattr(cutover, "spawn_passive", spawn)
        summary = cutover.activate_after_update(
            runtime_python="python", asynchronous_retirement=True,
            health_timeout=4 if outcome == "other-exit" else 12,
        )
        accepted, _ = occupied.accept()
        accepted.close()
        result = summary["result"]
        assert result["committed"] == (outcome == "retry-succeeds"), result
        assert len(attempts) == (1 if outcome == "other-exit" else 2), result
        assert bool((routing.read_table(directory) or {}).get("active")) == result["committed"]
        if outcome == "deadline-exhausted":
            assert result["error"] == "status-monitor preparation deadline exceeded"
            assert terminated == [202]
