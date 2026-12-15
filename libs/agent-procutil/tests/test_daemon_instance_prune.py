"""Focused regression tests for bounded daemon-instance auto-pruning and log rotation."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

import pytest

from agent_procutil import _daemon_instance_store as store
from agent_procutil.daemon_instances import (
    DaemonInstanceReceipt,
    DaemonInstanceSpec,
    prune_finished_instances,
)


@pytest.fixture
def instance_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = store._root(tmp_path / "registry", create=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_INSTANCE", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", str(root))
    monkeypatch.setattr(store, "_ensure_monitor", lambda: None)
    monkeypatch.setattr(store, "_admitted", None)
    return root, runtime


def _seed_record(
    root: Path,
    runtime: Path,
    number: int,
    *,
    state: str = "finished",
    pid: str = "4321",
    birth: str = "fixture-birth",
    updated: float,
    lifecycle: Literal["resident", "finite-worker"] = "resident",
    protected: str = "0",
) -> DaemonInstanceReceipt:
    receipt = store.reserve(
        DaemonInstanceSpec(
            "svc", runtime, Path(__file__).resolve(), registry_root=root, lifecycle=lifecycle,
        )
    )
    target = DaemonInstanceReceipt(f"{number:032x}", root)
    with store._locked(receipt) as old_path:
        row = store._read(old_path)
        old_path.unlink()
    receipt.record_path.with_suffix(".lock").unlink(missing_ok=True)
    row.update(
        instance_id=target.instance_id,
        state=state,
        pid=pid,
        birth=birth,
        updated=str(updated),
        created=str(updated),
        protected=protected,
    )
    with store._locked(target) as path:
        store._write(path, row)
    os.utime(target.record_path, (updated, updated))
    return target


def test_prune_enforces_cap_and_ttl_while_preserving_live_and_protected(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)

    live_running = _seed_record(
        root, runtime, 1, state="running", pid="1001", birth="live-1", updated=now - 86400,
    )
    live_finished_still_alive = _seed_record(
        root, runtime, 2, state="finished", pid="1002", birth="live-2", updated=now - 86400,
    )
    protected_finished = _seed_record(
        root, runtime, 3, state="finished", pid="1003", birth="dead-3",
        updated=now - 86400, protected="1",
    )
    expired_finished = [
        _seed_record(root, runtime, 10 + i, state="finished", pid=str(2000 + i),
                     birth=f"dead-{i}", updated=now - 7200 + i)
        for i in range(3)
    ]
    recent_finished = [
        _seed_record(root, runtime, 20 + i, state="finished", pid=str(3000 + i),
                     birth=f"dead-recent-{i}", updated=now - 600 + i)
        for i in range(5)
    ]

    def probe(pid: int, _birth: str) -> str:
        return "matching" if pid in (1001, 1002) else "dead"

    monkeypatch.setattr(store, "identity_state", probe)

    result = prune_finished_instances(
        registry_root=root,
        max_retained_finished=2,
        finished_ttl_seconds=3600.0,
        orphan_lock_grace_seconds=300.0,
        batch_limit=64,
        max_seconds=5.0,
    )

    assert not result.contended
    assert result.settled == 6  # 3 expired + 3 excess recent (5 - 2 cap)
    assert live_running.record_path.exists()
    assert live_finished_still_alive.record_path.exists()
    assert protected_finished.record_path.exists()
    assert all(not r.record_path.exists() for r in expired_finished)
    assert [r.record_path.exists() for r in recent_finished] == [False, False, False, True, True]


def test_prune_skips_corrupt_and_noncanonical_records_without_aborting(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    corrupt_hex = root / f"{99:032x}.instance"
    corrupt_hex.write_bytes(b"\x00\x00corrupt-instance-payload")
    os.utime(corrupt_hex, (now - 9000, now - 9000))
    stray = root / "not-a-hex-id.instance"
    stray.write_text("stray", encoding="utf-8")
    valid_expired = _seed_record(root, runtime, 100, state="finished", updated=now - 7200)

    result = prune_finished_instances(
        registry_root=root,
        max_retained_finished=10,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=5.0,
    )

    assert result.corrupt_skipped == 2
    assert result.settled == 1
    assert not valid_expired.record_path.exists()
    assert corrupt_hex.exists()
    assert stray.exists()


def test_prune_removes_aged_orphan_locks_and_preserves_recent_or_active_locks(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "matching")

    live = _seed_record(root, runtime, 1, state="running", updated=now - 1000)
    os.utime(live.record_path.with_suffix(".lock"), (now - 1000, now - 1000))

    aged_orphan = root / f"{2:032x}.lock"
    aged_orphan.write_bytes(b"")
    os.utime(aged_orphan, (now - 1000, now - 1000))

    recent_orphan = root / f"{3:032x}.lock"
    recent_orphan.write_bytes(b"")
    os.utime(recent_orphan, (now - 10, now - 10))

    contended_orphan = root / f"{4:032x}.lock"
    contended_orphan.write_bytes(b"")
    os.utime(contended_orphan, (now - 1000, now - 1000))

    # Hold an active lock on contended_orphan to verify it is never unlinked.
    with store._file_lock(contended_orphan):
        result = prune_finished_instances(
            registry_root=root,
            orphan_lock_grace_seconds=300.0,
            batch_limit=64,
            max_seconds=5.0,
        )

    assert result.locks_removed == 1
    assert not aged_orphan.exists()
    assert recent_orphan.exists()
    assert contended_orphan.exists()
    assert live.record_path.with_suffix(".lock").exists()


def test_prune_respects_batch_limit_and_reports_hit_limit(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    records = [
        _seed_record(root, runtime, 10 + i, state="finished", updated=now - 7200 + i)
        for i in range(6)
    ]

    first = prune_finished_instances(
        registry_root=root, max_retained_finished=0, finished_ttl_seconds=0.0,
        batch_limit=2, max_seconds=5.0,
    )
    assert first.settled == 2
    assert first.hit_limit is True

    second = prune_finished_instances(
        registry_root=root, max_retained_finished=0, finished_ttl_seconds=0.0,
        batch_limit=10, max_seconds=5.0,
    )
    assert second.settled == 4
    assert second.hit_limit is False
    assert all(not r.record_path.exists() for r in records)


def test_newer_running_records_do_not_inflate_cap_eviction(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    recent_finished = _seed_record(root, runtime, 1, state="finished", updated=now - 60)
    running = [
        _seed_record(root, runtime, 10 + i, state="running", updated=now - 10 + i)
        for i in range(6)
    ]

    result = prune_finished_instances(
        registry_root=root,
        max_retained_finished=2,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=5.0,
    )

    assert result.settled == 0
    assert result.live_skipped == 6
    assert recent_finished.record_path.exists()
    assert all(r.record_path.exists() for r in running)


def test_cursor_advances_past_uncollectable_prefix_to_reach_later_expired(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    uncollectable = [
        _seed_record(root, runtime, i + 1, state="running", updated=now - 9000)
        for i in range(3)
    ]
    later_expired = [
        _seed_record(root, runtime, 10 + i, state="finished", updated=now - 9000)
        for i in range(2)
    ]

    first = prune_finished_instances(
        registry_root=root, max_retained_finished=0, finished_ttl_seconds=3600.0,
        batch_limit=3, max_seconds=5.0,
    )
    assert first.settled == 0
    assert first.live_skipped == 3
    assert first.hit_limit is True

    second = prune_finished_instances(
        registry_root=root, max_retained_finished=0, finished_ttl_seconds=3600.0,
        batch_limit=3, max_seconds=5.0,
    )
    assert second.settled == 2
    assert all(not r.record_path.exists() for r in later_expired)
    assert all(r.record_path.exists() for r in uncollectable)


def test_oversized_inventory_bounds_stat_and_read_work_to_batch_limit(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    for i in range(25):
        _seed_record(root, runtime, i + 1, state="finished", updated=now - 7200)

    reads: list[Path] = []
    original_read = store._read

    def counted_read(path: Path) -> dict[str, str]:
        reads.append(path)
        return original_read(path)

    monkeypatch.setattr(store, "_read", counted_read)

    result = prune_finished_instances(
        registry_root=root, max_retained_finished=0, finished_ttl_seconds=3600.0,
        batch_limit=5, max_seconds=5.0,
    )

    assert result.inspected == 5
    assert result.settled == 5
    assert result.hit_limit is True
    # Only the 5 selected batch records are read (5 classification + 5 cleanup).
    assert len({p.stem for p in reads}) == 5


def test_missing_runtime_root_with_scope_filter_is_skipped_as_corrupt(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    malformed = DaemonInstanceReceipt(f"{1:032x}", root)
    store._write(malformed.record_path, {
        "schema": "1", "instance_id": malformed.instance_id, "state": "finished",
    })
    valid_expired = _seed_record(root, runtime, 2, state="finished", updated=now - 7200)

    result = prune_finished_instances(
        registry_root=root,
        runtime_root=runtime,
        max_retained_finished=10,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=5.0,
    )

    assert result.corrupt_skipped == 1
    assert result.settled == 1
    assert malformed.record_path.exists()
    assert not valid_expired.record_path.exists()


def test_reconcile_cleans_aged_orphan_locks_in_orphan_only_registry(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)

    aged_orphan = root / f"{5:032x}.lock"
    aged_orphan.write_bytes(b"")
    os.utime(aged_orphan, (now - 1000, now - 1000))

    assert store.reconcile(root, 128, 5) == []
    assert not aged_orphan.exists()


def test_prune_dry_run_previews_records_locks_and_artifacts_without_mutation(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_identity as identity

    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")
    monkeypatch.setattr(identity, "identity_state", lambda *_a: "dead")

    expired = _seed_record(root, runtime, 1, state="finished", updated=now - 7200)
    artifact = runtime / "disposable.tmp"
    artifact.write_text("temp", encoding="utf-8")
    disposable = DaemonInstanceReceipt(f"{2:032x}", root)
    disposable_row = {
        "schema": "1",
        "instance_id": disposable.instance_id,
        "service": "svc",
        "purpose": "unattended-test",
        "lifecycle": "resident",
        "state": "running",
        "pid": "5432",
        "birth": "dead-test",
        "runtime_root": str(runtime),
        "deadline": "1",
        "hard_deadline": "2",
        "ttl": "1",
        "protected": "0",
        "artifact_count": "1",
        "artifact_0_path": str(artifact),
        "updated": str(now - 7200),
    }
    if sys.platform.startswith("linux"):
        from agent_procutil import _daemon_instance_clock as lease_clock

        disposable_row.update(lease_clock.fields(1, 2, 0))
    store._write(disposable.record_path, disposable_row)
    aged_orphan = root / f"{3:032x}.lock"
    aged_orphan.write_bytes(b"")
    os.utime(aged_orphan, (now - 1000, now - 1000))
    contended_orphan = root / f"{4:032x}.lock"
    contended_orphan.write_bytes(b"")
    os.utime(contended_orphan, (now - 1000, now - 1000))

    with store._file_lock(contended_orphan):
        preview = prune_finished_instances(
            registry_root=root,
            max_retained_finished=10,
            finished_ttl_seconds=3600.0,
            orphan_lock_grace_seconds=300.0,
            dry_run=True,
        )

    assert preview.dry_run is True
    assert preview.settled == 0
    assert preview.locks_removed == 0
    assert set(preview.would_settle) == {expired.instance_id, disposable.instance_id}
    assert preview.would_remove_locks == (aged_orphan.name,)
    assert contended_orphan.name not in preview.would_remove_locks
    assert preview.would_remove_artifacts == (str(artifact),)
    # Nothing was mutated or created during dry-run.
    assert expired.record_path.exists()
    assert disposable.record_path.exists()
    assert artifact.exists()
    assert aged_orphan.exists()
    assert not (root / ".prune.instances.cursor").exists()
    assert not (root / ".prune.locks.cursor").exists()


def test_cap_converges_across_multiple_small_batches_independently_of_ttl(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    records = [
        _seed_record(root, runtime, i + 1, state="finished", updated=now - 600 + i * 10)
        for i in range(6)
    ]

    for _ in range(4):
        prune_finished_instances(
            registry_root=root,
            max_retained_finished=2,
            finished_ttl_seconds=3600.0,
            batch_limit=2,
            max_seconds=5.0,
        )

    assert [r.record_path.exists() for r in records] == [False, False, False, False, True, True]


def test_scan_budget_exhaustion_still_processes_candidates_and_advances_cursor(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_prune as prune_mod

    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")
    monkeypatch.setattr(prune_mod, "_SCAN_DEADLINE_CHECK_STRIDE", 2)

    records = [
        _seed_record(root, runtime, i + 1, state="finished", updated=now - 7200)
        for i in range(6)
    ]

    mono = [100.0]
    scan_calls = [0]

    def advancing_clock() -> float:
        value = mono[0]
        scan_calls[0] += 1
        # Jump straight past the 35% scan budget (1.4s) on the 3rd clock check
        # while staying within the 70% classify budget (2.8s).
        mono[0] += 1.5 if scan_calls[0] == 3 else 0.02
        return value

    monkeypatch.setattr(store, "_monotonic_clock", advancing_clock)

    first = prune_finished_instances(
        registry_root=root,
        max_retained_finished=0,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=4.0,
    )
    assert first.hit_limit is True
    assert first.settled >= 1
    assert (root / ".prune.instances.cursor").exists()
    remaining = [r for r in records if r.record_path.exists()]
    assert len(remaining) < len(records)


def test_reconcile_lock_cursor_advances_past_preserved_prefix_to_remove_aged_orphans(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "matching")

    preserved = [
        _seed_record(root, runtime, i + 1, state="running", updated=now - 1000)
        for i in range(2)
    ]
    aged_orphan = root / f"{9:032x}.lock"
    aged_orphan.write_bytes(b"")
    os.utime(aged_orphan, (now - 1000, now - 1000))

    store.reconcile(root, 2, 5)
    assert aged_orphan.exists()
    store.reconcile(root, 2, 5)
    assert not aged_orphan.exists()
    assert all(r.record_path.with_suffix(".lock").exists() for r in preserved)


def test_live_finite_workers_do_not_evict_recent_finished_resident(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)

    finished_resident = _seed_record(
        root, runtime, 1, state="finished", pid="4001", birth="dead-res", updated=now - 120,
    )
    live_workers = [
        _seed_record(
            root, runtime, 10 + i, state="running", pid=str(5000 + i),
            birth=f"live-fw-{i}", updated=now - 10 + i, lifecycle="finite-worker",
        )
        for i in range(2)
    ]

    def probe(pid: int, _birth: str) -> str:
        return "matching" if pid >= 5000 else "dead"

    monkeypatch.setattr(store, "identity_state", probe)

    result = prune_finished_instances(
        registry_root=root,
        max_retained_finished=2,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=5.0,
    )

    assert result.settled == 0
    assert result.live_skipped == 2
    assert finished_resident.record_path.exists()
    assert all(w.record_path.exists() for w in live_workers)


def test_classification_budget_exhaustion_still_reclaims_queued_targets(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    records = [
        _seed_record(root, runtime, i + 1, state="finished", updated=now - 7200)
        for i in range(5)
    ]

    mono = [100.0]
    original_read = store._read
    read_count = [0]

    def slow_read(path: Path) -> dict[str, str]:
        read_count[0] += 1
        if read_count[0] == 2:
            # Exhaust the 70% classification budget after reading 2 records,
            # leaving the 30% cleanup reserve intact.
            mono[0] = 102.9
        return original_read(path)

    monkeypatch.setattr(store, "_monotonic_clock", lambda: mono[0])
    monkeypatch.setattr(store, "_read", slow_read)

    result = prune_finished_instances(
        registry_root=root,
        max_retained_finished=0,
        finished_ttl_seconds=3600.0,
        batch_limit=64,
        max_seconds=4.0,
    )

    assert result.hit_limit is True
    assert result.settled >= 2
    assert sum(1 for r in records if not r.record_path.exists()) >= 2


def test_cli_rejects_dry_run_for_reconcile(tmp_path: Path) -> None:
    import subprocess

    result = subprocess.run(
        [
            sys.executable, "-m", "agent_procutil.daemon_instances",
            "reconcile", "--terminate", "--dry-run", "--registry-root", str(tmp_path),
        ],
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 2
    assert "--dry-run" in result.stderr


def test_cap_eviction_rereads_respect_classify_deadline_and_preserve_deferred(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "dead")

    records = [
        _seed_record(root, runtime, i + 1, state="finished", updated=now - 600 + i * 10)
        for i in range(4)
    ]

    # Pass 1 populates .prune.retained with records[0], records[1] (within cap=2).
    first = prune_finished_instances(
        registry_root=root, max_retained_finished=2, finished_ttl_seconds=3600.0,
        batch_limit=2, max_seconds=5.0,
    )
    assert first.settled == 0

    # Pass 2 classifies records[2], records[3], then hits classify_deadline
    # right before rereading prior retained records[0], records[1].
    mono = [200.0]
    original_read = store._read
    reads = [0]

    def budget_exhausting_read(path: Path) -> dict[str, str]:
        reads[0] += 1
        data = original_read(path)
        if reads[0] == 2:
            mono[0] = 203.0  # past 70% classify_deadline (202.8)
        return data

    monkeypatch.setattr(store, "_monotonic_clock", lambda: mono[0])
    monkeypatch.setattr(store, "_read", budget_exhausting_read)

    second = prune_finished_instances(
        registry_root=root, max_retained_finished=2, finished_ttl_seconds=3600.0,
        batch_limit=2, max_seconds=4.0,
    )
    assert second.hit_limit is True
    assert reads[0] == 2  # No excess rereads past classify_deadline.

    # Pass 3 with normal clock settles the preserved deferred excess records.
    monkeypatch.setattr(store, "_read", original_read)
    monkeypatch.setattr(store, "_monotonic_clock", lambda: 300.0)
    third = prune_finished_instances(
        registry_root=root, max_retained_finished=2, finished_ttl_seconds=3600.0,
        batch_limit=2, max_seconds=5.0,
    )
    assert third.settled == 2
    assert [r.record_path.exists() for r in records] == [False, False, True, True]


def test_hit_limit_reports_true_when_wrap_around_combined_count_exceeds_batch(
    instance_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import _daemon_instance_prune as prune_mod

    root, runtime = instance_env
    now = 1_700_000_000.0
    monkeypatch.setattr(store, "_wall_clock", lambda: now)
    monkeypatch.setattr(store, "identity_state", lambda *_a: "matching")

    # 6 records with cursor at #3 => 3 after + 3 before = 6 > limit=4,
    # even though neither heap (3 <= 4) overflows individually.
    for i in range(6):
        _seed_record(root, runtime, i + 1, state="running", updated=now - 100)
    prune_mod._write_prune_cursor(store, root, "instances", f"{3:032x}")

    result = prune_finished_instances(
        registry_root=root, max_retained_finished=10, finished_ttl_seconds=3600.0,
        batch_limit=4, max_seconds=5.0,
    )
    assert result.inspected == 4
    assert result.hit_limit is True
