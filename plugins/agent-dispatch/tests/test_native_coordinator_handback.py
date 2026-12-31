"""Rebind real retained Dispatch stores in the original living process."""

from __future__ import annotations

import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from zdd import breadcrumb, routing
from zdd.cutover_lock import CutoverLock
from zdd.diagnostics import process_start_time
from zdd.native_passive_unit import NativePreparationError, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal
from zdd.private_unix import UnixChannel

from agent_dispatch import __version__, server
from agent_dispatch.config import Config
from agent_dispatch.coordinator_writer_stores import CoordinatorWriterStores
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.native_coordinator_handback import HandbackPublication
from agent_dispatch.native_coordinator_start import ActivatedCoordinatorSocket
from agent_dispatch.native_writer_witness import NativeWriterWitness
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import QueueWriterEpoch, QueueWriterLease, WriterEpochRefused, advance_writer_epoch
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native receiver custody")


def test_still_live_native_coordinator_reuses_its_stores_after_exact_handback(tmp_path: Path) -> None:
    db = tmp_path / "tasks.db"
    cfg = Config(db_path=str(db), sweep_interval=0)
    TaskQueue(db).close()
    before = CoordinatorWriterStores(QueueWriterEpoch(db, 1))
    steering, relay = before.side_epochs
    WorktreeSteerStore(steering.database)
    WorktreeStatusRelayStore(relay.database)
    identities = before.identities()
    all_databases = (db, steering.database, relay.database)
    for path in all_databases:
        advance_writer_epoch(path, previous=None, successor=1)
    birth = process_start_time(os.getpid())
    assert birth is not None
    owner = PeerIdentity(os.getpid(), birth, str(linux_uid()))
    with closing(socket.socket()) as bound, closing(socket.socket()) as candidate:
        bound.bind(("127.0.0.1", 0))
        candidate.bind(("127.0.0.1", 0))
        old = routing.publish_active(
            tmp_path, bind="127.0.0.1", port=bound.getsockname()[1],
            pid=owner.pid, version=__version__, process_start_time=owner.start_time,
        )
        active = ActivatedCoordinatorSocket(bound, tmp_path, old, before, identities)
        app = server.build_app(cfg, writer_epoch=active.writer_epoch, native=active)
        queue = app.state.queue
        steer_store = app.state.worktree_steers
        relay_store = app.state.worktree_status_relay
        repo = "example.invalid/fixture/handback"
        worker = "fixture-worktree"
        side_machine = "fixture-machine"
        with closing(TaskStoreV2(db, writer_epoch=active.writer_epoch)) as v2:
            try:
                work = queue.create("retained task", repo=repo)
                assert isinstance(work, Task)
                steer_store.post_worktree_steer(worker, repo=repo, machine=side_machine, card={"title": "retained"})
                retained = steer_store.get_worktree_steer(worker, repo=repo, machine=side_machine)
                relay_store.put(repo, worker, {"title": "retained"}, fetched_at=1, poll_interval_seconds=10)
                status = relay_store.get(repo, worker)
                assert retained is not None and status is not None and active.owns_route()
                retained_v2 = v2.get_task(work.id)
                assert retained_v2 is not None

                with CutoverLock(tmp_path):
                    opened = breadcrumb.write_breadcrumb(
                        tmp_path, state="conditional-started", old=old.to_dict(), new_port=candidate.getsockname()[1],
                    )
                    failed, previous = routing.publish_active_with_previous_guarded(
                        tmp_path, bind="127.0.0.1", port=candidate.getsockname()[1],
                        pid=os.getppid(), version="fixture-successor", expected_active=old, demote_existing=True,
                    )
                    assert previous == old
                    breadcrumb.write_breadcrumb(
                        tmp_path, state="conditional-flipped", old=old.to_dict(), new_port=failed.port,
                        new_pid=failed.pid, new_process_start_time=failed.process_start_time,
                        started_at=opened["started_at"],
                    )
                    witness = NativeWriterWitness(opened["started_at"], old, failed, owner, 1, 3, identities)
                    before.transfer_to(identities, generation=3, before_publication=lambda: witness.publish(tmp_path))
                    with pytest.raises(WriterEpochRefused):
                        queue.get(work.id)
                    with pytest.raises(WriterEpochRefused):
                        v2.get_task(work.id)
                    assert not active.owns_route()

                    restored, previous = routing.publish_active_with_previous_guarded(
                        tmp_path, bind=old.bind, port=old.port, pid=old.pid, version=old.version,
                        process_start_time=old.process_start_time, expected_active=failed, demote_existing=True,
                    )
                    assert previous == failed and not active.owns_route()
                    request = HandbackPublication(opened["started_at"], failed, restored, 3, 4)
                    left, right = socket.socketpair()
                    with closing(right), closing(UnixChannel(left, Deadline(3), expected=owner)) as authenticated:
                        with active.binding._guard, pytest.raises(PrivateIPCError) as timeout:
                            active.binding.accept_handback(request, owner_channel=authenticated, deadline=Deadline(0.1))
                        assert timeout.value.reason is Refusal.DEADLINE

                        def verify_route_lock_released() -> None:
                            with routing.routing_lock(tmp_path, deadline=time.monotonic() + 1):
                                assert (routing.read_table(tmp_path) or {})["active"] == restored.to_dict()

                        with ThreadPoolExecutor(max_workers=1) as pool:
                            pool.submit(verify_route_lock_released).result(timeout=2)
                        with pytest.raises(NativePreparationError):
                            active.binding.accept_handback(
                                replace(request, attempt="replaced"), owner_channel=authenticated, deadline=Deadline(3),
                            )
                        with pytest.raises(NativePreparationError, match="witness"):
                            active.binding.accept_handback(
                                replace(request, failed_writer_generation=2, writer_generation=3),
                                owner_channel=authenticated, deadline=Deadline(3),
                            )
                        for path in (db, steering.database):
                            advance_writer_epoch(path, previous=3, successor=4)
                        with pytest.raises(WriterEpochRefused):
                            active.binding.accept_handback(request, owner_channel=authenticated, deadline=Deadline(3))
                        assert not active.owns_route()
                        advance_writer_epoch(relay.database, previous=3, successor=4)
                        active.binding.accept_handback(request, owner_channel=authenticated, deadline=Deadline(3))
                        assert active.owns_route()
                        with pytest.raises(NativePreparationError):
                            active.binding.accept_handback(request, owner_channel=authenticated, deadline=Deadline(3))

                    assert queue.get(work.id) == work
                    assert steer_store.get_worktree_steer(worker, repo=repo, machine=side_machine) == retained
                    assert relay_store.get(repo, worker) == status
                    assert queue.create("accepted after handback", repo=repo) is not None
                    assert v2.get_task(work.id) == retained_v2
                    assert before.identities() == identities
                    assert breadcrumb.read_breadcrumb(tmp_path) is not None
            finally:
                queue.close()


