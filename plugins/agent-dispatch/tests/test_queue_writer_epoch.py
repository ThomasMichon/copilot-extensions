"""Use real isolated SQLite mutations at the receiver's TaskQueue boundary."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from agent_dispatch import assignment_admission, identity, queue_writer_epoch, server, telemetry, tracking
from agent_dispatch import queue as queue_module
from agent_dispatch.config import Config
from agent_dispatch.core_v2.admission import has_retained_v2_work
from agent_dispatch.core_v2.lane_runner import run_local_headless_lane_v2
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.coordinator_loops import _reap_orphans
from agent_dispatch.epoch_task_queue import EpochTaskQueue
from agent_dispatch.pool_fit_snapshot import read_pool_fit
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_records import Status
from agent_dispatch.standing_linked_wake import _event_transaction
from agent_dispatch.queue_writer_epoch import (
    QueueWriterEpoch, QueueWriterLease, WriterEpochRefused, advance_writer_epoch, hold_queue_replacement,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux queue writer epoch custody")


def test_coordinator_embedding_fences_its_queue_and_retains_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    relationship_writer = object()
    monkeypatch.setattr(assignment_admission, "configured_writer", lambda *_: relationship_writer)
    checked: list[bool] = []
    monkeypatch.setattr(server, "require_worker_admission", lambda: checked.append(True))
    monkeypatch.setattr(telemetry, "load_sink_from_config", lambda: True)
    cfg = Config(db_path=str(database), relationship_admission="fixture:writer", relationship_authority="local")
    old = server.build_app(cfg, writer_epoch=QueueWriterEpoch(database, 1)).state.queue
    try:
        old.require_worker_admission()
        assert checked == [True]
        assert old._relationship_writer is relationship_writer
        assert old._relationship_authority == "local"
        task = old.create("retained", repo="example.invalid/fixture/queue", exclusive_key="fixture-exclusive")
        assert isinstance(task, Task)
        reservation, acquired = old.reserve_spawn(task.id)
        assert acquired
        old.record_spawn_worktree(
            reservation.key, "fixture-created", ownership="created",
            creating_host="fixture-host", driver="agent-dispatch",
        )
        releasing = old.request_spawn_release(reservation.key, detail="unsettled fixture")
        assert releasing.state == "releasing" and not releasing.exclusive_released
        advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(WriterEpochRefused, match="stale"):
            old.create("stale writer", repo="example.invalid/fixture/queue")
        new = server.build_app(cfg, writer_epoch=QueueWriterEpoch(database, 2)).state.queue
        try:
            assert new.get(task.id) == task
            assert new.get_reservation(reservation.key) == releasing
            assert new.create("successor writer", repo="example.invalid/fixture/queue") is not None
        finally:
            new.close()
    finally:
        old.close()


def test_coordinator_refuses_an_epoch_for_another_database(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    unrelated = tmp_path / "unexpected" / "other.db"
    with pytest.raises(WriterEpochRefused, match="does not match"):
        server.build_app(Config(db_path=str(unrelated)), writer_epoch=QueueWriterEpoch(database, 1))
    assert not unrelated.parent.exists()


@pytest.mark.parametrize("markers", ["initialized", "lock-only", "state-only"])
def test_legacy_startup_cannot_open_an_enrolled_queue(tmp_path: Path, markers: str) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    if markers == "initialized":
        advance_writer_epoch(database, previous=None, successor=1)
    else:
        suffix = ".writer-epoch.lock" if markers == "lock-only" else ".writer-epoch"
        database.with_name(f"{database.name}{suffix}").touch(mode=0o600)
    database.chmod(0o644)
    before = database.stat()
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
        server.build_app(Config(db_path=str(database)))
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
        TaskStoreV2(database)
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
        TaskQueue(database)
    after = database.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_mode) == (before.st_ino, before.st_mtime_ns, before.st_mode)


def test_retained_work_probe_cannot_migrate_an_enrolled_legacy_schema(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, lease_until REAL)")
        advance_writer_epoch(database, previous=None, successor=1)
        with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
            has_retained_v2_work(database)
        assert [row[1] for row in connection.execute("PRAGMA table_info(tasks)")] == ["id", "lease_until"]
    finally:
        connection.close()


@pytest.mark.parametrize("initialized", [False, True])
def test_headless_lane_refuses_epoch_enrollment_before_initializing_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initialized: bool,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    if initialized:
        advance_writer_epoch(database, previous=None, successor=1)
    else:
        database.with_name(f"{database.name}.writer-epoch.lock").touch(mode=0o600)
    snapshot = database.read_bytes()

    def unexpected_queue(*_args: object, **_kwargs: object) -> None:
        pytest.fail("guarded lane must refuse before constructing TaskQueue")

    monkeypatch.setattr(queue_module, "TaskQueue", unexpected_queue)
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
        run_local_headless_lane_v2(
            Namespace(), repo="example.invalid/fixture/queue", emit=lambda _: 0,
            db_path=database, override_file=tmp_path / "overrides.json", machine="fixture",
        )
    assert database.read_bytes() == snapshot


@pytest.mark.parametrize("operation", ["cached-handle", "heartbeat", "background-reap"])
def test_stale_receiver_cannot_mutate_and_successor_preserves_worker_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    old = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)
    try:
        worker, session = "fixture/worker", "fixture-session"
        task = old.create("held", repo="example.invalid/fixture/queue", exclusive_key="fixture-exclusive", now=100)
        orphan = old.create(
            "orphan", repo="example.invalid/fixture/queue", status=Status.PROPOSED,
            target_machine="fixture", target_worktree="gone",
            source="context-handoff", now=100,
        )
        assert isinstance(task, Task) and isinstance(orphan, Task)
        reservation, acquired = old.reserve_spawn(task.id, now=101)
        assert acquired
        old.record_spawn(reservation.key, session_handle=session)
        assert old.claim_one(worker, task_id=task.id, now=102) is not None
        held = old.start(task.id, worker, owner_session_id=session, now=103)
        before = old.get_reservation(reservation.key)
        assert before is not None
        with old._connect() as cached:
            cached.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (held.updated_at, held.id))
        advance_writer_epoch(database, previous=1, successor=2)

        if operation == "cached-handle":
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                cached.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (999, held.id))
        elif operation == "heartbeat":
            with pytest.raises(WriterEpochRefused, match="stale"):
                old.heartbeat(held.id, worker, now=500, expected_owner_session_id=session,
                              expected_generation=held.generation)
        else:
            monkeypatch.setattr(identity, "resolve_machine", lambda: "fixture")
            monkeypatch.setattr(tracking, "live_worktrees", lambda: {"still-live"})
            with pytest.raises(WriterEpochRefused, match="stale"):
                _reap_orphans(old, grace=0)

        successor = EpochTaskQueue(QueueWriterEpoch(database, 2))
        try:
            assert successor.get(held.id) == held
            assert successor.get(orphan.id) == orphan
            renewed = successor.heartbeat(
                held.id, worker, now=200, expected_owner_session_id=session, expected_generation=held.generation,
            )
            assert renewed.owner == worker and renewed.owner_session_id == session
            assert renewed.generation == held.generation and renewed.lease_expires_at != held.lease_expires_at
            assert successor.get_reservation(reservation.key) == before
        finally:
            successor.close()
    finally:
        old.close()


@pytest.mark.parametrize("pooled", [False, True])
def test_epoch_cannot_advance_with_a_checked_out_connection(tmp_path: Path, pooled: bool) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    queue = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=pooled)
    try:
        with queue._connect() as outer:
            inner = queue._connect()
            assert inner is not outer
            try:
                with pytest.raises(WriterEpochRefused, match="custody"):
                    advance_writer_epoch(database, previous=1, successor=2)
            finally:
                inner.close()
            with pytest.raises(WriterEpochRefused, match="custody"):
                advance_writer_epoch(database, previous=1, successor=2)
        advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(WriterEpochRefused, match="stale"):
            queue._connect()
    finally:
        queue.close()


def test_epoch_cannot_authorize_a_replacement_database(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    queue = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)
    try:
        with queue._connect() as pooled:
            pooled.execute("SELECT COUNT(*) FROM tasks").fetchone()
            with pytest.raises(WriterEpochRefused, match="custody"):
                with hold_queue_replacement(database, expected_epoch=1):
                    pytest.fail("replacement admitted during a queue operation")
        with pytest.raises(WriterEpochRefused, match="custody"):
            with hold_queue_replacement(database, expected_epoch=1):
                pytest.fail("replacement admitted while a real idle WAL handle survived")
        queue.close()
        with hold_queue_replacement(database, expected_epoch=1):
            replacement = tmp_path / "replacement.db"
            TaskQueue(replacement).close()
            database.rename(tmp_path / "prior.db")
            replacement.rename(database)
    finally:
        queue.close()
    with pytest.raises(WriterEpochRefused, match="stale"):
        EpochTaskQueue(QueueWriterEpoch(database, 1))
    with pytest.raises(WriterEpochRefused, match="changed"):
        advance_writer_epoch(database, previous=1, successor=2)


def test_fresh_checkout_cannot_open_replacement_after_epoch_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    acquire = QueueWriterEpoch.acquire

    def replace_after_admission(epoch: QueueWriterEpoch) -> QueueWriterLease:
        lease = acquire(epoch)
        database.rename(tmp_path / "original.db")
        with sqlite3.connect(database) as replacement:
            replacement.execute("CREATE TABLE unrelated (marker INTEGER)")
        return lease

    monkeypatch.setattr(QueueWriterEpoch, "acquire", replace_after_admission)
    with pytest.raises(WriterEpochRefused, match="database changed"):
        EpochTaskQueue(QueueWriterEpoch(database, 1))
    with sqlite3.connect(database) as replacement:
        assert replacement.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert [row[0] for row in replacement.execute("SELECT name FROM sqlite_master")] == ["unrelated"]


@pytest.mark.parametrize("release", ["context", "close"])
def test_unconsumed_returning_cannot_write_after_pooled_checkout_release(
    tmp_path: Path, release: str,
) -> None:
    database = tmp_path / "tasks.db"
    seed = TaskQueue(database)
    seed.create("first", repo="example.invalid/fixture/queue", now=100)
    seed.create("second", repo="example.invalid/fixture/queue", now=100)
    seed.close()
    advance_writer_epoch(database, previous=None, successor=1)
    queue = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)
    try:
        if release == "context":
            with queue._connect() as conn:
                cursor = conn.execute("UPDATE tasks SET updated_at=200 RETURNING updated_at")
                assert cursor.fetchone()[0] == 200 and not conn.in_transaction
        else:
            conn = queue._connect()
            cursor = conn.cursor()
            cursor.execute("UPDATE tasks SET updated_at=200 RETURNING updated_at")
            assert cursor.fetchone()[0] == 200 and not conn.in_transaction
            conn.close()
        advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(sqlite3.ProgrammingError, match="closed cursor"):
            cursor.fetchall()
        successor = EpochTaskQueue(QueueWriterEpoch(database, 2))
        try:
            with successor._connect() as conn:
                assert [row[0] for row in conn.execute("SELECT updated_at FROM tasks")] == [200, 200]
        finally:
            successor.close()
    finally:
        queue.close()


def test_unkeyed_create_holds_epoch_through_postcommit_spill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    queue = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)
    try:
        queue.blob_threshold = 8
        spill = queue._spill_committed_payload
        blocked: list[bool] = []

        def interleaved_spill(task_id: str, content: str) -> None:
            try:
                advance_writer_epoch(database, previous=1, successor=2)
            except WriterEpochRefused:
                blocked.append(True)
            spill(task_id, content)

        monkeypatch.setattr(queue, "_spill_committed_payload", interleaved_spill)
        task = queue.create("unkeyed", repo="example.invalid/fixture/queue", payload_inline="fixture payload")
        assert isinstance(task, Task)
        assert blocked == [True] and task.payload_ref and queue.read_payload(task) == "fixture payload"
        advance_writer_epoch(database, previous=1, successor=2)
        successor = EpochTaskQueue(QueueWriterEpoch(database, 2))
        try:
            assert successor.get(task.id) == task
        finally:
            successor.close()
    finally:
        queue.close()


def test_initialization_retries_an_interrupted_uncommitted_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    with monkeypatch.context() as interrupted:
        def fail_publish(*_args: object) -> None:
            raise OSError("fixture stopped after lock creation")

        interrupted.setattr(queue_writer_epoch, "_publish", fail_publish)
        with pytest.raises(WriterEpochRefused, match="publication"):
            advance_writer_epoch(database, previous=None, successor=1)
    lock = queue_writer_epoch._lock_file(database)
    first_inode = lock.stat().st_ino
    with pytest.raises(WriterEpochRefused):
        EpochTaskQueue(QueueWriterEpoch(database, 1))
    advance_writer_epoch(database, previous=None, successor=1)
    assert lock.stat().st_ino == first_inode
    verified = EpochTaskQueue(QueueWriterEpoch(database, 1))
    verified.close()
    lock.with_suffix("").unlink()
    with pytest.raises(WriterEpochRefused, match="initialization"):
        advance_writer_epoch(database, previous=None, successor=1)


def test_visible_epoch_does_not_authorize_checkout_when_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    sync = os.fsync

    def fail_marker_sync(fd: int) -> None:
        if sys.platform == "linux" and stat.S_ISREG(os.fstat(fd).st_mode) and os.pread(fd, 2, 0) == b"A":
            raise OSError("fixture stopped after marker write")
        sync(fd)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "fsync", fail_marker_sync)
        with pytest.raises(WriterEpochRefused, match="publication"):
            advance_writer_epoch(database, previous=None, successor=1)
        assert queue_writer_epoch._lock_file(database).read_bytes() == b"A"
        with pytest.raises(WriterEpochRefused, match="unavailable"):
            EpochTaskQueue(QueueWriterEpoch(database, 1))
    admitted = EpochTaskQueue(QueueWriterEpoch(database, 1))
    admitted.close()


def test_epoch_checkout_durability_work_stays_constant_with_pool_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "tasks.db"
    ordinary = TaskQueue(tmp_path / "ordinary.db", reuse_connections=True)
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    guarded = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)
    sync = os.fsync
    work: list[bool] = []

    def observe_sync(fd: int) -> None:
        work.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        sync(fd)

    monkeypatch.setattr(os, "fsync", observe_sync)
    try:
        with ordinary._connect() as conn:
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        assert work == []
        with guarded._connect() as first:
            first.execute("SELECT COUNT(*) FROM tasks").fetchone()
        with guarded._connect() as second:
            assert second is first
            second.execute("SELECT COUNT(*) FROM tasks").fetchone()
        assert work == [False, True, False, True]
    finally:
        ordinary.close()
        guarded.close()


def test_direct_pool_read_and_background_transaction_use_the_epoch(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    seed = TaskQueue(database)
    repo = "example.invalid/fixture/queue"
    task = seed.create("held", repo=repo, now=100)
    assert isinstance(task, Task)
    seed.close()
    advance_writer_epoch(database, previous=None, successor=1)
    old = EpochTaskQueue(QueueWriterEpoch(database, 1))
    try:
        assert read_pool_fit(old, task.id, repo) is not None
        with _event_transaction(old) as conn:
            conn.execute("UPDATE tasks SET updated_at=200 WHERE id=?", (task.id,))
        assert (after := old.get(task.id)) is not None and after.updated_at == 200
        advance_writer_epoch(database, previous=1, successor=2)
        with pytest.raises(WriterEpochRefused, match="stale"):
            read_pool_fit(old, task.id, repo)
        with pytest.raises(WriterEpochRefused, match="stale"):
            with _event_transaction(old):
                pytest.fail("stale direct connection reached the mutation")
    finally:
        old.close()


def test_identity_handle_close_preserves_other_sqlite_process_locks(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    epoch = QueueWriterEpoch(database, 1)
    queue = EpochTaskQueue(epoch, reuse_connections=True)
    try:
        with queue._connect() as conn:
            conn.execute("BEGIN")
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
            epoch.acquire().close()
            result = subprocess.run(
                [sys.executable, "-c", """
import errno, fcntl, os, sys
with open(sys.argv[1], 'rb+') as database:
    try:
        fcntl.lockf(database, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0x40000002, os.SEEK_SET)
    except OSError as exc:
        assert exc.errno in (errno.EACCES, errno.EAGAIN), exc
        print('locked')
    else:
        print('unlocked')
""", str(database)], capture_output=True, text=True, timeout=5, check=True,
            )
            assert result.stdout == "locked\n"
    finally:
        queue.close()


def test_unqualified_cursor_factory_cannot_strand_writer_custody(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    queue = EpochTaskQueue(QueueWriterEpoch(database, 1), reuse_connections=True)

    class FailingCursor(sqlite3.Cursor):
        def close(self) -> None:
            raise RuntimeError("unqualified receiver cleanup")

    try:
        with queue._connect() as conn:
            with pytest.raises(WriterEpochRefused, match="native SQLite cursors"):
                conn.cursor(FailingCursor)
            assert conn.cursor(sqlite3.Cursor).execute("SELECT 1").fetchone()[0] == 1
        advance_writer_epoch(database, previous=1, successor=2)
        successor = EpochTaskQueue(QueueWriterEpoch(database, 2))
        successor.close()
    finally:
        queue.close()
