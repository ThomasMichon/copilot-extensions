"""First writer enrollment against retained SQLite state and native peer custody."""

from __future__ import annotations

import gc
import multiprocessing
import os
import socket
import sqlite3
import subprocess
import sys
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import cast

import pytest
from zdd import routing
from zdd.cutover_lock import CutoverLock
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation
from zdd.native_passive import Preparation, SelectedService
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixChannel, UnixListener, connect

from agent_dispatch import native_serving_launch, queue_writer_epoch
from agent_dispatch.config import Config
from agent_dispatch.coordinator_writer_stores import CoordinatorWriterStores
from agent_dispatch.core_v2.admission import has_configured_pool_cohort
from agent_dispatch.core_v2.runtime import create_supervisor_v2
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import KeyedBridgeClient
from agent_dispatch.legacy_writer_admission import FirstEnrollmentAdmission
from agent_dispatch.legacy_sqlite_connection import open_legacy_connection
from agent_dispatch.native_coordinator_transfer import NativeCoordinatorWriterTransfer
from agent_dispatch.native_passive_start import NATIVE_SERVE_STAGE
from agent_dispatch.native_serving_launch import NativeFirstWriterEnrollment, NativeServingLaunch
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import (
    QueueWriterEpoch, WriterEpochRefused, WriterEpochTransferUnconfirmed, advance_writer_epoch, enroll_writer_epochs,
)
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore
from agent_dispatch.writer_cohort_enrollment import (
    ClosedWriterCohort, CohortWriterFence, request_cohort_fence, serve_cohort_fence,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native writer cohort")

_ATTEMPT = "fixture-enrollment"
_REPO = "example.invalid/fixture/queue"


def _peer(pid: int) -> PeerIdentity:
    birth = process_start_time(pid)
    assert birth is not None
    return PeerIdentity(pid, birth, str(linux_uid()))


def _prepare(root: Path) -> CoordinatorWriterStores:
    database = root / "tasks.db"
    TaskQueue(database).close()
    WorktreeSteerStore(root / "worktree-steers.sqlite3").post_worktree_steer(
        "fixture-worktree", repo=_REPO, machine="fixture-machine", card={"title": "retained"},
    )
    WorktreeStatusRelayStore(root / "worktree-status-relay.sqlite3").put(
        _REPO, "fixture-worktree", {"status": "retained"}, fetched_at=1, poll_interval_seconds=10,
    )
    return CoordinatorWriterStores(QueueWriterEpoch(database, 1))


def _store(epoch: QueueWriterEpoch, admission: FirstEnrollmentAdmission) -> TaskStoreV2:
    return create_supervisor_v2(
        db_path=epoch.database, supervisor_id="fixture", with_workspaces=False,
        bridge=cast(KeyedBridgeClient, object()), first_enrollment=admission,
    )[0]


def _child_writer(root: Path, address: Path, owner: PeerIdentity, task_id: str) -> None:
    epoch = QueueWriterEpoch(root / "tasks.db", 1)
    admission = FirstEnrollmentAdmission()
    with closing(_store(epoch, admission)) as store:
        deadline = Deadline(8)
        with closing(connect(address, owner, deadline)) as channel:
            serve_cohort_fence(
                channel, owner=owner, root=root, attempt=_ATTEMPT,
                identities=CoordinatorWriterStores(epoch).identities(), admission=admission,
                close_owned_handles=store.close_for_first_enrollment, deadline=deadline,
            )
            with pytest.raises(WriterEpochRefused, match="closed"):
                store.get_task(task_id)
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                store._conn.execute("SELECT id FROM tasks")
            assert read_frame(channel, deadline) == {"resume": _ATTEMPT}
            store.adopt_first_writer_epoch(_ATTEMPT, epoch)
            renewed = store.renew_lease(task_id, "fixture/worker", now=103)
            write_frame(channel, {"id": renewed.id, "owner": renewed.owner}, deadline)
            assert read_frame(channel, deadline) == {"verified": True}


@pytest.mark.parametrize("stage_sync_failed", [False, True])
def test_native_owner_enrolls_and_stages_without_replacing_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage_sync_failed: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("ipc").mkdir(mode=0o700)
    address = Path("ipc/c")
    owner = _peer(os.getpid())
    writers = _prepare(tmp_path)
    identities = writers.identities()
    admission = FirstEnrollmentAdmission()
    with subprocess.Popen([sys.executable, "-B", "-c", "input()"], stdin=subprocess.PIPE, text=True) as standby:
        prepared_peer = _peer(standby.pid)
        standby.communicate("\n", timeout=3)
        assert standby.returncode == 0
    with closing(_store(writers.queue, admission)) as store, closing(UnixListener(address)) as listener:
        task = store.create_task(repo=_REPO, prompt="retained", now=100).task
        claimed = store.claim_next("fixture/worker", now=101)
        assert claimed is not None and claimed.id == task.id
        with pytest.raises(WriterEpochRefused, match="draining owner"):
            store.close_for_first_enrollment()

        child = multiprocessing.get_context("spawn").Process(
            target=_child_writer, args=(tmp_path, address, owner, task.id),
        )
        child.start()
        try:
            assert child.pid is not None
            participant = _peer(child.pid)
            expected = frozenset((owner, participant))
            route = routing.publish_active(
                tmp_path, bind="127.0.0.1", port=9100, pid=owner.pid, version="fixture",
                process_start_time=owner.start_time,
            )
            assert route.generation == writers.queue.generation
            selected = SelectedService(tmp_path, tmp_path, "agent-dispatch.service", "fixture-successor")
            prepared = Preparation("b" * 32, route, 9101, prepared_peer, selected.unit, "a" * 32, 1, selected)
            activation = NativeActivation(
                selected, prepared, lambda *_: pytest.fail("staging must not read live service state"),
                lambda *_: pytest.fail("staging must not transfer serving custody"),
            )
            transfer = NativeCoordinatorWriterTransfer(activation, route.generation, route.generation + 1)
            cfg = Config(db_path=str(writers.queue.database))
            stage = tmp_path / NATIVE_SERVE_STAGE
            witness = tmp_path / f".dispatch-writer-enrollment-{_ATTEMPT}.json"
            deadline = Deadline(8)
            left, right = socket.socketpair()
            with (
                CutoverLock(tmp_path) as guard,
                closing(listener.accept(deadline, expected=participant)) as child_channel,
                closing(UnixChannel(left, deadline, expected=owner)) as owner_client,
                closing(UnixChannel(right, deadline, expected=owner)) as owner_server,
                ThreadPoolExecutor(max_workers=1) as threads,
            ):
                with pytest.raises(WriterEpochRefused, match="invalid"):
                    request_cohort_fence(owner_client, owner, "fixture.invalid", identities, deadline)
                with pytest.raises(WriterEpochRefused, match="invalid"):
                    serve_cohort_fence(
                        owner_server, owner=owner, root=tmp_path, attempt="fixture.invalid",
                        identities=identities, admission=admission,
                        close_owned_handles=store.close_for_first_enrollment, deadline=deadline,
                    )
                with pytest.raises(WriterEpochRefused, match="invalid"):
                    admission.close_admission("fixture.invalid", deadline, store.close_for_first_enrollment)
                assert store.get_task(task.id) == claimed
                fence_reply = threads.submit(
                    serve_cohort_fence, owner_server, owner=owner, root=tmp_path, attempt=_ATTEMPT,
                    identities=identities, admission=admission, close_owned_handles=store.close_for_first_enrollment,
                    deadline=deadline,
                )
                own_fence = request_cohort_fence(owner_client, owner, _ATTEMPT, identities, deadline)
                fence_reply.result(timeout=2)
                child_fence = request_cohort_fence(child_channel, participant, _ATTEMPT, identities, deadline)
                report = ClosedWriterCohort(identities, expected, (), True, True)

                def arm(fences: tuple[CohortWriterFence, ...], evidence: ClosedWriterCohort) -> NativeServingLaunch:
                    return native_serving_launch.arm_native_serving_after_enrollment(
                        transfer, cfg,
                        enrollment=NativeFirstWriterEnrollment(guard, _ATTEMPT, expected, fences, lambda _: evidence),
                        timeout=deadline.remaining(),
                    )

                with pytest.raises(WriterEpochRefused, match="exact writer cohort"):
                    arm((own_fence,), report)
                fences = (own_fence, child_fence)
                for unconfirmed in (
                    replace(report, inventory_complete=False),
                    replace(report, writable_holders=(participant,)),
                    replace(report, replacement_admission_closed=False),
                ):
                    with pytest.raises(WriterEpochRefused, match="writer exclusion"):
                        arm(fences, unconfirmed)
                    assert not queue_writer_epoch._lock_file(writers.queue.database).exists()
                    assert not witness.exists() and not stage.exists()
                stage.mkdir(mode=0o700)
                try:
                    with pytest.raises(NativePreparationError, match="already retained"):
                        arm(fences, report)
                    assert not witness.exists() and not (stage / "intent.json").exists()
                finally:
                    stage.rmdir()
                with pytest.raises(WriterEpochRefused):
                    native_serving_launch.arm_native_serving(transfer, cfg, timeout=deadline.remaining())
                assert not witness.exists() and not stage.exists()

                if stage_sync_failed:
                    def interrupt_stage_sync(_root: Path) -> None:
                        raise OSError("fixture: serving intent directory sync unconfirmed")

                    monkeypatch.setattr(native_serving_launch, "sync_directory", interrupt_stage_sync)
                    with pytest.raises(WriterEpochTransferUnconfirmed, match="stage needs reconciliation"):
                        arm(fences, report)
                else:
                    assert arm(fences, report) == NativeServingLaunch.read(selected)
                assert witness.is_file() and (stage / "intent.json").is_file()
                assert (routing.read_table(tmp_path) or {})["active"] == route.to_dict()
                with writers.checkout(identities):
                    pass
                with pytest.raises(WriterEpochRefused, match="closure has not settled"):
                    store.adopt_first_writer_epoch("wrong-attempt", writers.queue)
                store.adopt_first_writer_epoch(_ATTEMPT, writers.queue)
                assert store.get_task(task.id) == claimed
                assert writers.identities() == identities
                with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
                    TaskStoreV2(writers.queue.database)
                write_frame(child_channel, {"resume": _ATTEMPT}, deadline)
                assert read_frame(child_channel, deadline) == {"id": task.id, "owner": claimed.owner}
                renewed = store.get_task(task.id)
                assert renewed is not None and renewed.lease_until != claimed.lease_until
                write_frame(child_channel, {"verified": True}, deadline)
        finally:
            child.join(timeout=10)
            assert not child.is_alive() and child.exitcode == 0


def test_partial_first_enrollment_never_admits_any_epoch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    writers = _prepare(tmp_path)
    epochs = (writers.queue, *writers.side_epochs)
    publications: list[Path] = []
    publish = queue_writer_epoch._publish

    def interrupt_second(path: Path, generation: int, identity: tuple[int, int]) -> None:
        if publications:
            raise OSError("fixture: second epoch state not published")
        publish(path, generation, identity)
        publications.append(path)

    monkeypatch.setattr(queue_writer_epoch, "_publish", interrupt_second)
    with pytest.raises(WriterEpochTransferUnconfirmed):
        enroll_writer_epochs(
            tuple(zip((epoch.database for epoch in epochs), writers.identities(), strict=True)),
            generation=1, attempt=_ATTEMPT, authorize_enrollment=lambda: None,
        )
    assert len(publications) == 1
    for epoch in epochs:
        with pytest.raises(WriterEpochRefused):
            epoch.acquire()
        with pytest.raises(WriterEpochRefused, match="initialization"):
            advance_writer_epoch(epoch.database, previous=None, successor=1)
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"):
        TaskStoreV2(writers.queue.database)

    unrelated = tmp_path / "unrelated.db"
    TaskQueue(unrelated).close()
    members = ((unrelated, queue_writer_epoch._database_identity(unrelated)),)
    with pytest.raises(WriterEpochRefused, match="already reserved"):
        enroll_writer_epochs(members, generation=1, attempt=_ATTEMPT, authorize_enrollment=lambda: None)
    assert not queue_writer_epoch._lock_file(unrelated).exists()
    monkeypatch.setattr(queue_writer_epoch, "_publish", publish)
    enroll_writer_epochs(members, generation=1, attempt="separate-cohort", authorize_enrollment=lambda: None)
    with closing(QueueWriterEpoch(unrelated, 1).acquire()):
        pass
    for epoch in epochs:
        with pytest.raises(WriterEpochRefused):
            epoch.acquire()


def test_fence_drains_outer_work_without_interrupting_nested_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    admission = FirstEnrollmentAdmission()
    draining, closed = Event(), Event()
    condition = admission._changed
    wait = condition.wait

    def signal_drain(timeout: float | None = None) -> bool:
        draining.set()
        return wait(timeout)

    def competing_checkout() -> None:
        with admission.checkout():
            pytest.fail("new outer checkout entered fenced admission")

    monkeypatch.setattr(condition, "wait", signal_drain)
    with ThreadPoolExecutor(max_workers=2) as threads:
        with admission.checkout():
            pending = threads.submit(admission.close_admission, _ATTEMPT, Deadline(3), closed.set)
            assert draining.wait(2)
            with pytest.raises(WriterEpochRefused, match="fenced"):
                threads.submit(competing_checkout).result(timeout=2)
            with admission.checkout():
                assert not closed.is_set()
            assert not closed.is_set()
        pending.result(timeout=2)
    assert closed.is_set()
    admission.require_closed(_ATTEMPT)


def test_drain_timeout_never_closes_and_failed_callback_is_not_replayed() -> None:
    admission = FirstEnrollmentAdmission()
    closed = Event()
    with admission.checkout(), ThreadPoolExecutor(max_workers=1) as threads:
        def time_out() -> None:
            admission.close_admission(_ATTEMPT, Deadline(0.1), closed.set)

        with pytest.raises(PrivateIPCError) as exc:
            threads.submit(time_out).result(timeout=2)
        assert exc.value.reason is Refusal.DEADLINE
        assert not closed.is_set()

    def failed_close() -> None:
        assert not closed.is_set()
        closed.set()
        raise OSError("fixture: handle closure unconfirmed")

    with pytest.raises(OSError, match="closure unconfirmed"):
        admission.close_admission(_ATTEMPT, Deadline(2), failed_close)
    with pytest.raises(WriterEpochRefused, match="owner reconciliation"):
        admission.close_admission(_ATTEMPT, Deadline(2), failed_close)
    with pytest.raises(WriterEpochRefused, match="closure has not settled"):
        admission.require_closed(_ATTEMPT)


@pytest.mark.parametrize("writer", ["coordinator-pool", "supervisor-store", "steering", "relay"])
def test_native_enrollment_excludes_packaged_sqlite_handles(tmp_path: Path, writer: str) -> None:
    writers = _prepare(tmp_path)
    identities = writers.identities()
    epochs = (writers.queue, *writers.side_epochs)
    members = tuple(zip((epoch.database for epoch in epochs), identities, strict=True))
    with ExitStack() as stack:
        if writer == "coordinator-pool":
            queue = stack.enter_context(closing(TaskQueue(writers.queue.database, reuse_connections=True)))
            queue.create("retained", repo=_REPO)
        elif writer == "supervisor-store":
            stack.enter_context(closing(TaskStoreV2(writers.queue.database)))
        elif writer == "steering":
            stack.enter_context(WorktreeSteerStore(epochs[1].database)._connect())
        else:
            stack.enter_context(WorktreeStatusRelayStore(epochs[2].database)._connect())
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            enroll_writer_epochs(
                members, generation=1, attempt=_ATTEMPT,
                authorize_enrollment=lambda: pytest.fail("live SQLite writer must preclude authorization"),
            )
        assert not any(queue_writer_epoch._lock_file(epoch.database).exists() for epoch in epochs)

    def authorize() -> None:
        # A competing launcher may arrive before the first epoch marker exists.
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            TaskQueue(writers.queue.database)
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            TaskStoreV2(writers.queue.database)
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            has_configured_pool_cohort(writers.queue.database)
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            advance_writer_epoch(writers.queue.database, previous=None, successor=1)
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            with WorktreeSteerStore(epochs[1].database)._connect():
                pytest.fail("replacement steering writer admitted")
        with pytest.raises(WriterEpochRefused, match="custody is unavailable"):
            with WorktreeStatusRelayStore(epochs[2].database)._connect():
                pytest.fail("replacement relay writer admitted")

    enroll_writer_epochs(members, generation=1, attempt=_ATTEMPT, authorize_enrollment=authorize)
    with writers.checkout(identities):
        pass


def _seed_cursor_database(database: Path) -> None:
    with closing(open_legacy_connection(database, isolation_level=None)) as connection:
        connection.executescript("CREATE TABLE sample (value INT); INSERT INTO sample VALUES (1), (2)")


def _cursor_values(database: Path) -> list[int]:
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return [row[0] for row in connection.execute("SELECT value FROM sample ORDER BY value")]


def test_ordinary_close_settles_returning_before_epoch_publication(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    _seed_cursor_database(database)
    with closing(open_legacy_connection(database, isolation_level=None)) as connection:
        cursor = connection.execute("UPDATE sample SET value = value + 10 RETURNING value")
        with pytest.raises(WriterEpochRefused, match="custody"):
            advance_writer_epoch(database, previous=None, successor=1)
        connection.close()
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            cursor.fetchone()
        assert _cursor_values(database) == [11, 12]
        advance_writer_epoch(database, previous=None, successor=1)
    del cursor
    gc.collect()
    assert _cursor_values(database) == [11, 12]


def test_connection_and_live_returning_cursor_collect_without_leaking_admission(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    _seed_cursor_database(database)

    def abandon() -> weakref.ReferenceType[sqlite3.Connection]:
        connection = open_legacy_connection(database, isolation_level=None)
        cursor = connection.execute("UPDATE sample SET value = value + 10 RETURNING value")
        connection.row_factory = lambda *_: cursor  # Deliberately retain a cursor/connection cycle.
        return weakref.ref(connection)

    with ThreadPoolExecutor(max_workers=1) as threads:
        reference = threads.submit(abandon).result(timeout=2)
    gc.collect()
    assert reference() is None
    advance_writer_epoch(database, previous=None, successor=1)
    assert _cursor_values(database) == [11, 12]


def test_ordinary_writer_preserves_native_thread_affinity(tmp_path: Path) -> None:
    database = tmp_path / "tasks.db"
    _seed_cursor_database(database)
    with closing(open_legacy_connection(database)) as connection, ThreadPoolExecutor(max_workers=1) as threads:
        cursor = connection.execute("SELECT value FROM sample ORDER BY value")
        borrowed_operations = (
            lambda: cursor.execute("UPDATE sample SET value=100"),
            cursor.fetchone,
            lambda: next(cursor),
            cursor.close,
            connection.commit,
            connection.rollback,
            connection.close,
            lambda: setattr(connection, "isolation_level", None),
        )
        for operation in borrowed_operations:
            with pytest.raises(sqlite3.ProgrammingError, match="another thread"):
                threads.submit(operation).result(timeout=2)
        assert cursor.fetchall() == [(1,), (2,)]
        connection.execute("UPDATE sample SET value = value + 10")
        connection.commit()
    assert _cursor_values(database) == [11, 12]
