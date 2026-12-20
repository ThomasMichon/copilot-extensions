"""Regression tests for slow Windows/mux cold-start embody receipts (#16956)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    activity,
    embody_receipt,
    locks,
    output,
    reclaim,
    session_liveness,
    sessions,
    sessions_pane_retire,
    tracking,
)
from agent_worktrees import config as cfg


def _record(sid: str | None = None, pane: str = "%1") -> SimpleNamespace:
    return SimpleNamespace(
        resolved_head_session=sid,
        session_entry=lambda _sid: SimpleNamespace(pane_id=pane),
    )


def _setup_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


def test_healthy_exact_pane_startup_past_deadline_is_nonfatal_and_preserves_truth(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live exact pane past deadline reports startup-in-progress without claiming registration."""
    now = _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    state = SimpleNamespace(record=_record(None))
    monkeypatch.setattr(tracking, "load_record", lambda _p: state.record)
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")
    monkeypatch.setattr(
        embody_receipt,
        "observe_starting_pane",
        lambda sess, pane, **_kw: {
            "status": "live",
            "session_name": sess,
            "pane_id": pane,
            "window_pane": "1.0",
            "pane_pid": 4242,
            "pane_start_time": "133800000000000000",
            "pane_current_command": "copilot",
            "active_pids": [4243],
            "process_alive": True,
            "launch_active": True,
        },
    )

    launches = 0

    def operation(_target: dict[str, Any]) -> int:
        nonlocal launches
        launches += 1
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
            "work_dir": "/example",
            "resume_session": None,
            "mux_verified": True,
            "seeded": False,
            "seed_delivery": "native-startup",
            "seed_id": "seed-123",
            "seed_deferred": True,
            "seed_reason": "native-startup-pending",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=45.0), operation)
    streams = capfd.readouterr()
    result = json.loads(streams.out)

    # Non-fatal distinct startup-in-progress receipt; explicit 45s deadline honored.
    assert rc == 0
    assert launches == 1
    assert now[0] == pytest.approx(45.0)
    assert result["ok"] is True
    assert result["state"] == "starting"
    assert result["session_wait"] == "startup-in-progress"
    assert result["startup_in_progress"] is True
    # Must NOT claim native registration or seed delivery.
    assert result["session_verified"] is False
    assert result["session_id"] is None
    assert result["session_reason"] == "unregistered"
    assert result["seeded"] is False
    assert result["seed_deferred"] is True
    assert result["seed_reason"] == "native-startup-pending"
    assert "error" not in result
    assert "do not create another process" in result["note"].lower()
    # Exact read-only psmux (session:window.pane) and native status hints included.
    assert result["diagnostic_command"] == "psmux capture-pane -p -t wt-example:1.0 -S -15"
    assert result["inspect_commands"] == [
        "psmux capture-pane -p -t wt-example:1.0 -S -15",
        "agent-worktrees head-session --worktree-id example --json",
    ]
    assert result["pane_observation"]["status"] == "live"
    assert result["pane_observation"]["window_pane"] == "1.0"
    assert result["pane_observation"]["pane_pid"] == 4242
    assert result["pane_observation"]["launch_active"] is True
    # Periodic progress was emitted to stderr (never stdout) during the 45s wait.
    assert "[embody] waiting for native session registration on wt-example (%1)" in streams.err

    # Simulate registration completing AFTER the deadline: a read-only observation now sees live
    # without any relaunch or seed replay.
    state.record = _record("late-session-1", "%1")
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "live")
    monkeypatch.setattr(
        sessions,
        "mux_binding_for_session",
        lambda _sid, **_kw: {
            "session_name": "wt-example",
            "pane_id": "%1",
            "pane_pid": 4242,
            "copilot_pid": 4243,
        },
    )
    later = embody_receipt._observe(result, {})
    assert later["state"] == "live" and later["session_verified"] is True
    assert later["session_id"] == "late-session-1"
    assert launches == 1


