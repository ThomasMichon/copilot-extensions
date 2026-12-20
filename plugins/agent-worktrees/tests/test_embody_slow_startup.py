"""Regression tests for slow Windows/mux cold-start embody receipts (#16956)."""

from __future__ import annotations

import argparse
import json
import subprocess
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
            "pane_pid": 4242,
            "pane_start_time": "133800000000000000",
            "pane_current_command": "copilot",
            "process_alive": True,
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
    # Exact read-only psmux and native status hints included.
    assert result["diagnostic_command"] == "psmux capture-pane -p -t wt-example -S -15"
    assert result["inspect_commands"] == [
        "psmux capture-pane -p -t wt-example -S -15",
        "agent-worktrees head-session --worktree-id example --json",
    ]
    assert result["pane_observation"]["status"] == "live"
    assert result["pane_observation"]["pane_pid"] == 4242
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


@pytest.mark.parametrize("pane_status", ["ambiguous", "absent", "dead", "exited", "unavailable"])
def test_ambiguous_dead_or_unrelated_pane_stays_fatal_timeout_with_diagnostic_hint(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    pane_status: str,
) -> None:
    """Ambiguous, dead, exited, absent, or unavailable panes never report startup-in-progress."""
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
            "process_alive": False,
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
    assert result["diagnostic_command"] == "psmux capture-pane -p -t wt-example -S -15"
    assert "do not create another process" in result["error"]


@pytest.mark.parametrize(
    ("stdout", "start_time", "expected_status", "expected_alive"),
    [
        ("wt-example|%1|4242|0|copilot\nwt-other|%1|9999|0|copilot\n", "12345", "live", True),
        (
            "wt-example|%1|4242|0|copilot\nwt-example|%1|4243|0|copilot\n",
            "12345",
            "ambiguous",
            False,
        ),
        ("wt-other|%1|9999|0|copilot\nwt-example|%2|4242|0|copilot\n", "12345", "absent", False),
        ("wt-example|%1|4242|1|copilot\n", "12345", "dead", False),
        ("wt-example|%1|4242|0|copilot\n", None, "exited", False),
        ("wt-example|%1|not-a-pid|0|copilot\n", "12345", "unknown", False),
    ],
)
def test_observe_starting_pane_parses_mux_output_strictly(
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    start_time: str | None,
    expected_status: str,
    expected_alive: bool,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout, ""),
    )
    monkeypatch.setattr(locks, "process_start_time", lambda _pid: start_time)

    obs = embody_receipt.observe_starting_pane("wt-example", "%1", mux="psmux")
    assert obs["status"] == expected_status
    assert obs["process_alive"] is expected_alive


def test_build_diagnostic_hints_supports_psmux_and_tmux() -> None:
    payload = {"worktree_id": "abc-1234", "session": "wt-abc-1234"}
    win_hints = embody_receipt.build_diagnostic_hints(payload, mux="psmux")
    assert win_hints["diagnostic_command"] == "psmux capture-pane -p -t wt-abc-1234 -S -15"
    assert win_hints["inspect_commands"] == [
        "psmux capture-pane -p -t wt-abc-1234 -S -15",
        "agent-worktrees head-session --worktree-id abc-1234 --json",
    ]
    posix_hints = embody_receipt.build_diagnostic_hints(payload, mux="tmux")
    assert posix_hints["diagnostic_command"] == "tmux capture-pane -p -t =wt-abc-1234 -S -15"
    assert posix_hints["inspect_commands"][1] == (
        "agent-worktrees head-session --worktree-id abc-1234 --json"
    )
