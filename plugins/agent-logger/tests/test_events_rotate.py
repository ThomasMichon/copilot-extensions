"""Tests for ``agent_logger.sync.events_rotate``."""

from __future__ import annotations

import os
import time
from pathlib import Path

from agent_logger.sync import events_rotate
from agent_logger.sync.events_rotate import rotate_inactive_sessions, rotate_session

THRESHOLD = 1000


def _session(root: Path, sid: str, size: int, *, age: float = 3600.0) -> Path:
    d = root / sid
    d.mkdir(parents=True)
    events = d / "events.jsonl"
    events.write_bytes(b"x" * size)
    old = time.time() - age
    os.utime(events, (old, old))
    (d / "workspace.yaml").write_text(f"id: {sid}\ncwd: {root}\n", encoding="utf-8")
    return d


def _rotating_runner(calls: list[tuple[str, str, int]], root: Path):
    def runner(session_id: str, cwd: str, threshold: int, timeout: float):
        calls.append((session_id, cwd, threshold))
        d = root / session_id
        (d / "events.1.jsonl").write_bytes((d / "events.jsonl").read_bytes())
        (d / "events.jsonl").write_bytes(b"y" * 10)
        return None

    return runner


def _kwargs(**extra):
    return {"threshold_bytes": THRESHOLD, "min_idle_seconds": 60, "rotation_wait": 0, **extra}


def test_rotates_large_idle_session(tmp_path: Path) -> None:
    d = _session(tmp_path, "s1", 5000)
    calls: list[tuple[str, str, int]] = []

    res = rotate_session(d, runner=_rotating_runner(calls, tmp_path), **_kwargs())

    assert res.status == "rotated"
    assert res.new_rotated_files == ["events.1.jsonl"]
    assert res.final_bytes == 10
    assert calls == [("s1", str(tmp_path), THRESHOLD)]


def test_skips_ineligible_sessions_without_running(tmp_path: Path) -> None:
    small = _session(tmp_path, "small", 10)
    recent = _session(tmp_path, "recent", 5000, age=0)
    owned = _session(tmp_path, "owned", 5000)
    (owned / f"inuse.{os.getpid()}.lock").write_text("", encoding="utf-8")
    calls: list[tuple[str, str, int]] = []
    runner = _rotating_runner(calls, tmp_path)

    reasons = [
        rotate_session(d, runner=runner, **_kwargs()).reason for d in (small, recent, owned)
    ]

    assert reasons == ["below-threshold", "recently-written", f"owner-alive:{os.getpid()}"]
    assert calls == []


def test_stale_lock_from_dead_process_does_not_block(tmp_path: Path, monkeypatch) -> None:
    d = _session(tmp_path, "stale", 5000)
    (d / "inuse.999999.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(events_rotate, "_pid_alive", lambda pid: False)
    calls: list[tuple[str, str, int]] = []

    res = rotate_session(d, runner=_rotating_runner(calls, tmp_path), **_kwargs())

    assert res.status == "rotated"


def test_runtime_decline_and_silent_failure(tmp_path: Path) -> None:
    declined = _session(tmp_path, "declined", 5000)
    silent = _session(tmp_path, "silent", 5000)

    res_declined = rotate_session(
        declined, runner=lambda *a: "checkpoint reconstruction deferred", **_kwargs()
    )
    res_silent = rotate_session(silent, runner=lambda *a: None, **_kwargs())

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


def test_scan_dry_run_and_limit(tmp_path: Path) -> None:
    for sid in ("a", "b", "c"):
        _session(tmp_path, sid, 5000)
    _session(tmp_path, "tiny", 10)
    calls: list[tuple[str, str, int]] = []
    runner = _rotating_runner(calls, tmp_path)

    dry = rotate_inactive_sessions(tmp_path, dry_run=True, runner=runner, **_kwargs())
    assert calls == []
    applied = rotate_inactive_sessions(
        tmp_path, dry_run=False, limit=2, runner=runner, **_kwargs()
    )

    assert (dry.candidates, dry.skipped_small) == (3, 1)
    assert [r.status for r in dry.results] == ["would-rotate"] * 3
    assert (applied.rotated, applied.bytes_before, applied.bytes_after) == (2, 10000, 20)
    assert [c[0] for c in calls] == ["a", "b"]


def test_acp_environment_sets_threshold_and_disables_plugins() -> None:
    env = events_rotate._acp_environment(1234)

    assert env[events_rotate.ROTATION_ENV] == "1234"
    assert env["COPILOT_PLUGIN_DIR_ONLY"] == "true"
