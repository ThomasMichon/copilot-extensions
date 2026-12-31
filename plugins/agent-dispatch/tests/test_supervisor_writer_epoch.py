"""Use the existing supervisor factory to exercise durable writer admission."""

from __future__ import annotations

import argparse
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from agent_dispatch.core_v2 import lane_runner
from agent_dispatch.core_v2.admission import has_retained_legacy_work
from agent_dispatch.core_v2.runtime import create_supervisor_v2
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import CycleReport, KeyedBridgeClient, SupervisorV2
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import (
    QueueWriterEpoch, WriterEpochRefused, advance_writer_epoch, hold_queue_replacement,
)
from agent_dispatch.supervise_registration_cli import register_supervise_commands
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore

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


def test_epoch_supervisor_initialization_preserves_owner_only_store_files(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    files = [database, Path(f"{database}-wal"), Path(f"{database}-shm")]
    for path in files:
        path.touch()
        path.chmod(0o644)
    advance_writer_epoch(database, previous=None, successor=1)
    store = _supervisor_store(database, QueueWriterEpoch(database, 1))
    try:
        store.create_task(repo="example.invalid/fixture/queue", prompt="fixture")
        for path in files:
            if path.exists():
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        store.close()


def test_failed_supervisor_factory_releases_its_namespace_hold(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    with pytest.raises(ValueError, match="max_concurrent"):
        create_supervisor_v2(
            db_path=database, supervisor_id="fixture", with_workspaces=False,
            bridge=cast(KeyedBridgeClient, object()), writer_epoch=QueueWriterEpoch(database, 1),
            max_concurrent=0,
        )
    with hold_queue_replacement(database, expected_epoch=1):
        assert database.is_file()


def _lane_args(*arguments: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true")
    register_supervise_commands(parser.add_subparsers(), handler=lambda _: 0)
    return parser.parse_args(["--local", "supervise", "--all-repos", "--once", *arguments])


def _seed_lane_stores(tmp_path: Path) -> tuple[Path, Path, Path]:
    queue, steering, relay = (tmp_path / name for name in (
        "tasks.db", "worktree-steers.sqlite3", "worktree-status-relay.sqlite3",
    ))
    TaskQueue(queue).close()
    WorktreeSteerStore(steering).post_worktree_steer(
        "fixture-worktree", repo="example.invalid/fixture/queue", machine="fixture", card={"title": "retained"},
    )
    WorktreeStatusRelayStore(relay).put(
        "example.invalid/fixture/queue", "fixture-worktree", {"status": "retained"},
        fetched_at=1, poll_interval_seconds=10,
    )
    return queue, steering, relay


def test_packaged_lane_holds_selected_writer_custody_across_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_CORE_V2", raising=False)
    paths = _seed_lane_stores(tmp_path)
    with closing(TaskStoreV2(paths[0])) as store:
        task = store.create_task(repo="example.invalid/fixture/queue", prompt="retained", now=100).task
    for path in paths:
        advance_writer_epoch(path, previous=None, successor=1)
    args = _lane_args("--writer-epoch", "1")
    assert lane_runner.can_run_local_headless_lane_v2(args, environ={}, db_path=paths[0])

    def observe_cycle(_supervisor: SupervisorV2) -> CycleReport:
        for path in paths:
            with pytest.raises(WriterEpochRefused, match="custody"):
                advance_writer_epoch(path, previous=1, successor=2)
        return CycleReport(paused=True)

    def embedded_factory(**kwargs: Any) -> tuple[TaskStoreV2, SupervisorV2]:
        return create_supervisor_v2(**kwargs, with_workspaces=False, bridge=cast(KeyedBridgeClient, object()))

    monkeypatch.setattr(lane_runner, "create_supervisor_v2", embedded_factory)
    monkeypatch.setattr(SupervisorV2, "run_cycle", observe_cycle)
    reports: list[Any] = []

    def emit(report: object) -> int:
        reports.append(report)
        return 0

    assert lane_runner.run_local_headless_lane_v2(
        args, repo=None, emit=emit, db_path=paths[0],
        machine="fixture", override_file=tmp_path / "overrides.json",
    ) == 0
    assert reports[0]["paused"] is True
    for path in paths:
        advance_writer_epoch(path, previous=1, successor=2)
    with closing(_supervisor_store(paths[0], QueueWriterEpoch(paths[0], 2))) as store:
        assert store.get_task(task.id) == task


@pytest.mark.parametrize("qualifier", ["stale", "partial", "scope", "retained-legacy"])
def test_packaged_lane_refuses_unqualified_writer_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualifier: str,
) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_CORE_V2", raising=False)
    paths = _seed_lane_stores(tmp_path)
    if qualifier == "retained-legacy":
        with closing(TaskQueue(paths[0])) as queue:
            task = queue.create("legacy", repo="example.invalid/fixture/queue")
            assert isinstance(task, Task)
            queue.claim_one("fixture/worker", task_id=task.id)
    for path in paths[:2] if qualifier == "partial" else paths:
        advance_writer_epoch(path, previous=None, successor=1)
    args = _lane_args("--writer-epoch", "2" if qualifier == "stale" else "1")
    if qualifier == "scope":
        args.local = False
        args.shared = True
    monkeypatch.setattr(
        lane_runner, "create_supervisor_v2", lambda **_: pytest.fail("unqualified lane opened its store"),
    )
    with pytest.raises(WriterEpochRefused, match={
        "stale": "stale",
        "partial": "custody",
        "scope": "local headless",
        "retained-legacy": "retained legacy work",
    }[qualifier]):
        lane_runner.run_local_headless_lane_v2(
            args, repo=None, emit=lambda _: pytest.fail("unqualified lane ran"), db_path=paths[0],
            machine="fixture", override_file=tmp_path / "overrides.json",
        )


def test_selected_epoch_migrates_pre_marker_v2_ownership_before_classification(tmp_path: Path) -> None:
    database, *sides = _seed_lane_stores(tmp_path)
    repo = "example.invalid/fixture/queue"
    with closing(TaskQueue(database)) as queue:
        v2 = queue.create("older V2", repo=repo, labels=["v2"])
        legacy = queue.create("legacy", repo=repo, labels=["legacy"])
        assert isinstance(v2, Task) and isinstance(legacy, Task)
        with queue._connect() as conn:
            conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL")
            conn.execute("ALTER TABLE tasks ADD COLUMN execution_key TEXT")
            conn.execute("ALTER TABLE task_attachments ADD COLUMN bridge_session_id TEXT")
            conn.execute(
                "UPDATE tasks SET status='started', owner='fixture-v2', execution_key='exec', lease_until=999 "
                "WHERE id=?",
                (v2.id,),
            )
            conn.execute(
                "INSERT INTO task_attachments (task_id, session_id, bridge_session_id, attached_at) "
                "VALUES (?, 'session-v2', 'session-v2', 12.0)",
                (v2.id,),
            )
            conn.execute("UPDATE tasks SET status='started', owner='fixture-legacy' WHERE id=?", (legacy.id,))
    for path in (database, *sides):
        advance_writer_epoch(path, previous=None, successor=1)
    epoch = QueueWriterEpoch(database, 1)
    assert not has_retained_legacy_work(database, repo=repo, labels=["v2"], writer_epoch=epoch)
    assert has_retained_legacy_work(database, repo=repo, labels=["legacy"], writer_epoch=epoch)
    with closing(_supervisor_store(database, epoch)) as store:
        task = store.get_task(v2.id)
        assert task is not None and task.owner == "fixture-v2" and task.lease_until == 999
        assert [attachment.bridge_session_id for attachment in store.list_active_attachments(repo=repo)] == ["session-v2"]
