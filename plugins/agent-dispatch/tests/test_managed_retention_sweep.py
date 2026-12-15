"""Regression tests for automatic bounded debris sweeping in managed retention."""

from __future__ import annotations

import os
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
from agent_dispatch.managed_runtime import ManagedRuntimeError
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


def test_cleanup_automatically_sweeps_aged_staging_deleting_failed_and_stale_locks(
    tmp_path: Path,
) -> None:
    h: Any = RetentionHarness(tmp_path)
    snapshot = h.generation("1")
    h.retention.select(snapshot, h.state)
    root = h.policy.root
    now = time.time()
    old = now - (FAILED_MIN_AGE_SECONDS + 120)
    fresh = now - 30

    aged_deleting = root / ".deleting" / ("a" * 32)
    aged_deleting.mkdir(parents=True)
    (aged_deleting / "payload.bin").write_bytes(b"old-deleting")
    _backdate(aged_deleting, old)

    fresh_deleting = root / ".deleting" / ("b" * 32)
    fresh_deleting.mkdir(parents=True)
    (fresh_deleting / "payload.bin").write_bytes(b"fresh-deleting")
    _backdate(fresh_deleting, fresh)

    aged_staging = root / ".staging" / ("c" * 32)
    aged_staging.mkdir(parents=True)
    (aged_staging / "nested").mkdir()
    (aged_staging / "nested" / "file.txt").write_text("old-staging", encoding="utf-8")
    _backdate(aged_staging, old)

    fresh_staging = root / ".staging" / ("d" * 32)
    fresh_staging.mkdir(parents=True)
    (fresh_staging / "file.txt").write_text("fresh-staging", encoding="utf-8")
    _backdate(fresh_staging, fresh)

    aged_failed = root / ".failed" / ("e" * 32)
    aged_failed.mkdir(parents=True)
    (aged_failed / "file.txt").write_text("old-failed", encoding="utf-8")
    _backdate(aged_failed, old)

    stale_lock = root / f".materialize-{'0' * 16}.lock"
    stale_lock.write_text("999999", encoding="ascii")
    stale_owner = root / f".materialize-{'0' * 16}.lock.owner"
    stale_owner.write_text("999999", encoding="ascii")
    os.utime(stale_lock, (old, old))
    os.utime(stale_owner, (old, old))

    active_owner = snapshot.runtimes[0].cell.parent.name
    active_scope_lock = root / f".materialize-{active_owner}.lock"
    active_scope_lock.write_text("999999", encoding="ascii")
    os.utime(active_scope_lock, (old, old))

    retention = h.make_retention(policy=RetentionPolicy(2, 86400))
    retention.clock = lambda: now
    result = retention.cleanup()

    assert result.deleted == ()
    assert snapshot.runtimes[0].cell.exists()
    assert set(result.swept_debris) == {aged_deleting, aged_staging, aged_failed, stale_lock}
    assert not aged_deleting.exists()
    assert not aged_staging.exists()
    assert not aged_failed.exists()
    assert not stale_lock.exists()
    assert not stale_owner.exists()
    assert fresh_deleting.exists()
    assert fresh_staging.exists()
    assert active_scope_lock.exists()
    assert (root / ".materialize.lock").exists()


def test_sweep_skips_staging_while_scoped_materialize_lock_is_held(tmp_path: Path) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    now = time.time()
    old = now - (STAGING_MIN_AGE_SECONDS + 300)

    aged_staging = root / ".staging" / ("1" * 32)
    aged_staging.mkdir(parents=True)
    (aged_staging / "file.txt").write_text("in-flight-peer", encoding="utf-8")
    _backdate(aged_staging, old)

    aged_deleting = root / ".deleting" / ("2" * 32)
    aged_deleting.mkdir(parents=True)
    (aged_deleting / "file.txt").write_text("unpublished", encoding="utf-8")
    _backdate(aged_deleting, old)

    scoped_lock = SingleInstance(root / f".materialize-{'a' * 16}.lock")
    assert scoped_lock.acquire()
    try:
        swept = sweep_managed_debris(root, clock=lambda: now)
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

    now = time.time() + DELETING_MIN_AGE_SECONDS + 600
    with pytest.raises(ManagedRuntimeError):
        sweep_managed_debris(root, clock=lambda: now)

    assert sentinel.read_text(encoding="utf-8") == "important"


def test_sweep_is_non_fatal_on_permission_error_and_continues_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    now = time.time()
    old = now - (DELETING_MIN_AGE_SECONDS + 300)

    locked_dir = root / ".deleting" / ("1" * 32)
    locked_dir.mkdir(parents=True)
    locked_file = locked_dir / "locked.dll"
    locked_file.write_bytes(b"busy")
    _backdate(locked_dir, old)

    peer_dir = root / ".deleting" / ("2" * 32)
    peer_dir.mkdir(parents=True)
    (peer_dir / "free.txt").write_text("ok", encoding="utf-8")
    _backdate(peer_dir, old)

    real_unlink = managed_retention_sweep._unlink_file

    def guarded_unlink(path: Path) -> None:
        if path == locked_file:
            raise PermissionError("file locked by antivirus")
        real_unlink(path)

    monkeypatch.setattr(managed_retention_sweep, "_unlink_file", guarded_unlink)
    swept = sweep_managed_debris(root, clock=lambda: now)

    assert swept == (peer_dir,)
    assert locked_dir.exists()
    assert not peer_dir.exists()
    assert "unable to sweep aged managed .deleting debris" in caplog.text


def test_sweep_respects_max_entries_and_time_budget(tmp_path: Path) -> None:
    root = tmp_path / "mr"
    root.mkdir()
    now = time.time()
    old = now - (DELETING_MIN_AGE_SECONDS + 300)

    dirs = []
    for index in range(5):
        entry = root / ".deleting" / f"{index:032x}"
        entry.mkdir(parents=True)
        (entry / "data.bin").write_bytes(b"x")
        _backdate(entry, old)
        dirs.append(entry)

    swept_first = sweep_managed_debris(root, clock=lambda: now, max_entries=2)
    assert len(swept_first) == 2
    assert sum(1 for entry in dirs if entry.exists()) == 3

    ticks = iter([100.0, 100.0, 200.0])
    swept_expired = sweep_managed_debris(
        root,
        clock=lambda: now,
        monotonic=lambda: next(ticks, 200.0),
        budget_seconds=1.0,
    )
    assert len(swept_expired) == 0
    assert sum(1 for entry in dirs if entry.exists()) == 3
