"""Real library handshake deadlines on private IPC, not manager qualification."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import os
from pathlib import Path
import socket
import shutil
import sys
from uuid import uuid4
from typing import cast

import pytest

from agent_machines import systemd_manager_reader as reader
from agent_machines import systemd_referenced_reader as referenced
from agent_machines import systemd_reload_reader as reload_reader

if sys.platform != "linux":
    pytest.skip("Linux abstract UNIX sockets are required", allow_module_level=True)

from dbus_fast.aio import MessageBus


def private_connector(address: str) -> Callable[[str], MessageBus]:
    def connect(selected: str) -> MessageBus:
        assert selected == "unix:path=/fixture/explicit-bus"
        return MessageBus(bus_address=address, negotiate_unix_fd=False)

    return connect


@pytest.mark.parametrize("phase", ["authentication", "hello"])
def test_stalled_library_handshake_closes_the_peer_within_the_shared_budget(
    monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    async def exercise() -> None:
        address = "ce-manager-reader-" + uuid4().hex
        monkeypatch.setattr(reader, "_new_bus", private_connector("unix:abstract=" + address))
        accepted = asyncio.Event()
        eof = asyncio.Event()
        handlers: set[asyncio.Task[None]] = set()
        errors: list[BaseException] = []
        hello_bytes: list[bytes] = []

        async def hold_handshake(
            stream: asyncio.StreamReader, writer: asyncio.StreamWriter,
        ) -> None:
            accepted.set()
            try:
                await stream.readuntil(b"\r\n")
                if phase == "hello":
                    writer.write(b"OK " + b"a" * 32 + b"\r\n")
                    await writer.drain()
                    assert await stream.readuntil(b"\r\n") == b"BEGIN\r\n"
                while data := await stream.read(4096):
                    hello_bytes.append(data)
                eof.set()
            except BaseException as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()

        def accept(stream: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.create_task(hold_handshake(stream, writer))
            handlers.add(task)
            task.add_done_callback(handlers.discard)

        server = await asyncio.start_unix_server(accept, path="\0" + address)
        try:
            with pytest.raises(reader.ManagerReadError, match="deadline-exceeded"):
                await reader.read_manager_units(
                    ("example.service",), bus_path=Path("/fixture/explicit-bus"),
                    account_uid=os.getuid(), timeout=0.2,
                )
            assert accepted.is_set()
            await asyncio.wait_for(eof.wait(), timeout=1.0)
            if phase == "hello":
                assert b"".join(hello_bytes)
            assert not errors
        finally:
            server.close()
            await server.wait_closed()
            for task in tuple(handlers):
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)

    asyncio.run(exercise())


def test_cancelled_library_connect_closes_its_created_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        sockets: list[socket.socket] = []

        async def stall_connect(sock: socket.socket, address: object) -> None:
            sockets.append(sock)
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", stall_connect)
        monkeypatch.setattr(
            reader, "_new_bus", private_connector("unix:path=/fixture/explicit-bus"),
        )
        with pytest.raises(reader.ManagerReadError, match="deadline-exceeded"):
            await reader.read_manager_units(
                ("example.service",), bus_path=Path("/fixture/explicit-bus"),
                account_uid=os.getuid(), timeout=0.1,
            )
        assert len(sockets) == 1 and sockets[0].fileno() == -1

    asyncio.run(exercise())


@pytest.mark.parametrize("mode,outcome", [
    ("read", outcome)
    for outcome in ("success", "denied", "cancel", "cleanup-error", "cleanup-timeout")
] + [
    ("reload", outcome)
    for outcome in ("success", "ack-only", "subscribe-denied", "denied", "cancel")
])
def test_referenced_read_on_a_fixture_bus_releases_its_connection(
    monkeypatch: pytest.MonkeyPatch, mode: str, outcome: str,
) -> None:
    from dbus_fast import Message, MessageType, Variant

    daemon_binary = shutil.which("dbus-daemon")
    if daemon_binary is None:
        pytest.skip("private D-Bus fixture requires dbus-daemon")
    processes: list[asyncio.subprocess.Process] = []

    async def exercise() -> None:
        address = "unix:abstract=ce-referenced-reader-" + uuid4().hex
        daemon = await asyncio.create_subprocess_exec(
            daemon_binary, "--session", "--nofork", "--nopidfile",
            "--address=" + address, "--print-address=1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        processes.append(daemon)
        service: MessageBus | None = None
        operation: asyncio.Task[
            referenced.ReferencedManagerObservation | reload_reader.ReloadedManagerObservation
        ] | None = None
        signal_sends: list[Awaitable[None]] = []
        calls: list[Message] = []
        references: set[str] = set()
        subscribers: set[str] = set()
        property_read = asyncio.Event()
        client_gone = asyncio.Event()
        names = ("example.service", "example.timer")
        paths = {name: "/org/freedesktop/systemd1/unit/" + name.replace(".", "_2e") for name in names}
        try:
            assert daemon.stdout is not None
            assert await asyncio.wait_for(daemon.stdout.readline(), 2.0)
            service = await asyncio.wait_for(MessageBus(bus_address=address).connect(), 2.0)
            await service.request_name(reader._MANAGER)

            def handle(request: Message) -> Message | bool | None:
                if (
                    request.message_type == MessageType.SIGNAL
                    and request.interface == reader._BUS and request.member == "NameOwnerChanged"
                    and calls and request.body == [calls[0].sender, calls[0].sender, ""]
                ):
                    references.clear()
                    subscribers.discard(request.body[0])
                    client_gone.set()
                if request.message_type != MessageType.METHOD_CALL:
                    return None
                calls.append(request)
                if request.member == "Subscribe":
                    if outcome == "subscribe-denied":
                        return Message.new_error(
                            request, "org.freedesktop.DBus.Error.AccessDenied", "Fixture refusal",
                        )
                    assert request.sender is not None
                    subscribers.add(request.sender)
                    return Message.new_method_return(request)
                if request.member == "Reload":
                    assert service is not None
                    if subscribers and outcome != "ack-only":
                        for state in (True, False):
                            signal_sends.append(service.send(Message.new_signal(
                                reader._MANAGER_PATH, reader._MANAGER_INTERFACE,
                                "Reloading", "b", [state],
                            )))
                    return Message.new_method_return(request)
                if request.member == "Get":
                    return Message.new_method_return(request, "v", [Variant("as", ["/fixture/units"])])
                if request.member == "GetUnit":
                    return Message.new_method_return(request, "o", [paths[request.body[0]]])
                if request.member in {"RefUnit", "UnrefUnit"}:
                    if request.member == "RefUnit":
                        references.add(request.body[0])
                    else:
                        references.remove(request.body[0])
                    return Message.new_method_return(request)
                if request.member == "GetAll":
                    assert references == set(names)
                    property_read.set()
                    if outcome == "cancel":
                        return True
                    if outcome == "denied":
                        return Message.new_error(
                            request, "org.freedesktop.DBus.Error.AccessDenied", "Fixture refusal",
                        )
                    name = next(name for name, path in paths.items() if path == request.path)
                    values = (
                        {"Id": Variant("s", name), "LoadState": Variant("s", "loaded")}
                        if request.body == [reader._MANAGER + ".Unit"]
                        else {"Environment": Variant("as", ["A=one two"])}
                    )
                    return Message.new_method_return(request, "a{sv}", [values])
                return None

            service.add_message_handler(handle)
            match = await service.call(Message(
                destination=reader._BUS, path=reader._BUS_PATH, interface=reader._BUS,
                member="AddMatch", signature="s",
                body=["type='signal',interface='org.freedesktop.DBus',member='NameOwnerChanged'"],
            ))
            assert match is not None and match.message_type == MessageType.METHOD_RETURN
            monkeypatch.setattr(reader, "_new_bus", private_connector(address))

            async def observe() -> (
                referenced.ReferencedManagerObservation | reload_reader.ReloadedManagerObservation
            ):
                if mode == "reload":
                    return await reload_reader.reload_and_read_manager_definitions(
                        names, bus_path=Path("/fixture/explicit-bus"),
                        account_uid=os.getuid(), timeout=2.0,
                    )
                return await referenced.read_referenced_manager_definitions(
                    names, bus_path=Path("/fixture/explicit-bus"),
                    account_uid=os.getuid(), timeout=2.0,
                )

            operation = asyncio.create_task(observe())
            if outcome not in {"ack-only", "subscribe-denied"}:
                await asyncio.wait_for(property_read.wait(), 2.0)
            if outcome == "ack-only":
                with pytest.raises(
                    reload_reader.ManagerReloadError, match="reload-cycle-unverified",
                ) as raised:
                    await operation
                assert raised.value.reload_submitted
                assert not property_read.is_set()
            elif outcome == "subscribe-denied":
                with pytest.raises(
                    reload_reader.ManagerReloadError, match="method-error",
                ) as denied:
                    await operation
                assert denied.value.error_name == "org.freedesktop.DBus.Error.AccessDenied"
                assert not denied.value.reload_submitted
                assert not property_read.is_set()
            elif outcome == "cancel":
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            elif outcome == "denied":
                with pytest.raises(reader.ManagerReadError, match="method-error"):
                    await operation
            else:
                result = await operation
                if isinstance(result, reload_reader.ReloadedManagerObservation):
                    assert result.reload_cycles == 1
                    observed = result.definitions
                else:
                    observed = result
                assert observed.before.manager_owner == service.unique_name
                assert observed.before.manager_pid == os.getpid()
                assert observed.units[0].type_properties == (
                    ("Environment", referenced.FrozenVariant("as", ("A=one two",))),
                )
                assert not references
            await asyncio.wait_for(client_gone.wait(), 1.0)
            assert not references and not subscribers
            client_name = calls[0].sender
            reply = await service.call(Message(
                destination=reader._BUS, path=reader._BUS_PATH,
                interface=reader._BUS, member="NameHasOwner", signature="s", body=[client_name],
            ))
            assert reply is not None and reply.body == [False]
            assert [c.body for c in calls if c.member == "RefUnit"] == (
                [] if outcome in {"ack-only", "subscribe-denied"}
                else [[name] for name in names]
            )
            assert sum(c.member == "Subscribe" for c in calls) == int(mode == "reload")
            assert sum(c.member == "Reload" for c in calls) == int(
                mode == "reload" and outcome != "subscribe-denied"
            )
            await asyncio.gather(*signal_sends)
        finally:
            try:
                try:
                    if operation is not None and not operation.done():
                        operation.cancel()
                        await asyncio.gather(operation, return_exceptions=True)
                finally:
                    if service is not None:
                        service.disconnect()
                        wait_for_disconnect = cast(
                            Callable[[], Awaitable[None]], service.wait_for_disconnect,
                        )

                        async def settle_service() -> None:
                            if outcome == "cleanup-error":
                                raise OSError("Fixture disconnect wait failed")
                            if outcome == "cleanup-timeout":
                                await asyncio.Event().wait()
                            await wait_for_disconnect()

                        await asyncio.wait_for(settle_service(), 1.0)
            finally:
                if daemon.returncode is None:
                    daemon.terminate()
                await asyncio.wait_for(daemon.communicate(), 2.0)
                assert daemon.returncode is not None

    async def control() -> None:
        try:
            if outcome in {"cleanup-error", "cleanup-timeout"}:
                with pytest.raises(OSError if outcome == "cleanup-error" else TimeoutError):
                    await exercise()
            else:
                await exercise()
            assert processes and all(process.returncode is not None for process in processes)
        finally:
            for process in processes:
                if process.returncode is None:
                    process.terminate()
                    await asyncio.wait_for(process.communicate(), 2.0)

    asyncio.run(control())
