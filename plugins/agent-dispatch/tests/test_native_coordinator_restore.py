"""Exercise the owner-driven return over authenticated local channels."""

from __future__ import annotations

import multiprocessing
import os
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from zdd import breadcrumb, routing
from zdd.cutover_lock import CutoverLock
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.native_passive import Preparation, SelectedService
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal
from zdd.private_unix import UnixChannel, UnixListener, connect

from agent_dispatch import __version__, native_coordinator_handback, server
from agent_dispatch.config import Config
from agent_dispatch.coordinator_writer_stores import CoordinatorWriterStores
from agent_dispatch.native_coordinator_handback import NativeCoordinatorBinding, read_native_return_fence
from agent_dispatch.native_coordinator_restore import BoundCoordinatorRestore
from agent_dispatch.native_coordinator_start import ActivatedCoordinatorSocket
from agent_dispatch.native_writer_witness import NativeWriterWitness
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import (
    QueueWriterEpoch, WriterEpochRefused, WriterEpochTransferUnconfirmed, advance_writer_epoch,
)
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native receiver custody")


def _peer(pid: int) -> PeerIdentity:
    birth = process_start_time(pid)
    assert birth is not None
    return PeerIdentity(pid, birth, str(linux_uid()))


def _serve_failed(control: Connection, socket_path: Path, database: Path, lose_ack: bool) -> None:
    with closing(control):
        assert control.poll(10)
        witness = control.recv()
        assert isinstance(witness, NativeWriterWitness)
        assert witness.successor.pid == os.getpid()
        writers = CoordinatorWriterStores(QueueWriterEpoch(database, witness.successor_generation))
        binding = NativeCoordinatorBinding(socket_path.parent.parent, witness.successor, writers, witness.identities)
        with closing(UnixListener(socket_path)) as listener:
            control.send("listening")
            if lose_ack:
                def disconnect_without_reply(*_args: object) -> None:
                    raise PrivateIPCError(Refusal.CLOSED)

                with (
                    closing(listener.accept(Deadline(10), expected=witness.owner)) as channel,
                    pytest.MonkeyPatch.context() as patch,
                ):
                    patch.setattr(native_coordinator_handback, "write_frame", disconnect_without_reply)
                    with pytest.raises(PrivateIPCError, match=Refusal.CLOSED.value):
                        binding.serve_return_fence(witness, owner_channel=channel, deadline=Deadline(8))
                with pytest.raises(WriterEpochRefused, match="fenced"):
                    binding.stores.queue.acquire()
                control.send("acknowledgement lost")
            with closing(listener.accept(Deadline(10), expected=witness.owner)) as channel:
                binding.serve_return_fence(witness, owner_channel=channel, deadline=Deadline(8))
                with pytest.raises(WriterEpochRefused, match="fenced"):
                    binding.stores.queue.acquire()
                control.send("fenced")
                if control.poll(10):
                    assert not binding.owns_route()


