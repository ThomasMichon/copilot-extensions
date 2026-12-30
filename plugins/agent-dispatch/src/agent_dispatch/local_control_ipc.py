"""OS-authenticated local control IPC transport and non-env capability helpers.

Provides a dedicated non-TCP local control channel between the coordinator and
same-user local clients (emitters, local CLI) without relying on inherited
environment variables or an extra local control token:

- Linux / POSIX: ``AF_UNIX`` stream socket inside a ``0700`` user-owned
  directory (socket ``0600``), mutually authenticated via kernel
  ``SO_PEERCRED`` (and process start-time match on the client side).
- Windows: owner-only DACL Named Pipe with ``PIPE_REJECT_REMOTE_CLIENTS``,
  mutually authenticated via ``ImpersonateNamedPipeClient`` + ``OpenThreadToken``
  and ``GetNamedPipeClientProcessId`` / ``GetNamedPipeServerProcessId`` +
  process-token SID and process start-time verification.

TCP endpoints (loopback, LAN, remote, ``--shared``, federated) never attach
``LOCAL_OS_PEER_SCOPE_KEY`` and remain explicitly bearer-authenticated.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import secrets
import select
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import unquote, urlsplit

import h11

from .client_control import (
    CONTROL_CREDENTIAL_ENV_KEYS as CONTROL_CREDENTIAL_ENV_KEYS,
)
from .client_control import (
    _ordinary_regular_file,
)
from .client_control import (
    read_control_token_file as read_control_token_file,
)
from .client_control import (
    read_control_token_stdin as read_control_token_stdin,
)
from .client_control import (
    resolve_control_token_vault_ref as resolve_control_token_vault_ref,
)
from .client_control import (
    strip_control_credential_env as strip_control_credential_env,
)
from .local_control_ipc_client import (
    AsyncLocalControlIPCTransport as AsyncLocalControlIPCTransport,
)
from .local_control_ipc_client import (
    LocalControlIPCTransport as LocalControlIPCTransport,
)

if TYPE_CHECKING:
    from .local_control_ipc_win import WinPipeAPI

LOCAL_OS_PEER_SCOPE_KEY = "dispatch_local_os_peer"
CONTROL_ENDPOINT_FILENAME = "control-endpoint.json"

_MAX_CONTROL_DESCRIPTOR_BYTES = 16 * 1024
_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_MAX_CONCURRENT_CONNECTIONS = 32
_MAX_CONCURRENT_STREAMS = 64
_UNIX_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_UNIX_CRED_STRUCT = struct.Struct("3i")


class _WorkerSlot:
    """Tracks whether an active IPC worker holds a control slot or a streaming slot."""

    def __init__(
        self,
        control_sem: threading.BoundedSemaphore,
        stream_sem: threading.BoundedSemaphore,
    ) -> None:
        self._control_sem = control_sem
        self._stream_sem = stream_sem
        self._lock = threading.Lock()
        self._kind: str = "control"

    def promote_to_stream(self) -> bool:
        """Transfer slot ownership from the control pool to the streaming pool."""
        with self._lock:
            if self._kind == "stream":
                return True
            if self._kind != "control":
                return False
            if not self._stream_sem.acquire(blocking=False):
                return False
            self._kind = "stream"
            self._control_sem.release()
            return True

    @property
    def is_stream(self) -> bool:
        with self._lock:
            return self._kind == "stream"

    def release(self) -> None:
        with self._lock:
            kind = self._kind
            self._kind = "released"
        if kind == "control":
            self._control_sem.release()
        elif kind == "stream":
            self._stream_sem.release()


def _is_streaming_request(
    method: str, target: str, headers: list[tuple[bytes, bytes]],
) -> bool:
    if method.upper() != "GET":
        return False
    path = unquote(urlsplit(target).path or "/")
    if path == "/events":
        return True
    return any(
        k.lower() == b"accept" and b"text/event-stream" in v.lower()
        for k, v in headers
    )


def _send_stream_capacity_exhausted(
    conn: h11.Connection, stream: _ByteStream, timeout: float,
) -> None:
    payload = b'{"detail":"local control stream capacity exhausted"}'
    wire = (
        conn.send(
            h11.Response(
                status_code=503,
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            )
        )
        + conn.send(h11.Data(data=payload))
        + conn.send(h11.EndOfMessage())
    )
    stream.write_all(wire, timeout)


@dataclass(frozen=True)
class LocalOSPeer:
    """Server-verified same-user OS peer attached to the ASGI scope."""

    pid: int
    principal: str
    transport: str
    authenticated: bool = True


@dataclass(frozen=True)
class LocalControlEndpoint:
    """Advertised OS-authenticated local control endpoint descriptor."""

    transport: str
    endpoint: str
    pid: int
    process_start_time: str
    version: str = ""


class _ByteStream(Protocol):
    def read(self, size: int, timeout: float) -> bytes: ...
    def write_all(self, data: bytes, timeout: float) -> None: ...
    def shutdown(self) -> None: ...
    def close(self) -> None: ...


def local_control_ipc_supported() -> bool:
    """True on platforms with kernel same-user peer authentication for local IPC."""
    if sys.platform == "win32":
        return True
    if sys.platform.startswith("linux") and hasattr(socket, "AF_UNIX"):
        return True
    return False


def _process_birth(pid: int) -> str | None:
    try:
        from zdd.diagnostics import process_start_time

        return process_start_time(pid)
    except Exception:
        return None


def write_control_endpoint(
    run_directory: Path, endpoint: LocalControlEndpoint,
) -> Path | None:
    """Atomically advertise the coordinator's local OS-authenticated control endpoint."""
    from .rendezvous import _endpoint_lock, _replace_endpoint

    try:
        run_directory.mkdir(parents=True, exist_ok=True)
        path = run_directory / CONTROL_ENDPOINT_FILENAME
        payload = json.dumps({
            "schema": 1,
            "transport": endpoint.transport,
            "endpoint": endpoint.endpoint,
            "pid": endpoint.pid,
            "process_start_time": endpoint.process_start_time,
            "version": endpoint.version,
        }, sort_keys=True).encode("utf-8")
        with _endpoint_lock(run_directory):
            suffix = f".{CONTROL_ENDPOINT_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            tmp = run_directory / suffix
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            _replace_endpoint(tmp, path)
        return path
    except OSError:
        return None


