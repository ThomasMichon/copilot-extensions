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

    def fake_prune(*, registry_root: object = None) -> object:
        calls.append(1)
        return next(results)

    monkeypatch.setattr(daemon_instances, "prune_finished_instances", fake_prune)
    monkeypatch.setattr(daemon_instances, "admitted_registry_root", lambda: None)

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


def test_maintain_daemon_instances_uses_admitted_registry_after_env_pop(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from pathlib import Path
    import agent_procutil.daemon_instances as daemon_instances

    root = Path(str(tmp_path)) / "isolated-registry"
    runtime = Path(str(tmp_path)) / "runtime"
    runtime.mkdir(parents=True)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_INSTANCE", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)

    seen_roots: list[Path | None] = []

    def capture_prune(*, registry_root: Path | None = None) -> object:
        seen_roots.append(registry_root)
        return SimpleNamespace(hit_limit=False)

    monkeypatch.setattr(daemon_instances, "prune_finished_instances", capture_prune)

    with daemon_instances.admit_daemon_instance(
        "agent-dispatch-supervisor",
        runtime_root=runtime,
        source=Path(__file__).resolve(),
        purpose="production",
        registry_root=root,
    ):
        # Admission removes COPILOT_EXTENSIONS_DAEMON_REGISTRY from os.environ;
        # maintenance must still target the admitted registry root.
        assert "COPILOT_EXTENSIONS_DAEMON_REGISTRY" not in os.environ
        dispatch_logs.maintain_daemon_instances(force=True)

    assert seen_roots == [root]
