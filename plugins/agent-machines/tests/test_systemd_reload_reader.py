"""Inert global-reload protocol controls, not native systemd qualification."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import sys

import pytest

from agent_machines import systemd_manager_reader as reader
from agent_machines import systemd_reload_reader as reload_reader

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, MessageFlag, Variant

from .test_systemd_manager_reader import BUS_PATH, OWNER, PATHS
from .test_systemd_referenced_reader import NAMES, ReferencedBus


class ReloadBus(ReferencedBus):
    def __init__(self) -> None:
        super().__init__()
        self.handlers: list[Callable[[Message], None]] = []
        self.events: tuple[object, ...] = (True, False)
        self.reload_entered = asyncio.Event()
        self.reload_gate: asyncio.Event | None = None
        self.subscribed = False
        self.subscribe_entered = asyncio.Event()
        self.subscribe_gate: asyncio.Event | None = None

    def add_message_handler(self, handler: Callable[[Message], None]) -> None:
        self.handlers.append(handler)

    def emit(self, event: object) -> None:
        message = Message.new_signal(
            reader._MANAGER_PATH, reader._MANAGER_INTERFACE, "Reloading", "b", [False],
        )
        message.sender = OWNER
        if event == "wrong-owner":
            message.sender = ":1.99"
        elif event == "wrong-path":
            message.path = "/example/foreign"
        elif event == "wrong-interface":
            message.interface = "example.Foreign"
        elif event == "wrong-member":
            message.member = "Other"
        elif event == "signature":
            message.signature = "s"
        elif event == "body":
            message.body = []
        elif event == "fds":
            message.unix_fds = [10]
        else:
            message.body = [event]
        for handler in self.handlers:
            handler(message)

    async def call(self, request: Message) -> Message:
        if request.member not in {"AddMatch", "Subscribe", "Reload"}:
            return await super().call(request)
        assert request.destination is not None
        request.serial = len(self.calls) + 1
        self.calls.append(request)
        if request.member == "Subscribe":
            self.subscribe_entered.set()
            if self.subscribe_gate is not None:
                await self.subscribe_gate.wait()
            self.subscribed = True
        elif request.member == "Reload":
            assert any(call.member == "AddMatch" for call in self.calls)
            self.reload_entered.set()
            if self.subscribed:
                for event in self.events:
                    self.emit(event)
            if self.reload_gate is not None:
                await self.reload_gate.wait()
            self.loaded.clear()
        reply = Message.new_method_return(request)
        reply.sender = request.destination
        return self.intercept(request, reply)

    def disconnect(self) -> None:
        self.subscribed = False
        super().disconnect()


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> ReloadBus:
    bus = ReloadBus()
    monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
    return bus


def query(timeout: float = 1.0) -> reload_reader.ReloadedManagerObservation:
    return asyncio.run(reload_reader.reload_and_read_manager_definitions(
        NAMES, bus_path=BUS_PATH, account_uid=os.getuid(), timeout=timeout,
    ))


def test_reload_waits_for_completed_cycle_then_references_the_rebuilt_units(bus: ReloadBus) -> None:
    result = query()
    assert result.reload_cycles == 1
    assert result.before.manager_owner == result.definitions.before.manager_owner == OWNER
    assert result.definitions.before.units == tuple(reader.UnloadedUnit(name) for name in NAMES)
    assert tuple(item.unit.name for item in result.definitions.units) == NAMES
    members = [call.member for call in bus.calls]
    assert (
        members.index("AddMatch") < members.index("Subscribe")
        < members.index("Reload") < members.index("RefUnit")
    )
    match, = (call for call in bus.calls if call.member == "AddMatch")
    assert match.body == [
        f"type='signal',sender='{OWNER}',path='{reader._MANAGER_PATH}',"
        f"interface='{reader._MANAGER_INTERFACE}',member='Reloading'",
    ]
    reload, = (call for call in bus.calls if call.member == "Reload")
    assert reload.destination == OWNER and reload.signature == "" and reload.body == []
    assert all(call.flags == MessageFlag.NO_AUTOSTART for call in bus.calls)
    assert not bus.subscribed and not bus.references and bus.disconnected and bus.settled


@pytest.mark.parametrize("events", [
    (), (False,), (True,), (True, True, False), (True, False, True),
    ("wrong-owner", False), ("wrong-path", False),
    ("wrong-interface", False), ("wrong-member", False),
    ("signature", True, False), ("body", True, False), ("fds", True, False),
    (1, False), ("invalid", True, False),
])
def test_successful_method_reply_is_not_a_completed_reload(
    bus: ReloadBus, events: tuple[object, ...],
) -> None:
    bus.events = events
    with pytest.raises(reload_reader.ManagerReloadError, match="reload-cycle-unverified") as raised:
        query()
    assert raised.value.reload_submitted
    assert not any(call.member == "RefUnit" for call in bus.calls)
    assert sum(call.member == "Reload" for call in bus.calls) == 1
    assert bus.disconnected and bus.settled


def test_completed_cycles_are_interval_evidence_not_a_fabricated_transaction_id(bus: ReloadBus) -> None:
    bus.events = (False, True, False, True, False)
    assert query().reload_cycles == 2
    assert sum(call.member == "Reload" for call in bus.calls) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_or_cancelled_subscription_never_submits_reload(
    bus: ReloadBus, cancel: bool,
) -> None:
    async def exercise() -> None:
        bus.subscribe_gate = asyncio.Event()
        operation = asyncio.create_task(reload_reader.reload_and_read_manager_definitions(
            NAMES, bus_path=BUS_PATH, account_uid=os.getuid(), timeout=0.3,
        ))
        await asyncio.wait_for(bus.subscribe_entered.wait(), timeout=1.0)
        if cancel:
            operation.cancel()
        error = reload_reader.ManagerReloadCancelled if cancel else reload_reader.ManagerReloadError
        with pytest.raises(error) as raised:
            await asyncio.wait_for(operation, timeout=1.0)
        assert isinstance(raised.value, (
            reload_reader.ManagerReloadError, reload_reader.ManagerReloadCancelled,
        ))
        assert not raised.value.reload_submitted
        assert not any(call.member == "Reload" for call in bus.calls)
        assert not bus.subscribed and bus.disconnected and bus.settled

    asyncio.run(exercise())


@pytest.mark.parametrize("member,submitted", [
    ("GetUnit", False), ("AddMatch", False), ("Subscribe", False), ("Reload", True),
    ("GetAll", True), ("UnrefUnit", True),
])
@pytest.mark.parametrize("error_name", [
    "org.freedesktop.DBus.Error.AccessDenied", "org.freedesktop.DBus.Error.NoReply",
])
def test_errors_keep_submission_uncertainty_and_never_replay(
    bus: ReloadBus, member: str, submitted: bool, error_name: str,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == member:
            assert request.destination is not None
            reply = Message.new_error(request, error_name, "Unavailable")
            reply.sender = request.destination
        return reply

    bus.intercept = intercept
    with pytest.raises(reload_reader.ManagerReloadError, match="method-error") as raised:
        query()
    assert raised.value.reload_submitted is submitted
    assert raised.value.error_name == error_name
    assert sum(call.member == "Reload" for call in bus.calls) == int(submitted)
    assert not bus.subscribed and not bus.references and bus.disconnected and bus.settled


@pytest.mark.parametrize("member", ["AddMatch", "Subscribe", "Reload"])
@pytest.mark.parametrize("change", ["signature", "sender", "serial"])
def test_reload_and_subscription_replies_require_exact_authenticated_void_responses(
    bus: ReloadBus, member: str, change: str,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == member:
            if change == "signature":
                reply.signature, reply.body = "s", ["unexpected"]
            elif change == "sender":
                reply.sender = ":1.99"
            else:
                reply.reply_serial += 1
        return reply

    bus.intercept = intercept
    with pytest.raises(reload_reader.ManagerReloadError) as raised:
        query()
    assert raised.value.reload_submitted is (member == "Reload")
    assert not any(call.member == "RefUnit" for call in bus.calls)
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("change", ["owner", "bus", "pid", "paths"])
def test_changed_manager_scope_is_rejected_before_any_post_reload_reference(
    bus: ReloadBus, change: str,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if bus.reload_entered.is_set():
            if change == "owner" and request.member == "GetNameOwner":
                reply.body = [":1.99"]
            elif change == "owner" and request.destination == ":1.99":
                reply.sender = request.destination
            elif change == "bus" and request.member == "GetId":
                reply.body = ["b" * 32]
            elif change == "pid" and request.member == "GetConnectionUnixProcessID":
                reply.body = [4321]
            elif change == "paths" and request.member == "Get":
                reply.body = [Variant("as", PATHS[::-1])]
        return reply

    bus.intercept = intercept
    with pytest.raises(reload_reader.ManagerReloadError, match="manager-changed") as raised:
        query()
    assert raised.value.reload_submitted
    assert not any(call.member == "RefUnit" for call in bus.calls)
    assert bus.disconnected and bus.settled


def test_incomplete_reload_started_during_property_reads_discards_the_result(bus: ReloadBus) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "GetAll" and sum(
            call.member == "GetAll" for call in bus.calls
        ) == 1:
            bus.emit(True)
        return reply

    bus.intercept = intercept
    with pytest.raises(reload_reader.ManagerReloadError, match="reload-cycle-unverified") as raised:
        query()
    assert raised.value.reload_submitted
    assert not bus.references and bus.disconnected and bus.settled


@pytest.mark.parametrize("outcome", ["timeout", "cancel", "cleanup", "connect"])
def test_lifecycle_failures_keep_effect_status_and_settle_the_dedicated_connection(
    bus: ReloadBus, outcome: str,
) -> None:
    async def exercise() -> None:
        if outcome in {"timeout", "cancel"}:
            bus.reload_gate = asyncio.Event()
        elif outcome == "cleanup":
            bus.cleanup_error = ConnectionError("Fixture cleanup failed")
        else:
            bus.connect_error = ConnectionError("Fixture connect failed")
        operation = asyncio.create_task(reload_reader.reload_and_read_manager_definitions(
            NAMES, bus_path=BUS_PATH, account_uid=os.getuid(), timeout=0.3,
        ))
        if outcome == "cancel":
            await asyncio.wait_for(bus.reload_entered.wait(), timeout=1.0)
            operation.cancel()
        error = (
            reload_reader.ManagerReloadCancelled if outcome == "cancel"
            else reload_reader.ManagerReloadError
        )
        with pytest.raises(error) as raised:
            await asyncio.wait_for(operation, timeout=1.0)
        assert isinstance(raised.value, (
            reload_reader.ManagerReloadError, reload_reader.ManagerReloadCancelled,
        ))
        assert raised.value.reload_submitted is (outcome != "connect")
        assert not bus.references
        if outcome == "connect":
            assert not bus.connected
        else:
            assert bus.disconnected
            assert bus.settled is (outcome != "cleanup")

    asyncio.run(exercise())
