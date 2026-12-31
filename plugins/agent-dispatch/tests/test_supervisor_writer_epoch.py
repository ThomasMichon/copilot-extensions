"""Use the existing supervisor factory to exercise durable writer admission."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import cast

import pytest

from agent_dispatch.core_v2.runtime import create_supervisor_v2
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import KeyedBridgeClient
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused, advance_writer_epoch

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux queue writer epoch custody")


def _supervisor_store(database: Path, epoch: QueueWriterEpoch) -> TaskStoreV2:
    store, _ = create_supervisor_v2(
        db_path=database, supervisor_id="fixture", with_workspaces=False,
        bridge=cast(KeyedBridgeClient, object()), writer_epoch=epoch,
    )
    return store


def test_supervisor_store_preserves_work_and_refuses_a_stale_epoch(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    old = _supervisor_store(database, QueueWriterEpoch(database, 1))
    try:
        task = old.create_task(repo="example.invalid/fixture/queue", prompt="retained", now=100).task
        claimed = old.claim_next("fixture/worker", now=101)
        assert claimed is not None and claimed.id == task.id
        with old._lock:
            assert old.get_task(task.id) == claimed
            with pytest.raises(WriterEpochRefused, match="custody"):
                advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            old._conn.execute("SELECT id FROM tasks")

        advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(WriterEpochRefused, match="stale"):
            old.renew_lease(task.id, "fixture/worker", now=103)
        new = _supervisor_store(database, QueueWriterEpoch(database, 2))
        try:
            assert new.get_task(task.id) == claimed
            renewed = new.renew_lease(task.id, "fixture/worker", now=103)
            assert renewed.owner == claimed.owner and renewed.lease_until != claimed.lease_until
        finally:
            new.close()
    finally:
        old.close()


def test_supervisor_rejects_an_epoch_for_another_database(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    unrelated = tmp_path / "unexpected" / "other.db"
    with pytest.raises(WriterEpochRefused, match="does not match"):
        _supervisor_store(unrelated, QueueWriterEpoch(database, 1))
    assert not unrelated.parent.exists()
