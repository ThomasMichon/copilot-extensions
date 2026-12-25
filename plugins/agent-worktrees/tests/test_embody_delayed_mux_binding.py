"""Fixture-only proof that transient mux evidence does not poison launch receipts."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import embody_receipt, output, session_liveness, sessions, tracking


@pytest.mark.parametrize("record_read_fails", [False, True])
def test_wait_recovers_when_exact_mux_binding_appears_after_initial_miss(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    record_read_fails: bool,
) -> None:
    now = [0.0]
    samples: list[float] = []
    pane = "%3"
    record = SimpleNamespace(
        resolved_head_session="original",
        session_entry=lambda _sid: SimpleNamespace(pane_id=pane),
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path)
    reads = 0

    def load(_path: Path) -> SimpleNamespace:
        nonlocal reads
        reads += 1
        if record_read_fails and reads == 2:
            raise OSError("transient record read")
        return record

    monkeypatch.setattr(tracking, "load_record", load)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "live")

    def binding(sid: str, *, expected_session_name: str) -> dict[str, Any] | None:
        assert sid == "original" and expected_session_name == "wt-example"
        samples.append(now[0])
        if len(samples) == 1:
            return None
        return {"session_name": expected_session_name, "pane_id": pane, "copilot_pid": 101}

    monkeypatch.setattr(sessions, "mux_binding_for_session", binding)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({
            "created": True, "session": "wt-example", "worktree_id": "example",
            "new_pane": pane, "resume_session": "original",
        })
        return 0

    assert embody_receipt.run(argparse.Namespace(wait_session_timeout=3), operation) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["session_wait"] == "confirmed" and result["session_id"] == "original"
    assert len(samples) == 2 and 2.0 <= samples[1] < 3.0


@pytest.mark.parametrize("observations_cross_deadline", [False, True])
def test_deadline_prevents_a_late_observation_or_success(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    observations_cross_deadline: bool,
) -> None:
    now = [0.0]
    samples: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    def observe(_result: dict[str, Any], _bindings: dict[Any, Any]) -> dict[str, Any]:
        samples.append(now[0])
        if observations_cross_deadline:
            now[0] += 1.0
        return {"session_verified": observations_cross_deadline, "state": "starting"}

    monkeypatch.setattr(embody_receipt, "_observe", observe)

    def operation(_target: dict[str, Any]) -> int:
        output._json_output({"created": True, "session": "wt-example"})
        return 0

    assert embody_receipt.run(argparse.Namespace(wait_session_timeout=0.5), operation) == 3
    result = json.loads(capfd.readouterr().out)
    assert result["session_wait"] == "timeout" and not result["session_verified"]
    assert result["state"] == ("unknown" if observations_cross_deadline else "starting")
    assert samples == ([0.0] if observations_cross_deadline else [0.0, 0.3])
