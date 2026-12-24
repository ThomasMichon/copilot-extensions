"""Tests for caller-budgeted ``serve-start.lock`` wait handling in cutover CLI."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch import (
    action_controls,
    config,
    coordinator_cli,
    install_paths,
    single_instance,
    source_coordinator_options,
    source_start,
)
from agent_dispatch.source_coordinator_options import cutover_lock_wait_budget

pytestmark = pytest.mark.usefixtures("isolated_service_environment")


@pytest.mark.parametrize(
    (
        "platform_name",
        "source_replacement",
        "reconcile_existing",
        "health_timeout",
        "drain_timeout",
        "expected",
    ),
    [
        ("win32", True, False, 60.0, 60.0, 120.0),
        ("linux", True, False, 60.0, 60.0, 120.0),
        ("win32", True, False, 1.0, 1.0, 2.0),
        ("win32", True, False, 120.0, 120.0, 180.0),
        ("win32", False, True, 90.0, 90.0, 90.0),
        ("win32", False, True, 200.0, 200.0, 120.0),
        ("win32", False, True, 0.3, 0.3, 0.3),
        ("linux", False, True, 90.0, 90.0, 30.0),
        ("linux", False, True, 0.3, 0.3, 0.3),
        ("win32", False, False, 10.0, 30.0, 30.0),
        ("win32", False, False, 90.0, 30.0, 90.0),
        ("linux", False, False, 250.0, 30.0, 180.0),
    ],
)
def test_cutover_lock_wait_budget_respects_mode_and_platform(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    source_replacement: bool,
    reconcile_existing: bool,
    health_timeout: float,
    drain_timeout: float,
    expected: float,
) -> None:
    monkeypatch.setattr(sys, "platform", platform_name)
    args = argparse.Namespace(health_timeout=health_timeout, drain_timeout=drain_timeout)
    assert cutover_lock_wait_budget(
        args, source_replacement=source_replacement, reconcile_existing=reconcile_existing,
    ) == expected


def test_source_replacement_waits_past_30s_for_concurrent_cutover_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Installer __source-start (health=60, drain=60) must tolerate a concurrent
    cutover holding serve-start.lock past 30s and still fail closed at 120s."""
    now = [0.0]

    def _monotonic() -> float:
        return now[0]

    def _sleep(seconds: float) -> None:
        now[0] += seconds

    clock = SimpleNamespace(monotonic=_monotonic, sleep=_sleep)
    monkeypatch.setattr(coordinator_cli, "_resolve_cli_module", lambda: SimpleNamespace(time=clock))
    monkeypatch.setattr(coordinator_cli, "_client_token_value", lambda: None)
    monkeypatch.setattr(source_start, "require_selected_source", lambda: tmp_path)
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "routing_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "load_config", lambda: SimpleNamespace(host="127.0.0.1"))
    monkeypatch.setattr(
        action_controls, "action_decision", lambda *_a, **_k: SimpleNamespace(inhibited=False),
    )
    monkeypatch.setattr(source_coordinator_options, "admit_cutover_route", lambda *_a, **_k: None)
    monkeypatch.setattr(single_instance, "read_holder_pid", lambda _path: 4321)

    released_at = [45.0]
    run_calls: list[float] = []

    class _ContendedLock:
        def acquire(self) -> bool:
            return now[0] >= released_at[0]

        def release(self) -> None:
            pass

    def _fake_run_coordinator(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        run_calls.append(now[0])
        return {"ok": True}

    monkeypatch.setattr(single_instance, "SingleInstance", lambda _path: _ContendedLock())
    monkeypatch.setattr(source_start, "run_coordinator", _fake_run_coordinator)

    args = argparse.Namespace(
        json=True, health_timeout=60.0, drain_timeout=60.0, force=False, recover=False,
    )
    # Concurrent cutover holds serve-start.lock for 45s (> old 30s cap), then releases.
    assert coordinator_cli._cmd_cutover(
        args, source_replacement=True, source_environment=dict(os.environ),
        result_sink=lambda _r: None,
    ) == 0
    assert run_calls == [45.0]

    # Genuinely wedged holder never releases -> fails closed at 120s with exit 2.
    now[0] = 0.0
    released_at[0] = 999.0
    assert coordinator_cli._cmd_cutover(
        args, source_replacement=True, source_environment=dict(os.environ),
        result_sink=lambda _r: None,
    ) == 2
    assert now[0] == 120.0
    err = capsys.readouterr().err
    assert "after waiting 120s" in err and "pid 4321" in err
