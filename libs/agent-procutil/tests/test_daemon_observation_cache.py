"""A long-lived observer re-reads only new or replaced daemon registrations."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_procutil import _daemon_instance_identity as identity
from agent_procutil import _daemon_instance_store as store
from agent_procutil.daemon_observation import InspectionCache, observe_instances


def _record(root: Path, number: int, state: str) -> Path:
    instance = f"{number:032x}"
    path = root / f"{instance}.instance"
    store._write(path, {
        "schema": "2", "instance_id": instance, "service": "svc", "state": state, "pid": "0",
    })
    return path


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[Path]]:
    root = store._root(tmp_path / "registry", create=True)
    reads: list[Path] = []
    original = store._read

    def counted(path: Path) -> dict[str, str]:
        reads.append(path)
        return original(path)

    monkeypatch.setattr(store, "_read", counted)
    return root, reads


def test_unchanged_registrations_are_not_reread(registry: tuple[Path, list[Path]]) -> None:
    root, reads = registry
    finished = [_record(root, number, "finished") for number in range(1, 6)]
    running = _record(root, 9, "running")
    cache = InspectionCache()

    def keep(record: dict[str, str]) -> bool:
        return record["state"] != "finished"

    first = observe_instances(root, keep=keep, cache=cache)
    assert [row["instance_id"] for row in first] == [running.stem]
    assert len(reads) == 6

    reads.clear()
    second = observe_instances(root, keep=keep, cache=cache)
    assert [row["instance_id"] for row in second] == [running.stem]
    assert reads == []

    _record(root, 9, "finished")
    added = _record(root, 10, "running")
    finished[0].unlink()
    reads.clear()
    third = observe_instances(root, keep=keep, cache=cache)
    assert [row["instance_id"] for row in third] == [added.stem]
    assert sorted(reads) == sorted([running, added])


def test_warm_cache_rechecks_process_identity(
    registry: tuple[Path, list[Path]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, reads = registry
    path = root / f"{1:032x}.instance"
    store._write(path, {
        "schema": "2", "instance_id": path.stem, "service": "svc", "state": "running",
        "pid": "123", "birth": "birth",
    })
    states = ("matching", "dead", "reused", "unknown")
    remaining = iter(states)
    probes: list[tuple[int, str]] = []

    def probe(pid: int, birth: str) -> str:
        probes.append((pid, birth))
        return next(remaining)

    def keep(record: dict[str, str]) -> bool:
        return record["state"] == "running"

    monkeypatch.setattr(identity, "identity_state", probe)
    cache = InspectionCache()
    for index, state in enumerate(states):
        reads.clear()
        observed = observe_instances(root, keep=keep, cache=cache)
        assert [row["process_identity_state"] for row in observed] == [state]
        assert reads == ([path] if index == 0 else [])
    assert probes == [(123, "birth")] * len(states)


def test_unreadable_registrations_stay_visible_and_uncached(
    registry: tuple[Path, list[Path]],
) -> None:
    root, reads = registry
    broken = root / f"{7:032x}.instance"
    broken.write_bytes(b"not a record")
    cache = InspectionCache()
    for _ in range(2):
        rows = observe_instances(root, keep=lambda record: False, cache=cache)
        assert [row.get("reason") for row in rows] == ["invalid-record"]
    assert reads == [broken, broken]


def test_registration_removed_during_scan_is_skipped(
    registry: tuple[Path, list[Path]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = registry
    removed = _record(root, 3, "running")
    kept = _record(root, 4, "running")
    counted = store._read

    def racing(path: Path) -> dict[str, str]:
        if path == removed:
            path.unlink()
        return counted(path)

    monkeypatch.setattr(store, "_read", racing)
    rows = observe_instances(root, keep=lambda record: True, cache=InspectionCache())
    assert [row["instance_id"] for row in rows] == [kept.stem]


@pytest.mark.parametrize("first_keeps", [False, True])
def test_cache_does_not_reuse_another_selection_policy(
    registry: tuple[Path, list[Path]], first_keeps: bool,
) -> None:
    root, reads = registry
    record = _record(root, 1, "running")
    cache = InspectionCache()
    def keep(row: dict[str, str]) -> bool:
        return True

    def reject(row: dict[str, str]) -> bool:
        return False

    first, second = (keep, reject) if first_keeps else (reject, keep)

    assert bool(observe_instances(root, keep=first, cache=cache)) is first_keeps
    assert bool(observe_instances(root, keep=second, cache=cache)) is not first_keeps
    assert reads == [record, record]


@pytest.mark.parametrize("first_unfiltered", [False, True])
def test_cache_does_not_reuse_filtered_results_for_unfiltered_reads(
    registry: tuple[Path, list[Path]], first_unfiltered: bool,
) -> None:
    root, reads = registry
    record = _record(root, 1, "running")
    cache = InspectionCache()

    def reject(row: dict[str, str]) -> bool:
        return False

    first, second = (None, reject) if first_unfiltered else (reject, None)
    assert bool(observe_instances(root, keep=first, cache=cache)) is first_unfiltered
    assert bool(observe_instances(root, keep=second, cache=cache)) is not first_unfiltered
    assert reads == [record, record]


def test_cache_bounds_entries_across_roots_and_can_recover_evicted_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots = [store._root(tmp_path / str(i), create=True) for i in range(3)]
    paths = [_record(root, i + 1, "running") for i, root in enumerate(roots)]
    reads = []
    original = store._read

    def counted(path: Path) -> dict[str, str]:
        reads.append(path)
        return original(path)

    monkeypatch.setattr(store, "_read", counted)
    cache = InspectionCache(max_entries=2)
    for root in [*roots, roots[0]]:
        assert len(observe_instances(root, cache=cache)) == 1
    assert reads == [*paths, paths[0]]


def test_repeated_scans_larger_than_cache_reuse_existing_entries(
    registry: tuple[Path, list[Path]],
) -> None:
    root, reads = registry
    records = [_record(root, number, "running") for number in range(1, 4)]
    cache = InspectionCache(max_entries=2)
    for expected_reads in (3, 1, 1):
        reads.clear()
        rows = observe_instances(root, cache=cache)
        assert [row["instance_id"] for row in rows] == [path.stem for path in records]
        assert len(reads) == expected_reads


def test_unselected_finished_flood_does_not_evict_kept_running_records(
    registry: tuple[Path, list[Path]],
) -> None:
    root, reads = registry
    running = [_record(root, number, "running") for number in range(1, 3)]
    for number in range(10, 30):
        _record(root, number, "finished")

    def keep(record: dict[str, str]) -> bool:
        return record["state"] != "finished"

    cache = InspectionCache(max_entries=5)
    first = observe_instances(root, keep=keep, cache=cache)
    assert [row["instance_id"] for row in first] == [p.stem for p in running]

    reads.clear()
    second = observe_instances(root, keep=keep, cache=cache)
    assert [row["instance_id"] for row in second] == [p.stem for p in running]
    # Running records stay pinned in cache instead of being evicted by finished flood.
    assert all(path not in reads for path in running)
