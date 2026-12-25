"""In-process manager-reply and lifecycle controls, not native systemd proof."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from agent_machines import systemd_manager_reader as reader

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, MessageFlag, Variant

OWNER = ":1.42"
PATHS = ["/example/unit path", "/example/runtime"]
UNIT = "example.service"
ABSENT = "example.timer"
OBJECT = "/org/freedesktop/systemd1/unit/example_2eservice"
BUS_PATH = Path("/example/bus with,delimiters")


class Bus:
    def __init__(self) -> None:
        self.calls: list[Message] = []
        self.rewrite: Callable[[Message, Message], Message] = lambda request, reply: reply
        self.connected = False
        self.disconnected = False
        self.settled = False
        self.delay = 0.0
        self.connect_error: Exception | None = None
        self.cleanup_error: Exception | None = None
        self.address: str | None = None

    async def connect(self) -> Bus:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True
        return self

    async def call(self, request: Message) -> Message:
        assert request.member is not None and request.destination is not None
        request.serial = len(self.calls) + 1
        self.calls.append(request)
        await asyncio.sleep(self.delay)
        signature, value = {
            "GetId": ("s", "a" * 32),
            "GetNameOwner": ("s", OWNER),
            "GetConnectionUnixUser": ("u", os.getuid()),
            "GetConnectionUnixProcessID": ("u", 1234),
            "Get": ("v", Variant("as", PATHS)),
            "GetUnit": ("o", OBJECT),
        }[request.member]
        if request.member == "GetUnit" and request.body == [ABSENT]:
            reply = Message.new_error(
                request, "org.freedesktop.systemd1.NoSuchUnit", "Unit is not loaded.",
            )
        else:
            reply = Message.new_method_return(request, signature, [value])
        reply.sender = request.destination
        return self.rewrite(request, reply)

    def disconnect(self) -> None:
        self.disconnected = True

    async def wait_for_disconnect(self) -> None:
        if self.cleanup_error is not None:
            raise self.cleanup_error
        self.settled = True


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> Bus:
    bus = Bus()

    def new_bus(address: str) -> Bus:
        bus.address = address
        return bus

    monkeypatch.setattr(reader, "_new_bus", new_bus)
    return bus


def query(**changes: object) -> reader.ManagerObservation:
    options: dict[str, Any] = dict(bus_path=BUS_PATH, account_uid=os.getuid(), timeout=1.0)
    options.update(changes)
    return asyncio.run(reader.read_manager_units((UNIT, ABSENT), **options))


def test_exact_lookup_binds_names_manager_account_and_literal_search_paths(bus: Bus) -> None:
    result = query()
    assert result.units == (reader.LoadedUnit(UNIT, OBJECT), reader.UnloadedUnit(ABSENT))
    assert result.manager_owner == OWNER and result.manager_pid == 1234
    assert result.account_uid == os.getuid() and result.bus_id == "a" * 32
    assert result.bus_path == BUS_PATH and result.unit_path == tuple(PATHS)
    assert bus.address == "unix:path=/example/bus%20with%2Cdelimiters"
    assert bus.disconnected and bus.settled
    assert [call.member for call in bus.calls] == [
        "GetId", "GetNameOwner", "GetConnectionUnixUser", "GetConnectionUnixProcessID",
        "Get", "GetUnit", "GetUnit", "Get", "GetNameOwner",
    ]
    for call in bus.calls:
        assert call.flags == MessageFlag.NO_AUTOSTART
        if call.member == "GetUnit":
            assert call.destination == OWNER
            assert call.path == "/org/freedesktop/systemd1"
            assert call.interface == "org.freedesktop.systemd1.Manager"
        if call.member == "Get":
            assert call.body == ["org.freedesktop.systemd1.Manager", "UnitPath"]


@pytest.mark.parametrize("path", [
    "/example/owned~manager/bus",
    "/example/spaces +commas,%percent;/bus",
    "/example/\u00fc/bus",
])
def test_filesystem_address_is_accepted_by_the_actual_library_parser(
    bus: Bus, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    from dbus_fast.aio import MessageBus

    constructed: list[MessageBus] = []

    def new_bus(address: str) -> Bus:
        constructed.append(MessageBus(bus_address=address, negotiate_unix_fd=False))
        return bus

    monkeypatch.setattr(reader, "_new_bus", new_bus)
    result = query(bus_path=Path(path))
    assert len(constructed) == 1 and result.bus_path == Path(path)


@pytest.mark.parametrize("error_name", [
    "org.freedesktop.DBus.Error.AccessDenied",
    "org.freedesktop.DBus.Error.NoReply",
    "org.freedesktop.DBus.Error.ServiceUnknown",
    "org.freedesktop.systemd1.LoadFailed",
])
def test_nonabsence_errors_keep_their_type_and_never_become_empty_results(
    bus: Bus, error_name: str,
) -> None:
    def rewrite(request: Message, reply: Message) -> Message:
        if request.member == "GetUnit":
            reply = Message.new_error(request, error_name, "Unavailable")
            reply.sender = OWNER
        return reply

    bus.rewrite = rewrite
    with pytest.raises(reader.ManagerReadError, match="method-error") as raised:
        query()
    assert raised.value.error_name == error_name
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("change", ["sender", "serial", "signature", "body", "fds"])
def test_even_named_absence_requires_a_valid_reply_from_the_addressed_manager(
    bus: Bus, change: str,
) -> None:
    def rewrite(request: Message, reply: Message) -> Message:
        if request.body == [ABSENT]:
            if change == "sender":
                reply.sender = ":1.99"
            elif change == "serial":
                reply.reply_serial += 1
            elif change == "signature":
                reply.signature = ""
            elif change == "body":
                reply.body = []
            else:
                reply.unix_fds = [99]
        return reply

    bus.rewrite = rewrite
    with pytest.raises(reader.ManagerReadError):
        query()
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("member,value", [
    ("GetId", "not-a-bus-id"),
    ("GetNameOwner", "org.freedesktop.systemd1"),
    ("GetConnectionUnixUser", -1),
    ("GetConnectionUnixUser", True),
    ("GetConnectionUnixProcessID", 0),
    ("GetConnectionUnixProcessID", True),
    ("Get", Variant("s", "/example/space separated paths")),
    ("Get", Variant("as", ["relative"])),
    ("GetUnit", "/"),
])
def test_malformed_identity_search_or_object_evidence_refuses(
    bus: Bus, member: str, value: object,
) -> None:
    def rewrite(request: Message, reply: Message) -> Message:
        if request.member == member:
            reply.body = [value]
        return reply

    bus.rewrite = rewrite
    with pytest.raises(reader.ManagerReadError):
        query()
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("member", ["Get", "GetNameOwner"])
def test_changed_manager_or_search_order_discards_the_whole_read(bus: Bus, member: str) -> None:
    def rewrite(request: Message, reply: Message) -> Message:
        if request.member == member and sum(c.member == member for c in bus.calls) == 2:
            reply.body = [":1.43" if member == "GetNameOwner" else Variant("as", PATHS[::-1])]
        return reply

    bus.rewrite = rewrite
    with pytest.raises(reader.ManagerReadError, match="manager-changed"):
        query()
    assert bus.disconnected and bus.settled


def test_missing_manager_is_not_unit_absence(bus: Bus) -> None:
    def rewrite(request: Message, reply: Message) -> Message:
        if request.member == "GetNameOwner":
            reply = Message.new_error(request, "org.freedesktop.DBus.Error.NameHasNoOwner", "")
            assert request.destination is not None
            reply.sender = request.destination
        return reply

    bus.rewrite = rewrite
    with pytest.raises(reader.ManagerReadError, match="method-error"):
        query()
    assert not any(c.member == "GetUnit" for c in bus.calls)


@pytest.mark.parametrize("changes", [
    {"account_uid": -1}, {"account_uid": True},
    {"bus_path": Path("relative")}, {"bus_path": Path("/example/../bus")},
    {"timeout": float("inf")}, {"timeout": float("nan")}, {"timeout": 0},
    {"timeout": True}, {"timeout": 10**1000},
])
def test_invalid_scope_or_budget_never_opens_a_transport(
    bus: Bus, changes: dict[str, object],
) -> None:
    with pytest.raises(reader.ManagerReadError):
        query(**changes)
    assert bus.address is None


@pytest.mark.parametrize("names", [(), (UNIT, UNIT), ("../example.service",), ("\ud800.service",)])
def test_invalid_names_never_open_a_transport(bus: Bus, names: tuple[str, ...]) -> None:
    with pytest.raises(reader.ManagerReadError, match="invalid-query"):
        asyncio.run(reader.read_manager_units(names, bus_path=BUS_PATH, account_uid=os.getuid()))
    assert bus.address is None


def test_one_budget_covers_the_sequence_not_each_individual_method(bus: Bus) -> None:
    bus.delay = 0.025
    with pytest.raises(reader.ManagerReadError, match="deadline-exceeded"):
        query(timeout=0.1)
    assert 1 <= len(bus.calls) < 9 and bus.disconnected and bus.settled


def test_transport_failure_and_cleanup_failure_never_return_observations(bus: Bus) -> None:
    bus.connect_error = ConnectionError("transport lost")
    with pytest.raises(reader.ManagerReadError, match="transport-error"):
        query()
    bus.connect_error = None
    bus.cleanup_error = OSError("cleanup did not settle")
    with pytest.raises(reader.ManagerReadError, match="cleanup-failed"):
        query()


@pytest.mark.parametrize("error", [OSError("unavailable"), ImportError("unavailable")])
def test_unavailable_transport_construction_is_a_typed_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    def unavailable(address: str) -> Bus:
        raise error

    monkeypatch.setattr(reader, "_new_bus", unavailable)
    with pytest.raises(reader.ManagerReadError, match="transport-error"):
        query()


def test_nonlinux_refuses_before_importing_its_linux_only_transport(
    bus: Bus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(reader.ManagerReadError, match="unsupported-platform"):
        query()
    assert bus.address is None


def test_external_cancellation_preserves_cancellation_and_settles_connection(bus: Bus) -> None:
    async def exercise() -> None:
        bus.delay = 1.0
        task = asyncio.create_task(reader.read_manager_units(
            (UNIT,), bus_path=BUS_PATH, account_uid=os.getuid(),
        ))
        while not bus.calls:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert bus.disconnected and bus.settled
