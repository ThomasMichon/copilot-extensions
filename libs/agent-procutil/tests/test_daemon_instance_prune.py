"""Focused regression tests for bounded daemon-instance auto-pruning and log rotation."""

from __future__ import annotations

import os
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