def read_control_endpoint(run_directory: Path) -> LocalControlEndpoint | None:
    """Read ``<run_dir>/control-endpoint.json`` safely without following symlinks."""
    path = run_directory / CONTROL_ENDPOINT_FILENAME
    try:
        info = path.lstat()
    except OSError:
        return None
    if not _ordinary_regular_file(info) or info.st_size > _MAX_CONTROL_DESCRIPTOR_BYTES:
        return None
    getuid = getattr(os, "getuid", None)
    if getuid is not None and (info.st_uid != getuid() or bool(info.st_mode & 0o022)):
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        return None
    transport = raw.get("transport")
    endpoint = raw.get("endpoint")
    pid = raw.get("pid")
    birth = raw.get("process_start_time")
    version = raw.get("version") or ""
    if (
        transport not in ("unix", "pipe")
        or not isinstance(endpoint, str) or not endpoint
        or type(pid) is not int or pid <= 0
        or not isinstance(birth, str) or not birth
        or not isinstance(version, str)
    ):
        return None
    return LocalControlEndpoint(
        transport=transport, endpoint=endpoint, pid=pid,
        process_start_time=birth, version=version,
    )


def clear_control_endpoint(
    run_directory: Path, *, pid: int, endpoint: str | None = None,
) -> None:
    """Remove ``control-endpoint.json`` under the mutation lock only if still owned."""
    from .rendezvous import _endpoint_lock

    if not run_directory.exists():
        return
    try:
        with _endpoint_lock(run_directory):
            current = read_control_endpoint(run_directory)
            if current is None or current.pid != pid:
                return
            if endpoint is not None and current.endpoint != endpoint:
                return
            (run_directory / CONTROL_ENDPOINT_FILENAME).unlink(missing_ok=True)
    except OSError:
        pass


