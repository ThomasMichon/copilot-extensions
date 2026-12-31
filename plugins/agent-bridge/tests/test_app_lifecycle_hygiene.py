"""Regression tests for agent-bridge startup/periodic daemon hygiene."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_bridge import app_lifecycle


def test_run_daemon_hygiene_once_prunes_finished_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = tmp_path / "daemon-instances"
    registry.mkdir()
    prune_mock = MagicMock(
        return_value=MagicMock(
            settled=3, locks_removed=2, corrupt_skipped=0, hit_limit=True,
        )
    )
    monkeypatch.setattr(app_lifecycle, "prune_finished_instances", prune_mock)

    hit_limit = app_lifecycle._run_daemon_hygiene_once(registry)

    assert hit_limit is True
    prune_mock.assert_called_once_with(registry_root=registry)


def test_daemon_hygiene_loop_runs_on_startup_and_periodically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    done = asyncio.Event()

    def fake_once(root: Path) -> bool:
        calls.append(root)
        if len(calls) >= 2:
            done.set()
        return False

    monkeypatch.setattr(app_lifecycle, "_HYGIENE_STARTUP_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(app_lifecycle, "_HYGIENE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_lifecycle, "_run_daemon_hygiene_once", fake_once)

    async def exercise() -> None:
        task = asyncio.create_task(app_lifecycle._daemon_hygiene_loop(tmp_path))
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())
    assert calls[:2] == [tmp_path, tmp_path]


def test_daemon_hygiene_loop_waits_for_in_flight_prune_on_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def slow_prune(_root: Path) -> bool:
        entered.set()
        assert release.wait(2.0)
        completed.set()
        return False

    monkeypatch.setattr(app_lifecycle, "_HYGIENE_STARTUP_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(app_lifecycle, "_run_daemon_hygiene_once", slow_prune)

    async def exercise() -> None:
        task = asyncio.create_task(app_lifecycle._daemon_hygiene_loop(tmp_path))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done(), "cancellation must wait for native prune thread to settle"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert completed.is_set()

    asyncio.run(exercise())
