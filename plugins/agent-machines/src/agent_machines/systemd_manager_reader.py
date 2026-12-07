"""Explicit, non-loading observations from one selected systemd manager."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import sys
from typing import TYPE_CHECKING, TypeVar, cast
from urllib.parse import quote

if TYPE_CHECKING:
    from dbus_fast import Message
    from dbus_fast.aio import MessageBus

_BUS = "org.freedesktop.DBus"
_BUS_PATH = "/org/freedesktop/DBus"
_MANAGER = "org.freedesktop.systemd1"
_MANAGER_PATH = "/org/freedesktop/systemd1"
_MANAGER_INTERFACE = _MANAGER + ".Manager"
_NO_SUCH_UNIT = _MANAGER + ".NoSuchUnit"
_T = TypeVar("_T")


class ManagerReadError(RuntimeError):
    """The selected manager did not supply a complete usable observation."""

    def __init__(self, reason: str, *, error_name: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error_name = error_name


@dataclass(frozen=True)
class LoadedUnit:
    """GetUnit returned this object, not its definition or inactivity."""

    name: str
    object_path: str


@dataclass(frozen=True)
class UnloadedUnit:
    """The addressed manager explicitly returned NoSuchUnit for this name."""

    name: str


@dataclass(frozen=True)
class ManagerObservation:
    """One bounded read, not lifecycle serialization or retirement admission."""

    bus_path: Path
    account_uid: int
    bus_id: str
    manager_owner: str
    manager_pid: int
    unit_path: tuple[str, ...]
    units: tuple[LoadedUnit | UnloadedUnit, ...]


def _new_bus(address: str) -> MessageBus:
    from dbus_fast.aio import MessageBus

    return MessageBus(bus_address=address, negotiate_unix_fd=False)


async def _call(
    bus: MessageBus, destination: str, path: str, interface: str, member: str,
    signature: str = "", body: list[object] | None = None,
) -> Message:
    from dbus_fast import Message, MessageFlag, MessageType

    request = Message(
        destination=destination, path=path, interface=interface, member=member,
        signature=signature, body=body or [], flags=MessageFlag.NO_AUTOSTART,
    )
    reply = await bus.call(request)
    if (
        not isinstance(reply, Message)
        or reply.message_type not in {MessageType.METHOD_RETURN, MessageType.ERROR}
        or reply.sender != destination or reply.unix_fds
        or type(reply.reply_serial) is not int or reply.reply_serial <= 0
        or reply.reply_serial != request.serial
    ):
        raise ManagerReadError("invalid-response")
    return reply


def _value(reply: Message, signature: str) -> object:
    from dbus_fast import MessageType

    if reply.message_type == MessageType.ERROR:
        raise ManagerReadError("method-error", error_name=reply.error_name)
    if reply.signature != signature or len(reply.body) != 1:
        raise ManagerReadError("invalid-response")
    return reply.body[0]


async def _bus_value(bus: MessageBus, member: str, signature: str, *body: str) -> object:
    return _value(await _call(
        bus, _BUS, _BUS_PATH, _BUS, member, "s" if body else "", list(body),
    ), signature)


async def _owner(bus: MessageBus) -> str:
    owner = await _bus_value(bus, "GetNameOwner", "s", _MANAGER)
    if not isinstance(owner, str) or re.fullmatch(r":[0-9]+(?:\.[0-9]+)+", owner) is None:
        raise ManagerReadError("invalid-manager-owner")
    return owner


async def _unit_path(bus: MessageBus, owner: str) -> tuple[str, ...]:
    from dbus_fast import Variant

    value = _value(await _call(
        bus, owner, _MANAGER_PATH, "org.freedesktop.DBus.Properties",
        "Get", "ss", [_MANAGER_INTERFACE, "UnitPath"],
    ), "v")
    if (
        not isinstance(value, Variant) or value.signature != "as"
        or not isinstance(value.value, list) or not 1 <= len(value.value) <= 256
    ):
        raise ManagerReadError("invalid-unit-search-path")
    paths: list[str] = value.value
    if any(
        not isinstance(path, str) or len(path) > 4096 or "\0" in path
        or not PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
        for path in paths
    ):
        raise ManagerReadError("invalid-unit-search-path")
    return tuple(paths)


async def _lookup(bus: MessageBus, owner: str, name: str) -> LoadedUnit | UnloadedUnit:
    from dbus_fast import MessageType

    reply = await _call(
        bus, owner, _MANAGER_PATH, _MANAGER_INTERFACE, "GetUnit", "s", [name],
    )
    if (
        reply.message_type == MessageType.ERROR and reply.error_name == _NO_SUCH_UNIT
        and reply.signature == "s" and len(reply.body) == 1
        and isinstance(reply.body[0], str)
    ):
        return UnloadedUnit(name)
    path = _value(reply, "o")
    if (
        not isinstance(path, str)
        or re.fullmatch(r"/org/freedesktop/systemd1/unit/[A-Za-z0-9_]+", path) is None
    ):
        raise ManagerReadError("invalid-unit-object")
    return LoadedUnit(name, path)


async def _observe(
    bus: MessageBus, bus_path: Path, uid: int, names: tuple[str, ...],
    _operation_deadline: float | None = None,
) -> ManagerObservation:
    bus_id = await _bus_value(bus, "GetId", "s")
    if not isinstance(bus_id, str) or re.fullmatch(r"[a-fA-F0-9]{32}", bus_id) is None:
        raise ManagerReadError("invalid-bus-identity")
    owner = await _owner(bus)
    account = await _bus_value(bus, "GetConnectionUnixUser", "u", owner)
    pid = await _bus_value(bus, "GetConnectionUnixProcessID", "u", owner)
    if type(account) is not int or account != uid:
        raise ManagerReadError("manager-account-mismatch")
    if type(pid) is not int or pid <= 0:
        raise ManagerReadError("invalid-manager-process")
    paths = await _unit_path(bus, owner)
    units = tuple([await _lookup(bus, owner, name) for name in names])
    if await _unit_path(bus, owner) != paths or await _owner(bus) != owner:
        raise ManagerReadError("manager-changed")
    return ManagerObservation(bus_path, uid, bus_id, owner, pid, paths, units)


async def read_manager_units(
    names: tuple[str, ...], *, bus_path: Path, account_uid: int, timeout: float = 5.0,
) -> ManagerObservation:
    """Read exact loaded-unit presence without LoadUnit, enumeration or unit reads.

    The caller selects the endpoint and owns its user-manager/search-root policy.
    One shared budget covers connect, authentication, Hello, all reads and cleanup.
    This does not establish effective loaded definitions or authorize mutation.
    """
    return await _read_manager_bus(
        names, _observe, bus_path=bus_path, account_uid=account_uid, timeout=timeout,
    )


def _require_operation_time(deadline: float) -> None:
    if asyncio.get_running_loop().time() >= deadline:
        raise ManagerReadError("deadline-exceeded")


async def _read_manager_bus(
    names: tuple[str, ...],
    operation: Callable[[MessageBus, Path, int, tuple[str, ...], float], Awaitable[_T]],
    *,
    bus_path: Path,
    account_uid: int,
    timeout: float,
    operation_errors: tuple[type[Exception], ...] = (),
) -> _T:
    if sys.platform != "linux":
        raise ManagerReadError("unsupported-platform")
    if (
        type(account_uid) is not int or account_uid < 0
        or account_uid != os.getuid() or account_uid != os.geteuid()
    ):
        raise ManagerReadError("local-account-mismatch")
    if (
        not isinstance(bus_path, Path) or not bus_path.is_absolute()
        or ".." in bus_path.parts or "\0" in str(bus_path)
        or type(names) is not tuple or not 1 <= len(names) <= 16
        or any(
            not isinstance(name, str) or len(name) > 255
            or re.fullmatch(r"[A-Za-z0-9_:@.\\-]+\.(?:service|timer)", name) is None
            for name in names
        )
        or len(set(names)) != len(names)
    ):
        raise ManagerReadError("invalid-query")
    if type(timeout) not in {int, float} or not 0 < timeout <= 30:
        raise ManagerReadError("invalid-budget")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    reserve = min(0.25, timeout / 5)
    operation_deadline = deadline - reserve
    try:
        bus = _new_bus("unix:path=" + quote(str(bus_path), safe="/").replace("~", "%7E"))
        connected = False
        try:
            try:
                await asyncio.wait_for(bus.connect(), timeout=operation_deadline - loop.time())
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                raise ManagerReadError("connection-unavailable") from exc
            connected = True
            result = await asyncio.wait_for(
                operation(bus, bus_path, account_uid, names, operation_deadline),
                timeout=max(0.0, operation_deadline - loop.time()),
            )
            _require_operation_time(operation_deadline)
            return result
        finally:
            if connected:
                bus.disconnect()
                try:
                    await asyncio.wait_for(
                        cast(Callable[[], Awaitable[None]], bus.wait_for_disconnect)(),
                        timeout=max(0.0, deadline - loop.time()),
                    )
                except Exception as exc:
                    raise ManagerReadError("cleanup-failed") from exc
    except ManagerReadError:
        raise
    except TimeoutError as exc:
        raise ManagerReadError("deadline-exceeded") from exc
    except Exception as exc:
        if isinstance(exc, operation_errors):
            raise
        raise ManagerReadError("transport-error") from exc