def discover_local_control_endpoint(
    run_directory: Path, *, routing_directory: Path | None = None,
) -> LocalControlEndpoint | None:
    """Return the active local OS-authenticated control endpoint, or ``None``."""
    if not local_control_ipc_supported():
        return None
    ep = read_control_endpoint(run_directory)
    if ep is None:
        return None
    expected_transport = "pipe" if sys.platform == "win32" else "unix"
    if ep.transport != expected_transport:
        return None
    if routing_directory is not None:
        try:
            from zdd import routing

            table = routing.read_table(routing_directory, strict=True)
        except Exception:
            table = None
        if isinstance(table, dict):
            active_raw = table.get("active")
            active = (
                routing.Endpoint.from_dict(active_raw)
                if isinstance(active_raw, dict)
                else None
            )
            if active is not None and active.pid:
                if active.pid != ep.pid:
                    return None
                if (
                    active.process_start_time
                    and active.process_start_time != ep.process_start_time
                ):
                    return None
    live_birth = _process_birth(ep.pid)
    if live_birth is None or live_birth != ep.process_start_time:
        return None
    if ep.transport == "unix":
        try:
            sinfo = Path(ep.endpoint).lstat()
        except OSError:
            return None
        if not stat.S_ISSOCK(sinfo.st_mode):
            return None
    return ep


# -- OS-specific streams & peer authentication -------------------------------


def _ensure_private_unix_dir(run_directory: Path) -> Path:
    ctrl_dir = run_directory / "ctrl"
    ctrl_dir.mkdir(parents=True, exist_ok=True)
    info = ctrl_dir.lstat()
    getuid = getattr(os, "getuid", None)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise OSError("control socket directory must be a physical directory")
    if getuid is not None and info.st_uid != getuid():
        raise PermissionError("control socket directory is not owned by the current user")
    if info.st_mode & 0o077:
        os.chmod(ctrl_dir, 0o700)
    return ctrl_dir


def _unix_socket_path(run_directory: Path) -> Path:
    ctrl_dir = _ensure_private_unix_dir(run_directory)
    name = f"c-{os.getpid()}-{secrets.token_hex(4)}.sock"
    candidate = ctrl_dir / name
    if len(str(candidate).encode("utf-8")) <= 104:
        return candidate
    getuid = getattr(os, "getuid", None)
    uid_tag = str(getuid()) if getuid is not None else "user"
    fallback_dir = Path(tempfile.gettempdir()) / f"ad-ctrl-{uid_tag}"
    fallback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    finfo = fallback_dir.lstat()
    if stat.S_ISLNK(finfo.st_mode) or (getuid is not None and finfo.st_uid != getuid()):
        raise PermissionError("fallback control socket directory is untrusted")
    if finfo.st_mode & 0o077:
        os.chmod(fallback_dir, 0o700)
    return fallback_dir / name


def _unix_peer_cred(conn: socket.socket) -> LocalOSPeer | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, _UNIX_SO_PEERCRED, _UNIX_CRED_STRUCT.size)
        pid, uid, _gid = _UNIX_CRED_STRUCT.unpack(raw)
    except OSError:
        return None
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or pid <= 0 or uid != geteuid():
        return None
    return LocalOSPeer(pid=int(pid), principal=str(uid), transport="unix", authenticated=True)


class _UnixStream:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self, size: int, timeout: float) -> bytes:
        self._sock.settimeout(max(0.05, timeout))
        return self._sock.recv(size)

    def write_all(self, data: bytes, timeout: float) -> None:
        self._sock.settimeout(max(0.05, timeout))
        self._sock.sendall(data)

    def shutdown(self) -> None:
        with suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self.close()

    def close(self) -> None:
        with suppress(OSError):
            self._sock.close()


# -- ASGI bridge & HTTP/1.1 local control server -----------------------------


