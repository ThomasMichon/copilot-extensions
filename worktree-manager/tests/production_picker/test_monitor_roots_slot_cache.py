"""The Picker heartbeat reuses its engine-slot resolution without missing a cutover."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import agent_plugin_runtime, engine_client
from worktree_manager.production_picker import monitor_roots


def _engine_install(tmp_path: Path, version: str = "1.0.0") -> tuple[Path, Path]:
    root = tmp_path / "agent-worktrees"
    slot = root / "versions" / version
    slot.mkdir(parents=True)
    (root / "current-version").write_text(version)
    return root, slot


def _write_marker(root: Path, version: str) -> None:
    staged = root / "current-version.tmp"
    staged.write_text(version)
    os.replace(staged, root / "current-version")


def _primed(cache: monitor_roots.EngineSlotCache) -> None:
    """The first resolution has no known root to verify against; the next
    resolution verifies the marker and is the first one cached."""
    cache()
    cache()


def _counting_resolver(
    slots: list[Path | None],
) -> tuple[Callable[[], Path | None], list[bool]]:
    calls: list[bool] = []

    def resolve() -> Path | None:
        calls.append(True)
        return slots[0]

    return resolve, calls


@pytest.fixture
def slot_python(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_plugin_runtime, "_slot_python",
        lambda slot: slot / "env" / "bin" / "python",
    )


@pytest.mark.usefixtures("slot_python")
def test_engine_slot_cache_reuses_resolution_until_ttl(tmp_path: Path) -> None:
    _root, slot = _engine_install(tmp_path)
    resolve, calls = _counting_resolver([slot])
    now = [100.0]
    cache = monitor_roots.EngineSlotCache(resolve, clock=lambda: now[0])
    _primed(cache)

    for tick in range(6):
        now[0] = 100.0 + tick * 10
        assert cache() == (slot, os.path.realpath(slot / "env"))
    assert len(calls) == 2
    now[0] = 100.0 + monitor_roots.ENGINE_SLOT_TTL_S
    cache()
    assert len(calls) == 3


@pytest.mark.usefixtures("slot_python")
def test_engine_slot_cache_rechecks_immediately_after_version_cutover(tmp_path: Path) -> None:
    root, old_slot = _engine_install(tmp_path)
    new_slot = root / "versions" / "1.0.1"
    new_slot.mkdir()
    slots: list[Path | None] = [old_slot]
    resolve, calls = _counting_resolver(slots)
    cache = monitor_roots.EngineSlotCache(resolve, clock=lambda: 100.0)
    _primed(cache)
    assert cache()[0] == old_slot

    _write_marker(root, "1.0.1")
    slots[0] = new_slot

    assert cache()[0] == new_slot
    assert len(calls) == 3


@pytest.mark.usefixtures("slot_python")
def test_engine_slot_cache_does_not_cache_a_cutover_during_resolution(tmp_path: Path) -> None:
    root, old_slot = _engine_install(tmp_path)
    new_slot = root / "versions" / "1.0.1"
    new_slot.mkdir()
    calls: list[bool] = []
    cutover_during_next_resolution = [False]

    def resolve() -> Path | None:
        calls.append(True)
        if not cutover_during_next_resolution[0]:
            return new_slot if (root / "current-version").read_text() == "1.0.1" else old_slot
        cutover_during_next_resolution[0] = False
        _write_marker(root, "1.0.1")  # lands after the resolver read "1.0.0"
        return old_slot

    cache = monitor_roots.EngineSlotCache(resolve, clock=lambda: 100.0)
    _primed(cache)
    cutover_during_next_resolution[0] = True
    assert cache.refresh()[0] == old_slot

    assert cache()[0] == new_slot
    assert len(calls) == 4


@pytest.mark.usefixtures("slot_python")
def test_engine_slot_cache_rechecks_when_slot_vanishes_and_retries_misses_sooner(
    tmp_path: Path,
) -> None:
    _root, slot = _engine_install(tmp_path)
    slots: list[Path | None] = [slot]
    resolve, calls = _counting_resolver(slots)
    now = [100.0]
    cache = monitor_roots.EngineSlotCache(resolve, clock=lambda: now[0])
    _primed(cache)
    slot.rmdir()
    slots[0] = None
    assert cache() == (None, None)
    assert len(calls) == 3

    now[0] += monitor_roots.ENGINE_SLOT_MISS_TTL_S - 1
    cache()
    assert len(calls) == 3
    now[0] += 1
    cache()
    assert len(calls) == 4


_CachedMonitor = tuple[
    monitor_roots.EngineSlotCache, list[bool], list[list[str]], list[Path], Path,
]


def _cached_monitor_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lock_prefix: Callable[[Path], str],
) -> _CachedMonitor:
    root, old_slot = _engine_install(tmp_path)
    new_slot = root / "versions" / "1.0.1"
    new_slot.mkdir()
    slots: list[Path | None] = [old_slot]
    resolve, calls = _counting_resolver(slots)
    spawned: list[list[str]] = []
    reads: list[Path] = []

    def read_lock(path: Path) -> dict[str, Any]:
        reads.append(path)
        return {"pid": 1, "prefix": lock_prefix(new_slot), "mux": True}

    def spawn(argv: list[str]) -> bool:
        spawned.append(argv)
        return True

    monkeypatch.setattr(monitor_roots, "automatic_maintenance_enabled", lambda: True)
    monkeypatch.setattr(monitor_roots, "status_monitor_enabled", lambda: True)
    monkeypatch.setattr(monitor_roots, "_lock_is_live", lambda data: True)
    monkeypatch.setattr(monitor_roots, "_caller_has_mux", lambda: True)
    monkeypatch.setattr(monitor_roots, "_read_lock", read_lock)
    monkeypatch.setattr(engine_client, "engine_base_command", lambda: ["engine"])
    monkeypatch.setattr(monitor_roots, "_spawn_status_monitor", spawn)
    cache = monitor_roots.EngineSlotCache(resolve, clock=lambda: 100.0)
    _primed(cache)
    slots[0] = new_slot  # selection moved without a marker change the memo can see
    return cache, calls, spawned, reads, root


@pytest.mark.usefixtures("slot_python")
def test_cached_ensure_refreshes_before_replacing_a_mismatched_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache, calls, spawned, reads, root = _cached_monitor_fixture(
        monkeypatch, tmp_path, lambda new_slot: str(new_slot / "env"),
    )

    assert monitor_roots.ensure_status_monitor_running(slot_cache=cache) is True
    assert spawned == []
    assert len(calls) == 3
    assert reads == [root / "status-monitor.lock"] * 2


@pytest.mark.usefixtures("slot_python")
def test_cached_ensure_spawns_when_fresh_resolution_still_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache, calls, spawned, _reads, _root = _cached_monitor_fixture(
        monkeypatch, tmp_path, lambda _new_slot: str(tmp_path / "retired-runtime"),
    )

    assert monitor_roots.ensure_status_monitor_running(slot_cache=cache) is True
    assert spawned == [["engine"]]
    assert len(calls) == 3
