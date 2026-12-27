"""Preparation progress is truthful, stderr-only, and stops with its stage."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import launch_progress

pytestmark = pytest.mark.guard


def test_heartbeat_is_visible_before_stage_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = threading.Event()
    output: list[str] = []

    class Progress:
        def write(self, text: str) -> int:
            output.append(text)
            if " running " in text:
                emitted.set()
            return len(text)

        def flush(self) -> None:
            pass

    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    monkeypatch.setattr(sys, "stderr", Progress())
    monkeypatch.setattr(launch_progress, "HEARTBEAT_SECONDS", 0.01)
    with launch_progress.step("Projection preparation"):
        assert emitted.wait(2)
        assert " done " not in "".join(output)
    text = "".join(output)
    assert "starting" in text and " running " in text and " done " in text
    assert "[elapsed " in text and "[duration " in text


def test_failure_is_reported_without_swallowing_the_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    with pytest.raises(ValueError, match="invalid declaration"):
        with launch_progress.step("Projection preparation"):
            raise ValueError("invalid declaration")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "starting" in captured.err and "failed" in captured.err
    assert "finished" not in captured.err


def test_default_fast_stage_is_console_silent_and_persists_activity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("WORKTREE_VERBOSE", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_PROGRESS", raising=False)
    path = tmp_path / "activity.jsonl"
    monkeypatch.setattr(launch_progress.activity, "log_path", lambda: path)
    with launch_progress.step("Verifying worktree liveness", worktree_id="wt-a"):
        pass
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["state"] for event in events] == ["started", "finished"]
    assert events[0]["phase"] == "Verifying worktree liveness"
    assert capsys.readouterr() == ("", "")


def test_default_slow_stage_emits_wait_notice_without_plumbing_frames(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("WORKTREE_VERBOSE", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_PROGRESS", raising=False)
    events: list[dict[str, Any]] = []
    waiting = threading.Event()

    def log_event(event: str, **fields: Any) -> None:
        events.append(fields)
        if fields["state"] == "waiting":
            waiting.set()

    monkeypatch.setattr(launch_progress.activity, "log_event", log_event)
    monkeypatch.setattr(launch_progress, "HEARTBEAT_SECONDS", 0.01)
    with launch_progress.step("Synchronizing repository source"):
        assert waiting.wait(2)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[launch] Synchronizing repository source: still working" in captured.err
    assert "starting" not in captured.err and "[elapsed " not in captured.err and "[duration " not in captured.err
    assert events[0]["state"] == "started" and events[-1]["state"] == "finished"


def test_disabled_stage_stays_console_silent_under_verbose_and_records_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    events: list[dict[str, Any]] = []
    waiting = threading.Event()

    def log_event(event: str, **fields: Any) -> None:
        events.append(fields)
        if fields["state"] == "waiting":
            waiting.set()

    monkeypatch.setattr(launch_progress.activity, "log_event", log_event)
    monkeypatch.setattr(launch_progress, "HEARTBEAT_SECONDS", 0.01)
    with launch_progress.step("Preparing launch prompt", enabled=False, worktree_id="wt-a"):
        assert waiting.wait(2)
    assert capsys.readouterr() == ("", "")
    assert events[0]["state"] == "started"
    assert any(event["state"] == "waiting" for event in events)
    assert events[-1]["state"] == "finished"


@pytest.mark.parametrize("env_var", ["WORKTREE_VERBOSE", "AGENT_WORKTREES_LAUNCH_PROGRESS"])
def test_verbose_opt_in_env_vars_enable_timestamped_trace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], env_var: str,
) -> None:
    monkeypatch.delenv("WORKTREE_VERBOSE", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_LAUNCH_PROGRESS", raising=False)
    monkeypatch.setenv(env_var, "1")
    monkeypatch.setattr(launch_progress.activity, "log_event", lambda *a, **k: None)
    with launch_progress.step("Verifying worktree liveness"):
        pass
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "launch/Verifying-worktree-liveness starting" in captured.err
    assert "launch/Verifying-worktree-liveness done" in captured.err


def test_quiet_stage_persists_timing_without_sensitive_error_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "activity.jsonl"
    monkeypatch.setattr(launch_progress.activity, "log_path", lambda: path)
    with pytest.raises(ValueError):
        with launch_progress.step("Preparing launch prompt", enabled=False, worktree_id="wt-a"):
            raise ValueError("private prompt and credentials must not enter the trace")
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["state"] for event in events] == ["started", "failed"]
    assert events[0]["step_id"] == events[1]["step_id"]
    assert all(event["worktree_id"] == "wt-a" for event in events)
    assert all(event["elapsed_ms"] >= 0 for event in events)
    assert events[1]["error_type"] == "ValueError"
    assert "private prompt" not in path.read_text(encoding="utf-8")
    assert capsys.readouterr() == ("", "")


def test_durable_heartbeat_precedes_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[dict[str, Any]] = []
    waiting = threading.Event()

    def log_event(event: str, **fields: Any) -> None:
        events.append(fields)
        if fields["state"] == "waiting":
            waiting.set()

    monkeypatch.setattr(launch_progress.activity, "log_event", log_event)
    monkeypatch.setattr(launch_progress, "HEARTBEAT_SECONDS", 0.01)
    with launch_progress.step("Verifying worktree liveness"):
        assert waiting.wait(2)
        assert events[0]["state"] == "started"
        assert all(event["state"] != "finished" for event in events)
    assert events[-1]["state"] == "finished"
    assert len({event["step_id"] for event in events}) == 1


def test_legacy_adapter_keeps_start_elapsed_and_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = threading.Event()
    text: list[str] = []

    class Sink:
        def write(self, value: str) -> int:
            text.append(value)
            if "still working" in value:
                emitted.set()
            return len(value)

        def flush(self) -> None:
            pass

    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    monkeypatch.setattr(launch_progress.output, "HumanOperation", None)
    monkeypatch.setattr(launch_progress.activity, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(launch_progress, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(sys, "stderr", Sink())
    with launch_progress.step("Fixture preparation"):
        assert emitted.wait(2)
    captured = "".join(text)
    assert "[launch] Fixture preparation: starting" in captured
    assert "still working (" in captured and "s elapsed)" in captured
    assert "finished (" in captured


def test_failed_output_start_keeps_activity_and_restores_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from update_telemetry.human import current_operation

    events: list[dict[str, Any]] = []

    class Broken:
        def write(self, value: str) -> int:
            raise OSError("closed diagnostic stream")

        def flush(self) -> None:
            pass

    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    monkeypatch.setattr(launch_progress.activity, "log_event",
                        lambda event, **fields: events.append(fields))
    monkeypatch.setattr(sys, "stderr", Broken())
    with pytest.raises(OSError, match="closed diagnostic stream"):
        with launch_progress.step("Fixture preparation"):
            pytest.fail("stage body must not run after output startup fails")
    assert events[0]["state"] == "started"
    assert current_operation() is None


def test_failed_heartbeat_start_records_failure_and_restores_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from update_telemetry.human import current_operation

    events: list[dict[str, Any]] = []

    def refuse(thread: threading.Thread) -> None:
        raise RuntimeError("heartbeat startup refused")

    monkeypatch.setenv("WORKTREE_VERBOSE", "1")
    monkeypatch.setattr(launch_progress.activity, "log_event",
                        lambda event, **fields: events.append(fields))
    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError, match="heartbeat startup refused"):
        with launch_progress.step("Fixture preparation"):
            pytest.fail("stage body must not run after heartbeat startup fails")
    assert [event["state"] for event in events] == ["started", "failed"]
    assert events[-1]["error_type"] == "RuntimeError"
    assert current_operation() is None
