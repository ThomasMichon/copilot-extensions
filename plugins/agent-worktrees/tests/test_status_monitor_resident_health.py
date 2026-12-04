from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import doctor_render, locks, status_monitor_runtime


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ({"enabled": True, "running": True, "pid": 7}, "\u2713 Resident status-monitor: running (pid 7)"),
        ({"enabled": True, "running": False}, "! Resident status-monitor: not running"),
        ({"enabled": False}, None),
    ],
)
def test_doctor_reports_a_missing_resident_monitor(
    report: dict[str, Any], expected: str | None, capsys: pytest.CaptureFixture[str],
) -> None:
    doctor_render.render_resident_monitor(report)
    out = capsys.readouterr().out
    if expected is None:
        assert out == ""
    else:
        assert expected in out


def test_resident_monitor_report_without_a_lock_is_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    monkeypatch.setattr(status_monitor_runtime, "_monitor_lock_path", lambda: tmp_path / "status-monitor.lock")
    report = status_monitor_runtime.resident_monitor_report()
    assert report["running"] is False and report["pid"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing violation")
def test_write_lock_survives_a_reader_holding_the_lock_open(tmp_path: Path) -> None:
    path = tmp_path / "status-monitor.lock"
    assert locks.write_lock(path)
    reader = open(path, encoding="utf-8")
    threading.Timer(0.2, reader.close).start()
    assert locks.write_lock(path, extra={"generation": 2})
    written = locks.read_lock(path)
    assert written is not None and written["generation"] == 2