async def _invoke_asgi_streaming(
    app: Any,
    *,
    conn: h11.Connection,
    stream: _ByteStream,
    method: str,
    target: str,
    headers: list[tuple[bytes, bytes]],
    body: bytes,
    peer: LocalOSPeer,
    write_timeout: float,
    register_disconnect: Callable[[asyncio.Event], None],
    unregister_disconnect: Callable[[asyncio.Event], None],
    on_stream_response: Callable[[], bool] | None = None,
) -> None:
    parsed = urlsplit(target)
    raw_path_str = parsed.path or "/"
    decoded_path = unquote(raw_path_str)
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": decoded_path,
        "raw_path": raw_path_str.encode("latin-1"),
        "query_string": parsed.query.encode("latin-1"),
        "root_path": "",
        "headers": headers,
        "client": ("local-os-peer", 0),
        "server": ("local-control", 0),
        LOCAL_OS_PEER_SCOPE_KEY: peer,
    }
    delivered = False
    disconnect_event = asyncio.Event()
    register_disconnect(disconnect_event)

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    started = False
    finished = False

    async def send(message: dict[str, Any]) -> None:
        nonlocal started, finished
        if disconnect_event.is_set():
            return
        mtype = message["type"]
        if mtype == "http.response.start":
            status_code = int(message["status"])
            raw_headers = [(bytes(k), bytes(v)) for k, v in (message.get("headers") or ())]
            is_sse = any(
                k.lower() == b"content-type" and b"text/event-stream" in v.lower()
                for k, v in raw_headers
            )
            if is_sse and on_stream_response is not None and not on_stream_response():
                started = True
                finished = True
                try:
                    await asyncio.to_thread(
                        _send_stream_capacity_exhausted, conn, stream, write_timeout,
                    )
                except (OSError, TimeoutError):
                    pass
                disconnect_event.set()
                return
            out_headers = [
                (k, v)
                for k, v in raw_headers
                if k.lower() not in (b"transfer-encoding", b"connection")
            ]
            has_len = any(k.lower() == b"content-length" for k, _ in out_headers)
            if not has_len:
                out_headers.append((b"transfer-encoding", b"chunked"))
            wire = conn.send(h11.Response(status_code=status_code, headers=out_headers))
            started = True
            try:
                await asyncio.to_thread(stream.write_all, wire, write_timeout)
            except (OSError, TimeoutError):
                disconnect_event.set()
        elif mtype == "http.response.body":
            if not started or finished:
                return
            chunk = bytes(message.get("body") or b"")
            more_body = bool(message.get("more_body", False))
            wire = b""
            if chunk:
                wire += conn.send(h11.Data(data=chunk))
            if not more_body:
                wire += conn.send(h11.EndOfMessage())
                finished = True
            if wire:
                try:
                    await asyncio.to_thread(stream.write_all, wire, write_timeout)
                except (OSError, TimeoutError):
                    disconnect_event.set()

    try:
        await app(scope, receive, send)
    finally:
        disconnect_event.set()
        unregister_disconnect(disconnect_event)


def _serve_h11_connection(
    stream: _ByteStream,
    *,
    initial_data: bytes,
    peer: LocalOSPeer,
    slot: _WorkerSlot,
    dispatch_stream: Callable[
        [
            h11.Connection,
            _ByteStream,
            str,
            str,
            list[tuple[bytes, bytes]],
            bytes,
            LocalOSPeer,
            float,
            _WorkerSlot,
        ],
        None,
    ],
    idle_timeout: float = 30.0,
) -> None:
    conn = h11.Connection(h11.SERVER)
    if initial_data:
        conn.receive_data(initial_data)
    try:
        while True:
            req_event: h11.Request | None = None
            body_parts: list[bytes] = []
            body_size = 0
            while True:
                event = conn.next_event()
                if event is h11.NEED_DATA:
                    chunk = stream.read(65536, idle_timeout)
                    if not chunk:
                        return
                    conn.receive_data(chunk)
                    continue
                if isinstance(event, h11.Request):
                    req_event = event
                elif isinstance(event, h11.Data):
                    body_size += len(event.data)
                    if body_size > _MAX_REQUEST_BODY_BYTES:
                        return
                    body_parts.append(bytes(event.data))
                elif isinstance(event, h11.EndOfMessage):
                    break
                elif isinstance(event, h11.ConnectionClosed):
                    return
            if req_event is None:
                return
            method = req_event.method.decode("ascii", errors="replace")
            target = req_event.target.decode("latin-1")
            req_headers = [(bytes(k).lower(), bytes(v)) for k, v in req_event.headers]
            if _is_streaming_request(method, target, req_headers):
                if not slot.promote_to_stream():
                    _send_stream_capacity_exhausted(conn, stream, idle_timeout)
                    return
            dispatch_stream(
                conn,
                stream,
                method,
                target,
                req_headers,
                b"".join(body_parts),
                peer,
                idle_timeout,
                slot,
            )
            if (
                slot.is_stream
                or conn.our_state is h11.MUST_CLOSE
                or conn.our_state is not h11.DONE
            ):
                return
            conn.start_next_cycle()
    except (OSError, TimeoutError, h11.ProtocolError):
        return
    finally:
        stream.close()


