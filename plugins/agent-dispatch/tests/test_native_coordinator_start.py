"""Exercise the selected receiver with real sockets, routing and a retained queue."""

from __future__ import annotations

import os
import socket
import sys
import time
import urllib.error
import urllib.request
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from dataclasses import replace
from inspect import unwrap
from pathlib import Path
from threading import Event

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from zdd import breadcrumb, routing
from zdd.conditional import RuntimeAttestation
from zdd.cutover_lock import CutoverLock
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.native_passive import Preparation, SelectedService
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixChannel, UnixListener, connect

from agent_dispatch import (
    __version__, config, coordinator_cli, native_coordinator_start, native_passive_start, native_serving_launch,
    queue_writer_epoch, server,
)
from agent_dispatch.config import Config
from agent_dispatch.coordinator_worktree_status import register_worktree_status_routes
from agent_dispatch.coordinator_worktree_steering import register_worktree_steering_routes
from agent_dispatch.coordinator_writer_stores import CoordinatorWriterStores
from agent_dispatch.epoch_task_queue import EpochTaskQueue
from agent_dispatch.native_coordinator_observation import answer_owner_observation, observe_owner
from agent_dispatch.events import EventBus
from agent_dispatch.native_coordinator_transfer import BoundCoordinatorTransfer, NativeCoordinatorWriterTransfer
from agent_dispatch.native_recovery_service import recovery_address
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_worktree_steering import WorktreeSteerStore
from agent_dispatch.queue_writer_epoch import (
    QueueWriterEpoch, WriterEpochRefused, WriterEpochTransferUnconfirmed, advance_writer_epoch,
)
from agent_dispatch.worktree_status_relay import WorktreeStatusRelayStore

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native receiver")


def _peer(pid: int) -> PeerIdentity:
    birth = process_start_time(pid)
    assert birth is not None
    return PeerIdentity(pid, birth, str(linux_uid()))


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_native_owner_refuses_async_callable_before_opening_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AsyncAttestation:
        async def __call__(self, _endpoint: routing.Endpoint, _budget: float) -> None:
            pytest.fail("asynchronous attestation must not be called")

    peer = _peer(os.getpid())
    endpoint = routing.Endpoint(
        "127.0.0.1", 9100, peer.pid, __version__, process_start_time=peer.start_time,
    )
    monkeypatch.setattr(native_coordinator_start, "connect", lambda *_: pytest.fail("unexpected control connection"))
    with pytest.raises(PrivateIPCError) as error, native_coordinator_start.prepare_native_coordinator(
        tmp_path / "c", endpoint, cfg=Config(), timeout=1,
        attest_ready=AsyncAttestation(),  # type: ignore[arg-type]
    ):
        pytest.fail("preparation must not admit an asynchronous attester")
    assert error.value.reason is Refusal.AUTHORITY


