"""Re-resolve the data route without moving the original hosted ACP waiter."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, cast

import pytest
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_host.host_custody import boot_id, process_start_ticks
from ssh_manager.generated_profile import GeneratedHostProfile
from ssh_manager import private_forward
from zdd.private_protocol import Deadline

from agent_bridge.acp_client import AcpClient
from agent_bridge.core_v2 import hosted_connection_readback as readback, mesh_profile
from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver
from agent_bridge.core_v2.actor_lifecycle import _SessionActorLifecycleMixin
from agent_bridge.core_v2.actor_types import SessionSnapshot, SessionState
from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport, ForwardTunnel
from agent_bridge.core_v2.operations import AsyncOperationCoordinator, OperationStore
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import DirectTunnel, HostRegistration, TransportUnavailableError, tunnel_dial
from agent_bridge.session_host import far_side_client
from agent_bridge.session_host import deferred_cleanup
from agent_bridge.session_host.ssh_transport import MeshSshTransport
from test_core_v2_actor import _FakeVenueTransport as _PermissiveVenue
from test_session_host_v2_auth import _auth, _expected
from test_private_ssh_forward import _ALIAS, _Runner, runner as runner

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("network"),
    pytest.mark.effect("process"),
    pytest.mark.skipif(sys.platform != "linux", reason="requires an exact v2 Host identity"),
]

_ACP = """
import json, sys
def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)
prompt = None
for raw in sys.stdin:
    request = json.loads(raw)
    if request.get("method") == "initialize":
        send({"id": request["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif request.get("method") == "session/prompt":
        prompt = request["id"]
        send({"id": "original-permission", "method": "session/request_permission", "params": {
            "sessionId": "synthetic-session",
            "toolCall": {"toolCallId": "permission-tool", "title": "Synthetic permission"},
            "options": [{"optionId": "allow", "kind": "allow_once", "name": "Allow"}],
        }})
    elif request.get("id") == "original-permission":
        with open(sys.argv[1], "a", encoding="utf-8") as evidence:
            evidence.write(json.dumps(request) + "\\n")
        if prompt is not None:
            send({"id": prompt, "result": {"stopReason": "end_turn"}})
            prompt = None
"""

_PROFILE = (
    b"Host mesh-fixture\n    HostName mesh-fixture.example\n    User fixture\n"
    b"    Port 22\n    StrictHostKeyChecking yes\n"
)


class _FakeVenueTransport(_PermissiveVenue):
    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id)

    async def stop_exact_host(
        self, reg: HostRegistration, *, before_dispatch: Callable[..., Awaitable[Any]],
    ) -> bool:
        await before_dispatch()
        return await self.stop_host(reg)


@pytest.mark.asyncio
async def test_keyed_end_absence_guard_does_not_discover_an_unbound_host(tmp_path: Path) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from test_core_v2_actor import _SECRET_A, _extract_driver

    sid = "unbound-keyed-end"
    host = HostRegistration(sid, "different-discovered-host", 51000, 2000)
    transport = _FakeVenueTransport(registrations=[host])
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    try:
        actor = engine.register_session(session_id=sid, transport=transport, secret_hex=_SECRET_A)
        assert actor.snapshot().launch_id is None and actor.driver is None
        with pytest.raises(RuntimeError, match="session-end-target-unconfirmed"):
            await actor._stop_for_end(dedup_key="end-without-target", launch_id=None, admit=lambda: None)
        assert transport.stops == 0 and transport.registrations == [host]
        assert (await actor.stop()).state is SessionState.STOPPED
        assert transport.stops == 1 and not transport.registrations
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_readback_refuses_default_tcp_before_creating_a_forward(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    mesh = MeshSshTransport("mesh-fixture", generated=GeneratedHostProfile("mesh-fixture", "a" * 64, _PROFILE))
    owner = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=(sys.executable,))
    try:
        monkeypatch.setattr(mesh_profile, "os", SimpleNamespace(name="nt"))

        async def unowned() -> None:
            pytest.fail("readback attempted route setup on an unprovable TCP forward")

        monkeypatch.setattr(mesh, "ensure_route", unowned)
        probe = mesh_profile.ForwardReadback(DirectTunnel("127.0.0.1", 1), "a" * 32, 2, 0, 1, Deadline(1))
        with pytest.raises(TransportUnavailableError, match="hosted-forward-unqualified"):
            await mesh_profile.establish_owned_forward(
                owner, HostRegistration("test-session", "a" * 32, 41000, 2), readback=probe,
            )
    finally:
        await owner.aclose()


@pytest.mark.asyncio
async def test_keyed_end_refuses_a_venue_without_complete_discovery(tmp_path: Path) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from test_core_v2_actor import _SECRET_A, _extract_driver

    transport = _PermissiveVenue()
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    actor = engine.register_session(session_id="unproven-absence", transport=transport, secret_hex=_SECRET_A)
    try:
        with pytest.raises(TransportUnavailableError, match="complete-list-unavailable"):
            await actor._stop_for_end(dedup_key="unproven", launch_id=None, admit=lambda: None)
        assert not transport.stops
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_cancelled_stop_witness_is_withdrawn_before_releasing_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from test_core_v2_actor import _SECRET_A, _extract_driver

    original = HostRegistration("cancelled-witness", "original-launch", 51000, 2000)
    writing, release_write = asyncio.Event(), asyncio.Event()
    failed_setup = False

    class HeldWitness(_FakeVenueTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]]) -> bool:
            nonlocal failed_setup
            if not failed_setup:
                failed_setup = True
                witness = asyncio.ensure_future(before_dispatch())
                try:
                    await asyncio.wait_for(writing.wait(), 2)
                    witness.cancel()
                    await asyncio.sleep(0)
                    release_write.set()
                    with pytest.raises(asyncio.CancelledError):
                        await witness
                finally:
                    release_write.set()
                    await asyncio.gather(witness, return_exceptions=True)
                raise TransportUnavailableError("fixture: stop expired before dispatch")
            await before_dispatch()
            return await self.stop_host(reg)

    transport = HeldWitness(registrations=[original])
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    actor = engine.register_session(
        session_id=original.session_id, transport=transport, secret_hex=_SECRET_A,
        launch_id=original.launch_id, initial_state=SessionState.DISCONNECTED,
    )
    run_store = engine._coordinator._run_store

    async def hold_write(operation: Callable[..., object], **kwargs: object) -> object:
        if operation == engine._store.set_end_stop_attempted and kwargs.get("registration") and not writing.is_set():
            writing.set()
            await release_write.wait()
        return await run_store(operation, **kwargs)

    monkeypatch.setattr(engine._coordinator, "_run_store", hold_write)

    async def end() -> SessionSnapshot:
        return await actor._stop_for_end(
            dedup_key="held-witness", launch_id=original.launch_id, admit=lambda: None, require_incumbent=False,
        )

    try:
        with pytest.raises(TransportUnavailableError, match="expired before dispatch"):
            await end()
        current = engine._store.get(scope=f"session:{original.session_id}", dedup_key="held-witness")
        assert current is not None and current.status.value == "pending" and current.result is None
        assert transport.registrations == [original]
        assert (await end()).state is SessionState.STOPPED and transport.stops == 1
    finally:
        release_write.set()
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [False, True])
async def test_unkeyed_idle_refusal_preserves_ownership_flag_during_lock_wait(tmp_path: Path, original: bool) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from agent_bridge.session_manager import SessionBusyError
    from test_core_v2_actor import _SECRET_A, _extract_driver

    transport = _FakeVenueTransport()
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    actor = engine.register_session(session_id="busy-before-stop", transport=transport, secret_hex=_SECRET_A)
    actor._preserve_end_ownership = original
    preflight = asyncio.Event()
    busy = False

    def check() -> bool:
        preflight.set()
        return busy

    try:
        async with actor._stop_lock:
            stopping = asyncio.create_task(actor.stop_if_idle(extra_busy_check=check, preserve_ownership=not original))
            await asyncio.wait_for(preflight.wait(), 2)
            busy = True
        with pytest.raises(SessionBusyError):
            await stopping
        assert actor._preserve_end_ownership is original and not transport.stops
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_keyed_idle_absence_guard_refuses_a_later_host(tmp_path: Path, pending: bool) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from test_core_v2_actor import _SECRET_A, _extract_driver

    sid, key = "conditional-absent-end", "old-idle-end"
    transport = _FakeVenueTransport()
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    try:
        actor = engine.register_session(session_id=sid, transport=transport, secret_hex=_SECRET_A)
        assert await actor.try_reattach(passive=True) is None and actor.last_reattach_absent
        assert not actor._confirmed_stopped
        if pending:
            engine._store.acquire(scope=f"session:{sid}", dedup_key=key, kind="end-stop", payload={"launch_id": None})
        replacement = HostRegistration(sid, "new-host-after-absence", 51000, 2000)
        transport.registrations.append(replacement)
        with pytest.raises(RuntimeError, match="session-end-target-unconfirmed"):
            await actor._stop_for_end(dedup_key=key, launch_id=None, admit=lambda: None, if_idle=True)
        assert transport.stops == 0 and transport.registrations == [replacement]
        assert (await actor.stop()).state is SessionState.STOPPED
        assert transport.stops == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("change", ["different-host", "late-busy", "unavailable-list"])
async def test_keyed_end_admits_only_under_the_stop_lock(tmp_path: Path, pending: bool, change: str) -> None:
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.engine import SessionEngine
    from agent_bridge.core_v2.operations import OperationConflictError, OperationStatus
    from agent_bridge.session_manager import SessionBusyError
    from test_core_v2_actor import _SECRET_A, _extract_driver

    sid, key = "locked-end", "original-end"
    original = HostRegistration(sid, "original-launch", 51000, 2000)
    later = HostRegistration(sid, "later-launch", 51001, 2001)
    entered, finish_read = asyncio.Event(), asyncio.Event()

    class HeldTransport(_FakeVenueTransport):
        async def list_registrations(self, session_id: str) -> list[HostRegistration]:
            assert actor._stop_lock.locked()
            entered.set()
            await finish_read.wait()
            return await super().list_registrations(session_id)

    transport = HeldTransport(registrations=[original])
    engine = SessionEngine(tmp_path / "engine.db", driver_factory=_extract_driver)
    actor = engine.register_session(
        session_id=sid, transport=transport, secret_hex=_SECRET_A,
        launch_id=original.launch_id, initial_state=SessionState.DISCONNECTED,
    )
    scope = f"session:{sid}"
    if pending:
        engine._store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": original.launch_id})
    busy = False
    effects: list[str] = []

    def admit() -> None:
        if busy:
            raise SessionBusyError(sid, ["pending_interaction"])

    async def exact_end() -> SessionSnapshot:
        return await actor._stop_for_end(
            dedup_key=key, launch_id=original.launch_id, admit=admit, if_idle=True,
            on_stop=lambda: effects.append("admitted"), require_incumbent=False,
        )

    stopping = asyncio.create_task(exact_end())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if change == "different-host":
            transport.registrations[:] = [later]
            finish_read.set()
            with pytest.raises(RuntimeError, match="session-end-launch-changed"):
                await stopping
            assert transport.registrations == [later]
        elif change == "late-busy":
            busy = True
            finish_read.set()
            with pytest.raises(SessionBusyError, match="pending_interaction"):
                await stopping
            assert transport.registrations == [original]
        else:
            transport.unavailable_listings = 1
            finish_read.set()
            with pytest.raises(TransportUnavailableError, match="ssh disconnected"):
                await stopping
            assert transport.registrations == [original]
        assert not effects and not transport.stops
        assert actor.snapshot().state is SessionState.DISCONNECTED
        assert actor.snapshot().launch_id == original.launch_id
        if change != "different-host":
            receipt = engine._store.get(scope=scope, dedup_key=key)
            assert receipt is not None and receipt.status is OperationStatus.PENDING
            with pytest.raises(OperationConflictError):
                await actor.stop(dedup_key=key)
            assert transport.registrations == [original] and not transport.stops
            busy = False
            assert (await exact_end()).state is SessionState.STOPPED
            assert not transport.registrations and effects == ["admitted"]
    finally:
        finish_read.set()
        await asyncio.gather(stopping, return_exceptions=True)
        await engine.shutdown()


@pytest.mark.asyncio
async def test_keyed_end_still_stops_the_attached_identity_when_discovery_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from agent_bridge.core_v2.reconciler import RegistrationReconciler
    from test_core_v2_actor import _FakeDriver, _SECRET_A, _extract_driver

    transport = _FakeVenueTransport()

    async def attach(*_args: object) -> _FakeDriver:
        return _FakeDriver()

    engine = SessionEngine(
        tmp_path / "engine.db", driver_factory=_extract_driver, reconciler=RegistrationReconciler(attach_fn=attach),
    )
    actor = engine.register_session(session_id="known-end", transport=transport, secret_hex=_SECRET_A)
    try:
        connected = await actor.ensure()
        assert connected.launch_id is not None and actor.driver is not None
        assert len(transport.registrations) == 1

        async def empty(_session_id: str) -> list[HostRegistration]:
            return []

        async def setup_not_yet(*_args: object, **_kwargs: object) -> bool:
            raise OSError("fixture: forward setup is pending")

        async def hold_drain() -> None:
            await asyncio.Event().wait()

        drain = asyncio.create_task(hold_drain())
        actor._drain_task = drain
        monkeypatch.setattr(transport, "list_registrations", empty)
        with monkeypatch.context() as patch:
            patch.setattr(transport, "stop_exact_host", setup_not_yet, raising=False)
            with pytest.raises(TransportUnavailableError, match="forward setup is pending"):
                await actor._stop_for_end(
                    dedup_key="known-end", launch_id=connected.launch_id, admit=lambda: None, require_incumbent=False,
                )
            pending = engine._store.get(scope="session:known-end", dedup_key="known-end")
            assert pending is not None and pending.status.value == "pending" and pending.result is None
            assert not transport.stops and actor.driver is not None
            assert not drain.done() and not actor._preserve_end_ownership

        async def close_not_yet() -> None:
            raise RuntimeError("fixture: incumbent close is pending after stop")

        with monkeypatch.context() as patch:
            patch.setattr(actor.driver, "close", close_not_yet, raising=False)
            with pytest.raises(TransportUnavailableError, match="incumbent close is pending"):
                await actor._stop_for_end(
                    dedup_key="known-end", launch_id=connected.launch_id, admit=lambda: None, require_incumbent=False,
                )
            pending = engine._store.get(scope="session:known-end", dedup_key="known-end")
            assert pending is not None and pending.status.value == "pending" and pending.result is not None
            assert not transport.registrations and drain.cancelled()

        async def confirm(_sid: str, reg: HostRegistration | None) -> bool:
            return reg is not None and reg.launch_id == connected.launch_id and not transport.registrations

        monkeypatch.setattr(transport, "confirm_end_absence", confirm, raising=False)
        snap = await actor._stop_for_end(dedup_key="known-end", launch_id=connected.launch_id, admit=lambda: None)
        assert snap.state is SessionState.STOPPED and not transport.registrations
        assert int(transport.stops) == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True])
async def test_keyed_end_retry_settles_an_unconfirmed_stop_without_stopping_again(tmp_path: Path, gone: bool) -> None:
    from agent_bridge.core_v2.engine import SessionEngine
    from test_core_v2_actor import _SECRET_A, _extract_driver

    original = HostRegistration("lost-stop-reply", "original-launch", 51000, 2000)

    class LostReply(_FakeVenueTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]]) -> bool:
            assert reg == original
            assert self.registrations
            await before_dispatch()
            self.stops += 1
            if gone:
                self.registrations.clear()
            return False

        async def confirm_end_absence(self, session_id: str, reg: HostRegistration | None) -> bool:
            return reg == original and session_id == original.session_id and not self.registrations

    transport = LostReply(registrations=[original])
    operations_db = tmp_path / "engine.db"
    engine = SessionEngine(operations_db, driver_factory=_extract_driver)
    actor = engine.register_session(
        session_id=original.session_id, transport=transport, secret_hex=_SECRET_A,
        launch_id=original.launch_id, initial_state=SessionState.DISCONNECTED,
    )
    try:
        with pytest.raises(TransportUnavailableError, match="stop was not confirmed"):
            await actor._stop_for_end(
                dedup_key="lost-reply", launch_id=original.launch_id, admit=lambda: None, require_incumbent=False,
            )
        receipt = engine._store.get(scope=f"session:{original.session_id}", dedup_key="lost-reply")
        assert receipt is not None and receipt.status.value == "pending"
        assert receipt.result is not None and receipt.result["attempted"]["host_pid"] == original.host_pid
        await engine.shutdown()
        engine = SessionEngine(operations_db, driver_factory=_extract_driver)
        actor = engine.register_session(
            session_id=original.session_id, transport=transport, secret_hex=_SECRET_A,
            launch_id=original.launch_id, initial_state=SessionState.DISCONNECTED,
        )
        if not gone:
            with pytest.raises(TransportUnavailableError, match="stop-unconfirmed"):
                await actor._stop_for_end(dedup_key="lost-reply", launch_id=original.launch_id, admit=lambda: None)
            assert transport.stops == 1
            transport.registrations.clear()
        settled = await actor._stop_for_end(dedup_key="lost-reply", launch_id=original.launch_id, admit=lambda: None)
        assert settled.state is SessionState.STOPPED and settled.launch_id is None and transport.stops == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "same", "unknown", "changed-profile", "late-profile", "missing-profile", "foreign-owner",
    "same-endpoint", "changed-host", "changed-cursor", "lost-owner",
    "changed-waiter", "slow-establishment", "slow-cleanup", "slow-export", "cleanup-retry",
    "cancelled-budget", "expired-budget", "unix-same", "unix-refusal", "queued-export", "slow-final-export", "late-host-cursor",
    "no-attachment-epoch", "detached-frontend", "replaced-frontend", "same-forward-object", "retire-queued-export",
    "retire-slow-tcp-probe", "retire-active-probe", "end-session-residue", "end-session-pending",
    "retire-spawning-probe", "rebound-client", "lost-owner-before-return",
])
async def test_readback_refuses_drift_and_returns_to_the_same_original_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner: _Runner, case: str,
) -> None:
    profile = GeneratedHostProfile("mesh-fixture", "a" * 64, _PROFILE)
    mesh = MeshSshTransport("mesh-fixture", generated=profile)
    replies = tmp_path / "child-replies"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _ACP, str(replies), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    auth = _auth()
    server = SessionHost(child, v2_auth=auth, lifetime_policy="acp", v2_attachment_evidence=case != "no-attachment-epoch")
    port = await server.serve()

    class Forward:
        calls = 0
        cancelled = 0

        async def establish(self) -> int:
            self.calls += 1
            return port

        async def cancel(self) -> None:
            self.cancelled += 1

    incumbent_forward = Forward()
    venue = DriverRemoteVenueTransport(
        mesh, venue_id="fixture", child_argv=(sys.executable,),
        forward_factory=None if case.startswith("unix-") else lambda *_: incumbent_forward,
    )
    venue.register_secret(auth.sid, auth.launch_id, auth.key.hex())
    mesh._identity = ("/fixture", "a" * 32)
    selected_profile, selected_mesh, selected_venue = profile, mesh, venue
    if case == "foreign-owner":
        selected_profile = GeneratedHostProfile(
            "other-fixture", "e" * 64, _PROFILE.replace(b"mesh-fixture", b"other-fixture"),
        )
        selected_mesh = MeshSshTransport("other-fixture", generated=selected_profile)
        selected_mesh._identity = mesh._identity
        selected_venue = DriverRemoteVenueTransport(
            selected_mesh, venue_id="other-fixture", child_argv=(sys.executable,),
        )
        selected_venue.register_secret(auth.sid, auth.launch_id, auth.key.hex())
    driver: AcpSessionDriver | None = None
    rebound: asyncio.subprocess.Process | None = None
    operations: OperationStore | None = None
    durable_registry: SessionRegistryStore | None = None
    prompt_task: asyncio.Task[object] | None = None
    opened = 0
    verified = 0
    inspected = 0
    closed = 0
    relay: asyncio.Server | None = None
    relay_connected = asyncio.Event()
    relay_done = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleanup_done = asyncio.Event()
    export_release = threading.Event()
    export_started = threading.Event()
    cursor_advanced = threading.Event()
    budget_cancel = threading.Event()
    pool_release = threading.Event()
    pool_busy: asyncio.Future[bool] | None = None
    fail_close = case in ("cleanup-retry", "retire-slow-tcp-probe", "end-session-residue", "end-session-pending")
    close_calls = 0
    generation = server._inspection_generation
    original_front = None

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        relay_connected.set()
        peer_reader, peer_writer = await asyncio.open_connection("127.0.0.1", port)

        async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                target.write(data)
                await target.drain()

        tasks = [asyncio.create_task(pump(reader, peer_writer)), asyncio.create_task(pump(peer_reader, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            peer_writer.close()
            await asyncio.gather(writer.wait_closed(), peer_writer.wait_closed(), return_exceptions=True)
            relay_done.set()

    async def unix_spawn(*args: str, **kwargs: object) -> object:
        nonlocal opened
        assert args[-1] == "mesh-fixture"
        if runner.processes:
            opened += 1
            if case == "unix-refusal":
                server._ack_cursor += 1
        runner.handler = proxy
        return await runner.spawn(*args[:-1], _ALIAS, **kwargs)

    if case.startswith("unix-"):
        monkeypatch.setattr(private_forward, "create_ssh_subprocess", unix_spawn)

    try:
        registration = HostRegistration(
            auth.sid, auth.launch_id, port, os.getpid(),
            int(process_start_ticks(os.getpid())), boot_id(),
        )
        incumbent = await mesh_profile.establish_owned_forward(venue, registration)
        incumbent_custody = tuple(mesh._forwards)
        host, local_port = tunnel_dial(incumbent)
        attachment = await far_side_client.open_attach(
            host, local_port, auth, _expected(port), last_acked=0, include_attachment=case != "no-attachment-epoch",
        )
        connected = ConnectedHost(registration, incumbent, attachment)
        driver = AcpSessionDriver(
            connected, AcpDriverConfig(str(tmp_path), acp_session_id="synthetic-session", auto_approve=False),
        )
        assert await driver.connect(adopt=True) == "synthetic-session"
        client = driver.acp_client
        assert type(client) is AcpClient
        if case == "rebound-client":
            rebound = await asyncio.create_subprocess_exec(
                sys.executable, "-c", _ACP, str(replies), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            assert rebound.stdout is not None and rebound.stdin is not None
            await client.start_streams(rebound.stdout, rebound.stdin)
            client.adopt_session("synthetic-session")
        if case != "unknown":
            async def prompt() -> object:
                return await client.send_prompt("proof")

            prompt_task = asyncio.create_task(prompt())

            async def expect_waiter() -> None:
                while (
                    client._pending_permission_future is None
                    or server.ack_cursor != server.max_seq or driver.last_acked != server.ack_cursor
                ):
                    await asyncio.sleep(.005)

            await asyncio.wait_for(expect_waiter(), 3)
        waiter = client._pending_permission_future
        original_front = server._front
        assert client.current_requests.snapshot(client).availability == "unknown"

        def export(alias: str, *, timeout: float) -> dict[str, object]:
            assert alias == selected_mesh.host_alias
            if case in ("queued-export", "retire-queued-export"):
                export_started.set()
            if case == "slow-export" or (case == "slow-final-export" and opened):
                assert 0 < timeout <= .4
                export_started.set()
                assert export_release.wait(3)
            if case == "missing-profile":
                raise TransportUnavailableError("missing fixture profile")
            if case == "late-host-cursor" and opened:
                cursor_advanced.set()
            return (GeneratedHostProfile("mesh-fixture", "b" * 64, _PROFILE)
                    if case == "changed-profile" or (case == "late-profile" and opened) else selected_profile).payload()

        async def verify(command: str, *, timeout: float) -> tuple[int, str, str]:
            nonlocal verified
            assert command == "true" and 0 < timeout <= 3
            verified += 1
            return 0, "", ""

        class Candidate:
            cleanup_pending = False

            async def establish(self) -> int:
                nonlocal opened, relay
                opened += 1
                if case in ("slow-establishment", "retire-spawning-probe"):
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cleanup_started.set()
                        await finish_cleanup.wait()
                        cleanup_done.set()
                        raise
                if case == "changed-host":
                    server._inspection_generation = "0" * 32
                elif case == "changed-cursor":
                    server._ack_cursor += 1
                elif case == "changed-waiter":
                    assert client._pending_permission_id is not None
                    client.resolve_permission(client._pending_permission_id, "allow")
                elif case == "lost-owner":
                    assert isinstance(incumbent, ForwardTunnel) and incumbent.on_close is not None
                    incumbent.on_close()
                elif case == "detached-frontend":
                    server._front = None
                elif case == "replaced-frontend":
                    server._attachment_epoch += 1
                if case == "same-endpoint":
                    return port
                relay_connected.clear()
                relay_done.clear()
                relay = await asyncio.start_server(proxy, "127.0.0.1", 0)
                return int(relay.sockets[0].getsockname()[1])

            async def cancel(self) -> None:
                nonlocal closed, fail_close, close_calls
                close_calls += 1
                if fail_close:
                    fail_close = False
                    raise OSError("fixture: candidate close refused")
                if case in ("slow-cleanup", "retire-slow-tcp-probe", "retire-active-probe",
                            "end-session-residue", "end-session-pending"):
                    cleanup_started.set()
                    await finish_cleanup.wait()
                    cleanup_done.set()
                closed += 1
                if case in ("same-endpoint", "slow-establishment", "retire-spawning-probe"):
                    return
                assert relay is not None
                relay.close()
                await relay.wait_closed()
                if relay_connected.is_set():
                    await asyncio.wait_for(relay_done.wait(), 2)

        class FixtureProbe(ForwardTunnel):
            def __init__(self) -> None:
                self.forward = Candidate()
                super().__init__(self.forward, "127.0.0.1", 0)

            async def establish(self) -> None:
                try:
                    self.local_port = await self.forward.establish()
                except BaseException:
                    await self.close()
                    raise

        original_inspection = server._inspection_snapshot

        def inspection() -> dict[str, object]:
            nonlocal inspected
            inspected += 1
            snapshot = original_inspection()
            if cursor_advanced.is_set():
                snapshot["max_seq"] = server.max_seq + 1
            return snapshot

        monkeypatch.setattr(server, "_inspection_snapshot", inspection)
        if not case.startswith("unix-"):
            monkeypatch.setattr(mesh_profile, "_new_private_tunnel", lambda *_: FixtureProbe())
        if case == "same-forward-object":
            class SharedForward:
                async def establish(self) -> int:
                    return await incumbent_forward.establish()

                async def cancel(self) -> None:
                    await incumbent_forward.cancel()

            monkeypatch.setattr(venue, "_forward_factory", lambda *_: SharedForward())
        monkeypatch.setattr(readback, "_read_owner_export", export)
        monkeypatch.setattr(selected_mesh, "run", verify)
        if case == "lost-owner-before-return":
            within = venue._readback_cleanup.within

            async def finish_read_then_lose_owner(operation: Awaitable[Any], timeout: float) -> Any:
                result = await within(operation, timeout)
                venue._admitted_generated_forwards.pop(id(incumbent))
                return result

            monkeypatch.setattr(venue._readback_cleanup, "within", finish_read_then_lose_owner)
        if case in ("queued-export", "retire-queued-export"):
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            pool_busy = loop.run_in_executor(None, pool_release.wait, 4)
        if case in ("same", "unix-same", "same-forward-object"):
            result = await readback.readback_hosted_connection(venue, driver, Deadline(3))
            found = client.current_requests.hosted_waiter(client)
            assert found is not None and result.occurrence == found[1] and found[0] is waiter
            assert result.acp_session_id == "synthetic-session"
            assert result.last_acked == server.ack_cursor == driver.last_acked
        elif case in ("retire-active-probe", "retire-spawning-probe"):
            config_name = mesh.ssh_config().config_file
            assert config_name is not None
            config_path = Path(config_name)
            probing = asyncio.create_task(readback.readback_hosted_connection(venue, driver, Deadline(3)))
            if case == "retire-active-probe":
                await asyncio.wait_for(cleanup_started.wait(), 1)
            else:
                async def expect_spawn() -> None:
                    while not opened:
                        await asyncio.sleep(.005)

                await asyncio.wait_for(expect_spawn(), 1)
            monkeypatch.setattr(deferred_cleanup, "CLOSE_TIMEOUT", .04)
            with pytest.raises(TransportUnavailableError, match="generated-forward-cleanup-pending"):
                await asyncio.wait_for(venue.aclose(), 1)
            assert venue._readback_probe_lock.locked() and registration.session_id not in venue._cleanup_locks
            assert not cleanup_done.is_set() and close_calls == int(case == "retire-active-probe")
            assert config_path.is_file()
            assert venue._close_task is not None and venue._close_task.done()
            finish_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await probing
            await asyncio.wait_for(venue.aclose(), 1)
            assert cleanup_done.is_set() and close_calls == 1 and not config_path.exists()
        elif case == "retire-queued-export":
            probing = asyncio.create_task(readback.readback_hosted_connection(venue, driver, Deadline(3)))

            async def expect_queued() -> None:
                while not venue._readback_export_lock.locked():
                    await asyncio.sleep(.005)

            await asyncio.wait_for(expect_queued(), 1)
            await venue.aclose()
            with pytest.raises(asyncio.CancelledError):
                await probing
        else:
            with pytest.raises(TransportUnavailableError, match="hosted-"):
                budget = .4 if case.startswith("slow-") or case == "queued-export" else 3.0
                if case == "cancelled-budget":
                    budget_cancel.set()
                if case == "expired-budget":
                    budget = .00001
                deadline = Deadline(budget, cancelled=budget_cancel)
                if case == "expired-budget":
                    await asyncio.sleep(.01)
                await asyncio.wait_for(readback.readback_hosted_connection(selected_venue, driver, deadline), 1.5)
        if case in ("slow-establishment", "slow-cleanup"):
            await asyncio.wait_for(cleanup_started.wait(), 2)
            assert venue._readback_probe_lock.locked()
            ordinary = venue._borrow_cleanup_lock(registration.session_id)
            try:
                await asyncio.wait_for(ordinary.acquire(), .1)
                ordinary.release()
            finally:
                venue._release_cleanup_lock(registration.session_id)
            assert not cleanup_done.is_set() and venue._readback_cleanup.pending == 1
            finish_cleanup.set()
            await asyncio.wait_for(cleanup_done.wait(), 2)
            async with venue._readback_probe_lock:
                pass
        if case in ("slow-export", "slow-final-export"):
            assert export_started.is_set() and registration.session_id not in venue._cleanup_locks
            assert venue._readback_export_lock.locked()
            assert venue._readback_cleanup.pending == 1
            free_lock = venue._borrow_cleanup_lock(registration.session_id)
            try:
                await asyncio.wait_for(free_lock.acquire(), .1)
                free_lock.release()
            finally:
                venue._release_cleanup_lock(registration.session_id)
            export_release.set()
            async with venue._readback_export_lock:
                pass
            if case == "slow-final-export":
                async with venue._readback_probe_lock:
                    pass
        if pool_busy is not None:
            pool_release.set()
            await pool_busy
            await asyncio.get_running_loop().run_in_executor(None, lambda: None)
            async with venue._readback_export_lock:
                assert not export_started.is_set()
        if case == "retire-slow-tcp-probe":
            assert close_calls == 1 and len(venue._retained_readback_tunnels) == 1
            monkeypatch.setattr(deferred_cleanup, "CLOSE_TIMEOUT", .04)
            with pytest.raises(TransportUnavailableError, match="generated-forward-cleanup-pending"):
                await asyncio.wait_for(venue.aclose(), 1)
            assert cleanup_started.is_set() and not cleanup_done.is_set() and close_calls == 2
            with pytest.raises(TransportUnavailableError, match="generated-forward-cleanup-pending"):
                await asyncio.wait_for(venue.aclose(), 1)
            assert close_calls == 2
            finish_cleanup.set()
            await asyncio.wait_for(cleanup_done.wait(), 1)
            assert venue._readback_cleanup._retirement is not None
            await asyncio.wait_for(asyncio.shield(venue._readback_cleanup._retirement), 1)
            assert close_calls == 2 and not venue._retained_readback_tunnels
        if case in ("end-session-residue", "end-session-pending"):
            from types import SimpleNamespace

            from agent_bridge.core_v2 import end_observer
            from agent_bridge.core_v2.facade import CoreV2SessionFacade
            from agent_bridge.core_v2.facade_prompts import _TurnHandle
            from agent_bridge.core_v2.session_lineage import last_launch
            from agent_bridge.session_manager import SessionBusyError

            assert close_calls == 1 and len(venue._retained_readback_tunnels) == 1
            sid = registration.session_id
            facade = object.__new__(CoreV2SessionFacade)
            object.__setattr__(facade, "_legacy", SimpleNamespace())
            facade._transports = {sid: venue}
            facade._closed = False
            facade._drain_tasks = set()
            facade._handoffs_in_progress = set()
            operations = OperationStore(tmp_path / "end-operations.db")
            store = operations
            coordinator = AsyncOperationCoordinator(store)
            durable_registry = SessionRegistryStore(tmp_path / "end-registry.db")
            registry = durable_registry
            persisted = registry.upsert(
                session_id=sid, venue_id=venue.venue_id, secret_hex="fixture", cwd=str(tmp_path),
                state=SessionState.IDLE, launch_id=registration.launch_id,
            )
            registry.upsert(
                session_id=sid, venue_id=venue.venue_id, secret_hex="fixture", cwd=str(tmp_path),
                state=SessionState.IDLE, launch_id=registration.launch_id,
            )
            assert last_launch(registry, sid) == registration.launch_id
            record = SimpleNamespace(
                session_id=sid, venue_id=venue.venue_id, launch_id=registration.launch_id, state=SessionState.IDLE,
                background_recovery_enabled=True, created_at=persisted.created_at, acp_session_id="synthetic-session",
                exact_end_phase=None,
            )
            stopped = SessionSnapshot(sid, venue.venue_id, SessionState.STOPPED, None, 0, 0, None)
            snapshot = SessionSnapshot(sid, venue.venue_id, SessionState.IDLE, registration.launch_id, 0, 0, None)
            actor = SimpleNamespace(
                session_id=sid, snapshot=lambda: snapshot, is_stopping=False, is_starting=False,
                driver=None, _confirmed_stopped=False,
                _registration=None, _driver=None, _launch_id=registration.launch_id, _ensure_lock=asyncio.Lock(),
                last_reattach_absent=False,
            )
            actor_model = cast(_SessionActorLifecycleMixin, actor)
            actor._require_unbound_end = lambda: _SessionActorLifecycleMixin._require_unbound_end(actor_model)
            actor._list_end_registrations = lambda: _SessionActorLifecycleMixin._list_end_registrations(actor_model)
            actor._verify_unbound_end_absence = (
                lambda **options: _SessionActorLifecycleMixin._verify_unbound_end_absence(actor_model, **options)
            )
            async def absent(_sid: str) -> list[HostRegistration]:
                return []

            actor._transport = SimpleNamespace(venue_id=venue.venue_id, list_registrations_for_end=absent)
            mesh._generated_identity = ("/fixture", "a" * 32)
            venue._remote_dir = "/fixture/host-cache"
            venue.end_observer = end_observer.ObserverBundle("fixture.pyz", 10, "b" * 64)

            async def verify_bundle(reader: DriverRemoteVenueTransport, *_args: object) -> str:
                assert reader._transport is not mesh and reader._transport._generated_identity == mesh._generated_identity
                return "MATCH"

            async def list_at_retirement(
                reader: DriverRemoteVenueTransport, _bundle: str, session_id: str, *, require_complete: bool,
            ) -> list[HostRegistration]:
                assert reader._transport is not mesh and require_complete
                return cast(list[HostRegistration], await actor._transport.list_registrations_for_end(session_id))

            monkeypatch.setattr(DriverRemoteVenueTransport, "_verify_remote_bundle", verify_bundle)
            monkeypatch.setattr(end_observer, "list_verified_bundle", list_at_retirement)
            managed_queue: list[str] = []
            legacy_queue: list[str] = []
            admitted_queue: list[str] = []
            turn = _TurnHandle(turn_index=1, generation=7, dispatched=True)
            facade._turn_handles = {sid: turn}
            facade._turn_generations = {sid: 7}
            facade._reattach_pending = set()
            facade._adopted_hosts = set()

            def clear(queue: list[str]) -> int:
                count = len(queue)
                queue.clear()
                return count

            monkeypatch.setattr(facade, "_resolve_v2_record", lambda _: record, raising=False)
            monkeypatch.setattr(facade, "_require_record", lambda _: record, raising=False)
            monkeypatch.setattr(facade, "_view_from_record", lambda _, **_options: SimpleNamespace(), raising=False)
            monkeypatch.setattr(facade, "_turn_lock_for", lambda _: asyncio.Lock(), raising=False)
            monkeypatch.setattr(facade, "_registry", SimpleNamespace(
                _conn=registry._conn, _lock=registry._lock,
                turn_retirement_gate=registry.turn_retirement_gate,
                get=registry.get,
                clear_pending_prompts=lambda _: clear(managed_queue),
                count_pending_prompts=lambda _: len(managed_queue),
                peek_next_admitted_turn=lambda _: next(iter(admitted_queue), None),
                list_pending_receipt_turns=lambda _: [],
            ), raising=False)
            monkeypatch.setattr(facade, "_clear_legacy_managed_queue", lambda _: clear(legacy_queue), raising=False)
            monkeypatch.setattr(facade, "_oldest_legacy_managed_created_at", lambda _, strict=False: None, raising=False)
            monkeypatch.setattr(facade, "_has_active_turn_task", lambda _: False, raising=False)
            monkeypatch.setattr(facade, "_active_async_busy_items", lambda *_args, **_kwargs: [], raising=False)
            monkeypatch.setattr(facade, "_reconcile_pending_receipt_turns", lambda _, **_kw: None, raising=False)
            reconciler = RegistrationReconciler()
            monkeypatch.setattr(facade, "_engine", SimpleNamespace(
                get_actor=lambda _: actor, _coordinator=coordinator, _reconciler=reconciler,
            ), raising=False)
            monkeypatch.setattr(facade, "_is_draining", lambda: False, raising=False)
            async def no_resume(*args: object, **kwargs: object) -> None:
                pytest.fail("resume started while end still held readback cleanup")

            monkeypatch.setattr(facade, "_execute_resume_v2", no_resume, raising=False)

            def persist_stopped(
                snap: SessionSnapshot, *, background_recovery_enabled: bool | None = None, preserve_ownership: bool = False,
            ) -> None:
                assert snap.state is not SessionState.STOPPED or preserve_ownership
                record.state, record.launch_id = snap.state, snap.launch_id
                if background_recovery_enabled is not None:
                    record.background_recovery_enabled = background_recovery_enabled
                registry.update_runtime(
                    sid, state=snap.state, launch_id=snap.launch_id, last_acked=snap.last_acked,
                    background_recovery_enabled=background_recovery_enabled,
                )

            monkeypatch.setattr(facade, "_sync_record", persist_stopped, raising=False)

            async def current_actor(_record: object) -> object:
                return actor

            monkeypatch.setattr(facade, "_ensure_actor_for_record", current_actor, raising=False)

            async def stop(*args: object, **kwargs: object) -> None:
                nonlocal snapshot
                assert kwargs["dedup_key"] == "end-request" and kwargs["_require_end_stop"] is True
                if snapshot.launch_id != registration.launch_id:
                    pytest.fail("stale keyed end reached stop and its turn effects")
                assert close_calls == 1
                store.acquire(
                    scope=f"session:{sid}", dedup_key="end-request", kind="end-stop",
                    payload={"launch_id": registration.launch_id},
                )
                store.complete(scope=f"session:{sid}", dedup_key="end-request", result={"state": "stopped"})
                # The mock stops the facade only; the original observation fixture still owns its stream.
                for close in incumbent_custody:
                    mesh._forwards.discard(close)
                snapshot = stopped
                actor._confirmed_stopped = True
                actor._launch_id = None

            class RemovalReached(Exception):
                pass

            from agent_bridge.core_v2 import end_retirement_worker

            commit_end = end_retirement_worker._retire_in_worker

            async def at_removal(*args: object, **kwargs: object) -> None:
                assert facade._transports[sid] is venue
                assert close_calls == 2 and not venue._retained_readback_tunnels
                assert facade._is_stopping(sid)
                assert sid not in facade._queued_resume_intents() and sid not in facade._queued_resume_tasks()
                raise RemovalReached

            monkeypatch.setattr(facade, "stop_session", stop, raising=False)
            monkeypatch.setattr(end_retirement_worker, "_retire_in_worker", at_removal)
            if case == "end-session-pending":
                monkeypatch.setattr(deferred_cleanup, "CLOSE_TIMEOUT", .15)
            ending = asyncio.create_task(facade.end_session(sid, force=True, dedup_key="end-request"))
            try:
                await asyncio.wait_for(cleanup_started.wait(), 1)
                queued = await facade.resume_session(sid)
                resume = facade._queued_resume_tasks()[sid]
                await asyncio.sleep(0)
                assert queued.resume_queued and not ending.done() and not resume.done()
                if case == "end-session-pending":
                    with pytest.raises(TransportUnavailableError, match="hosted-forward-cleanup-pending"):
                        await ending
                    assert facade._transports[sid] is venue and not cleanup_done.is_set()
                    assert record.state is SessionState.STOPPED and not record.background_recovery_enabled
                    with pytest.raises(ConnectionError):
                        await venue._readback_cleanup.within(asyncio.sleep(0), .1)
                    finish_cleanup.set()
                    retained = DirectTunnel("127.0.0.1", port)
                    venue._retain_tunnel(sid, retained)
                    async with mesh_profile.drain_venue_readbacks(venue, sid):
                        assert retained.closed and sid not in venue._unclosed_tunnels
                    assert await venue._readback_cleanup.within(asyncio.sleep(0, result=True), .1)
                    snapshot = SessionSnapshot(sid, venue.venue_id, SessionState.IDLE, "replacement-launch", 0, 0, None)
                    record.state, record.launch_id = snapshot.state, snapshot.launch_id
                    deletes: list[tuple[str, bool]] = []

                    def delete(session_id: str, *, release_ownership: bool, **kwargs: object) -> None:
                        deletes.append((session_id, release_ownership))
                        raise OSError("fixture: legacy deletion failed")

                    monkeypatch.setattr(facade, "_legacy_db", lambda: SimpleNamespace(delete_session=delete), raising=False)
                    managed_queue.append("replacement managed prompt")
                    legacy_queue.append("replacement legacy prompt")
                    with pytest.raises(TransportUnavailableError, match="session-end-launch-changed"):
                        await facade.end_session(sid, force=True, dedup_key="end-request")
                    with pytest.raises(TransportUnavailableError, match="session-end-launch-changed"):
                        await CoreV2SessionFacade.stop_session(
                            facade, sid, force=True, reap_host=True, dedup_key="end-request", _require_end_stop=True,
                        )
                    with pytest.raises(TransportUnavailableError, match="session-end-launch-changed"):
                        await facade._retire_ended_session(sid, stopped, native=True)
                    assert not deletes
                    assert managed_queue == ["replacement managed prompt"] and legacy_queue == ["replacement legacy prompt"]
                    assert facade._turn_generations[sid] == 7 and not turn.interrupted
                    target_scope = f"end-target:session:{sid}"
                    original_target = {
                        "launch_id": registration.launch_id, "lineage": registration.launch_id,
                        "created_at": record.created_at,
                    }
                    binding = store.bind_end_target(scope=target_scope, dedup_key="pending-end", target=original_target)
                    assert binding.result == original_target and binding.status.value == "succeeded"
                    store.acquire(
                        scope=f"session:{sid}", dedup_key="pending-end", kind="end-stop",
                        payload={"launch_id": registration.launch_id},
                    )
                    with pytest.raises(TransportUnavailableError, match="session-end-launch-changed"):
                        await facade.end_session(sid, force=True, dedup_key="pending-end")
                    assert managed_queue == ["replacement managed prompt"] and legacy_queue == ["replacement legacy prompt"]
                    assert facade._transports[sid] is venue and id(facade._require_record(sid)) == id(record)
                    assert actor.snapshot() == snapshot and record.launch_id == "replacement-launch"
                    snapshot = stopped
                    record.state, record.launch_id = SessionState.STOPPED, None
                    entered, continue_start = asyncio.Event(), asyncio.Event()

                    async def held_start() -> None:
                        stop_sequence = facade._stop_seqs().get(sid, 0)
                        with facade._starting_scope(sid, expected_stop_seq=stop_sequence):
                            entered.set()
                            await continue_start.wait()
                            facade._check_resume_stop_fence(sid, stop_sequence)

                    starting = asyncio.create_task(held_start())
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        with pytest.raises(TransportUnavailableError, match="session-end-launch-changed"):
                            await facade.end_session(sid, force=True, dedup_key="end-request")
                        assert not starting.done() and facade._is_starting(sid)
                        assert managed_queue == ["replacement managed prompt"] and legacy_queue == ["replacement legacy prompt"]
                        assert facade._turn_generations[sid] == 7 and not turn.interrupted
                    finally:
                        continue_start.set()
                        await starting
                    record.state, record.launch_id = SessionState.IDLE, registration.launch_id
                    with monkeypatch.context() as patch:
                        patch.setattr(facade, "_active_async_busy_items", lambda *_a, **_kw: ["active_turn"])
                        with pytest.raises(SessionBusyError, match="active_turn"):
                            await facade.end_session(sid, dedup_key="end-request")
                    assert managed_queue == ["replacement managed prompt"]
                    managed_queue.clear()
                    admitted_queue.append("retained admitted turn")
                    with pytest.raises(SessionBusyError):
                        await facade.end_session_if_idle(sid, dedup_key="end-request")
                    assert admitted_queue == ["retained admitted turn"] and facade._transports[sid] is venue
                    actor._launch_id, actor._state = registration.launch_id, SessionState.DISCONNECTED
                    actor.snapshot = lambda: SessionSnapshot(sid, venue.venue_id, actor._state, actor._launch_id, 0, 0, None)
                    actor._stop_lock = asyncio.Lock()
                    actor._reconcile_ended_launch = lambda launch: _SessionActorLifecycleMixin._reconcile_ended_launch(
                        cast(_SessionActorLifecycleMixin, actor), launch,
                    )

                    actor._transport = SimpleNamespace(list_registrations_for_end=absent)
                    with pytest.raises(RemovalReached):
                        await facade.end_session(sid, force=True, dedup_key="end-request")
                    assert actor._launch_id is None and actor._state is SessionState.STOPPED
                    actor.snapshot = lambda: snapshot
                    assert record.state is SessionState.STOPPED and record.launch_id is None

                    async def unpersisted_replacement(_sid: str) -> list[HostRegistration]:
                        return [HostRegistration(sid, "unpersisted-later-launch", 51000, 2)]

                    actor._transport = SimpleNamespace(list_registrations_for_end=unpersisted_replacement)
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="end-request")
                    assert not deletes and facade._transports[sid] is venue
                    absence_reads = 0

                    async def replacement_at_retirement(session_id: str) -> list[HostRegistration]:
                        nonlocal absence_reads
                        absence_reads += 1
                        return [] if absence_reads == 1 else await unpersisted_replacement(session_id)

                    actor._transport = SimpleNamespace(list_registrations_for_end=replacement_at_retirement)
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="end-request")
                    assert absence_reads == 2 and not deletes and facade._transports[sid] is venue
                    actor._transport = SimpleNamespace(list_registrations_for_end=absent)
                    facade._engine._store = store
                    monkeypatch.setattr(end_retirement_worker, "_retire_in_worker", commit_end)

                    class RetainedAttach(DirectTunnel):
                        still_open = True

                        async def close(self) -> None:
                            if self.still_open:
                                raise OSError("fixture: failed attach forward still open")
                            await super().close()

                    attach_forward = RetainedAttach("127.0.0.1", port)
                    reconciler._retain_tunnel(sid, attach_forward)
                    with pytest.raises(RuntimeError, match="native_end_unconfirmed") as refused:
                        await facade._retire_ended_session(sid, stopped, native=True)
                    assert str(refused.value.__cause__) == "hosted-forward-cleanup-pending"
                    assert not deletes and not attach_forward.closed
                    attach_forward.still_open = False
                    with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
                        await facade._retire_ended_session(sid, stopped, native=True)
                    assert attach_forward.closed and deletes == [(sid, True)] and facade._transports[sid] is venue
                    registry.upsert(
                        session_id=sid, venue_id=venue.venue_id, secret_hex="fixture", cwd=str(tmp_path),
                        state=SessionState.IDLE, launch_id="replacement-launch",
                    )
                    assert last_launch(registry, sid) == "replacement-launch"
                    registry.update_runtime(sid, state=SessionState.STOPPED, launch_id=None, last_acked=0)
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="end-request")
                    assert facade._transports[sid] is venue and deletes == [(sid, True)]
                    actor._confirmed_stopped = False
                    birth = HostRegistration(sid, "replacement-launch", 0, 2000, 23, "fixture-boot", "pid:[40]")
                    registry._conn.execute(
                        "INSERT INTO v2_verified_launch_births VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (sid, birth.launch_id, record.created_at, venue.venue_id,
                         birth.host_pid, birth.host_start_ticks, birth.boot_id, birth.pidns),
                    )

                    async def confirm_retained(session_id: str, original: HostRegistration) -> bool:
                        return session_id == sid and original == birth

                    actor._transport.confirm_end_absence = confirm_retained
                    assert await facade._require_current_end_replay(
                        sid, "fresh-confirmed-absence", require_known_target=True,
                    ) is None
                    absent_binding = store.get(scope=target_scope, dedup_key="fresh-confirmed-absence")
                    assert absent_binding is not None and absent_binding.result == {
                        "launch_id": None, "lineage": "replacement-launch", "created_at": record.created_at,
                    }

                    actor._confirmed_stopped = False
                    record.state = SessionState.DISCONNECTED
                    snapshot = SessionSnapshot(sid, venue.venue_id, SessionState.DISCONNECTED, None, 0, 0, None)
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="unknown-launch")
                    unknown_binding = store.get(scope=target_scope, dedup_key="unknown-launch")
                    assert unknown_binding is not None and unknown_binding.result == {
                        "launch_id": None, "lineage": "replacement-launch", "created_at": record.created_at,
                    }
                    store.acquire(
                        scope=f"session:{sid}", dedup_key="unknown-launch", kind="end-stop", payload={"launch_id": None},
                    )
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="unknown-launch")
                    assert admitted_queue == ["retained admitted turn"] and facade._transports[sid] is venue
                    actor._confirmed_stopped = True
                    snapshot = stopped
                    actor._registration, actor._driver, actor._launch_id = None, None, None
                    actor._ensure_lock = asyncio.Lock()
                    later = HostRegistration(sid, "later-unbound-launch", 51000, 2000)
                    seen: list[HostRegistration] = []

                    async def list_later(_sid: str) -> list[HostRegistration]:
                        seen.append(later)
                        return [later]

                    actor._transport = SimpleNamespace(list_registrations_for_end=list_later)
                    managed_queue.append("later managed prompt")
                    legacy_queue.append("later legacy prompt")
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session(sid, force=True, dedup_key="unknown-launch")
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await CoreV2SessionFacade.stop_session(
                            facade, sid, force=True, reap_host=True, dedup_key="unknown-launch", _require_end_stop=True,
                        )
                    assert seen == [later, later] and facade._transports[sid] is venue
                    assert managed_queue == ["later managed prompt"] and legacy_queue == [
                        "replacement legacy prompt", "later legacy prompt",
                    ]
                    assert facade._turn_generations[sid] == 7 and not turn.interrupted
                    busy_now: list[str] = []

                    async def concurrent_work(*_args: object, **_kwargs: object) -> None:
                        busy_now.append("pending_interaction")

                    def pending_activity(*_args: object, include_in_flight: bool = False, **_kwargs: object) -> list[str]:
                        return list(busy_now) if include_in_flight else []

                    with monkeypatch.context() as patch:
                        patch.setattr(facade, "_require_current_end_replay", concurrent_work)
                        patch.setattr(facade, "_active_async_busy_items", pending_activity)
                        facade._reattach_pending = set()
                        with pytest.raises(SessionBusyError, match="pending_interaction"):
                            await CoreV2SessionFacade.stop_session(
                                facade, sid, reap_host=True, dedup_key="fresh-end", _require_end_stop=True,
                            )
                    assert managed_queue == ["later managed prompt"] and not turn.interrupted

                    managed_queue.clear()
                    admitted_queue.clear()
                    legacy_queue.clear()
                    record.state = SessionState.DISCONNECTED
                    facade._adopted_hosts = set()
                    facade._reattach_pending = set()

                    async def rediscover(*, passive: bool) -> object:
                        nonlocal snapshot
                        pytest.fail("A keyed end cannot obtain an observer by opening a new attachment")

                    async def adopt(*_args: object, **_kwargs: object) -> None:
                        facade._adopted_hosts.discard(sid)

                    async def no_inflight(*_args: object) -> bool:
                        return False

                    async def stop_rediscovered(
                        *, dedup_key: str, launch_id: str | None, admit: Callable[[], None], if_idle: bool,
                        on_stop: Callable[[], None] | None, require_incumbent: bool, absence_only: bool, internal: bool,
                        retain_assignment: Callable[[], Awaitable[int]],
                        withdraw_assignment: Callable[[int], Awaitable[None]],
                    ) -> SessionSnapshot:
                        nonlocal snapshot
                        assert if_idle and launch_id == "rediscovered" and on_stop is None and require_incumbent
                        assert not absence_only and not internal
                        admit()
                        with OperationStore(tmp_path / "end-operations.db") as reopened:
                            receipt = reopened.get(scope=target_scope, dedup_key=dedup_key)
                            assert receipt is not None and receipt.status.value == "succeeded"
                            assert receipt.result == {
                                "launch_id": "rediscovered", "lineage": "rediscovered", "created_at": record.created_at,
                            }
                        snapshot = stopped
                        actor._launch_id, actor.driver = None, None
                        actor._transport = SimpleNamespace(list_registrations_for_end=absent)
                        return stopped

                    actor.try_reattach, actor._stop_for_end = rediscover, stop_rediscovered
                    monkeypatch.setattr(facade, "_adopt_if_reattached", adopt, raising=False)
                    monkeypatch.setattr(facade, "_is_adopted_turn_live", no_inflight, raising=False)

                    async def observe_removal(*args: object, **kwargs: object) -> None:
                        raise RemovalReached

                    monkeypatch.setattr(end_retirement_worker, "_retire_in_worker", observe_removal)
                    with pytest.raises(SessionBusyError, match="hosted_activity_unavailable"):
                        await facade.end_session_if_idle(sid, dedup_key="rediscovered-end")
                    snapshot = SessionSnapshot(sid, venue.venue_id, SessionState.IDLE, "rediscovered", 0, 0, None)
                    actor._launch_id, actor.driver = snapshot.launch_id, object()
                    persist_stopped(snapshot)
                    with pytest.raises(TransportUnavailableError, match="session-end-target-unconfirmed"):
                        await facade.end_session_if_idle(sid, dedup_key="rediscovered-end")
                    with pytest.raises(RemovalReached):
                        await facade.end_session_if_idle(sid, dedup_key="rediscovered-end-current")

                    record.state, record.launch_id = SessionState.IDLE, "zero-turn-launch"
                    record.venue_id, record.turn_count, record.updated_at = "local-fixture", 0, 0.0
                    registry.update_runtime(sid, state=record.state, launch_id=record.launch_id, last_acked=0)
                    snapshot = SessionSnapshot(sid, venue.venue_id, SessionState.IDLE, record.launch_id, 0, 0, None)
                    actor.driver = object()
                    facade._legacy._idle_reap_ttl_seconds = 1.0
                    monkeypatch.setattr(facade, "_peek_subscriber_state", lambda _: None, raising=False)
                    monkeypatch.setattr(facade._registry, "list_all", lambda: [record], raising=False)
                    monkeypatch.setattr(facade._registry, "get", lambda _: record, raising=False)

                    async def stop_for_reaper(
                        *, dedup_key: str, launch_id: str | None, admit: Callable[[], None], if_idle: bool,
                        on_stop: Callable[[], None] | None, require_incumbent: bool, absence_only: bool, internal: bool,
                        retain_assignment: Callable[[], Awaitable[int]],
                        withdraw_assignment: Callable[[int], Awaitable[None]],
                    ) -> SessionSnapshot:
                        nonlocal snapshot
                        assert dedup_key.startswith("idle-retire:") and launch_id == "zero-turn-launch"
                        assert if_idle and on_stop is None and require_incumbent and not absence_only and not internal
                        admit()
                        actor.driver, snapshot = None, stopped
                        return stopped

                    async def remove_for_reaper(*_args: object, **_kwargs: object) -> tuple[object, bool]:
                        assert record.state is SessionState.STOPPED
                        return object(), False

                    actor._stop_for_end = stop_for_reaper
                    monkeypatch.setattr(end_retirement_worker, "remove_ended_session", remove_for_reaper)
                    assert await facade.sweep_idle_sessions(now=100.0) == 1
                else:
                    finish_cleanup.set()
                    with pytest.raises(RemovalReached):
                        await ending
                with pytest.raises(asyncio.CancelledError):
                    await resume
            finally:
                finish_cleanup.set()
                await asyncio.gather(ending, return_exceptions=True)
        if case == "cleanup-retry":
            assert not venue._unclosed_tunnels and len(venue._retained_readback_tunnels) == 1 and closed == 0

            class Unrelated(DirectTunnel):
                async def close(self) -> None:
                    pytest.fail("readback attempted to close an unrelated retained forward")

            unrelated = Unrelated("127.0.0.1", port)
            venue._retain_tunnel(registration.session_id, unrelated)
            try:
                with pytest.raises(TransportUnavailableError, match="hosted-forward-unqualified"):
                    await readback.readback_hosted_connection(venue, driver, Deadline(3))
                assert venue._unclosed_tunnels[registration.session_id] == [unrelated] and closed == 1
            finally:
                venue._unclosed_tunnels.pop(registration.session_id, None)
            result = await readback.readback_hosted_connection(venue, driver, Deadline(3))
            assert result.last_acked == server.ack_cursor != 0
            assert not venue._unclosed_tunnels and not venue._retained_readback_tunnels
        if case.startswith("unix-"):
            assert len(runner.processes) == 2
            assert runner.processes[0].path.is_socket() and not runner.processes[1].path.exists()
            assert runner.processes[0].returncode is None and runner.processes[1].returncode == 0
        expected = 0 if case in (
            "unknown", "changed-profile", "missing-profile", "foreign-owner", "slow-export",
            "cancelled-budget", "expired-budget", "queued-export", "retire-queued-export", "no-attachment-epoch",
            "rebound-client",
        ) else 2 if case == "cleanup-retry" else 1
        assert opened == expected and verified == expected + int(case == "cleanup-retry")
        assert incumbent_forward.calls == int(not case.startswith("unix-"))
        assert incumbent_forward.cancelled == int(case.startswith("retire-"))
        assert closed == opened - int(
            case.startswith("unix-"),
        )
        assert inspected == opened - int(case in (
            "same-endpoint", "changed-host", "slow-establishment", "retire-spawning-probe",
            "changed-waiter", "lost-owner", "late-profile", "slow-final-export",
        ))
        assert driver.acp_client is client and driver._connected is connected
        assert connected.tunnel is incumbent and connected.attachment is attachment
        if case == "detached-frontend":
            server._front = original_front
        assert server._front is not None and not server._front.closed
        if waiter is not None and case != "changed-waiter":
            assert waiter is client._pending_permission_future and not waiter.done()
            assert not replies.exists() and client._pending_permission_id is not None
            assert client.resolve_permission(client._pending_permission_id, "allow")
        if prompt_task is not None:
            await asyncio.wait_for(prompt_task, 3)
            assert [json.loads(line)["id"] for line in replies.read_text().splitlines()] == ["original-permission"]
    finally:
        finish_cleanup.set()
        export_release.set()
        pool_release.set()
        if case == "detached-frontend" and server._front is None:
            server._front = original_front
        server._inspection_generation = generation
        if relay is not None:
            relay.close()
            await relay.wait_closed()
        if prompt_task is not None:
            prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)
        async def reap(process: asyncio.subprocess.Process) -> None:
            if process.returncode is None:
                process.kill()
            await asyncio.wait_for(process.communicate(), 3)

        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(reap, child)
            if operations is not None:
                cleanup.callback(operations.close)
            if durable_registry is not None:
                cleanup.callback(durable_registry.close)
            if rebound is not None:
                cleanup.push_async_callback(reap, rebound)
            cleanup.push_async_callback(server.close)
            cleanup.push_async_callback(venue.aclose)
            if selected_venue is not venue:
                cleanup.push_async_callback(selected_venue.aclose)
            if driver is not None:
                cleanup.push_async_callback(driver.close)
