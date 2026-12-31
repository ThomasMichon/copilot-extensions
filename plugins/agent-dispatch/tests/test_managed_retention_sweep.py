"""Regression tests for automatic bounded debris sweeping in managed retention."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import managed_retention_sweep
from agent_dispatch.managed_retention import RetentionPolicy
from agent_dispatch.managed_retention_sweep import (
    DELETING_MIN_AGE_SECONDS,
    FAILED_MIN_AGE_SECONDS,
    STAGING_MIN_AGE_SECONDS,
    sweep_managed_debris,
)
from agent_dispatch.managed_runtime import ManagedRuntimeError, _RootLock
from agent_dispatch.single_instance import SingleInstance
from tests.test_managed_retention import RetentionHarness


def _backdate(path: Path, timestamp: float) -> None:
    for item in sorted(path.rglob("*"), reverse=True):
        os.utime(item, (timestamp, timestamp))
    os.utime(path, (timestamp, timestamp))


def _create_junction_or_symlink(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"link/junction creation unavailable: {exc}")


def test_cleanup_sweeps_observed_debris_and_keeps_persistent_scoped_locks(
    tmp_path: Path,
) -> None:
    h: Any = RetentionHarness(tmp_path)
    snapshot = h.generation("1")
    h.retention.select(snapshot, h.state)
    root = h.policy.root
    t0 = 1_700_000_000.0
    ancient = t0 - 10 * 86400

    aged_deleting = root / ".deleting" / ("a" * 32)
    aged_deleting.mkdir(parents=True)
    (aged_deleting / "payload.bin").write_bytes(b"old-deleting")
    _backdate(aged_deleting, ancient)

    aged_staging = root / ".staging" / ("c" * 32)
    aged_staging.mkdir(parents=True)
    (aged_staging / "nested").mkdir()
    (aged_staging / "nested" / "file.txt").write_text("old-staging", encoding="utf-8")
    _backdate(aged_staging, ancient)

    aged_failed = root / ".failed" / ("e" * 32)
    aged_failed.mkdir(parents=True)
    (aged_failed / "file.txt").write_text("old-failed", encoding="utf-8")
    _backdate(aged_failed, ancient)

    # Persistent scoped lock files must NEVER be unlinked (prevents POSIX inode splitting).
    orphan_lock = root / f".materialize-{'0' * 16}.lock"
    orphan_lock.write_text("999999", encoding="ascii")
    orphan_owner = root / f".materialize-{'0' * 16}.lock.owner"
    orphan_owner.write_text("999999", encoding="ascii")
    os.utime(orphan_lock, (ancient, ancient))
    os.utime(orphan_owner, (ancient, ancient))

    # First pass observes unknown-residence entries and conservatively retains them.
    retention = h.make_retention(policy=RetentionPolicy(2, 86400))
    retention.clock = lambda: t0
    first = retention.cleanup()
    assert first.swept_debris == ()
    assert aged_deleting.exists() and aged_staging.exists() and aged_failed.exists()

    # After 1 hour (+60s), deleting and staging age out while failed (24h floor) stays.
    fresh_deleting = root / ".deleting" / ("b" * 32)
    fresh_deleting.mkdir(parents=True)
    (fresh_deleting / "payload.bin").write_bytes(b"fresh-deleting")
    _backdate(fresh_deleting, ancient)

    t1 = t0 + DELETING_MIN_AGE_SECONDS + 60.0
    retention.clock = lambda: t1
    second = retention.cleanup()
    assert set(second.swept_debris) == {aged_deleting, aged_staging}
    assert not aged_deleting.exists()
    assert not aged_staging.exists()
    assert aged_failed.exists()
    assert fresh_deleting.exists()  # observed at t1, not yet aged

    # After 24 hours (+60s), aged_failed and fresh_deleting are reclaimed; locks stay persistent.
    t2 = t0 + FAILED_MIN_AGE_SECONDS + 60.0
    retention.clock = lambda: t2
    third = retention.cleanup()
    assert set(third.swept_debris) == {aged_failed, fresh_deleting}
    assert not aged_failed.exists()
    assert not fresh_deleting.exists()
    assert snapshot.runtimes[0].cell.exists()
    assert orphan_lock.exists()
    assert orphan_owner.exists()
    assert (root / ".materialize.lock").exists()


def test_newly_renamed_backdated_cell_retained_until_bucket_residence_ages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Renaming an old cell into .deleting preserves payload mtimes; bucket-entry age governs."""
    h: Any = RetentionHarness(tmp_path)
    snapshot = h.generation("1")
    cell = snapshot.runtimes[0].cell
    t0 = 1_700_100_000.0
    ancient = t0 - 14 * 86400
    _backdate(cell, ancient)

    deleting = h.policy.root / ".deleting"
    real_rmtree = shutil.rmtree

    def locked_initial_delete(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.parent == deleting:
            raise PermissionError("simulated AV lock without changing timestamps")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", locked_initial_delete)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    retention = h.make_retention(policy=RetentionPolicy(0, 0))
    retention.clock = lambda: t0
    res1 = retention.cleanup()
    assert res1.deleted == (cell,)
    assert res1.swept_debris == ()
    residue = list(deleting.iterdir())
    assert len(residue) == 1
    # Payload mtime is still ancient, yet a follow-up sweep shortly after retains it!
    retention.clock = lambda: t0 + 30.0
    assert retention.cleanup().swept_debris == ()
    assert residue[0].exists()

    # Once bucket residence exceeds DELETING_MIN_AGE_SECONDS, it is reclaimed.
    retention.clock = lambda: t0 + DELETING_MIN_AGE_SECONDS + 10.0
    res_aged = retention.cleanup()
    assert res_aged.swept_debris == (residue[0],)
    assert not residue[0].exists()


def test_sweep_detaches_under_bounded_root_lock_and_deletes_outside_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_200_000.0
    aged = root / ".deleting" / ("1" * 32)
    aged.mkdir(parents=True)
    target_file = aged / "data.bin"
    target_file.write_bytes(b"payload")

    # Pass 1: observe entry.
    assert sweep_managed_debris(root, clock=lambda: t0) == ()

    # When _RootLock(root) is held, sweep defers promptly without blocking.
    t1 = t0 + DELETING_MIN_AGE_SECONDS + 60.0
    with _RootLock(root, timeout=1.0):
        started = time.monotonic()
        assert sweep_managed_debris(root, clock=lambda: t1, budget_seconds=0.1) == ()
        assert time.monotonic() - started < 2.0
    assert aged.exists()

    # When uncontended, recursive unlink MUST happen OUTSIDE _RootLock(root).
    real_unlink = managed_retention_sweep._unlink_file
    root_lock_free_during_unlink: list[bool] = []

    def check_lock_free_unlink(path: Path) -> None:
        if path.name == "data.bin":
            with _RootLock(root, timeout=0.0):
                root_lock_free_during_unlink.append(True)
        real_unlink(path)

    monkeypatch.setattr(managed_retention_sweep, "_unlink_file", check_lock_free_unlink)
    swept = sweep_managed_debris(root, clock=lambda: t1)
    assert swept == (aged,)
    assert root_lock_free_during_unlink == [True]
    assert not aged.exists()


def test_sweep_skips_staging_while_scoped_materialize_lock_is_held(tmp_path: Path) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_300_000.0

    aged_staging = root / ".staging" / ("1" * 32)
    aged_staging.mkdir(parents=True)
    (aged_staging / "file.txt").write_text("in-flight-peer", encoding="utf-8")

    aged_deleting = root / ".deleting" / ("2" * 32)
    aged_deleting.mkdir(parents=True)
    (aged_deleting / "file.txt").write_text("unpublished", encoding="utf-8")

    assert sweep_managed_debris(root, clock=lambda: t0) == ()

    t1 = t0 + STAGING_MIN_AGE_SECONDS + 300.0
    scoped_lock = SingleInstance(root / f".materialize-{'a' * 16}.lock")
    assert scoped_lock.acquire()
    try:
        swept = sweep_managed_debris(root, clock=lambda: t1)
    finally:
        scoped_lock.release()

    assert swept == (aged_deleting,)
    assert not aged_deleting.exists()
    assert aged_staging.exists()


def test_sweep_refuses_symlink_or_junction_and_preserves_target(tmp_path: Path) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    outside = tmp_path / "outside-durable"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("important", encoding="utf-8")

    deleting = root / ".deleting"
    deleting.mkdir()
    link = deleting / ("f" * 32)
    _create_junction_or_symlink(link, outside)

    with pytest.raises(ManagedRuntimeError):
        sweep_managed_debris(root, clock=lambda: 1_700_400_000.0)

    assert sentinel.read_text(encoding="utf-8") == "important"


def test_sweep_is_non_fatal_on_permission_error_and_continues_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_500_000.0

    locked_dir = root / ".deleting" / ("1" * 32)
    locked_dir.mkdir(parents=True)
    (locked_dir / "locked.dll").write_bytes(b"busy")

    peer_dir = root / ".deleting" / ("2" * 32)
    peer_dir.mkdir(parents=True)
    (peer_dir / "free.txt").write_text("ok", encoding="utf-8")

    assert sweep_managed_debris(root, clock=lambda: t0) == ()

    real_unlink = managed_retention_sweep._unlink_file

    def guarded_unlink(path: Path) -> None:
        if path.name == "locked.dll":
            raise PermissionError("file locked by antivirus")
        real_unlink(path)

    monkeypatch.setattr(managed_retention_sweep, "_unlink_file", guarded_unlink)
    t1 = t0 + DELETING_MIN_AGE_SECONDS + 300.0
    swept = sweep_managed_debris(root, clock=lambda: t1)

    assert swept == (peer_dir,)
    assert not peer_dir.exists()
    assert "unable to sweep aged managed .deleting debris" in caplog.text


def test_sweep_enforces_max_entries_and_deadline_during_scanning(tmp_path: Path) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_600_000.0

    dirs = []
    for index in range(5):
        entry = root / ".deleting" / f"{index:032x}"
        entry.mkdir(parents=True)
        (entry / "data.bin").write_bytes(b"x")
        dirs.append(entry)

    # Observe all 5 first.
    assert sweep_managed_debris(root, clock=lambda: t0) == ()
    t1 = t0 + DELETING_MIN_AGE_SECONDS + 300.0

    # Entry cap bounds deletions per pass.
    swept_first = sweep_managed_debris(root, clock=lambda: t1, max_entries=2)
    assert len(swept_first) == 2
    assert sum(1 for entry in dirs if entry.exists()) == 3

    # Deadline expiry during directory scanning stops conservatively without deleting.
    ticks = iter([100.0, 100.0, 100.0, 100.0, 100.0, 200.0])
    swept_expired = sweep_managed_debris(
        root,
        clock=lambda: t1,
        monotonic=lambda: next(ticks, 200.0),
        budget_seconds=1.0,
    )
    assert swept_expired == ()
    assert sum(1 for entry in dirs if entry.exists()) == 3


def test_sweep_bounds_observed_ledger_admission_and_preserves_existing_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized backlogs cap new ledger admissions so existing entries still age out."""
    monkeypatch.setattr(managed_retention_sweep, "_MAX_OBSERVED_ENTRIES", 2)
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_800_000.0

    dirs = []
    for index in range(5):
        entry = root / ".deleting" / f"{index:032x}"
        entry.mkdir(parents=True)
        (entry / "f.bin").write_bytes(b"x")
        dirs.append(entry)

    # Pass 1 admits at most 2 entries into .sweep-observed.json.
    assert sweep_managed_debris(root, clock=lambda: t0) == ()
    ledger = managed_retention_sweep._read_observed_ledger(root)
    assert len(ledger) == 2
    first_two_keys = set(ledger)

    # Intermediate pass preserves existing timestamps without resetting or exceeding cap.
    assert sweep_managed_debris(root, clock=lambda: t0 + 60.0) == ()
    ledger_mid = managed_retention_sweep._read_observed_ledger(root)
    assert set(ledger_mid) == first_two_keys
    assert all(ledger_mid[k] == t0 for k in first_two_keys)

    # Once aged, the first 2 are swept, freeing slots for the remaining backlog on later passes.
    t1 = t0 + DELETING_MIN_AGE_SECONDS + 10.0
    swept = sweep_managed_debris(root, clock=lambda: t1)
    assert len(swept) == 2
    assert sum(1 for entry in dirs if entry.exists()) == 3


def test_sweep_reserves_budget_to_reclaim_partial_page_and_keeps_unvisited_observed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When scanning hits the discovery sub-deadline, discovered aged entries are still swept."""
    monkeypatch.setattr(managed_retention_sweep, "_SCAN_CHECK_INTERVAL", 2)
    root = tmp_path / "mr"
    root.mkdir()
    t0 = 1_700_900_000.0
    dirs = []
    for index in range(6):
        entry = root / ".deleting" / f"{index:032x}"
        entry.mkdir(parents=True)
        (entry / "f.bin").write_bytes(b"x")
        dirs.append(entry)

    # Pass 1 observes all 6 entries.
    assert sweep_managed_debris(root, clock=lambda: t0) == ()
    assert len(managed_retention_sweep._read_observed_ledger(root)) == 6

    # Pass 2: budget=10s (deadline=110s, scan_deadline=105s). Clock advances past scan_deadline
    # (106s) partway through scanning, but stays well below overall deadline (110s), so the
    # discovered aged candidates MUST be reclaimed and unvisited observed keys MUST be retained.
    t1 = t0 + DELETING_MIN_AGE_SECONDS + 10.0
    calls = {"n": 0}

    def phased_monotonic() -> float:
        calls["n"] += 1
        # Initial deadline setup + scan_start see 100.0; during scan check advance to 106.0
        # (past 105.0 scan_deadline, still before 110.0 overall deadline).
        if calls["n"] <= 4:
            return 100.0
        return 106.0

    swept = sweep_managed_debris(
        root,
        clock=lambda: t1,
        monotonic=phased_monotonic,
        budget_seconds=10.0,
        max_entries=10,
    )
    assert len(swept) >= 1
    assert sum(1 for entry in dirs if entry.exists()) < 6
    remaining_ledger = managed_retention_sweep._read_observed_ledger(root)
    assert len(remaining_ledger) == sum(1 for entry in dirs if entry.exists())


