"""Exercise the selected receiver with real sockets, routing and a retained queue."""

from __future__ import annotations

import os
import socket
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from inspect import unwrap
from pathlib import Path
from threading import Event

import pytest
import uvicorn
from fastapi import FastAPI
from zdd import breadcrumb, routing
from zdd.conditional import RuntimeAttestation
from zdd.cutover_lock import CutoverLock
from zdd.diagnostics import process_start_time
from zdd.native_activation import NativeActivation, NativeContinuity
from zdd.native_passive import Preparation, SelectedService
from zdd.native_passive_unit import NativePreparationError, NativeUnit, linux_uid
from zdd.private_protocol import PeerIdentity, PrivateIPCError, Refusal
from zdd.private_unix import UnixListener

from agent_dispatch import __version__, config, native_coordinator_start, server
from agent_dispatch.config import Config
from agent_dispatch.epoch_task_queue import EpochTaskQueue
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from agent_dispatch.queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused, advance_writer_epoch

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


@pytest.mark.parametrize("case", ["activate", "disconnect", "before-flip", "untransferred", "other-writer"])
def test_native_start_needs_private_release_before_opening_the_real_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    root = tmp_path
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
    preparation = Preparation("fixture", old, port, incumbent, selected.unit, "a" * 32, 1, selected)
    writer = incumbent

    def observe(predecessor: routing.Endpoint, successor: routing.Endpoint, _timeout: float) -> NativeContinuity:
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
    listener = control / "s"
    listening = Event()

    class SignalledUnixListener(UnixListener):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            listening.set()

    monkeypatch.setattr(native_coordinator_start, "UnixListener", SignalledUnixListener)
    start = native_coordinator_start.NativeCoordinatorStart(
        activation, owner, listener, QueueWriterEpoch(database, 2), timeout=5,
    )

    with CutoverLock(root), ThreadPoolExecutor(max_workers=1) as pool:
        started = breadcrumb.write_breadcrumb(
            root, state="conditional-started", old=old.to_dict(), new_port=port,
            new_pid=owner.pid, new_process_start_time=owner.start_time,
        )
        job = pool.submit(unwrap(server.serve), cfg, native_start=start)
        if not listening.wait(4):
            if job.done():
                job.result()
            pytest.fail("native control listener did not become ready")
        try:
            with native_coordinator_start.prepare_native_coordinator(
                listener, candidate, cfg=cfg, timeout=4, attest_ready=attest,
            ) as (proof, release):
                assert proof.prepared and proof.pid == owner.pid
                with socket.socket() as probe:
                    probe.settimeout(0.1)
                    assert probe.connect_ex(("127.0.0.1", port)) != 0
                assert (routing.read_table(root) or {})["active"] == old.to_dict()
                assert not servers and not (root / "worktree-steers.sqlite3").exists()
                assert not (root / "worktree-status-relay.sqlite3").exists()
                if case not in {"disconnect", "before-flip"}:
                    active, previous = routing.publish_active_with_previous_guarded(
                        root, bind=candidate.bind, port=port, pid=candidate.pid, version=candidate.version,
                        process_start_time=candidate.process_start_time, expected_active=old, demote_existing=True,
                    )
                    assert previous == old
                    breadcrumb.write_breadcrumb(
                        root, state="conditional-flipped", old=old.to_dict(), new_port=port,
                        new_pid=owner.pid, new_process_start_time=owner.start_time, started_at=started["started_at"],
                    )
                    if case != "untransferred":
                        advance_writer_epoch(database, previous=1, successor=2)
                    if case != "other-writer":
                        writer = owner
                else:
                    active = replace(candidate, generation=old.generation + 1)
                if case != "disconnect":
                    with nullcontext() if case == "activate" else pytest.raises(PrivateIPCError):
                        release(active)
                if case == "activate":
                    app = servers[0].config.app
                    assert isinstance(app, FastAPI)
                    queue = app.state.queue
                    assert isinstance(queue, EpochTaskQueue)
                    assert queue.get(task.id) == task and queue.get_reservation(retained.key) == retained
                    assert queue.create("successor writer", repo="example.invalid/fixture/queue") is not None
        finally:
            stop_server.set()
            for running in servers:
                running.should_exit = True
        if case == "activate":
            job.result(timeout=5)
        else:
            error = {
                "disconnect": PrivateIPCError,
                "before-flip": NativePreparationError,
                "other-writer": NativePreparationError,
                "untransferred": WriterEpochRefused,
            }[case]
            with pytest.raises(error):
                job.result(timeout=5)
    assert (routing.read_table(root) or {})["active"] == (
        old if case in {"disconnect", "before-flip"} else active
    ).to_dict()
    assert breadcrumb.read_breadcrumb(root) is not None and not listener.exists()
    assert len(servers) == (1 if case == "activate" else 0)
    assert database.stat().st_ino == inode