def test_real_early_exit_is_still_fatal_even_if_pane_probe_stubbed(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirmed early exit for this launch_id stays launch-failed / exited."""
    _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))

    def operation(target: dict[str, Any]) -> int:
        env = embody_receipt.launch_environment(target, {})
        activity.log_event(
            "pane_exited",
            worktree_id="example",
            source="launcher",
            launch_id=env["WORKTREE_LAUNCH_ID"],
            exit_code="127",
        )
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=2.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 127
    assert result["ok"] is False
    assert result["state"] == "launch-failed"
    assert result["session_wait"] == "exited"
    assert result["exit_code"] == 127
    assert result["session_verified"] is False


@pytest.mark.parametrize(
    "pane_status",
    ["ambiguous", "absent", "dead", "exited", "wrapper-idle", "unavailable"],
)
def test_ambiguous_dead_or_unrelated_pane_stays_fatal_timeout_with_diagnostic_hint(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pane_status: str,
) -> None:
    """Ambiguous, dead, exited, wrapper-idle, absent, or unavailable panes stay timeout."""
    _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")
    monkeypatch.setattr(
        embody_receipt,
        "observe_starting_pane",
        lambda sess, pane, **_kw: {
            "status": pane_status,
            "session_name": sess,
            "pane_id": pane,
            "window_pane": "0.1" if pane_status == "wrapper-idle" else None,
            "process_alive": pane_status == "wrapper-idle",
            "launch_active": False,
        },
    )

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=1.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 3
    assert result["ok"] is False
    assert result["session_wait"] == "timeout"
    assert result["startup_in_progress"] is False
    assert result["session_verified"] is False
    assert result["pane_observation"]["status"] == pane_status
    expected_target = "wt-example:0.1" if pane_status == "wrapper-idle" else "wt-example"
    assert result["diagnostic_command"] == f"psmux capture-pane -p -t {expected_target} -S -15"
    assert "do not create another process" in result["error"]


def test_zero_exit_in_activity_log_rejects_startup_in_progress(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correlated code-0 pane_exited rejects startup-in-progress even if wrapper lingers."""
    _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")
    monkeypatch.setattr(
        embody_receipt,
        "observe_starting_pane",
        lambda sess, pane, **_kw: {
            "status": "live",
            "session_name": sess,
            "pane_id": pane,
            "window_pane": "0.0",
            "pane_pid": 4242,
            "process_alive": True,
            "launch_active": True,
        },
    )

    def operation(target: dict[str, Any]) -> int:
        env = embody_receipt.launch_environment(target, {})
        activity.log_event(
            "pane_exited",
            worktree_id="example",
            source="launcher",
            launch_id=env["WORKTREE_LAUNCH_ID"],
            exit_code="0",
        )
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=1.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 3
    assert result["ok"] is False
    assert result["state"] == "launch-failed"
    assert result["session_wait"] == "exited"
    assert result["exit_code"] == 0
    assert result["startup_in_progress"] is False
    assert result["session_verified"] is False


def test_missing_exit_log_with_idle_wrapper_rejects_startup_in_progress(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing exit log with only an idle wrapper (no launched child) returns timeout."""
    _setup_clock(monkeypatch)
    missing_log = tmp_path / "does-not-exist.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: missing_log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 0, "wt-example|%1|0.0|4242|0|pwsh\n", "",
        ),
    )
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    # Only the wrapper + conhost.exe console helper exist (launched child already exited).
    monkeypatch.setattr(
        reclaim,
        "build_process_table",
        lambda: {
            4242: {"ppid": 100, "name": "pwsh.exe"},
            4243: {"ppid": 4242, "name": "conhost.exe"},
        },
    )
    monkeypatch.setattr(sessions, "_windows_process_start_time", lambda pid: pid * 10)

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=1.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 3
    assert result["ok"] is False
    assert result["session_wait"] == "timeout"
    assert result["startup_in_progress"] is False
    assert result["pane_observation"]["status"] == "wrapper-idle"
    assert result["pane_observation"]["launch_active"] is False


@pytest.mark.parametrize(
    (
        "stdout", "start_time", "active_pids",
        "expected_status", "expected_alive", "expected_active",
    ),
    [
        (
            "wt-example|%1|1.0|4242|0|copilot\nwt-other|%1|0.0|9999|0|copilot\n",
            "12345", [4243], "live", True, True,
        ),
        (
            "wt-example|%1|0.0|4242|0|pwsh\n",
            "12345", [], "wrapper-idle", True, False,
        ),
        (
            "wt-example|%1|0.0|4242|0|copilot\nwt-example|%1|1.0|4243|0|copilot\n",
            "12345", [4242], "ambiguous", False, False,
        ),
        (
            "wt-other|%1|0.0|9999|0|copilot\nwt-example|%2|0.1|4242|0|copilot\n",
            "12345", [4242], "absent", False, False,
        ),
        ("wt-example|%1|0.0|4242|1|copilot\n", "12345", [4242], "dead", False, False),
        ("wt-example|%1|0.0|4242|0|copilot\n", None, [4242], "exited", False, False),
        ("wt-example|%1|0.0|not-a-pid|0|copilot\n", "12345", [4242], "unknown", False, False),
    ],
)
def test_observe_starting_pane_parses_mux_output_strictly(
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    start_time: str | None,
    active_pids: list[int],
    expected_status: str,
    expected_alive: bool,
    expected_active: bool,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout, ""),
    )
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: start_time)
    monkeypatch.setattr(embody_receipt, "_active_launch_pids", lambda _pid, **_kw: active_pids)

    obs = embody_receipt.observe_starting_pane("wt-example", "%1", mux="psmux")
    assert obs["status"] == expected_status
    assert obs["process_alive"] is expected_alive
    assert obs["launch_active"] is expected_active


def test_build_diagnostic_hints_targets_exact_non_active_launched_pane() -> None:
    payload = {"worktree_id": "abc-1234", "session": "wt-abc-1234", "new_pane": "%4"}
    pane_obs = {"session_name": "wt-abc-1234", "pane_id": "%4", "window_pane": "2.1"}

    win_hints = embody_receipt.build_diagnostic_hints(
        payload, pane_observation=pane_obs, mux="psmux",
    )
    assert win_hints["diagnostic_command"] == "psmux capture-pane -p -t wt-abc-1234:2.1 -S -15"
    assert win_hints["inspect_commands"] == [
        "psmux capture-pane -p -t wt-abc-1234:2.1 -S -15",
        "agent-worktrees head-session --worktree-id abc-1234 --json",
    ]
    posix_hints = embody_receipt.build_diagnostic_hints(
        payload, pane_observation=pane_obs, mux="tmux",
    )
    assert posix_hints["diagnostic_command"] == "tmux capture-pane -p -t =wt-abc-1234:2.1 -S -15"
    assert posix_hints["inspect_commands"][1] == (
        "agent-worktrees head-session --worktree-id abc-1234 --json"
    )

    # Without pane_observation coordinates, falls back cleanly to session target.
    fallback = embody_receipt.build_diagnostic_hints(payload, mux="psmux")
    assert fallback["diagnostic_command"] == "psmux capture-pane -p -t wt-abc-1234 -S -15"


def test_linux_bash_wrapper_with_copilot_cmdline_arg_is_not_mistaken_for_copilot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bash wrapper whose cmdline mentions 'copilot' still requires live descendants."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        reclaim,
        "build_process_table",
        lambda: {
            4242: {
                "ppid": 100,
                "name": "bash",
                "cmd": "bash /opt/pane-wrapper.sh copilot --allow-all",
            },
        },
    )
    assert embody_receipt._active_launch_pids(4242) == []

    # Direct copilot executable root IS recognized without needing descendants.
    monkeypatch.setattr(
        reclaim,
        "build_process_table",
        lambda: {4242: {"ppid": 100, "name": "copilot", "cmd": "/usr/local/bin/copilot"}},
    )
    assert embody_receipt._active_launch_pids(4242) == [4242]


def test_darwin_wrapped_launch_uses_ps_descendant_census(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS wrapped launches detect live Copilot children via ps instead of /proc."""
    monkeypatch.setattr(sys, "platform", "darwin")
    ps_stdout = (
        "  100     1 /usr/local/bin/tmux\n"
        " 4242   100 /bin/bash\n"
        " 4243  4242 /Users/dev/.local/bin/copilot\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, ps_stdout, ""),
    )
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "2026-12-20T00:00:00")
    assert embody_receipt._active_launch_pids(4242) == [4243]


def test_final_pane_probe_starts_within_deadline_and_handles_clock_advance(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """observe_starting_pane starts strictly before deadline and never re-starts after."""
    now = _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")

    probe_starts: list[tuple[float, float]] = []

    def slow_probe(sess: str, pane: str, *, timeout: float = 2.0, **_kw: Any) -> dict[str, Any]:
        probe_starts.append((now[0], timeout))
        # Simulate the probe taking 0.5s, pushing the clock past the 1.0s deadline.
        now[0] += 0.5
        return {
            "status": "live",
            "session_name": sess,
            "pane_id": pane,
            "window_pane": "0.0",
            "pane_pid": 4242,
            "process_alive": True,
            "launch_active": True,
        }

    monkeypatch.setattr(embody_receipt, "observe_starting_pane", slow_probe)

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=1.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 0
    assert result["session_wait"] == "startup-in-progress"
    assert len(probe_starts) == 1
    started_at, probe_timeout = probe_starts[0]
    assert started_at < 1.0
    assert probe_timeout <= 1.0 + 1e-6


def test_slow_observe_crossing_final_window_still_preserves_reserved_pane_sample(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking _observe() crossing the deadline reuses the reserved in-budget pane sample."""
    now = _setup_clock(monkeypatch)
    log = tmp_path / "activity.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: log)
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")

    probe_starts: list[float] = []

    def slow_observe(_result: dict[str, Any], _bindings: dict[Any, Any]) -> dict[str, Any]:
        # Each registration read takes 1.2s, jumping right over a narrow 350ms tail window.
        now[0] += 1.2
        return {
            "state": "starting",
            "session_id": None,
            "session_verified": False,
            "session_reason": "unregistered",
            "native_process": None,
        }

    def sample_pane(sess: str, pane: str, **_kw: Any) -> dict[str, Any]:
        probe_starts.append(now[0])
        return {
            "status": "live",
            "session_name": sess,
            "pane_id": pane,
            "window_pane": "0.0",
            "pane_pid": 4242,
            "process_alive": True,
            "launch_active": True,
        }

    monkeypatch.setattr(embody_receipt, "_observe", slow_observe)
    monkeypatch.setattr(embody_receipt, "observe_starting_pane", sample_pane)

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=5.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 0
    assert result["ok"] is True
    assert result["session_wait"] == "startup-in-progress"
    assert result["startup_in_progress"] is True
    assert len(probe_starts) == 1
    assert probe_starts[0] < 5.0


@pytest.mark.parametrize(
    ("label", "table"),
    [
        (
            "conhost-headless-activity-log",
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {
                    "ppid": 4242,
                    "name": "conhost.exe",
                    "cmd": (
                        r'conhost.exe --headless "C:\venv\Scripts\python.exe" '
                        r"-m agent_worktrees activity-log pane_exited "
                        r"--source launcher --field exit_code=1 --field runtime=0"
                    ),
                },
                4244: {
                    "ppid": 4243,
                    "name": "python.exe",
                    "cmd": (
                        r'"C:\venv\Scripts\python.exe" -m agent_worktrees '
                        r"activity-log pane_exited --source launcher"
                    ),
                },
            },
        ),
        (
            "plain-conhost-with-python-activity-log",
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {"ppid": 4242, "name": "conhost.exe", "cmd": r"conhost.exe 0x4"},
                4244: {
                    "ppid": 4243,
                    "name": "python.exe",
                    "cmd": (
                        r'"C:\venv\Scripts\python.exe" -m agent_worktrees '
                        r"activity-log pane_exited --source launcher"
                    ),
                },
            },
        ),
        (
            "managed-pane-lifecycle-end",
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {
                    "ppid": 4242,
                    "name": "python.exe",
                    "cmd": (
                        r'"C:\wm\.venv\Scripts\python.exe" -I -S -B -X utf8 '
                        r'C:\wm\.runtime-bootstrap\runtime_launcher.py '
                        r"-m worktree_manager.pane_lifecycle end --contract-version 1"
                    ),
                },
                4244: {"ppid": 4243, "name": "helper-child.exe", "cmd": "helper-child.exe"},
            },
        ),
        (
            "legacy-mux-callback-remove-via-uv",
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {
                    "ppid": 4242,
                    "name": "uv.exe",
                    "cmd": (
                        r'uv.exe run --quiet --project C:\wm\payload '
                        r"-m worktree_manager.mux_callback remove --project=p --worktree-id=w"
                    ),
                },
                4244: {
                    "ppid": 4243,
                    "name": "python.exe",
                    "cmd": r"python.exe -m worktree_manager.mux_callback remove",
                },
            },
        ),
        (
            "psmux-display-message-teardown-probe",
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {
                    "ppid": 4242,
                    "name": "psmux.exe",
                    "cmd": "psmux.exe display-message -p #{session_id}:#{session_created}",
                },
            },
        ),
    ],
)
def test_post_exit_helper_only_windows_subtrees_reject_startup_in_progress(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    table: dict[int, dict[str, Any]],
) -> None:
    """Helper-only post-exit subtrees must not produce exit 0 / startup-in-progress."""
    _setup_clock(monkeypatch)
    missing_log = tmp_path / f"missing-{label}.jsonl"
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    monkeypatch.setattr(activity, "log_path", lambda: missing_log)
    monkeypatch.setattr(tracking, "load_record", lambda _p: _record(None))
    monkeypatch.setattr(sessions_pane_retire, "_mux_bin", lambda _m=None: "psmux")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 0, "wt-example|%1|0.0|4242|0|pwsh\n", "",
        ),
    )
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "12345")
    monkeypatch.setattr(reclaim, "build_process_table", lambda: table)
    monkeypatch.setattr(sessions, "_windows_process_start_time", lambda pid: pid * 10)

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "ok": True,
            "created": True,
            "resumed": False,
            "worktree_id": "example",
            "session": "wt-example",
            "new_pane": "%1",
        })
        return 0

    rc = embody_receipt.run(argparse.Namespace(wait_session_timeout=1.0), operation)
    result = json.loads(capfd.readouterr().out)
    assert rc == 3
    assert result["ok"] is False
    assert result["session_wait"] == "timeout"
    assert result["startup_in_progress"] is False
    assert result["pane_observation"]["status"] == "wrapper-idle"
    assert result["pane_observation"]["launch_active"] is False


def test_posix_post_exit_helper_subshell_is_excluded_while_configured_launchers_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX wrapper teardown subshells return []; configured launchers stay active."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: "99999")

    teardown_table: dict[int, dict[str, Any]] = {
        4242: {
            "ppid": 100,
            "name": "bash",
            "cmd": "bash /opt/wm/bin/pane-wrapper.sh --aw-wt example copilot",
        },
        4250: {
            "ppid": 4242,
            "name": "bash",
            "cmd": "bash /opt/wm/bin/pane-wrapper.sh --aw-wt example copilot",
        },
        4251: {
            "ppid": 4250,
            "name": "env",
            "cmd": (
                "env -u PYTHONPATH WORKTREE_MANAGER_ROOT=/opt/wm "
                "/opt/wm/.venv/bin/python -I -S -B -X utf8 "
                "/opt/wm/.runtime-bootstrap/runtime_launcher.py "
                "-m worktree_manager.pane_lifecycle end --shell"
            ),
        },
        4252: {"ppid": 4250, "name": "sleep", "cmd": "sleep 0.05"},
        4253: {
            "ppid": 4242,
            "name": "agent-worktrees",
            "cmd": "agent-worktrees activity-log pane_exited --source launcher",
        },
        4254: {
            "ppid": 4242,
            "name": "bash",
            "cmd": "/bin/bash /home/dev/.local/bin/agent-worktrees activity-log pane_exited",
        },
        4255: {
            "ppid": 4242,
            "name": "tmux",
            "cmd": "tmux display-message -p #{session_id}:#{session_created}",
        },
    }
    monkeypatch.setattr(reclaim, "build_process_table", lambda: teardown_table)
    assert embody_receipt._active_launch_pids(4242) == []

    # Configured launchers (Python, uv, default-setup, copilot with helper text in
    # prompt) must stay active.
    configured_cases: list[tuple[dict[int, dict[str, Any]], list[int]]] = [
        (
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {"ppid": 4242, "name": "conhost.exe", "cmd": "conhost.exe 0x4"},
                4244: {
                    "ppid": 4243,
                    "name": "python.exe",
                    "cmd": r'"C:\Python312\python.exe" C:\repo\scripts\custom_launcher.py',
                },
            },
            [4244],
        ),
        (
            {
                4242: {"ppid": 100, "name": "bash"},
                4243: {
                    "ppid": 4242,
                    "name": "uv",
                    "cmd": "uv run --project /repo/tools custom-copilot-launcher",
                },
            },
            [4243],
        ),
        (
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {
                    "ppid": 4242,
                    "name": "copilot.exe",
                    "cmd": (
                        'copilot.exe --interactive '
                        '"Fix -m worktree_manager.pane_lifecycle end and activity-log pane_exited"'
                    ),
                },
            },
            [4243],
        ),
        # Unreadable command line on a helper-capable binary (python.exe) fails closed.
        (
            {
                4242: {"ppid": 100, "name": "pwsh.exe"},
                4243: {"ppid": 4242, "name": "conhost.exe"},
                4244: {"ppid": 4243, "name": "python.exe"},
            },
            [],
        ),
    ]
    for case_table, expected in configured_cases:
        def _table(current: dict[int, dict[str, Any]] = case_table) -> dict[int, dict[str, Any]]:
            return current

        monkeypatch.setattr(reclaim, "build_process_table", _table)
        assert embody_receipt._active_launch_pids(4242) == expected

