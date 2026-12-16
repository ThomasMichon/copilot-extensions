"""Cross-process integration coverage for agent-vault single-flight startup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import agent_procutil
import pytest

from agent_vault import config

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
]

_CONCURRENT_WORKER = """
import json, os, pathlib, sys, time
from agent_vault import launch

root = pathlib.Path(sys.argv[1])
barrier = root / "go"
spawns = root / "spawns.log"
ready = root / "ready"

deadline = time.monotonic() + 10.0
while not barrier.exists():
    if time.monotonic() >= deadline:
        raise SystemExit("barrier timeout")
    time.sleep(0.01)

def fake_spawn(args):
    with spawns.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "args": list(args)}) + "\\n")
    time.sleep(0.25)
    ready.write_text("ready", encoding="utf-8")
    return None

def fake_ping():
    return {"ok": True, "accepting_work": True} if ready.exists() else None

launch.spawn_service = fake_spawn
ok = launch.start_serialized(0, ping=fake_ping, ready=lambda r: bool(r and r.get("accepting_work")))
print(json.dumps({"ok": ok}))
"""

_RETRY_WORKER = """
import json, os, pathlib, sys, time
from types import SimpleNamespace
from agent_vault import launch

root = pathlib.Path(sys.argv[1])
mode = sys.argv[2]
child_pid = int(sys.argv[3])
spawns = root / "spawns.log"

def fake_spawn(args):
    with spawns.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "mode": mode, "args": list(args)}) + "\\n")
    return SimpleNamespace(pid=child_pid, poll=lambda: None)

launch.spawn_service = fake_spawn
time.sleep = lambda _seconds: None

if mode == "timeout":
    ok = launch.start_serialized(0, ping=lambda: None, ready=lambda r: bool(r and r.get("accepting_work")))
else:
    polls = iter((None, None, {"ok": True, "accepting_work": True}))
    ok = launch.start_serialized(
        0,
        ping=lambda: next(polls, {"ok": True, "accepting_work": True}),
        ready=lambda r: bool(r and r.get("accepting_work")),
    )
print(json.dumps({"ok": ok}))
"""


def _worker_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env[config.HOME_ENV] = str(root)
    return env


def test_cross_process_startup_single_flight_spawns_once(tmp_path: Path) -> None:
    env = _worker_env(tmp_path)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CONCURRENT_WORKER, str(tmp_path)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **agent_procutil.no_window_kwargs(),
        )
        for _ in range(3)
    ]
    try:
        (tmp_path / "go").write_text("1", encoding="utf-8")
        outcomes: list[bool] = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=20)
            assert proc.returncode == 0, stderr
            outcomes.append(bool(json.loads(stdout)["ok"]))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    assert outcomes == [True, True, True]
    lines = (tmp_path / "spawns.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["args"] == ["--tcp-port", "0", "--foreground", "--persistent"]


def test_cross_process_retry_reuses_live_pending_child_after_first_caller_exits(
    tmp_path: Path,
) -> None:
    env = _worker_env(tmp_path)
    slow_child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **agent_procutil.no_window_kwargs(),
    )
    try:
        first = subprocess.run(
            [sys.executable, "-c", _RETRY_WORKER, str(tmp_path), "timeout", str(slow_child.pid)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            **agent_procutil.no_window_kwargs(),
        )
        assert first.returncode == 0, first.stderr
        assert json.loads(first.stdout)["ok"] is False
        assert (tmp_path / "startup-pending.json").is_file()

        second = subprocess.run(
            [sys.executable, "-c", _RETRY_WORKER, str(tmp_path), "ready", str(slow_child.pid)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            **agent_procutil.no_window_kwargs(),
        )
        assert second.returncode == 0, second.stderr
        assert json.loads(second.stdout)["ok"] is True
    finally:
        if slow_child.poll() is None:
            slow_child.kill()
            slow_child.wait(timeout=5)

    lines = (tmp_path / "spawns.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["mode"] == "timeout"
    assert not (tmp_path / "startup-pending.json").exists()
