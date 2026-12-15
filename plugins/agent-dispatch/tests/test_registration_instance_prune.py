"""Regression tests for agent-dispatch automatic daemon-instance pruning."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_dispatch import diagnostic_logs as dispatch_logs
from agent_dispatch.supervisor_registration import settle_exited_registration_instance


def test_settle_exited_registration_instance_cleans_up_without_terminating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil.daemon_instances as daemon_instances

    receipt = object()
    cleanup_mock = MagicMock()
    monkeypatch.setattr(daemon_instances, "cleanup_instance", cleanup_mock)

    settle_exited_registration_instance(SimpleNamespace(instance_receipt=receipt))
    cleanup_mock.assert_called_once_with(receipt, terminate=False)

    # Handles processes without an instance_receipt silently.
    cleanup_mock.reset_mock()
    settle_exited_registration_instance(SimpleNamespace())
    cleanup_mock.assert_not_called()


def test_maintain_daemon_instances_debounces_and_speeds_up_on_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_procutil.daemon_instances as daemon_instances

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dispatch_logs, "_next_instance_prune", 0.0)
    results = iter([
        SimpleNamespace(hit_limit=True),
        SimpleNamespace(hit_limit=False),
        SimpleNamespace(hit_limit=False),
    ])
    calls: list[int] = []

    def fake_prune() -> object:
        calls.append(1)
        return next(results)

    monkeypatch.setattr(daemon_instances, "prune_finished_instances", fake_prune)

    dispatch_logs.maintain_file_logging()
    assert len(calls) == 1

    # Within backlog interval (30s): debounced.
    clock[0] += 10.0
    dispatch_logs.maintain_file_logging()
    assert len(calls) == 1

    # Past backlog interval: runs catch-up pass, then switches to 600s cadence.
    clock[0] += 25.0
    dispatch_logs.maintain_file_logging()
    assert len(calls) == 2

    clock[0] += 300.0
    dispatch_logs.maintain_file_logging()
    assert len(calls) == 2

    # Force bypasses debounce.
    dispatch_logs.maintain_daemon_instances(force=True)
    assert len(calls) == 3
