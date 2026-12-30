"""Launch-scoped, live caller admission; no durable receipt or replay authority."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from .osutil import process_start_time

CONTEXT_ENV = "AGENT_DRIVER_STARTUP_ADMISSION"
_LIMIT = 1024 * 1024
_REASON_LIMIT = 512
_STARTUP_COMMITTED = b"\x01"
_LOCAL_PATH_PATTERN = re.compile(
    r"(?:[A-Za-z]:[\\/][^\r\n'\",;)]+|\\\\[^\r\n'\",;)]+|/(?:Users|home|tmp|var|etc|mnt|opt)/[^\r\n'\",;)]+)"
)


def sanitize_refusal_reason(text: str) -> str:
    """Return a bounded, single-line refusal reason without local path identifiers."""
    scrubbed = _LOCAL_PATH_PATTERN.sub("<local-path>", text)
    compact = " ".join(scrubbed.split())
    return compact if len(compact) <= _REASON_LIMIT else compact[: _REASON_LIMIT - 3] + "..."


def prepare_private_startup_platform() -> None:
    """Require a tree owner for a Host that can be abandoned before indexing."""
    if sys.platform.startswith("linux"):
        return  # The receiving launcher preflights its pinned subreaper drain.
    if sys.platform == "win32":
        from ..winjob import setup_kill_on_close_job

        if setup_kill_on_close_job(allow_breakaway=False):
            return
    raise RuntimeError("Private Session Host startup requires owned descendant cleanup")


def write_startup_commit(writer: int) -> None:
    if os.write(writer, _STARTUP_COMMITTED) != 1:
        raise OSError("The Host did not receive its startup commitment")


class StartupHandoff:
    """An original launcher owns the only writer until its Host is indexed."""

    def __init__(self) -> None:
        self.reader: int | None
        self._writer: int | None
        self.reader, self._writer = os.pipe()

    @property
    def writer(self) -> int:
        if self._writer is None:
            raise RuntimeError("The Host startup handoff is already closed")
        return self._writer

    def close_reader(self) -> None:
        if self.reader is not None:
            reader, self.reader = self.reader, None
            os.close(reader)

    def close(self) -> None:
        try:
            self.close_reader()
        finally:
            if self._writer is not None:
                writer, self._writer = self._writer, None
                os.close(writer)

    def commit(self) -> None:
        try:
            write_startup_commit(self.writer)
        finally:
            self.close()


async def wait_for_startup_abandonment(
    reader: int, *, stop: Callable[[], asyncio.Task[None]],
) -> bool:
    """Return true on commitment; on EOF, stop the owner before returning false."""
    loop = asyncio.get_running_loop()
    result: asyncio.Future[bool] = loop.create_future()
    descriptor = os.dup(reader)

    def publish(committed: bool) -> None:
        if not result.done():
            result.set_result(committed)

    def receive() -> None:
        try:
            committed = os.read(descriptor, 1) == _STARTUP_COMMITTED
        except OSError:
            committed = False
        finally:
            os.close(descriptor)
        try:
            loop.call_soon_threadsafe(publish, committed)
        except RuntimeError:
            pass  # A normal Host shutdown may have closed the loop.

    # A blocked pipe must not hold up executor shutdown or lock buffered stdin
    # when explicit owner stop lets the Host exit with the writer still open.
    try:
        threading.Thread(target=receive, daemon=True).start()
    except RuntimeError:
        os.close(descriptor)
        raise
    if await result:
        return True
    await asyncio.shield(stop())
    return False


async def finish_host_tasks(
    server: asyncio.Task[Any], child: asyncio.Task[Any], *,
    host: Any, startup: asyncio.Task[bool] | None,
    owner_stop: asyncio.Future[asyncio.Task[None]] | None, stop: Callable[[], asyncio.Task[None]] | None,
    native_child: Any,
) -> None:
    if owner_stop is not None and owner_stop.done():
        await asyncio.shield(owner_stop.result())
        return
    if startup is not None and not startup.done():
        assert owner_stop is not None and stop is not None
        async def watch_exit() -> None:
            # asyncio publishes returncode independently of pipe EOF and wait().
            while native_child.returncode is None:
                await asyncio.sleep(0.025)

        native_exit = asyncio.create_task(watch_exit())
        try:
            done, _ = await asyncio.wait(
                (startup, owner_stop, native_exit, child, server), return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            native_exit.cancel()
            await asyncio.gather(native_exit, return_exceptions=True)
        if owner_stop in done:
            await asyncio.shield(owner_stop.result())
            return
        # A terminal event racing unobserved commitment still owes our drain.
        if startup not in done or child in done or server in done or native_child.returncode is not None:
            await asyncio.shield(stop())
            return
    if startup is not None and not await startup:
        return
    done, _ = await asyncio.wait((server, child), return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        if task is not server or not task.cancelled() or not host.closing:
            await task


def _bounded(text: str) -> str:
    return sanitize_refusal_reason(text)


def refusal_reason(exc: BaseException) -> str:
    """A bounded, single-line description of why the caller refused admission."""
    message = str(exc)
    return sanitize_refusal_reason(
        f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate startup admission field")
        result[key] = value
    return result


def _receive(connection: socket.socket) -> dict[str, Any]:
    def read(size: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            chunk = connection.recv(size - len(chunks))
            if not chunk:
                raise EOFError("Startup admission channel closed")
            chunks.extend(chunk)
        return bytes(chunks)

    size = struct.unpack("!I", read(4))[0]
    if not 0 < size <= _LIMIT:
        raise ValueError("Unsupported startup admission frame")
    value = json.loads(read(size), object_pairs_hook=_unique)
    if type(value) is not dict:
        raise ValueError("Unsupported startup admission document")
    return value


def _send(connection: socket.socket, value: dict[str, Any]) -> None:
    data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > _LIMIT:
        raise ValueError("Startup admission frame exceeds its bound")
    connection.sendall(struct.pack("!I", len(data)) + data)


class StartupAdmissionServer:
    """Only the retained Host may ask its original live caller to check effects."""

    def __init__(
        self, check: Callable[[dict[str, Any]], None], *,
        environment_keys: tuple[str, ...], timeout: float,
    ) -> None:
        birth = process_start_time(os.getpid())
        if birth is None:
            raise ValueError("Startup admission requires caller birth identity")
        self._check = check
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self._listener.settimeout(0.1)
        self._deadline = time.monotonic() + timeout
        self._nonce = secrets.token_hex(32)
        self._environment_keys = environment_keys
        self._connection: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()
        self.error: Exception | None = None
        self.context = json.dumps({
            "version": 1, "port": self._listener.getsockname()[1],
            "nonce": self._nonce, "parent_pid": os.getpid(), "parent_birth": birth,
            "environment_keys": list(environment_keys),
        }, separators=(",", ":"))

    def start(self, process: Any) -> None:
        birth = process_start_time(process.pid)
        if birth is None:
            self.close()
            raise ValueError("Startup admission requires retained Host birth identity")
        self._thread = threading.Thread(target=self._serve, args=(process, birth), daemon=True)
        self._thread.start()

    def _serve(self, process: Any, birth: str) -> None:
        try:
            while not self._closed.is_set() and time.monotonic() < self._deadline:
                if process.poll() is not None:
                    return
                try:
                    self._connection, _address = self._listener.accept()
                    break
                except socket.timeout:
                    continue
            else:
                return
            with self._connection as connection:
                connection.settimeout(max(0.001, self._deadline - time.monotonic()))
                while not self._closed.is_set() and time.monotonic() < self._deadline:
                    try:
                        value = _receive(connection)
                    except EOFError:
                        return
                    if (
                        set(value) != {
                            "version", "nonce", "host_pid", "parent_pid",
                            "argv", "cwd", "session_id", "environment",
                        }
                        or type(value["version"]) is not int or value["version"] != 1
                        or type(value["nonce"]) is not str
                        or not hmac.compare_digest(value["nonce"], self._nonce)
                        or type(value["host_pid"]) is not int or value["host_pid"] != process.pid
                        or type(value["parent_pid"]) is not int or value["parent_pid"] != os.getpid()
                        or process.poll() is not None or process_start_time(process.pid) != birth
                        or type(value["argv"]) is not list
                        or not all(type(arg) is str for arg in value["argv"])
                        or type(value["cwd"]) is not str or type(value["session_id"]) is not str
                        or type(value["environment"]) is not dict
                        or set(value["environment"]) != set(self._environment_keys)
                        or not all(v is None or type(v) is str for v in value["environment"].values())
                    ):
                        raise ValueError("Startup admission Host or request changed")
                    try:
                        self._check(value)
                    except Exception as exc:
                        self.error = exc
                        _send(connection, {
                            "version": 1, "accepted": False, "reason": refusal_reason(exc),
                        })
                        return
                    _send(connection, {"version": 1, "accepted": True})
        except (OSError, ValueError) as exc:
            if not self._closed.is_set():
                self.error = exc
        finally:
            self.close()

    def close(self) -> None:
        self._closed.set()
        self._listener.close()
        if self._connection is not None:
            try:
                self._connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._connection.close()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1)


class StartupAdmissionClient:
    def __init__(self, raw: str) -> None:
        value = json.loads(raw, object_pairs_hook=_unique)
        if (
            type(value) is not dict or set(value) != {
                "version", "port", "nonce", "parent_pid", "parent_birth", "environment_keys",
            }
            or type(value["version"]) is not int or value["version"] != 1
            or type(value["port"]) is not int or not 0 < value["port"] < 65536
            or type(value["nonce"]) is not str or len(value["nonce"]) != 64
            or type(value["parent_pid"]) is not int or value["parent_pid"] != os.getppid()
            or type(value["parent_birth"]) is not str
            or process_start_time(os.getppid()) != value["parent_birth"]
            or type(value["environment_keys"]) is not list
            or not all(type(key) is str and key for key in value["environment_keys"])
            or len(set(value["environment_keys"])) != len(value["environment_keys"])
        ):
            raise ValueError("Unsupported startup admission caller")
        self._context = value
        self._connection = socket.create_connection(("127.0.0.1", value["port"]), timeout=15)

    def check(
        self, argv: list[str], cwd: str | None, session_id: str, environment: dict[str, str],
    ) -> None:
        value = self._context
        if (
            os.getppid() != value["parent_pid"]
            or process_start_time(value["parent_pid"]) != value["parent_birth"]
        ):
            raise ValueError("Original startup admission caller changed")
        _send(self._connection, {
            "version": 1, "nonce": value["nonce"],
            "host_pid": os.getpid(), "parent_pid": os.getppid(),
            "argv": argv, "cwd": cwd or os.getcwd(), "session_id": session_id,
            "environment": {key: environment.get(key) for key in value["environment_keys"]},
        })
        result = _receive(self._connection)
        if (
            set(result) not in ({"version", "accepted"}, {"version", "accepted", "reason"})
            or type(result["version"]) is not int or result["version"] != 1
            or type(result["accepted"]) is not bool
        ):
            raise ValueError("Original caller refused startup admission")
        if result["accepted"] is not True:
            reason = result.get("reason")
            if type(reason) is str and reason:
                raise ValueError(
                    f"Original caller refused startup admission: {_bounded(reason)}"
                )
            raise ValueError("Original caller refused startup admission")

    def close(self) -> None:
        self._connection.close()
