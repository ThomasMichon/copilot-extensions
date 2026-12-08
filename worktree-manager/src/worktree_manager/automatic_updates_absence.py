"""Bounded, non-loading absence observation without an installed Machines peer."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, cast

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .automatic_updates_policy import PolicyError

if TYPE_CHECKING:
    from dbus_next.message import Message
    from dbus_next.aio.message_bus import MessageBus

LEGACY_NAME = "agent-machines-fleet-update-sweep"
SELF_NAME = "agent-machines-self-update-sweep"
_NAMES = tuple(
    f"{stem}.{suffix}" for stem in (LEGACY_NAME, SELF_NAME) for suffix in ("service", "timer")
)
_ARTIFACT_NAMES = frozenset((*_NAMES, *(name + ".d" for name in _NAMES)))
_BUS = "org.freedesktop.DBus"
_BUS_PATH = "/org/freedesktop/DBus"
_MANAGER = "org.freedesktop.systemd1"
_MANAGER_PATH = "/org/freedesktop/systemd1"
_INTERFACE = _MANAGER + ".Manager"
_OBSERVATION_TIMEOUT = 10.0


def path_present(path: Path) -> bool:
    """A dangling artifact is present; an inaccessible location is not absent."""
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        for parent in path.parents:
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode):
                parent.stat()
        return False


@dataclass
class _Scan:
    deadline: float
    examined: int = 0
    directories: dict[Path, tuple[int, ...] | None] = field(default_factory=dict)

    def check(self) -> None:
        self.examined += 1
        if time.monotonic() >= self.deadline or self.examined > 16384:
            raise PolicyError("legacy absence filesystem observation exceeded its budget")

    def directory(self, path: Path) -> tuple[int, ...] | None:
        self.check()
        if not path_present(path):
            return None
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise PolicyError(f"legacy unit search location is not a directory: {path}")
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    def inspect(self, roots: tuple[Path, ...]) -> list[str]:
        blockers: set[str] = set()
        observed: dict[Path, tuple[int, ...] | None] = {}

        def entry(path: Path) -> None:
            self.check()
            info = path.lstat()
            if path.name in _ARTIFACT_NAMES:
                blockers.add(str(path))
            if stat.S_ISLNK(info.st_mode) and path.resolve().name in _NAMES:
                blockers.add(str(path))

        for root in dict.fromkeys(roots):
            before = self.directory(root)
            observed[root] = before
            if before is None:
                continue
            for path in root.iterdir():
                entry(path)
                if path.name.endswith((".wants", ".requires", ".upholds")):
                    nested = self.directory(path)
                    observed[path] = nested
                    if nested is not None:
                        for child in path.iterdir():
                            entry(child)
                        if self.directory(path) != nested:
                            raise PolicyError("legacy activation directory changed during observation")
            if self.directory(root) != before:
                raise PolicyError("legacy unit search directory changed during observation")
        if any(observed.get(path) != identity for path, identity in self.directories.items()):
            raise PolicyError("legacy unit search files changed during observation")
        self.directories = observed
        return sorted(blockers)


def _new_bus(uid: int) -> MessageBus:
    from dbus_next.aio.message_bus import MessageBus
    from dbus_next.auth import AuthExternal

    return MessageBus(
        bus_address=f"unix:path=/run/user/{uid}/bus",
        auth=cast(Callable[[], AuthExternal], AuthExternal)(), negotiate_unix_fd=False,
    )


async def _call(
    bus: MessageBus, destination: str, member: str, *, signature: str = "",
    body: list[object] | None = None, property_read: bool = False,
) -> Message:
    from dbus_next.message import Message
    from dbus_next.constants import MessageFlag, MessageType

    request = Message(
        destination=destination,
        path=_BUS_PATH if destination == _BUS else _MANAGER_PATH,
        interface=(
            _BUS if destination == _BUS else
            "org.freedesktop.DBus.Properties" if property_read else _INTERFACE
        ),
        member=member, signature=signature, body=body or [],
        flags=MessageFlag.NO_AUTOSTART,
    )
    reply = await bus.call(request)
    if (
        not isinstance(reply, Message)
        or reply.message_type not in (MessageType.METHOD_RETURN, MessageType.ERROR)
        or reply.sender != destination or reply.unix_fds
        or type(reply.reply_serial) is not int or reply.reply_serial <= 0
        or reply.reply_serial != request.serial
    ):
        raise PolicyError("legacy absence manager returned an incompatible response")
    return reply


def _value(reply: Message, signature: str) -> object:
    from dbus_next.constants import MessageType

    if (
        reply.message_type != MessageType.METHOD_RETURN
        or reply.signature != signature or len(reply.body) != 1
    ):
        raise PolicyError(f"legacy absence manager observation failed: {reply.error_name}")
    return reply.body[0]


async def _owner(bus: MessageBus, uid: int) -> str:
    owner = _value(await _call(bus, _BUS, "GetNameOwner", signature="s", body=[_MANAGER]), "s")
    if not isinstance(owner, str) or re.fullmatch(r":[0-9]+(?:\.[0-9]+)+", owner) is None:
        raise PolicyError("legacy absence manager owner is invalid")
    account = _value(
        await _call(bus, _BUS, "GetConnectionUnixUser", signature="s", body=[owner]), "u",
    )
    if type(account) is not int or account != uid:
        raise PolicyError("legacy absence manager belongs to another account")
    return owner


async def _paths(bus: MessageBus, owner: str) -> tuple[Path, ...]:
    from dbus_next.signature import Variant

    value = _value(await _call(
        bus, owner, "Get", signature="ss", body=[_INTERFACE, "UnitPath"], property_read=True,
    ), "v")
    if (
        not isinstance(value, Variant) or value.signature != "as"
        or not isinstance(value.value, list) or not 1 <= len(value.value) <= 256
        or any(
            not isinstance(path, str) or len(path) > 4096 or "\0" in path
            or not PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
            for path in value.value
        )
    ):
        raise PolicyError("legacy absence manager search path is invalid")
    return tuple(Path(path) for path in cast(list[str], value.value))


async def _observe(home: Path, config: Path) -> list[str]:
    if sys.platform != "linux":
        raise PolicyError("legacy absence requires the Linux account manager")
    from dbus_next.constants import MessageType

    uid = os.getuid()
    if uid != os.geteuid():
        raise PolicyError("legacy absence requires the operating-system account identity")
    deadline = time.monotonic() + 5
    scan = _Scan(deadline)
    local = tuple(dict.fromkeys((home / ".config/systemd/user", config / "systemd/user")))
    if blockers := scan.inspect(local):
        return blockers
    bus = _new_bus(uid)
    try:
        async def read() -> list[str]:
            await bus.connect()
            owner = await _owner(bus, uid)
            paths = await _paths(bus, owner)
            roots = tuple(dict.fromkeys((*local, *paths)))
            if blockers := scan.inspect(roots):
                return blockers
            loaded: list[str] = []
            for name in _NAMES:
                reply = await _call(bus, owner, "GetUnit", signature="s", body=[name])
                if reply.message_type == MessageType.METHOD_RETURN:
                    _value(reply, "o")
                    loaded.append(f"{name} (loaded; absence is not verified)")
                elif not (
                    reply.error_name == _MANAGER + ".NoSuchUnit"
                    and reply.signature == "s" and len(reply.body) == 1
                    and isinstance(reply.body[0], str)
                ):
                    raise PolicyError(f"legacy unit absence is unknown: {name}: {reply.error_name}")
            if await _paths(bus, owner) != paths or await _owner(bus, uid) != owner:
                raise PolicyError("legacy absence manager changed during observation")
            return sorted(set(loaded + scan.inspect(roots)))

        return await asyncio.wait_for(read(), timeout=max(0.0, deadline - time.monotonic()))
    finally:
        cast(Callable[[], None], bus.disconnect)()
        await asyncio.wait_for(
            cast(Callable[[], Awaitable[None]], bus.wait_for_disconnect)(), timeout=1,
        )


def read_linux_absence(home: Path, config: Path) -> list[str]:
    """Own one same-generation observation child, including blocking construction."""
    from .automatic_updates_process import update_environment
    from .runtime_identity import running_slot
    from .self_install import default_root

    if sys.platform != "linux":
        raise PolicyError("legacy scheduler absence fallback is not qualified on this platform")
    slot = running_slot()
    prefix = (
        [sys.executable, "-I", "-S", "-B", "-X", "utf8",
         str(slot / ".runtime-bootstrap/runtime_launcher.py")]
        if slot is not None else [sys.executable, "-I", "-B"]
    )
    command = [
        *prefix, "-m", "worktree_manager.automatic_updates_absence",
        "--home", str(home), "--config", str(config),
    ]
    timeout = _OBSERVATION_TIMEOUT
    response_margin = min(1.0, timeout / 10)
    try:
        result = run_caller_owned(
            command, timeout=timeout, max_stdout_bytes=65536, max_stderr_bytes=65536,
            env=update_environment(default_root()),
            budget=OwnedExecutionBudget.from_timeout(
                timeout - response_margin,
                cleanup_reserve=min(2.0, (timeout - response_margin) / 4),
            ),
        )
    except OwnedCleanupError:
        raise
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise PolicyError(f"legacy absence observation failed or is unconfirmed: {exc}") from exc
    if result.returncode:
        raise PolicyError(
            "legacy absence observation failed or is unconfirmed: "
            + str(result.stderr or result.stdout).strip()[:2000]
        )
    try:
        value = json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise PolicyError("legacy absence observation returned invalid JSON") from exc
    if (
        not isinstance(value, dict) or type(value.get("contract")) is not int
        or value["contract"] != 1 or not isinstance(value.get("blockers"), list)
        or value.get("execution_source") != str(Path(__file__).resolve())
        or any(not isinstance(item, str) or not item for item in value["blockers"])
    ):
        raise PolicyError("legacy absence observation returned an incompatible result")
    return cast(list[str], value["blockers"])


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if sys.platform != "linux" or any(
            not path.is_absolute() or ".." in path.parts or "\0" in str(path)
            for path in (args.home, args.config)
        ):
            raise PolicyError("legacy absence requires Linux and absolute account configuration paths")
        blockers = asyncio.run(_observe(args.home, args.config))
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"legacy absence is unconfirmed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "contract": 1, "execution_source": str(Path(__file__).resolve()), "blockers": blockers,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
