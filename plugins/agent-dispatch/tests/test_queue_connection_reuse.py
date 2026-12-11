"""Regression tests for TaskQueue thread-local connection reuse and pool history bounds."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from agent_dispatch import queue_pool_catalog as pool_catalog
from agent_dispatch.pool_instances import PoolInstanceDefinition
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar import Filters


def _pool(name: str = "worker-a") -> PoolInstanceDefinition:
    return PoolInstanceDefinition(
        name, "host-a", "linux", 0, 2,
        Filters(permit={"role": frozenset({"worker"})}, reject={}),
    )


def test_pooled_connections_reuse_per_thread_isolate_nesting_and_release_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "tasks.db"
    q = TaskQueue(db, reuse_connections=True)
    try:
        orig_connect = sqlite3.connect
        connect_calls = 0

        def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal connect_calls
            connect_calls += 1
            return cast(sqlite3.Connection, orig_connect(*args, **kwargs))

        monkeypatch.setattr(sqlite3, "connect", counting_connect)

        # First call opens one pooled connection; subsequent calls reuse it.
        q.pool_catalog_snapshot()
        q.pool_catalog_snapshot()
        q.list_registrations()
        assert connect_calls == 1

        # Nested _connect() on the same thread gets a separate closing handle without colliding.
        with q._connect() as outer:
            with q._connect() as inner:
                assert inner is not outer
                assert inner.execute("SELECT 1").fetchone()[0] == 1
        assert connect_calls == 2

        # Idle pooled connection does not hold a WAL read mark and allows TRUNCATE checkpoint.
        with orig_connect(str(db), isolation_level=None) as checker:
            busy, _log, _ckpt = checker.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert busy == 0

        # sqlite3.Error evicts the broken pooled connection; the next call opens a fresh one.
        with pytest.raises(sqlite3.OperationalError):
            with q._connect() as conn:
                conn.execute("SELECT * FROM nonexistent_table_xyz")
        q.pool_catalog_snapshot()
        assert connect_calls == 3

        # Worker-thread pooled connections close cleanly when q.close() runs on the main thread.
        worker_done = threading.Event()

        def worker() -> None:
            q.pool_catalog_snapshot()
            worker_done.set()

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5)
        assert worker_done.is_set()
        assert len(q._pooled_conns) == 2
    finally:
        q.close()

    assert len(q._pooled_conns) == 0
    # After close(), late callers fall back cleanly to a one-shot closing connection.
    assert q.pool_catalog_snapshot().revision >= 0


def test_pool_publication_history_skips_identical_renewals_and_bounds_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pool_catalog, "POOL_PUBLICATION_HISTORY_RETENTION", 4)
    q = TaskQueue(tmp_path / "tasks.db")
    scope = q.begin_pool_publication(
        "host-a", "linux", "pub-1", expected_generation=0, now=100.0,
    )

    # First publish inserts history row #1.
    scope = q.publish_pool_catalog_scope(
        "host-a", "linux", "pub-1", generation=scope.generation, expected_revision=scope.revision,
        registration_revision=0, input_revision="in-1",
        definitions=(_pool("w0"),), now=101.0,
    )
    # 5 identical TTL-only renewals advance scope revision/TTL without appending duplicate history.
    for i in range(5):
        scope = q.publish_pool_catalog_scope(
            "host-a", "linux", "pub-1", generation=scope.generation, expected_revision=scope.revision,
            registration_revision=0, input_revision="in-1",
            definitions=(_pool("w0"),), now=105.0 + i * 5.0,
        )
    assert scope.revision == 6
    with q._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pool_publication_history").fetchone()[0] == 1

    # 6 distinct semantic changes prune older rows down to retention limit (4).
    for i in range(1, 7):
        scope = q.publish_pool_catalog_scope(
            "host-a", "linux", "pub-1", generation=scope.generation, expected_revision=scope.revision,
            registration_revision=0, input_revision=f"in-{i + 1}",
            definitions=(_pool(f"w{i}"),), now=200.0 + i,
        )
    with q._connect() as conn:
        rows = conn.execute(
            "SELECT revision FROM pool_publication_history ORDER BY revision"
        ).fetchall()
    assert len(rows) == 4
    assert [r[0] for r in rows] == [scope.revision - 3, scope.revision - 2, scope.revision - 1, scope.revision]