def test_native_observation_budget_starts_after_receiving_the_query(tmp_path: Path) -> None:
    owner = _peer(os.getpid())
    old = routing.Endpoint("127.0.0.1", 9100, owner.pid, "old", generation=1, process_start_time=owner.start_time)
    candidate = routing.Endpoint("127.0.0.1", 9101, owner.pid, __version__, process_start_time=owner.start_time)
    selected = SelectedService(tmp_path, tmp_path, "agent-dispatch.service", __version__)
    prepared = Preparation("b" * 32, old, candidate.port, owner, selected.unit, "a" * 32, 1, selected)
    expected = NativeContinuity(old, candidate, (owner,), True)
    activation = NativeActivation(
        selected, prepared, lambda *_: pytest.fail("no manager request expected"), lambda *_: expected,
        timeout=0.1,
    )
    ready = Event()
    deadline = Deadline(3)
    first, second = socket.socketpair()
    with (
        closing(UnixChannel(first, deadline, expected=owner)) as owner_channel,
        closing(UnixChannel(second, deadline, expected=owner)) as receiver_channel,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        def respond() -> None:
            ready.set()
            answer_owner_observation(owner_channel, deadline, activation, candidate, writer=old)

        pending = pool.submit(respond)
        assert ready.wait(1)
        time.sleep(0.2)
        assert observe_owner(receiver_channel, deadline, old, candidate, 1) == expected
        pending.result(timeout=2)


@pytest.mark.parametrize(
    "case", [
        "activate", "disconnect", "before-flip", "untransferred", "partial", "unenrolled",
        "wrong-generation", "other-writer", "busy", "changed-attempt", "changed-before-capture",
        "packaged", "packaged-unenrolled", "packaged-recovery-too-long",
    ],
)
def test_native_start_needs_private_release_before_opening_the_real_app(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    packaged = case in {"packaged", "packaged-recovery-too-long"}
    root = tmp_path_factory.mktemp("r") if packaged else tmp_path
    if case == "packaged-recovery-too-long":
        extra = 107 - len(os.fsencode(root / ".native-serve" / "control.sock")) - 1
        assert extra > 0
        root /= "x" * extra
        root.mkdir(mode=0o700)
    expected_serving = case in {"activate", "packaged"}
    database = root / "tasks.db"
    cfg = Config(db_path=str(database), sweep_interval=0)
    TaskQueue(database).close()
    advance_writer_epoch(database, previous=None, successor=1)
    predecessor_queue = EpochTaskQueue(QueueWriterEpoch(database, 1))
    try:
        task = predecessor_queue.create(
            "retained", repo="example.invalid/fixture/queue", exclusive_key="fixture-exclusive",
        )
        assert isinstance(task, Task)
        reservation, acquired = predecessor_queue.reserve_spawn(task.id)
        assert acquired
        predecessor_queue.record_spawn_worktree(
            reservation.key, "fixture-created", ownership="created",
            creating_host="fixture-host", driver="agent-dispatch",
        )
        retained = predecessor_queue.request_spawn_release(reservation.key, detail="unsettled fixture")
    finally:
        predecessor_queue.close()
    inode = database.stat().st_ino
    steering_path = root / "worktree-steers.sqlite3"
    relay_path = root / "worktree-status-relay.sqlite3"
    repo = "example.invalid/fixture/queue"
    steering = WorktreeSteerStore(steering_path)
    steering.post_worktree_steer(
        "fixture-worktree", repo=repo, machine="fixture-machine", card={"title": "retained card"},
    )
    steer = steering.get_worktree_steer("fixture-worktree", repo=repo, machine="fixture-machine")
    assert steer is not None
    relay = WorktreeStatusRelayStore(relay_path)
    relay.put(repo, "fixture-worktree", {"status": "retained"}, fetched_at=1, poll_interval_seconds=10)
    relay_entry = relay.get(repo, "fixture-worktree")
    side_before = tuple((path.stat().st_ino, path.read_bytes()) for path in (steering_path, relay_path))
    for path in (steering_path, relay_path):
        if case not in {"unenrolled", "packaged-unenrolled"} or path != relay_path:
            advance_writer_epoch(path, previous=None, successor=1)

    owner, incumbent = _peer(os.getpid()), _peer(os.getppid())
    with socket.socket() as incumbent_socket:
        incumbent_socket.bind(("127.0.0.1", 0))
        old_port, port = incumbent_socket.getsockname()[1], _port()
    old = routing.publish_active(
        root, bind="127.0.0.1", port=old_port, pid=incumbent.pid, version="0.0.1",
        process_start_time=incumbent.start_time,
    )
    candidate = routing.Endpoint("127.0.0.1", port, owner.pid, __version__, process_start_time=owner.start_time)
    selected = SelectedService(root, root, "agent-dispatch.service", __version__)
    unit = NativeUnit(
        selected.unit, "active", "running", owner.pid, f"/test/{selected.unit}", "f" * 32,
        root / selected.unit, root,
    )
    preparation = Preparation("b" * 32, old, port, incumbent, selected.unit, "a" * 32, 1, selected)
    writer = incumbent
    managed_transfer = case in {
        "activate", "before-flip", "busy", "changed-attempt", "changed-before-capture", "wrong-generation",
        "packaged", "packaged-unenrolled", "packaged-recovery-too-long",
    }
    successor_writers = CoordinatorWriterStores(QueueWriterEpoch(database, 2))
    identities = successor_writers.identities()

    def observe(predecessor: routing.Endpoint, successor: routing.Endpoint, _timeout: float) -> NativeContinuity:
        if managed_transfer:
            try:
                with successor_writers.checkout(identities):
                    return NativeContinuity(predecessor, successor, (owner,), True)
            except WriterEpochRefused:
                return NativeContinuity(predecessor, successor, (incumbent,), True)
        return NativeContinuity(predecessor, successor, (writer,), True)

    activation = NativeActivation(selected, preparation, lambda *_: unit, observe)
    monkeypatch.setattr(NativeActivation, "bind", lambda *_: unit)
    monkeypatch.setattr(native_coordinator_start, "_selected_target", lambda: (root, selected.unit))
    monkeypatch.setattr(config, "routing_dir", lambda: root)
    monkeypatch.setattr(config, "federation_enabled", lambda: False)
    monkeypatch.setattr("agent_dispatch.logging_setup.configure_coordinator_logging", lambda: None)
    monkeypatch.setattr("agent_dispatch.procutil.relocate_off_payload", lambda: None)
    monkeypatch.setattr("agent_dispatch.local_control_ipc.local_control_ipc_supported", lambda: False)
    monkeypatch.setattr(server, "_publish_routing", lambda *_, **_kw: pytest.fail("native candidate republished route"))
    monkeypatch.setattr(server, "_clear_routing", lambda: pytest.fail("native candidate retracted route"))
    monkeypatch.setattr(server, "_maybe_start_federation", lambda **_: pytest.fail("candidate launched federation"))

    servers: list[uvicorn.Server] = []
    stop_server = Event()
    run_server = uvicorn.Server.run

    def run(uvicorn_server: uvicorn.Server, *, sockets: list[socket.socket]) -> None:
        assert sockets[0].getsockname() == ("127.0.0.1", port)
        servers.append(uvicorn_server)
        if not stop_server.is_set():
            run_server(uvicorn_server, sockets=sockets)

    def attest(endpoint: routing.Endpoint, budget: float) -> RuntimeAttestation | None:
        import json

        try:
            with urllib.request.urlopen(f"{endpoint.base_url}/health", timeout=min(budget, 0.3)) as response:
                health = json.load(response)
        except (urllib.error.URLError, TimeoutError):
            return None
        slot = health["slot"]
        assert slot["self_retire"]["enabled"] is False and slot["abandoned_passive_reap"]["enabled"] is False
        return RuntimeAttestation(
            slot["pid"], slot["process_start_time"], health["version"],
            f'{health["runtime_config_identity"]}:{health["runtime_behavior_identity_v1"]}',
            health["status"] == "ok" and slot["role"] == "active",
        )

    monkeypatch.setattr(uvicorn.Server, "run", run)
    control = root / "c"
    control.mkdir(mode=0o700)
    listener = root / ".native-serve" / "control.sock" if packaged else control / "s"
    recovery = recovery_address(root, candidate)
    listening = Event()

    class SignalledUnixListener(UnixListener):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            listening.set()

    monkeypatch.setattr(native_coordinator_start, "UnixListener", SignalledUnixListener)
    start = native_coordinator_start.NativeCoordinatorStart(
        activation, owner, listener, QueueWriterEpoch(database, 2), predecessor_writer_generation=1, timeout=5,
    )

    with CutoverLock(root), ThreadPoolExecutor(max_workers=1) as pool:
        transfer = (
            NativeCoordinatorWriterTransfer(activation, 1, 3 if case == "wrong-generation" else 2)
            if managed_transfer else None
        )
        started = breadcrumb.write_breadcrumb(
            root, state="conditional-started", old=old.to_dict(), new_port=port,
            new_pid=owner.pid, new_process_start_time=owner.start_time,
        )
        if case == "packaged-unenrolled":
            assert transfer is not None
            monkeypatch.setattr(NativeActivation, "verify_prepared", lambda *_: None)
            with pytest.raises(WriterEpochRefused):
                native_serving_launch.arm_native_serving(transfer, cfg, timeout=10)
            assert not native_serving_launch.serving_launch_pending(root)
            assert (routing.read_table(root) or {})["active"] == old.to_dict()
            return
        launch = None
        if packaged:
            assert transfer is not None
            monkeypatch.setattr(native_passive_start, "install_dir", lambda: root)
            monkeypatch.setattr(native_serving_launch, "_selected_target", lambda: (root, selected.unit))
            monkeypatch.setattr(NativeActivation, "verify_prepared", lambda *_: None)
            monkeypatch.setattr(server, "_default_config", lambda: cfg)
            monkeypatch.setattr(
                coordinator_cli, "_live_local_coordinator", lambda **_: pytest.fail("ordinary startup was selected"),
            )
            launch = native_serving_launch.arm_native_serving(transfer, cfg, timeout=10)
            assert launch.control_socket == listener
            job = pool.submit(unwrap(coordinator_cli._cmd_serve), Namespace())
            if case == "packaged-recovery-too-long":
                assert len(os.fsencode(listener)) <= 107 < len(os.fsencode(recovery))
                with pytest.raises(SystemExit) as result:
                    job.result(timeout=5)
                assert result.value.code == 78 and not listener.exists()
                assert (routing.read_table(root) or {})["active"] == old.to_dict()
                with CoordinatorWriterStores(QueueWriterEpoch(database, 1)).checkout(identities):
                    assert not servers
                return
        else:
            job = pool.submit(unwrap(server.serve), cfg, native_start=start)
        if not listening.wait(4):
            if job.done():
                job.result()
            pytest.fail("native control listener did not become ready")
        if case == "changed-before-capture":
            capture = NativeCoordinatorWriterTransfer.capture

            def replace_before_capture(
                self: NativeCoordinatorWriterTransfer, database: Path, endpoint: routing.Endpoint,
                deadline: Deadline, *, prepared_attempt: str,
            ) -> BoundCoordinatorTransfer:
                replaced = breadcrumb.write_breadcrumb(
                    root, state="conditional-started", old=old.to_dict(), new_port=port,
                    new_pid=owner.pid, new_process_start_time=owner.start_time,
                )
                assert prepared_attempt == started["started_at"] != replaced["started_at"]
                return capture(self, database, endpoint, deadline, prepared_attempt=prepared_attempt)

            monkeypatch.setattr(NativeCoordinatorWriterTransfer, "capture", replace_before_capture)
        if launch is not None:
            assert transfer is not None
            prepare = launch.prepare_controller(candidate, transfer=transfer, cfg=cfg, attest_ready=attest)
        else:
            prepare = native_coordinator_start.prepare_native_coordinator(
                listener, candidate, cfg=cfg, timeout=4, attest_ready=attest, writer_transfer=transfer,
            )
        if case in {"unenrolled", "wrong-generation", "changed-before-capture"}:
            owner_error = NativePreparationError if case == "changed-before-capture" else PrivateIPCError
            with pytest.raises(owner_error), prepare:
                pytest.fail("an unqualified or replaced attempt prepared")
            with pytest.raises(WriterEpochRefused if case == "unenrolled" else PrivateIPCError):
                job.result(timeout=5)
            assert (routing.read_table(root) or {})["active"] == old.to_dict()
            assert not servers and not listener.exists()
            if case == "changed-before-capture":
                with CoordinatorWriterStores(QueueWriterEpoch(database, 1)).checkout(identities):
                    assert not servers
            return
        try:
            with prepare as (proof, release):
                assert proof.prepared and proof.pid == owner.pid
                assert recovery.exists() == packaged
                with socket.socket() as probe:
                    probe.settimeout(0.1)
                    assert probe.connect_ex(("127.0.0.1", port)) != 0
                assert (routing.read_table(root) or {})["active"] == old.to_dict()
                assert not servers
                assert side_before == tuple((path.stat().st_ino, path.read_bytes()) for path in (steering_path, relay_path))
                if case not in {"disconnect", "before-flip"}:
                    if case == "changed-attempt":
                        alternate = breadcrumb.write_breadcrumb(
                            root, state="conditional-started", old=old.to_dict(), new_port=port,
                            new_pid=owner.pid, new_process_start_time=owner.start_time,
                        )
                        assert alternate["started_at"] != started["started_at"]
                        started = alternate
                    active, previous = routing.publish_active_with_previous_guarded(
                        root, bind=candidate.bind, port=port, pid=candidate.pid, version=candidate.version,
                        process_start_time=candidate.process_start_time, expected_active=old, demote_existing=True,
                    )
                    assert previous == old
                    breadcrumb.write_breadcrumb(
                        root, state="conditional-flipped", old=old.to_dict(), new_port=port,
                        new_pid=owner.pid, new_process_start_time=owner.start_time, started_at=started["started_at"],
                    )
                    if not managed_transfer and case != "untransferred":
                        advance_writer_epoch(database, previous=1, successor=2)
                        advance_writer_epoch(steering_path, previous=1, successor=2)
                    if not managed_transfer and case not in {"untransferred", "partial"}:
                        advance_writer_epoch(relay_path, previous=1, successor=2)
                    if case != "other-writer":
                        writer = owner
                else:
                    active = replace(candidate, generation=old.generation + 1)
                if case != "disconnect":
                    refuse = (
                        NativePreparationError if case in {"before-flip", "changed-attempt"} else
                        WriterEpochRefused if case == "busy" else PrivateIPCError
                    )
                    borrowed = closing(QueueWriterEpoch(relay_path, 1).acquire()) if case == "busy" else nullcontext()
                    with borrowed, nullcontext() if expected_serving else pytest.raises(refuse):
                        release(active)
                if expected_serving:
                    app = servers[0].config.app
                    assert isinstance(app, FastAPI)
                    queue = app.state.queue
                    assert isinstance(queue, EpochTaskQueue)
                    assert queue.get(task.id) == task and queue.get_reservation(retained.key) == retained
                    assert queue.create("successor writer", repo="example.invalid/fixture/queue") is not None
                    assert app.state.worktree_steers.get_worktree_steer(
                        "fixture-worktree", repo=repo, machine="fixture-machine",
                    ) == steer
                    assert WorktreeStatusRelayStore(
                        relay_path, writer_epoch=QueueWriterEpoch(relay_path, 2),
                    ).get(repo, "fixture-worktree") == relay_entry
                    if launch is not None:
                        assert transfer is not None
                        assert recovery.exists()
                        budget = Deadline(3)
                        with closing(connect(recovery, owner, budget)) as channel:
                            write_frame(channel, {"operation": "not-a-recovery-operation"}, budget)
                            with pytest.raises(PrivateIPCError):
                                read_frame(channel, budget)
                        assert (routing.read_table(root) or {})["active"] == active.to_dict()
                        launch.retire_admitted(active, transfer=transfer, attest_ready=attest)
                        assert not native_serving_launch.serving_launch_pending(root)
        finally:
            stop_server.set()
            for running in servers:
                running.should_exit = True
        if expected_serving:
            job.result(timeout=5)
        else:
            error = {
                "disconnect": PrivateIPCError,
                "before-flip": PrivateIPCError,
                "other-writer": NativePreparationError,
                "untransferred": WriterEpochRefused,
                "partial": WriterEpochRefused,
                "busy": PrivateIPCError,
                "changed-attempt": PrivateIPCError,
            }[case]
            with pytest.raises(error):
                job.result(timeout=5)
    assert (routing.read_table(root) or {})["active"] == (
        old if case in {"disconnect", "before-flip"} else active
    ).to_dict()
    assert breadcrumb.read_breadcrumb(root) is not None and not listener.exists()
    assert not recovery.exists()
    assert len(servers) == (1 if expected_serving else 0)
    assert database.stat().st_ino == inode
    assert tuple(path.stat().st_ino for path in (steering_path, relay_path)) == tuple(row[0] for row in side_before)
    if case in {"busy", "before-flip", "changed-attempt"}:
        with CoordinatorWriterStores(QueueWriterEpoch(database, 1)).checkout(identities):
            assert not servers


def test_packaged_serve_refuses_a_malformed_native_intent_without_falling_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".native-serve").mkdir(mode=0o700)
    monkeypatch.setattr(native_passive_start, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(native_serving_launch, "_selected_target", lambda: (tmp_path, "agent-dispatch.service"))
    monkeypatch.setattr(config, "routing_dir", lambda: tmp_path)
    db = tmp_path / "tasks.db"
    monkeypatch.setattr(server, "_default_config", lambda: Config(db_path=str(db)))
    monkeypatch.setattr(server, "serve", lambda *_, **_kw: pytest.fail("unqualified startup reached serving"))
    with pytest.raises(SystemExit) as result:
        unwrap(coordinator_cli._cmd_serve)(Namespace())
    assert result.value.code == 78 and not db.exists()


@pytest.mark.parametrize("kind", ["steering", "relay"])
def test_native_side_stores_keep_independent_checkout_custody(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "side.sqlite3"
    store_class = WorktreeSteerStore if kind == "steering" else WorktreeStatusRelayStore
    legacy = store_class(path)
    advance_writer_epoch(path, previous=None, successor=1)
    previous = store_class(path, writer_epoch=QueueWriterEpoch(path, 1))
    with previous._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(WriterEpochRefused, match="custody"):
            advance_writer_epoch(path, previous=1, successor=2)
    advance_writer_epoch(path, previous=1, successor=2)
    with pytest.raises(WriterEpochRefused, match="ordinary startup refused"), legacy._connect():
        pytest.fail("ordinary checkout reached an enrolled side store")
    with pytest.raises(WriterEpochRefused, match="stale"), previous._connect():
        pytest.fail("stale checkout reached an enrolled side store")
    app = FastAPI()
    if isinstance(previous, WorktreeSteerStore):
        register_worktree_steering_routes(app, previous, EventBus())
        route = "/worktree-steers/fixture-worktree"
    else:
        register_worktree_status_routes(app, previous)
        route = "/worktree-status-relay"
    with TestClient(app) as client:
        assert client.get(
            route, params={"repo": "example.invalid/fixture/queue", "machine": "fixture",
                           "worktree_id": "fixture-worktree"},
        ).status_code == 409
    with store_class(path, writer_epoch=QueueWriterEpoch(path, 2))._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        assert connection.in_transaction


def test_native_writer_publication_failure_leaves_partial_set_for_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = tmp_path / "tasks.db"
    TaskQueue(queue).close()
    writers = CoordinatorWriterStores(QueueWriterEpoch(queue, 1))
    steering, relay = writers.side_epochs
    WorktreeSteerStore(steering.database)
    WorktreeStatusRelayStore(relay.database)
    for path in (queue, steering.database, relay.database):
        advance_writer_epoch(path, previous=None, successor=1)
    identities = writers.identities()
    publish = queue_writer_epoch._publish
    writes: list[Path] = []

    def interrupt(path: Path, generation: int, identity: tuple[int, int]) -> None:
        publish(path, generation, identity)
        writes.append(path)
        if len(writes) == 2:
            raise OSError("fixture: commit acknowledgment lost")

    monkeypatch.setattr(queue_writer_epoch, "_publish", interrupt)
    with pytest.raises(WriterEpochTransferUnconfirmed, match="unconfirmed"):
        writers.transfer_to(identities, generation=2, before_publication=lambda: None)
    assert len(writes) == 2
    for index, path in enumerate(sorted((queue, steering.database, relay.database))):
        with closing(QueueWriterEpoch(path, 2 if index < 2 else 1).acquire()):
            pass
    with pytest.raises(WriterEpochRefused):
        with CoordinatorWriterStores(QueueWriterEpoch(queue, 2)).checkout(identities):
            pytest.fail("partial custody was mistaken for a complete successor")
