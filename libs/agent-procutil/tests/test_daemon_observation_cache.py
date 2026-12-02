"""A long-lived observer re-reads only new or replaced daemon registrations."""

from __future__ import annotations

from pathlib import Path

import pytest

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
