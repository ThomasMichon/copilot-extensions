"""The resident mux daemon's per-tick filesystem cost stays bounded.

Each poll tick must not re-resolve the installed agent-worktrees plugin slot
(policy evaluation, marker reads and per-candidate slot probes) nor atomically
rewrite its own unchanged rendezvous lock.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

import pytest

from worktree_manager import mux_daemon
from worktree_manager.mux_daemon_live import StatusMonitorLockCache
from worktree_manager.mux_daemon_process import LockRefresher


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _counting(
    result: Path | None,
) -> tuple[Callable[[], Path | None], list[None]]:
    calls: list[None] = []

    def resolve() -> Path | None:
        calls.append(None)
        return result

    return resolve, calls


def test_status_monitor_lock_cache_resolves_once_per_ttl(tmp_path: Path) -> None:
    lock = tmp_path / "status-monitor.lock"  # Absent: monitor not running.
    resolve, calls = _counting(lock)
    clock = _Clock()
    cache = StatusMonitorLockCache(resolve, ttl_s=60.0, clock=clock)
    for _ in range(60):
        assert cache() == lock
        clock.now += 0.99
    assert len(calls) == 1
    clock.now += 1.0
    assert cache() == lock
    assert len(calls) == 2


def test_status_monitor_lock_cache_re_resolves_when_plugin_root_vanishes(tmp_path: Path) -> None:
    root = tmp_path / "agent-worktrees"
    root.mkdir()
    resolve, calls = _counting(root / "status-monitor.lock")
    cache = StatusMonitorLockCache(resolve, clock=_Clock())
    cache()
    cache()
    assert len(calls) == 1
    root.rmdir()
    cache()
    assert len(calls) == 2


def test_status_monitor_lock_cache_retries_unresolved_slot_sooner(tmp_path: Path) -> None:
    resolve, calls = _counting(None)
    clock = _Clock()
    cache = StatusMonitorLockCache(resolve, ttl_s=60.0, miss_ttl_s=10.0, clock=clock)
    assert cache() is None
    clock.now += 9.0
    assert cache() is None
    assert len(calls) == 1
    clock.now += 1.0
    cache()
    assert len(calls) == 2


def _refresher(
    tmp_path: Path, clock: _Clock,
) -> tuple[Path, list[dict[str, Any]], LockRefresher]:
    lock = tmp_path / "mux-daemon.lock"
    writes: list[dict[str, Any]] = []

    def write(path: Path, extra: dict[str, Any]) -> bool:
        writes.append(dict(extra))
        return mux_daemon.write_lock_data(path, extra)

    return lock, writes, LockRefresher(lock, write, heartbeat_s=30.0, clock=clock)


def test_lock_refresher_skips_unchanged_rewrites_until_heartbeat(tmp_path: Path) -> None:
    clock = _Clock()
    lock, writes, refresher = _refresher(tmp_path, clock)
    extra = {"manager_mux_generation": 1}
    for _ in range(29):
        refresher.refresh(extra)
        clock.now += 1.0
    assert len(writes) == 1
    data = mux_daemon.read_lock_data(lock)
    assert data is not None and data["manager_mux_generation"] == 1
    clock.now += 1.0
    assert refresher.refresh(extra)
    assert len(writes) == 2


def test_lock_refresher_rewrites_on_change_deletion_replacement_or_failure(tmp_path: Path) -> None:
    clock = _Clock()
    lock, writes, refresher = _refresher(tmp_path, clock)
    assert refresher.refresh({"manager_mux_generation": 1})
    assert refresher.refresh({"manager_mux_generation": 2})
    assert not refresher.refresh({"manager_mux_generation": 2})
    lock.unlink()
    assert refresher.refresh({"manager_mux_generation": 2})
    assert lock.exists()
    replacement = tmp_path / "foreign.tmp"
    replacement.write_text('{"pid": 1}', encoding="utf-8")
    os.replace(replacement, lock)
    assert refresher.refresh({"manager_mux_generation": 2})
    data = mux_daemon.read_lock_data(lock)
    assert data is not None and data["pid"] == os.getpid()
    assert len(writes) == 4

    attempts: list[Path] = []

    def fail(path: Path, extra: dict[str, Any]) -> bool:
        attempts.append(path)
        return False

    failing = LockRefresher(tmp_path / "other.lock", fail, clock=clock)
    assert not failing.refresh({"manager_mux_generation": 1})
    assert not failing.refresh({"manager_mux_generation": 1})
    assert len(attempts) == 2


def test_daemon_loop_resolves_slot_and_writes_lock_once_across_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve, resolutions = _counting(tmp_path / "absent.lock")
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", resolve)
    writes: list[Path] = []
    real_write = mux_daemon.write_lock_data

    def write(path: Path, extra: dict[str, Any]) -> bool:
        writes.append(path)
        return real_write(path, extra)

    monkeypatch.setattr(mux_daemon, "write_lock_data", write)
    assert mux_daemon.run_daemon_foreground(
        tmp_path, poll_interval_s=0, max_iterations=8
    ) == 0
    assert len(resolutions) == 1
    assert writes == [mux_daemon.lock_path(tmp_path)]


def test_republish_reuses_the_loop_cache_for_every_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_daemon.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    for i in range(5):
        registry.register({
            "project": "proj", "worktree_id": f"wt-{i}", "worktree_path": f"/src/wt-{i}",
            "mux_session": f"wt-{i}", "mux_bin": "fixture-mux", "session_incarnation": f"s:{i}",
            "panes": [{"pane_id": f"%{i}", "role": "head", "live": True}],
            "attached_clients": 0, "live": True, "mapping_revision": 1,
            "observed_at": "2026-09-25T00:00:00Z",
        })
    resolve, resolutions = _counting(tmp_path / "status-monitor.lock")
    monkeypatch.setattr(mux_daemon, "_status_monitor_lock_path", resolve)
    published: list[Any] = []

    def publish(**kwargs: Any) -> dict[str, Any]:
        published.append(kwargs["payload"])
        return {"applied": True}

    monkeypatch.setattr(mux_daemon, "mux_live_with_boot", publish)
    cache = StatusMonitorLockCache(resolve, clock=_Clock())
    assert mux_daemon._republish_live_mappings(
        registry, ensure_monitor=False, status_monitor_lock=cache,
    )
    assert len(published) == 5
    assert len(resolutions) == 1
