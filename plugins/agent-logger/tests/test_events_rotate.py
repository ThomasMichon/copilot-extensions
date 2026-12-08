"""Tests for ``agent_logger.sync.events_rotate``."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_logger.sync import events_rotate
from agent_logger.sync.events_rotate import AcpRunner, rotate_inactive_sessions, rotate_session
from agent_logger.sync.events_rotate_cli import register_rotate_subparser

THRESHOLD = 1000

Call = tuple[str, str, int, Path]


def _session(root: Path, sid: str, size: int, *, age: float = 3600.0) -> Path:
    d = root / sid
    d.mkdir(parents=True)
    events = d / "events.jsonl"
    events.write_bytes(b"x" * size)
    old = time.time() - age
    os.utime(events, (old, old))
    (d / "workspace.yaml").write_text(f"id: {sid}\ncwd: {root}\n", encoding="utf-8")
    return d


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "home" / "session-state"
    path.mkdir(parents=True)
    return path


def _rotating_runner(calls: list[Call], root: Path) -> AcpRunner:
    def runner(
        session_id: str, cwd: str, threshold: int, timeout: float, copilot_home: Path
    ) -> str | None:
        calls.append((session_id, cwd, threshold, copilot_home))
        d = root / session_id
        (d / "events.1.jsonl").write_bytes((d / "events.jsonl").read_bytes())
        (d / "events.jsonl").write_bytes(b"y" * 10)
        return None

    return runner


def _fixed(value: str | None) -> AcpRunner:
    def runner(*_args: object) -> str | None:
        return value

    return runner


def _kwargs(**extra: Any) -> dict[str, Any]:
    return {"threshold_bytes": THRESHOLD, "min_idle_seconds": 60, "rotation_wait": 0, **extra}


def test_rotates_large_idle_session_from_scanned_home(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(state.parent.parent / "ambient"))
    d = _session(state, "s1", 5000)
    calls: list[Call] = []

    res = rotate_session(d, runner=_rotating_runner(calls, state), **_kwargs())

    assert res.status == "rotated"
    assert res.new_rotated_files == ["events.1.jsonl"]
    assert res.final_bytes == 10
    assert calls == [("s1", str(state), THRESHOLD, state.parent)]


def test_refuses_session_outside_session_state(tmp_path: Path) -> None:
    d = _session(tmp_path / "elsewhere", "s1", 5000)
    calls: list[Call] = []

    res = rotate_session(d, runner=_rotating_runner(calls, tmp_path), **_kwargs())

    assert res.status == "failed"
    assert calls == []


def test_skips_ineligible_sessions_without_running(state: Path) -> None:
    small = _session(state, "small", 10)
    recent = _session(state, "recent", 5000, age=0)
    owned = _session(state, "owned", 5000)
    (owned / f"inuse.{os.getpid()}.lock").write_text("", encoding="utf-8")
    calls: list[Call] = []
    runner = _rotating_runner(calls, state)

    reasons = [
        rotate_session(d, runner=runner, **_kwargs()).reason for d in (small, recent, owned)
    ]

    assert reasons == ["below-threshold", "recently-written", f"owner-alive:{os.getpid()}"]
    assert calls == []


def test_stale_lock_from_dead_process_does_not_block(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _session(state, "stale", 5000)
    (d / "inuse.999999.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(events_rotate, "_pid_alive", lambda pid: False)
    calls: list[Call] = []

    res = rotate_session(d, runner=_rotating_runner(calls, state), **_kwargs())

    assert res.status == "rotated"


def test_runtime_decline_and_silent_failure(state: Path) -> None:
    declined = _session(state, "declined", 5000)
    silent = _session(state, "silent", 5000)

    res_declined = rotate_session(
        declined, runner=_fixed("checkpoint reconstruction deferred"), **_kwargs()
    )
    res_silent = rotate_session(silent, runner=_fixed(None), **_kwargs())

    assert (res_declined.status, res_declined.reason) == (
        "declined",
        "checkpoint reconstruction deferred",
    )
    assert res_silent.status == "failed"


def test_deferral_reason_parsed_from_cli_log(tmp_path: Path) -> None:
    (tmp_path / "process-1.log").write_text(
        "2026-12-08T09:31:11Z [WARNING] [rust:events_engine::persistence] Session journal "
        'rotation did not complete {"error":"invalid session journal: checkpoint '
        'reconstruction deferred: Checkpoint synthesis changes replayed usage"}\n',
        encoding="utf-8",
    )

    assert events_rotate._deferral_reason(tmp_path) == (
        "invalid session journal: checkpoint reconstruction deferred: "
        "Checkpoint synthesis changes replayed usage"
    )


def test_scan_dry_run_and_limit(state: Path) -> None:
    for sid in ("a", "b", "c"):
        _session(state, sid, 5000)
    _session(state, "tiny", 10)
    calls: list[Call] = []
    runner = _rotating_runner(calls, state)

    dry = rotate_inactive_sessions(state, dry_run=True, runner=runner, **_kwargs())
    assert calls == []
    applied = rotate_inactive_sessions(state, dry_run=False, limit=2, runner=runner, **_kwargs())

    assert (dry.candidates, dry.skipped_small) == (3, 1)
    assert [r.status for r in dry.results] == ["would-rotate"] * 3
    assert (applied.rotated, applied.bytes_before, applied.bytes_after) == (2, 10000, 20)
    assert [c[0] for c in calls] == ["a", "b"]


def test_acp_environment_binds_home_and_threshold(tmp_path: Path) -> None:
    env = events_rotate._acp_environment(1234, tmp_path)

    assert env[events_rotate.ROTATION_ENV] == "1234"
    assert env["COPILOT_HOME"] == str(tmp_path)
    assert env["COPILOT_PLUGIN_DIR_ONLY"] == "true"


@pytest.mark.parametrize(
    "argv",
    [
        ["--threshold-mb", "nan"],
        ["--threshold-mb", "inf"],
        ["--threshold-mb", "0"],
        ["--timeout", "-1"],
        ["--timeout", "nan"],
        ["--min-idle-seconds", "-5"],
        ["--limit", "0"],
    ],
)
def test_cli_rejects_invalid_numbers(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    register_rotate_subparser(parser.add_subparsers(dest="cmd"))

    with pytest.raises(SystemExit):
        parser.parse_args(["rotate-events", *argv])


_SPAWN_CHILD = """
import subprocess, sys, time
kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], **kwargs)
print(child.pid, flush=True)
time.sleep(120)
"""


def test_process_tree_kill_terminates_descendants() -> None:
    tree = events_rotate._ProcessTree()
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW")
    proc = tree.popen([sys.executable, "-c", _SPAWN_CHILD], stdout=subprocess.PIPE, **kwargs)
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline())
    assert events_rotate._pid_alive(child_pid)

    tree.kill(proc)

    _wait_until(lambda: not events_rotate._pid_alive(child_pid))
    proc.stdout.close()


_LEADER_EXITS = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print(child.pid, flush=True)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group retirement")
def test_process_tree_keeps_exited_leader_unreaped_until_group_kill() -> None:
    tree = events_rotate._ProcessTree()
    proc = tree.popen([sys.executable, "-c", _LEADER_EXITS], stdout=subprocess.PIPE)
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline())

    tree.wait_exit(proc, 10.0)

    # The exited leader stays a zombie, so its PID still names our group.
    assert proc.returncode is None
    assert getattr(os, "getpgid")(child_pid) == proc.pid
    tree.kill(proc)

    assert proc.returncode is not None
    _wait_until(lambda: not events_rotate._pid_alive(child_pid))
    proc.stdout.close()


def test_process_tree_observes_darwin_exit_without_os_waitid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    calls: list[int] = []

    def observe_unreaped(process: Any) -> object | None:
        calls.append(process.pid)
        return object() if len(calls) >= 2 else None

    fake = types.ModuleType("agent_procutil._darwin_caller_owned")
    setattr(fake, "observe_unreaped", observe_unreaped)
    monkeypatch.setitem(sys.modules, "agent_procutil._darwin_caller_owned", fake)
    monkeypatch.delattr(os, "waitid", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    proc = types.SimpleNamespace(pid=4242, returncode=None)

    started = time.monotonic()
    events_rotate._ProcessTree().wait_exit(proc, 30.0)  # type: ignore[arg-type]

    assert time.monotonic() - started < 5.0
    assert calls == [4242, 4242]
    # Observation never reaps; kill() still owns the leader.
    assert proc.returncode is None


@pytest.mark.parametrize("observe_first", [True, False])
def test_process_tree_never_signals_group_after_custody_loss(
    monkeypatch: pytest.MonkeyPatch, observe_first: bool,
) -> None:
    import types

    def reaped_elsewhere() -> bool:
        raise ChildProcessError("leader already reaped")

    signaled: list[int] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        events_rotate._ProcessTree, "_exit_observer", staticmethod(lambda _proc: reaped_elsewhere),
    )
    monkeypatch.setattr(os, "killpg", lambda pgid, _sig: signaled.append(pgid), raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    tree = events_rotate._ProcessTree()
    tree._custody = True
    proc = types.SimpleNamespace(pid=4242, returncode=None, wait=lambda timeout=None: 0)

    if observe_first:
        tree.wait_exit(proc, 1.0)  # type: ignore[arg-type]
    tree.kill(proc)  # type: ignore[arg-type]

    # The PID may name a reused group, so it is never signaled.
    assert signaled == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGCHLD disposition")
def test_process_tree_refuses_spawn_when_sigchld_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sigchld = getattr(signal, "SIGCHLD")
    spawned: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    previous = signal.signal(sigchld, signal.SIG_IGN)
    try:
        with pytest.raises(events_rotate.AcpError, match="SIGCHLD"):
            events_rotate._ProcessTree().popen([sys.executable, "-c", "pass"])
    finally:
        signal.signal(sigchld, previous)
    assert spawned == []


def _wait_until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "condition not met in time"
        time.sleep(0.1)


def test_drive_acp_retires_group_when_shutdown_wait_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[object] = []

    class Proc:
        stdin = None

    class Tree:
        def popen(self, *_args: object, **_kwargs: object) -> Proc:
            return Proc()

        def wait_exit(self, _proc: object, _timeout: float) -> None:
            raise KeyboardInterrupt

        def kill(self, proc: object) -> None:
            killed.append(proc)

    class Client:
        def __init__(self, _proc: object) -> None:
            pass

        def request(self, *_args: object) -> dict[str, object]:
            raise events_rotate.AcpError("stop")

    monkeypatch.setattr(events_rotate, "_ProcessTree", Tree)
    monkeypatch.setattr(events_rotate, "_AcpClient", Client)

    with pytest.raises(KeyboardInterrupt):
        events_rotate._drive_acp(
            "copilot", "s", str(tmp_path), THRESHOLD, 30.0, str(tmp_path), tmp_path,
        )

    assert len(killed) == 1
