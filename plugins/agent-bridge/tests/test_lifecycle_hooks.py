"""Tests for the daemon lifecycle hooks (startup sweep + start/stop records)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge import lifecycle_hooks, routing_state
from zdd import lifecycle


def test_record_start_writes_start(tmp_path: Path) -> None:
    assert lifecycle_hooks.record_start(tmp_path, "0.4.0-dev321", 9999) is True
    ev = lifecycle.read_events(tmp_path)
    assert len(ev) == 1
    assert ev[0]["action"] == "start"
    assert ev[0]["service"] == "agent-bridge"
    assert ev[0]["port"] == 9999


def test_record_stop_writes_stop(tmp_path: Path) -> None:
    lifecycle_hooks.record_stop(tmp_path)
    ev = lifecycle.read_events(tmp_path)
    assert any(e["action"] == "stop" and e["service"] == "agent-bridge" for e in ev)


def test_startup_sweep_invokes_reap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, Path]] = []
    database = tmp_path / "bridge.db"
    monkeypatch.setattr(routing_state, "repair_retirement_safe_route",
                        lambda root, db: calls.append((root, db)))
    lifecycle_hooks.startup_sweep(tmp_path, database=database)
    assert calls == [(tmp_path, database)]


def test_hooks_are_fail_open(tmp_path: Path) -> None:
    # A config dir whose parent is a file makes the underlying record/sweep fail;
    # none of the hooks may raise, and record_start reports the failed write.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    under = blocker / "under"
    assert lifecycle_hooks.record_start(under, "1.0", 1) is False
    lifecycle_hooks.record_stop(under)     # no raise
    lifecycle_hooks.startup_sweep(under, database=under / "bridge.db")   # no raise
