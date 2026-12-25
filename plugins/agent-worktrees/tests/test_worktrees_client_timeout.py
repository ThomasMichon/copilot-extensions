"""Regression tests for bounded resident current-roster waits."""

from __future__ import annotations

import argparse
import json
import time
from typing import Any

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import list_cache, list_cli
from agent_worktrees import worktrees_client as client
from agent_worktrees.worktrees_projection_index import ProjectionUnavailable


def test_waiting_read_times_out_instead_of_looping_forever_on_stale_or_retryable(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    stale: dict[str, Any] = {
        "projection": {"quality": "current"},
        "worktrees": [],
        "availability": {
            "status": "stale",
            "reason": "current-roster observation changed before publication",
        },
    }
    clock = [0.0]

    def sleep(delay: float) -> None:
        clock[0] += delay

    monkeypatch.setattr(client, "WAIT_TIMEOUT", 5.0)
    monkeypatch.setattr(client, "_resident", lambda _req: stale)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(
        ProjectionUnavailable,
        match="timed out waiting for current roster: current-roster observation changed before publication",
    ):
        client.read_current({"contract_version": 1, "project": "project"}, wait=True)
    assert clock[0] == pytest.approx(5.0)

    clock[0] = 0.0
    monkeypatch.setattr(cfg, "project_name", lambda: "project")
    monkeypatch.setattr(list_cache, "note_demand", lambda *a, **k: None)
    monkeypatch.setattr(list_cli, "_status_monitor_enabled", lambda: True)
    assert list_cli.cmd_list(argparse.Namespace(
        json=True, tracking_status="all", all=True, include_other_platforms=True,
    )) == 1
    out = json.loads(capfd.readouterr().out)
    assert "timed out waiting for current roster" in out["error"]