@pytest.mark.parametrize("lose_ack", [False, True])
def test_native_owner_restores_after_fencing_the_actual_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lose_ack: bool,
) -> None:
    root = tmp_path
    control_dir = root / "c"
    control_dir.mkdir(mode=0o700)
    failed_socket = control_dir / "s"
    db = root / "tasks.db"
    ctx = multiprocessing.get_context("spawn")
    owner_pipe, child_pipe = ctx.Pipe()
    child = ctx.Process(target=_serve_failed, args=(child_pipe, failed_socket, db, lose_ack))
    child.start()
    child_pipe.close()
    try:
        assert child.pid is not None
        owner, failed_peer = _peer(os.getpid()), _peer(child.pid)
        TaskQueue(db).close()
        writers = CoordinatorWriterStores(QueueWriterEpoch(db, 1))
        steering, status = writers.side_epochs
        WorktreeSteerStore(steering.database)
        WorktreeStatusRelayStore(status.database)
        identities = writers.identities()
        for path in (db, steering.database, status.database):
            advance_writer_epoch(path, previous=None, successor=1)

        with closing(socket.socket()) as old_socket, closing(socket.socket()) as new_socket:
            old_socket.bind(("127.0.0.1", 0))
            new_socket.bind(("127.0.0.1", 0))
            old = routing.publish_active(
                root, bind="127.0.0.1", port=old_socket.getsockname()[1],
                pid=owner.pid, version=__version__, process_start_time=owner.start_time,
            )
            native = ActivatedCoordinatorSocket(old_socket, root, old, writers, identities)
            app = server.build_app(Config(db_path=str(db)), writer_epoch=native.writer_epoch, native=native)
            queue = app.state.queue
            try:
                task = queue.create("same receiver", repo="example.invalid/fixture/return")
                assert isinstance(task, Task)
                with CutoverLock(root):
                    record = breadcrumb.write_breadcrumb(
                        root, state="conditional-started", old=old.to_dict(), new_port=new_socket.getsockname()[1],
                    )
                    failed, previous = routing.publish_active_with_previous_guarded(
                        root, bind="127.0.0.1", port=new_socket.getsockname()[1], pid=failed_peer.pid,
                        version="fixture-successor", process_start_time=failed_peer.start_time,
                        expected_active=old, demote_existing=True,
                    )
                    assert previous == old
                    breadcrumb.write_breadcrumb(
                        root, state="conditional-flipped", old=old.to_dict(), new_port=failed.port,
                        new_pid=failed.pid, new_process_start_time=failed.process_start_time,
                        started_at=record["started_at"],
                    )
                    selected = SelectedService(root, root, "agent-dispatch.service", "fixture-successor")
                    unit = NativeUnit(
                        selected.unit, "active", "running", failed_peer.pid, f"/test/{selected.unit}", "f" * 32,
                        root / selected.unit, root,
                    )
                    preparation = Preparation(
                        "fixture", old, failed.port, owner, selected.unit, "a" * 32, 1, selected,
                    )
                    activation = NativeActivation(
                        selected, preparation, lambda *_: unit,
                        lambda predecessor, successor, _: NativeContinuity(predecessor, successor, (failed_peer,), True),
                    )
                    monkeypatch.setattr(NativeActivation, "bind", lambda *_: unit)
                    witness = NativeWriterWitness(record["started_at"], old, failed, owner, 1, 3, identities)
                    writers.transfer_to(identities, generation=3, before_publication=lambda: witness.publish(root))
                    owner_pipe.send(witness)
                    assert owner_pipe.poll(8) and owner_pipe.recv() == "listening"

                    deadline = Deadline(8)
                    if lose_ack:
                        with closing(connect(failed_socket, failed_peer, deadline)) as lost:
                            with pytest.raises(PrivateIPCError, match=Refusal.CLOSED.value):
                                read_native_return_fence(lost, witness, deadline)
                        assert owner_pipe.poll(3) and owner_pipe.recv() == "acknowledgement lost"
                        assert (routing.read_table(root) or {})["active"] == failed.to_dict()
                    left, right = socket.socketpair()
                    with (
                        closing(UnixChannel(left, deadline, expected=owner)) as returned_channel,
                        closing(UnixChannel(right, deadline, expected=owner)) as old_channel,
                        closing(connect(failed_socket, failed_peer, deadline)) as failed_channel,
                        ThreadPoolExecutor(max_workers=1) as pool,
                    ):
                        adoption = pool.submit(
                            native.binding.serve_handback_adoption, owner_channel=old_channel, deadline=deadline,
                        )
                        restore = BoundCoordinatorRestore(root, activation, unit, witness, db)
                        with closing(QueueWriterEpoch(db, 3).acquire()):
                            fence = read_native_return_fence(failed_channel, witness, deadline)
                            assert owner_pipe.poll(3) and owner_pipe.recv() == "fenced"
                            with pytest.raises(NativePreparationError):
                                restore.restore(
                                    4, returned_channel=returned_channel, failed_channel=failed_channel,
                                    fence=replace(fence, attempt="another attempt"), deadline=deadline,
                                )
                            with pytest.raises(WriterEpochRefused):
                                restore.restore(
                                    4, returned_channel=returned_channel, failed_channel=failed_channel,
                                    fence=fence, deadline=deadline,
                                )
                            assert (routing.read_table(root) or {})["active"] == failed.to_dict()
                        handback = restore.restore(
                            4, returned_channel=returned_channel, failed_channel=failed_channel,
                            fence=fence, deadline=deadline,
                        )
                        adoption.result(timeout=2)
                        assert handback.restored.pid == old.pid and handback.failed == failed
                        assert handback.restored.generation > failed.generation
                        assert native.owns_route() and queue.get(task.id) == task
                        assert breadcrumb.read_breadcrumb(root) is not None
                        with pytest.raises(WriterEpochTransferUnconfirmed):
                            restore.restore(
                                4, returned_channel=returned_channel, failed_channel=failed_channel,
                                fence=fence, deadline=deadline,
                            )
                        owner_pipe.send("done")
            finally:
                queue.close()
    finally:
        owner_pipe.close()
        child.join(timeout=12)
        assert child.exitcode == 0