def test_slow_store_checkout_does_not_hold_receiver_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "tasks.db"
    TaskQueue(db).close()
    writers = CoordinatorWriterStores(QueueWriterEpoch(db, 1))
    steering, relay = writers.side_epochs
    WorktreeSteerStore(steering.database)
    WorktreeStatusRelayStore(relay.database)
    for path in (db, steering.database, relay.database):
        advance_writer_epoch(path, previous=None, successor=1)
    started, unblock = Event(), Event()
    acquire = QueueWriterEpoch.acquire

    def wait_on_queue(epoch: QueueWriterEpoch) -> QueueWriterLease:
        if epoch.database == db:
            started.set()
            assert unblock.wait(5), "the synthetic storage stall did not release"
        return acquire(epoch)

    monkeypatch.setattr(QueueWriterEpoch, "acquire", wait_on_queue)
    with closing(socket.socket()) as bound:
        bound.bind(("127.0.0.1", 0))
        endpoint = routing.publish_active(
            tmp_path, bind="127.0.0.1", port=bound.getsockname()[1], pid=os.getpid(), version=__version__,
        )
        native = ActivatedCoordinatorSocket(bound, tmp_path, endpoint, writers, writers.identities())
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(native.writer_epoch.acquire)
            try:
                assert started.wait(2)
                assert pool.submit(native.owns_route).result(timeout=2)
                with closing(pool.submit(native.binding.stores.steering.acquire).result(timeout=2)):
                    assert not pending.done()
            finally:
                unblock.set()
            pending.result(timeout=2).close()
