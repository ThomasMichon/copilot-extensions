"""Foreground Gateway registration; the existing deployment owner supervises it."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import time
import uuid
from types import FrameType
from collections.abc import Coroutine, Callable
from typing import Any, Protocol, TYPE_CHECKING, cast

from fleet_manager.credential_references import load_service_credentials
from fleet_manager.gateway_service_connector import ServiceConnector
from fleet_manager.private_state import create_private_file, private_directory, windows_private
from single_instance_lease import SingleInstance, pid_alive
from zdd.diagnostics import process_start_time

from .config import SSHServiceError, ServiceConfig, absolute, check
from .gateway import SSHService, _drain
from .store import DirectoryStore as DirectoryStore

if TYPE_CHECKING:
    from aiohttp import ClientSession
    from .local_control import LocalControl
    from .relay import NativeRelay, PosixOperations
    from .writer import FencedWriter

SignalHandler = Callable[[int, FrameType | None], Any] | int | None


class RegisteredConnector(Protocol):
    def run(self, stop: asyncio.Event) -> Coroutine[Any, Any, None]: ...


class RegisteredRelay(Protocol):
    def run(self, stop: asyncio.Event, ready: asyncio.Event) -> Coroutine[Any, Any, None]: ...


_LEASE = "agent-ssh-service.lock"
_READINESS_SCHEMA = "agent-ssh.readiness"
_READINESS_VERSION = 1


def _read_boot_id() -> str | None:
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return boot_id or None


def _process_identity(pid: int) -> str | None:
    start_time = process_start_time(pid)
    if start_time is None:
        return None
    boot_id = _read_boot_id()
    return f"{boot_id}:{start_time}" if boot_id is not None else start_time


def _write_readiness(
    path: Path, *, slot: str, gateway_origin: str, connected: bool
) -> bool:
    target = absolute(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    payload = {
        "schema": _READINESS_SCHEMA,
        "version": _READINESS_VERSION,
        "pid": pid,
        "process_start_time": _process_identity(pid),
        "slot": slot,
        "gateway_origin": gateway_origin,
        "connected": connected,
        "updated_at": time.time(),
    }
    tmp = target.with_name(f".{target.name}.{pid}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        try:
            os.replace(tmp, target)
        except PermissionError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32}:
                raise
            # A Windows --check-ready reader can briefly deny delete/rename sharing;
            # leave the prior marker in place and retry on the next tick.
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _read_owned_readiness_marker(path: Path) -> tuple[bool, dict[str, Any] | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None
    if isinstance(data, dict) and data.get("schema") == _READINESS_SCHEMA:
        return True, data
    return False, None


def invalidate_readiness(
    path: Path,
    *,
    slot: str = "",
    gateway_origin: str = "",
    force: bool = False,
    create: bool = False,
) -> None:
    """Clear any stale readiness marker at foreground startup without clobbering another live owner."""
    target = absolute(str(path))
    if not force:
        if not target.exists():
            if not create:
                return
        else:
            is_marker, data = _read_owned_readiness_marker(target)
            if not is_marker:
                if not create:
                    return
            elif data is not None:
                other_pid = data.get("pid")
                recorded_start = data.get("process_start_time")
                if (
                    isinstance(other_pid, int)
                    and not isinstance(other_pid, bool)
                    and other_pid > 0
                    and other_pid != os.getpid()
                    and isinstance(recorded_start, str)
                    and recorded_start
                    and pid_alive(other_pid)
                    and _process_identity(other_pid) == recorded_start
                ):
                    return
    _write_readiness(target, slot=slot, gateway_origin=gateway_origin, connected=False)


def check_readiness(path: Path, *, max_age_seconds: float = 30.0) -> bool:
    """Return True iff the foreground SSH service is live and attached to Gateway."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if (
        data.get("schema") != _READINESS_SCHEMA
        or data.get("version") != _READINESS_VERSION
        or data.get("connected") is not True
    ):
        return False
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if not pid_alive(pid):
        return False
    recorded_start = data.get("process_start_time")
    if not isinstance(recorded_start, str) or not recorded_start:
        return False
    live_start = _process_identity(pid)
    if live_start is None or live_start != recorded_start:
        return False
    updated_at = data.get("updated_at")
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        return False
    age = time.time() - float(updated_at)
    return -5.0 <= age <= max_age_seconds


