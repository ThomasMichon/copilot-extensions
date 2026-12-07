"""Inert reference/definition lifecycle controls, not native systemd proof."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import sys

import pytest

from agent_machines import systemd_manager_reader as reader
from agent_machines import systemd_referenced_reader as referenced

if sys.platform != "linux":
    pytest.skip("Linux D-Bus dependency is platform selected", allow_module_level=True)

from dbus_fast import Message, MessageFlag, Variant

from .test_systemd_manager_reader import BUS_PATH, OWNER, PATHS, Bus

NAMES = ("example.service", "example.timer")
OBJECTS = tuple("/org/freedesktop/systemd1/unit/example_2e" + s for s in ("service", "timer"))


class ReferencedBus(Bus):
    def __init__(self) -> None:
        super().__init__()
        self.names: tuple[str, ...] = NAMES
        self.objects: tuple[str, ...] = OBJECTS
        self.loaded = {self.names[0]}
        self.references: set[str] = set()
        self.intercept: Callable[[Message, Message], Message] = lambda request, reply: reply
        self.rewrite = self._rewrite

    def _rewrite(self, request: Message, reply: Message) -> Message:
        if request.member == "GetUnit":
            name = request.body[0]
            reply = (
                Message.new_method_return(request, "o", [self.objects[self.names.index(name)]])
                if name in self.loaded
                else Message.new_error(request, reader._NO_SUCH_UNIT, "Not loaded")
            )
            reply.sender = OWNER
        return self.intercept(request, reply)

    async def call(self, request: Message) -> Message:
        if request.member not in {"RefUnit", "UnrefUnit", "GetAll"}:
            return await super().call(request)
        request.serial = len(self.calls) + 1
        self.calls.append(request)
        await asyncio.sleep(self.delay)
        if request.member == "GetAll":
            assert self.references == set(self.names)
            name = self.names[self.objects.index(request.path)]
            properties = (
                {"Id": Variant("s", name), "LoadState": Variant("s", "loaded")}
                if request.body == [reader._MANAGER + ".Unit"]
                else {"Environment": Variant("as", ["A=one two"]), "Enabled": Variant("b", False)}
            )
            reply = Message.new_method_return(request, "a{sv}", [properties])
        else:
            name = request.body[0]
            if request.member == "RefUnit":
                self.loaded.add(name)
                self.references.add(name)
            else:
                self.references.remove(name)
            reply = Message.new_method_return(request)
        reply.sender = OWNER
        return self.intercept(request, reply)

    def disconnect(self) -> None:
        self.references.clear()
        super().disconnect()


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> ReferencedBus:
    bus = ReferencedBus()
    monkeypatch.setattr(reader, "_new_bus", lambda address: bus)
    return bus


def query(timeout: float = 1.0) -> referenced.ReferencedManagerObservation:
    return asyncio.run(referenced.read_referenced_manager_definitions(
        NAMES, bus_path=BUS_PATH, account_uid=os.getuid(), timeout=timeout,
    ))


def test_reference_all_before_properties_then_release_all_before_disconnect(bus: ReferencedBus) -> None:
    result = query()
    assert result.before.units == (
        reader.LoadedUnit(NAMES[0], OBJECTS[0]), reader.UnloadedUnit(NAMES[1]),
    )
    assert tuple(item.unit for item in result.units) == tuple(
        reader.LoadedUnit(name, path) for name, path in zip(NAMES, OBJECTS)
    )
    assert dict(result.units[0].type_properties) == {
        "Environment": referenced.FrozenVariant("as", ("A=one two",)),
        "Enabled": referenced.FrozenVariant("b", False),
    }
    assert [c.body for c in bus.calls if c.member == "GetAll"] == [
        [reader._MANAGER + "." + interface] for interface in ("Unit", "Service", "Unit", "Timer")
    ]
    assert [c.body for c in bus.calls if c.member == "UnrefUnit"] == [[NAMES[1]], [NAMES[0]]]
    assert bus.loaded == set(NAMES) and not bus.references
    assert bus.disconnected and bus.settled
    assert len(bus.calls) == 21
    assert all(c.flags == MessageFlag.NO_AUTOSTART for c in bus.calls)
    assert all(c.destination == OWNER for c in bus.calls if c.member in {
        "RefUnit", "UnrefUnit", "GetUnit", "GetAll", "Get",
    })


def test_reference_explicitly_handles_disappearance_between_initial_lookup_and_pin(
    bus: ReferencedBus,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if (
            request.member == "GetNameOwner" and len(bus.calls) > 2
            and not any(c.member == "RefUnit" for c in bus.calls)
        ):
            bus.loaded.clear()
        return reply

    bus.intercept = intercept
    assert len(query().units) == 2
    assert bus.loaded == set(NAMES)


@pytest.mark.parametrize("member,occurrence", [
    ("RefUnit", 1), ("RefUnit", 2), ("GetAll", 1), ("UnrefUnit", 1), ("UnrefUnit", 2),
])
@pytest.mark.parametrize("error_name", [
    "org.freedesktop.DBus.Error.AccessDenied", "org.freedesktop.DBus.Error.NoReply",
])
def test_partial_or_uncertain_reference_lifecycle_discards_result_and_disconnects(
    bus: ReferencedBus, member: str, occurrence: int, error_name: str,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if (
            request.member == member
            and sum(call.member == member for call in bus.calls) == occurrence
        ):
            reply = Message.new_error(request, error_name, "Unavailable")
            reply.sender = OWNER
        return reply

    bus.intercept = intercept
    with pytest.raises(reader.ManagerReadError, match="method-error") as raised:
        query()
    assert raised.value.error_name == error_name
    assert not bus.references and bus.disconnected and bus.settled
    if member == "RefUnit":
        assert not any(c.member == "GetAll" for c in bus.calls)


@pytest.mark.parametrize("change", ["sender", "serial", "signature", "body", "identity", "load", "missing"])
def test_unusable_property_evidence_never_returns_a_snapshot(
    bus: ReferencedBus, change: str,
) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "GetAll":
            if change == "sender":
                reply.sender = ":1.99"
            elif change == "serial":
                reply.reply_serial += 1
            elif change == "signature":
                reply.signature = "s"
            elif change == "body":
                reply.body = [{}]
            elif change == "identity":
                reply.body[0]["Id"] = Variant("s", "foreign.service")
            elif change == "load":
                reply.body[0]["LoadState"] = Variant("s", "not-found")
            else:
                reply.body[0].pop("Id", None)
        return reply

    bus.intercept = intercept
    with pytest.raises(reader.ManagerReadError):
        query()
    assert not bus.references and bus.disconnected and bus.settled


@pytest.mark.parametrize("member", ["RefUnit", "UnrefUnit"])
def test_successful_reference_reply_must_be_void(bus: ReferencedBus, member: str) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == member:
            reply.signature, reply.body = "s", ["not void"]
        return reply

    bus.intercept = intercept
    with pytest.raises(reader.ManagerReadError, match="invalid-reference-response"):
        query()
    assert not bus.references and bus.disconnected and bus.settled


def test_changed_search_scope_discards_referenced_properties(bus: ReferencedBus) -> None:
    def intercept(request: Message, reply: Message) -> Message:
        if request.member == "Get" and any(c.member == "GetAll" for c in bus.calls):
            reply.body = [Variant("as", PATHS[::-1])]
        return reply

    bus.intercept = intercept
    with pytest.raises(reader.ManagerReadError, match="manager-changed"):
        query()
    assert bus.disconnected and bus.settled


@pytest.mark.parametrize("outcome", ["timeout", "cancel", "early-timeout", "early-failure"])
def test_timeout_or_cancellation_does_not_wait_for_an_unbounded_unref(
    bus: ReferencedBus, outcome: str,
) -> None:
    async def exercise() -> None:
        bus.delay = 1.0 if outcome == "early-timeout" else 0.01
        if outcome == "early-failure":
            bus.connect_error = ConnectionError("Fixture refused before reference")
        operation = asyncio.create_task(referenced.read_referenced_manager_definitions(
            NAMES, bus_path=BUS_PATH, account_uid=os.getuid(), timeout=0.3,
        ))

        async def wait_for_reference() -> None:
            while not bus.references:
                if operation.done():
                    await operation
                    raise AssertionError("Reader finished without reaching a reference")
                await asyncio.sleep(0)

        try:
            with pytest.raises(
                asyncio.CancelledError if outcome == "cancel" else reader.ManagerReadError,
            ):
                await asyncio.wait_for(wait_for_reference(), timeout=1.0)
                bus.delay = 10
                if outcome == "cancel":
                    operation.cancel()
                await asyncio.wait_for(operation, timeout=1.0)
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        assert not bus.references
        if outcome == "early-failure":
            assert not bus.connected
        else:
            assert bus.disconnected and bus.settled

    asyncio.run(exercise())


def test_nested_variant_values_are_copied_without_erasing_dbus_types() -> None:
    original = Variant("a{sv}", {"x": Variant("a(ss)", [["one", "two"]])})
    frozen = referenced._freeze(original)
    original.value["x"].value[0][0] = "changed"
    assert frozen == referenced.FrozenVariant(
        "a{sv}", (("x", referenced.FrozenVariant("a(ss)", (("one", "two"),))),),
    )


def test_nonlinux_refuses_before_importing_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(reader.ManagerReadError, match="unsupported-platform"):
        query()