class LocalControlServer:
    """Dedicated OS-authenticated local control HTTP server sharing a FastAPI app."""

    def __init__(
        self,
        app: Any | None,
        *,
        run_directory: Path,
        version: str = "",
        verify_peer: Callable[[LocalOSPeer], bool] | None = None,
        own_loop: bool = False,
        max_connections: int = _MAX_CONCURRENT_CONNECTIONS,
        max_streams: int = _MAX_CONCURRENT_STREAMS,
    ) -> None:
        if not local_control_ipc_supported():
            raise RuntimeError(
                "OS-authenticated local control IPC is unavailable on this platform",
            )
        self._app = app
        self._run_dir = run_directory
        self._verify_peer = verify_peer
        self._stop = threading.Event()
        self._sem = threading.BoundedSemaphore(max(1, max_connections))
        self._stream_sem = threading.BoundedSemaphore(max(1, max_streams))
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
        self._active_streams: set[_ByteStream] = set()
        self._streams_lock = threading.Lock()
        self._active_disconnects: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._disconnects_lock = threading.Lock()
        self._own_loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._unix_sock: socket.socket | None = None
        self._unix_path: Path | None = None
        self._unix_inode: tuple[int, int] | None = None
        self._wake_r: socket.socket | None = None
        self._wake_w: socket.socket | None = None
        self._win_api: WinPipeAPI | None = None
        self._win_stop_event: int | None = None
        self._accept_thread: threading.Thread | None = None

        pid = os.getpid()
        birth = _process_birth(pid) or f"pid:{pid}"
        if own_loop:
            loop = asyncio.new_event_loop()
            self._own_loop = loop
            ready = threading.Event()

            def _run_loop() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            self._loop_thread = threading.Thread(
                target=_run_loop, name="dispatch-local-control-loop", daemon=True,
            )
            self._loop_thread.start()
            ready.wait(timeout=5.0)

        if sys.platform == "win32":
            from .local_control_ipc_win import WinPipeAPI, win_pipe_name

            self._win_api = WinPipeAPI()
            self._win_stop_event = self._win_api.create_event(manual_reset=True)
            pipe_name = win_pipe_name(run_directory)
            first_pipe = self._win_api.create_server_pipe(pipe_name, first_instance=True)
            self.endpoint = LocalControlEndpoint(
                transport="pipe", endpoint=pipe_name, pid=pid,
                process_start_time=birth, version=version,
            )
            self._accept_thread = threading.Thread(
                target=self._accept_windows_loop,
                args=(first_pipe, pipe_name),
                name="dispatch-local-control-pipe",
                daemon=True,
            )
            self._accept_thread.start()
        else:
            sock_path = _unix_socket_path(run_directory)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            sinfo = sock_path.lstat()
            srv.listen(max(32, max_connections + max_streams))
            srv.setblocking(False)
            self._unix_sock = srv
            self._unix_path = sock_path
            self._unix_inode = (sinfo.st_dev, sinfo.st_ino)
            self._wake_r, self._wake_w = socket.socketpair()
            self._wake_r.setblocking(False)
            self.endpoint = LocalControlEndpoint(
                transport="unix", endpoint=str(sock_path), pid=pid,
                process_start_time=birth, version=version,
            )
            self._accept_thread = threading.Thread(
                target=self._accept_unix_loop,
                name="dispatch-local-control-unix",
                daemon=True,
            )
            self._accept_thread.start()

    def set_app(self, app: Any) -> None:
        self._app = app

    def advertise(self) -> Path | None:
        return write_control_endpoint(self._run_dir, self.endpoint)

    def _target_app_and_loop(self) -> tuple[Any, asyncio.AbstractEventLoop]:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            app = self._app
            if app is not None:
                if self._own_loop is not None:
                    return app, self._own_loop
                loop = getattr(app.state, "event_loop", None)
                if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
                    return app, loop
            time.sleep(0.01)
        raise RuntimeError("coordinator app/event loop is not running")

    def _dispatch_stream(
        self,
        conn: h11.Connection,
        stream: _ByteStream,
        method: str,
        target: str,
        headers: list[tuple[bytes, bytes]],
        body: bytes,
        peer: LocalOSPeer,
        write_timeout: float,
        slot: _WorkerSlot,
    ) -> None:
        app, loop = self._target_app_and_loop()

        def _reg(ev: asyncio.Event) -> None:
            with self._disconnects_lock:
                self._active_disconnects.append((loop, ev))

        def _unreg(ev: asyncio.Event) -> None:
            with self._disconnects_lock:
                self._active_disconnects = [
                    item for item in self._active_disconnects if item[1] is not ev
                ]

        fut = asyncio.run_coroutine_threadsafe(
            _invoke_asgi_streaming(
                app,
                conn=conn,
                stream=stream,
                method=method,
                target=target,
                headers=headers,
                body=body,
                peer=peer,
                write_timeout=write_timeout,
                register_disconnect=_reg,
                unregister_disconnect=_unreg,
                on_stream_response=slot.promote_to_stream,
            ),
            loop,
        )
        fut.result()

    def _spawn_worker(self, fn: Callable[[_WorkerSlot], None]) -> bool:
        if not self._sem.acquire(blocking=False):
            return False
        slot = _WorkerSlot(self._sem, self._stream_sem)

        def _wrapped() -> None:
            try:
                fn(slot)
            finally:
                slot.release()
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=_wrapped, daemon=True)
        with self._workers_lock:
            self._workers.add(worker)
        worker.start()
        return True

    def _accept_unix_loop(self) -> None:
        if self._unix_sock is None or self._wake_r is None:
            return
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([self._unix_sock, self._wake_r], [], [], 1.0)
            except OSError:
                break
            if self._wake_r in ready or self._stop.is_set():
                break
            if self._unix_sock not in ready:
                continue
            try:
                conn, _ = self._unix_sock.accept()
            except OSError:
                continue
            if not self._spawn_worker(functools.partial(self._handle_unix_client, conn)):
                try:
                    conn.close()
                except OSError:
                    pass

    def _register_stream(self, stream: _ByteStream) -> bool:
        with self._streams_lock:
            if self._stop.is_set():
                return False
            self._active_streams.add(stream)
            return True

    def _unregister_stream(self, stream: _ByteStream) -> None:
        with self._streams_lock:
            self._active_streams.discard(stream)

    def _handle_unix_client(self, conn: socket.socket, slot: _WorkerSlot) -> None:
        peer = _unix_peer_cred(conn)
        if peer is None or (self._verify_peer is not None and not self._verify_peer(peer)):
            with suppress(OSError):
                conn.close()
            return
        stream = _UnixStream(conn)
        if not self._register_stream(stream):
            stream.shutdown()
            return
        try:
            _serve_h11_connection(
                stream,
                initial_data=b"",
                peer=peer,
                slot=slot,
                dispatch_stream=self._dispatch_stream,
            )
        finally:
            self._unregister_stream(stream)

    def _accept_windows_loop(self, first_pipe: int, pipe_name: str) -> None:
        if self._win_api is None or self._win_stop_event is None:
            return
        pending: int | None = first_pipe
        while not self._stop.is_set():
            if pending is None:
                try:
                    pending = self._win_api.create_server_pipe(pipe_name, first_instance=False)
                except OSError:
                    if self._stop.is_set():
                        break
                    time.sleep(0.05)
                    continue
            connected = self._win_api.wait_connect(pending, self._win_stop_event)
            pipe = pending
            pending = None
            if not connected or self._stop.is_set():
                self._win_api.native.k.CloseHandle(pipe)
                if self._stop.is_set():
                    break
                continue
            # Pre-create the next listening instance so concurrent lanes never see PIPE_BUSY.
            try:
                pending = self._win_api.create_server_pipe(pipe_name, first_instance=False)
            except OSError:
                pending = None
            if not self._spawn_worker(functools.partial(self._handle_windows_client, pipe)):
                with suppress(Exception):
                    self._win_api.native.k.DisconnectNamedPipe(pipe)
                self._win_api.native.k.CloseHandle(pipe)
        if pending is not None:
            self._win_api.native.k.CloseHandle(pending)

    def _handle_windows_client(self, pipe: int, slot: _WorkerSlot) -> None:
        from .local_control_ipc_win import WinPipeStream

        if self._win_api is None:
            return
        stream = WinPipeStream(
            self._win_api, pipe, server_side=True, stop_event=self._win_stop_event,
        )
        if not self._register_stream(stream):
            stream.shutdown()
            stream.close()
            return
        try:
            try:
                # Windows requires reading >= 1 byte before ImpersonateNamedPipeClient.
                first_chunk = stream.read(65536, 10.0)
                if not first_chunk:
                    stream.close()
                    return
                verified = self._win_api.verify_client_peer(pipe)
                if verified is None:
                    stream.close()
                    return
                peer = LocalOSPeer(
                    pid=verified[0], principal=verified[1], transport="pipe", authenticated=True,
                )
                if self._verify_peer is not None and not self._verify_peer(peer):
                    stream.close()
                    return
            except (OSError, TimeoutError):
                stream.close()
                return
            _serve_h11_connection(
                stream,
                initial_data=first_chunk,
                peer=peer,
                slot=slot,
                dispatch_stream=self._dispatch_stream,
            )
        finally:
            self._unregister_stream(stream)

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        shutdown_deadline = time.monotonic() + 3.0
        with self._disconnects_lock:
            active_streams = list(self._active_disconnects)
        for loop, ev in active_streams:
            with suppress(RuntimeError):
                if loop.is_running():
                    loop.call_soon_threadsafe(ev.set)
        clear_control_endpoint(
            self._run_dir, pid=self.endpoint.pid, endpoint=self.endpoint.endpoint,
        )
        if self._win_api is not None and self._win_stop_event is not None:
            self._win_api.native.k.SetEvent(self._win_stop_event)
        if self._wake_w is not None:
            with suppress(OSError):
                self._wake_w.send(b"x")
        with self._streams_lock:
            open_streams = list(self._active_streams)
        for active in open_streams:
            with suppress(Exception):
                active.shutdown()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=max(0.0, shutdown_deadline - time.monotonic()))
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=max(0.0, shutdown_deadline - time.monotonic()))
        if self._unix_sock is not None:
            try:
                self._unix_sock.close()
            except OSError:
                pass
            self._unix_sock = None
        if self._unix_path is not None and self._unix_inode is not None:
            try:
                cur = self._unix_path.lstat()
                if (cur.st_dev, cur.st_ino) == self._unix_inode:
                    self._unix_path.unlink(missing_ok=True)
            except OSError:
                pass
        for s in (self._wake_r, self._wake_w):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if self._win_api is not None and self._win_stop_event is not None:
            self._win_api.native.k.CloseHandle(self._win_stop_event)
            self._win_stop_event = None
        if self._own_loop is not None:
            self._own_loop.call_soon_threadsafe(self._own_loop.stop)
            if self._loop_thread is not None:
                self._loop_thread.join(timeout=2.0)
            self._own_loop.close()
            self._own_loop = None