async def _publish_readiness(
    connector: Any,
    readiness_file: Path,
    *,
    slot: str,
    gateway_origin: str,
    stop: asyncio.Event,
) -> None:
    connected_event = getattr(connector, "connected", None)
    _write_readiness(
        readiness_file, slot=slot, gateway_origin=gateway_origin, connected=False
    )
    try:
        if not isinstance(connected_event, asyncio.Event):
            await stop.wait()
            return
        while not stop.is_set():
            if not connected_event.is_set():
                wait_conn = asyncio.create_task(connected_event.wait())
                wait_stop = asyncio.create_task(stop.wait())
                try:
                    await asyncio.wait(
                        {wait_conn, wait_stop}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    wait_conn.cancel()
                    wait_stop.cancel()
                    await _drain(wait_conn, wait_stop)
                if stop.is_set():
                    break
            _write_readiness(
                readiness_file, slot=slot, gateway_origin=gateway_origin, connected=True
            )
            while connected_event.is_set() and not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set():
                    break
                if connected_event.is_set():
                    _write_readiness(
                        readiness_file,
                        slot=slot,
                        gateway_origin=gateway_origin,
                        connected=True,
                    )
            if not stop.is_set() and not connected_event.is_set():
                _write_readiness(
                    readiness_file,
                    slot=slot,
                    gateway_origin=gateway_origin,
                    connected=False,
                )
    finally:
        try:
            _write_readiness(
                readiness_file, slot=slot, gateway_origin=gateway_origin, connected=False
            )
        except (OSError, SSHServiceError):
            pass


async def _observe_writer(writer: FencedWriter) -> str | None:
    probe = asyncio.create_task(asyncio.to_thread(writer.observed_owner))
    try:
        return await asyncio.shield(probe)
    except asyncio.CancelledError:
        await _drain(probe)
        raise


async def _require_writer(writer: FencedWriter) -> None:
    owner = await _observe_writer(writer)
    check(owner is not None, "service-writer-unavailable")
    check(owner == writer.owner, "stale-service-writer")


async def _fenced_access(writer: FencedWriter,
                         access_token: Callable[[], Coroutine[Any, Any, str]]) -> str:
    await _require_writer(writer)
    access = await access_token()
    await _require_writer(writer)
    return access


class FencedConnector(ServiceConnector):
    """Do not publish an admission ticket returned after this owner was fenced."""

    def __init__(self, *, writer: FencedWriter, **options: Any) -> None:
        self.writer = writer
        super().__init__(**options)

    async def _admit(self, session: ClientSession) -> str:
        await _require_writer(self.writer)
        ticket = await super()._admit(session)
        await _require_writer(self.writer)
        return ticket

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await super().run(stop)
                return
            except SSHServiceError as error:
                if str(error) == "service-writer-unavailable":
                    try:
                        await asyncio.wait_for(stop.wait(), 0.25)
                    except asyncio.TimeoutError:
                        continue
                    return
                if str(error) != "stale-service-writer" or await _observe_writer(self.writer) == self.writer.owner:
                    raise
                await stop.wait()
                return


class UnsettledRelay(RuntimeError):
    def __init__(self, relay: NativeRelay, lease: SingleInstance,
                 previous: dict[signal.Signals, SignalHandler]) -> None:
        self.relay, self.lease = relay, lease
        self.previous = previous
        super().__init__("native-relay-cleanup-unconfirmed")

    async def settle(self) -> None:
        from agent_procutil.native_child import NativeChildCleanupError

        while True:
            if self.relay.custody is not None:
                try:
                    cast(subprocess.Popen[bytes], self.relay.process).returncode = self.relay.custody.retire()
                except NativeChildCleanupError:
                    pass
                else:
                    self.lease.release()
                    for selected_signal, handler in self.previous.items():
                        signal.signal(selected_signal, handler)
                    self.previous.clear()
                    return
            logging.getLogger(__name__).error(
                "ssh-native-relay-cleanup-unconfirmed code=foreground-custody-retained")
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                continue


async def registered_lifetime(
    connector: RegisteredConnector,
    relay: RegisteredRelay | None,
    stop: asyncio.Event,
    *,
    readiness_file: Path | None = None,
    slot: str = "",
    gateway_origin: str = "",
) -> None:
    tasks: list[asyncio.Task[None]] = []
    readiness_task: asyncio.Task[None] | None = None
    try:
        if readiness_file is not None:
            _write_readiness(
                readiness_file,
                slot=slot,
                gateway_origin=gateway_origin,
                connected=False,
            )
            readiness_task = asyncio.create_task(
                _publish_readiness(
                    connector,
                    readiness_file,
                    slot=slot,
                    gateway_origin=gateway_origin,
                    stop=stop,
                )
            )
        if relay is not None:
            ready = asyncio.Event()
            child = asyncio.create_task(relay.run(stop, ready))
            tasks.append(child)
            readiness = asyncio.create_task(ready.wait())
            stopping = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait(
                    {readiness, stopping, child}, return_when=asyncio.FIRST_COMPLETED)
                if child in done:
                    await child
                    check(stop.is_set(), "native-relay-stopped-before-registration")
                if stop.is_set():
                    return
            finally:
                readiness.cancel()
                stopping.cancel()
                await _drain(readiness, stopping)
        tasks.append(asyncio.create_task(connector.run(stop)))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
        check(stop.is_set(), "registered-ssh-lifetime-ended")
    finally:
        stop.set()
        if readiness_task is not None:
            await _drain(readiness_task)
        results, interrupted = await _drain(*tasks)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if interrupted:
            raise asyncio.CancelledError


async def run(config: ServiceConfig, *, stop: asyncio.Event | None = None,
              lifecycle: LocalControl | None = None,
              readiness_file: Path | None = None) -> None:
    stop = stop if stop is not None else asyncio.Event()
    if stop.is_set():
        return
    selected = config.to_dict()
    root = absolute(selected["data_dir"])
    private_directory(root)
    if readiness_file is not None:
        invalidate_readiness(
            readiness_file,
            slot=str(selected["slot"]),
            gateway_origin=str(selected["gateway_origin"]),
            create=False,
        )
    lease_path = absolute(str(root / _LEASE))
    if os.name == "nt":
        for name in ("directory.sqlite3", "directory.sqlite3-journal",
                     "directory.sqlite3-wal", "directory.sqlite3-shm", _LEASE):
            path = absolute(str(root / name))
            if path.exists():
                check(path.is_file() and path.stat().st_nlink == 1, "invalid-directory-store")
                # SQLite creates recovery files with the token's default owner.
                # Privileged ownership does not widen the same closed access grants.
                windows_private(path, privileged_owner=name.startswith("directory.sqlite3-"))
    if lease_path.exists():
        info = lease_path.stat()
        check(lease_path.is_file() and info.st_nlink == 1 and (
            os.name == "nt" or (info.st_uid == cast("PosixOperations", os).getuid() and info.st_mode & 0o022 == 0)
        ), "invalid-service-lease")
    check((root / "directory.sqlite3").exists()
          or {entry.name for entry in root.iterdir()} <= (
              {_LEASE, ".local-service"} if lifecycle is not None else {_LEASE}),
          "unowned-service-data-directory")
    credentials = load_service_credentials(
        proof_key_file=absolute(selected["proof_key_file"]),
        access_token_file=absolute(selected["access_token_file"]),
    )
    lease = SingleInstance(str(root), service="agent-ssh-service")
    if os.name == "nt":
        try:
            descriptor = create_private_file(lease.lock_path)
        except FileExistsError:
            windows_private(lease.lock_path)
        else:
            os.close(descriptor)
    if lifecycle is None:
        lease.acquire()
    service = None
    relay = None
    previous: dict[signal.Signals, SignalHandler] = {}
    loop = asyncio.get_running_loop()

    def withdraw(_signal: int | None = None, _frame: FrameType | None = None) -> None:
        loop.call_soon_threadsafe(stop.set)

    try:
        for selected_signal in (signal.SIGINT, signal.SIGTERM):
            previous[selected_signal] = signal.signal(selected_signal, withdraw)
        if lifecycle is None:
            store = DirectoryStore(config)
        else:
            await lifecycle.prepare(stop=stop, lease=lease)
            if not await lifecycle.wait_activation():
                return
            activation = asyncio.create_task(asyncio.to_thread(lifecycle.writer.activate))
            try:
                store = await asyncio.shield(activation)
            except asyncio.CancelledError:
                stop.set()
                await _drain(activation)
                raise
            original_access = credentials.access_token

            async def current_access() -> str:
                return await _fenced_access(lifecycle.writer, original_access)

            credentials_access = current_access
        if readiness_file is not None:
            invalidate_readiness(
                readiness_file,
                slot=str(selected["slot"]),
                gateway_origin=str(selected["gateway_origin"]),
                force=True,
                create=True,
            )
        if "relay" in selected:
            from .relay import NativeRelay

            relay = NativeRelay(store)
        service = SSHService(store, reconcile_relay=relay.reconcile if relay else None)
        connector_type = ServiceConnector if lifecycle is None else FencedConnector
        connector_options: dict[str, Any] = (
            {} if lifecycle is None else {"writer": lifecycle.writer}
        )
        connector = connector_type(
            **connector_options,
            slot=selected["slot"], gateway_origin=selected["gateway_origin"],
            access_token_callback=(
                credentials.access_token if lifecycle is None else credentials_access
            ), proof_key=credentials.proof_key,
            gateway_ca=selected["gateway_ca"], handler=service.binding,
            methods=frozenset({"GET", "POST"}),
        )
        if lifecycle is not None:
            lifecycle.attach(
                store=store, service=service, connector=connector,
                relay=relay, stop=stop, lease=lease,
            )
        await registered_lifetime(
            connector,
            relay,
            stop,
            readiness_file=readiness_file,
            slot=selected["slot"],
            gateway_origin=selected["gateway_origin"],
        )
    finally:
        result: list[Any]
        result, interrupted = [], False
        if service is not None:
            result, interrupted = await _drain(asyncio.create_task(service.close()))
        if relay is not None and relay.process is not None and relay.process.returncode is None:
            raise UnsettledRelay(relay, lease, previous)
        for selected_signal, handler in previous.items():
            signal.signal(selected_signal, handler)
        lease.release()
        for failure in result:
            if isinstance(failure, BaseException):
                raise failure
        if interrupted:
            raise asyncio.CancelledError
