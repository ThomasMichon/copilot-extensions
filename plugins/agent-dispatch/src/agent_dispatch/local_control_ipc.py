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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import functools
import io
import json
import os
from pathlib import Path
import secrets
import select
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import h11
import httpx

if TYPE_CHECKING:
    from .local_control_ipc_win import WinPipeAPI

LOCAL_OS_PEER_SCOPE_KEY = "dispatch_local_os_peer"
CONTROL_ENDPOINT_FILENAME = "control-endpoint.json"
CONTROL_CREDENTIAL_ENV_KEYS = frozenset({
    "AGENT_DISPATCH_CONTROL_TOKEN",
    "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
    "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT",
})

_MAX_CONTROL_DESCRIPTOR_BYTES = 16 * 1024
_MAX_TOKEN_FILE_BYTES = 16 * 1024
_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_MAX_CONCURRENT_CONNECTIONS = 32
_UNIX_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_UNIX_CRED_STRUCT = struct.Struct("3i")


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
    def close(self) -> None: ...


def local_control_ipc_supported() -> bool:
    """True on platforms with kernel same-user peer authentication for local IPC."""
    if sys.platform == "win32":
        return True
    if sys.platform.startswith("linux") and hasattr(socket, "AF_UNIX"):
        return True
    return False


def strip_control_credential_env(
    env: Mapping[str, str], *, windows: bool | None = None,
) -> dict[str, str]:
    """Return a copy of ``env`` with Dispatch control-bearer variables removed."""
    is_win = (os.name == "nt") if windows is None else windows
    if is_win:
        return {k: v for k, v in env.items() if k.upper() not in CONTROL_CREDENTIAL_ENV_KEYS}
    return {k: v for k, v in env.items() if k not in CONTROL_CREDENTIAL_ENV_KEYS}


def _ordinary_regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _is_valid_bearer_text(token: str) -> bool:
    return bool(token) and token.isascii() and "\r" not in token and "\n" not in token


def read_control_token_file(path: str | Path) -> tuple[str | None, str | None]:
    """Read a control bearer from a protected non-symlink regular file."""
    target = Path(path).expanduser()
    try:
        info = target.lstat()
    except OSError as exc:
        return None, f"cannot stat control token file ({exc.strerror or type(exc).__name__})"
    if not _ordinary_regular_file(info):
        return None, "control token file must be an ordinary regular file (no symlinks)"
    if info.st_size > _MAX_TOKEN_FILE_BYTES:
        return None, "control token file exceeds maximum size"
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        if info.st_uid != getuid():
            return None, "control token file is not owned by the current user"
        if info.st_mode & 0o077:
            return None, "control token file permissions must restrict group/other access (0600)"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        return None, f"cannot open control token file ({exc.strerror or type(exc).__name__})"
    try:
        with os.fdopen(fd, "rb") as stream:
            actual = os.fstat(stream.fileno())
            if not stat.S_ISREG(actual.st_mode) or actual.st_size > _MAX_TOKEN_FILE_BYTES:
                return None, "control token file changed during read"
            raw = stream.read(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read control token file ({exc.strerror or type(exc).__name__})"
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        return None, "control token file exceeds maximum size"
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, "control token file is not valid UTF-8"
    if not text:
        return None, "control token file is empty"
    if not _is_valid_bearer_text(text):
        return None, "control token file contains non-ASCII or multiline bearer text"
    return text, None


def read_control_token_stdin(
    stream: io.TextIOBase | Any | None = None,
) -> tuple[str | None, str | None]:
    """Read one control bearer line from stdin (STDIO pipe, never argv/env)."""
    src = sys.stdin if stream is None else stream
    try:
        raw = src.readline(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read control token from stdin ({exc.strerror or type(exc).__name__})"
    if len(raw) > _MAX_TOKEN_FILE_BYTES:
        return None, "control token on stdin exceeds maximum size"
    text = str(raw).strip()
    if not text:
        return None, "control token stdin is empty"
    if not _is_valid_bearer_text(text):
        return None, "control token on stdin contains non-ASCII or multiline bearer text"
    return text, None


def resolve_control_token_vault_ref(
    entry_ref: str,
    *,
    runner: Callable[..., Any] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a control bearer directly via ``agent-vault get <entry> password``."""
    import shutil
    import subprocess
    from agent_procutil import no_window_kwargs

    ref = entry_ref.strip()
    if not ref or "\0" in ref or "\r" in ref or "\n" in ref:
        return None, "invalid vault entry reference"
    exe = shutil.which("agent-vault")
    if not exe:
        return None, "agent-vault executable not found on PATH"
    run = subprocess.run if runner is None else runner
    try:
        proc = run(
            [exe, "get", ref, "password", "--require-running"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            env=strip_control_credential_env(os.environ),
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"vault reference lookup failed ({type(exc).__name__})"
    if int(proc.returncode) != 0:
        return None, f"agent-vault exited {proc.returncode}"
    lines = [line.strip() for line in str(proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, "agent-vault returned empty output"
    token = lines[-1]
    if not _is_valid_bearer_text(token):
        return None, "agent-vault returned invalid bearer text"
    return token, None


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
        tmp = run_directory / f".{CONTROL_ENDPOINT_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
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
        os.replace(tmp, path)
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
    """Remove ``control-endpoint.json`` only when it still names this generation."""
    current = read_control_endpoint(run_directory)
    if current is None or current.pid != pid:
        return
    if endpoint is not None and current.endpoint != endpoint:
        return
    try:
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
            active = routing.Endpoint.from_dict(active_raw) if isinstance(active_raw, dict) else None
            if active is not None and active.pid:
                if active.pid != ep.pid:
                    return None
                if active.process_start_time and active.process_start_time != ep.process_start_time:
                    return None
    live_birth = _process_birth(ep.pid)
    if live_birth is not None and live_birth != ep.process_start_time:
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

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# -- ASGI bridge & HTTP/1.1 local control server -----------------------------


async def _invoke_asgi(
    app: Any,
    *,
    method: str,
    target: str,
    headers: list[tuple[bytes, bytes]],
    body: bytes,
    peer: LocalOSPeer,
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    parsed = urlsplit(target)
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": parsed.path or "/",
        "raw_path": (parsed.path or "/").encode("latin-1"),
        "query_string": parsed.query.encode("latin-1"),
        "root_path": "",
        "headers": headers,
        "client": ("local-os-peer", 0),
        "server": ("local-control", 0),
        LOCAL_OS_PEER_SCOPE_KEY: peer,
    }
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    response_headers: list[tuple[bytes, bytes]] = []
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, response_headers
        mtype = message["type"]
        if mtype == "http.response.start":
            status_code = int(message["status"])
            response_headers = [
                (bytes(k), bytes(v)) for k, v in (message.get("headers") or ())
            ]
        elif mtype == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                chunks.append(bytes(chunk))

    await app(scope, receive, send)
    return status_code, response_headers, b"".join(chunks)


def _serve_h11_connection(
    stream: _ByteStream,
    *,
    initial_data: bytes,
    peer: LocalOSPeer,
    dispatch_asgi: Callable[[str, str, list[tuple[bytes, bytes]], bytes, LocalOSPeer], tuple[int, list[tuple[bytes, bytes]], bytes]],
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
            status, resp_headers, resp_body = dispatch_asgi(
                method, target, req_headers, b"".join(body_parts), peer,
            )
            filtered = [
                (k, v)
                for k, v in resp_headers
                if k.lower() not in (b"content-length", b"transfer-encoding", b"connection")
            ]
            filtered.append((b"content-length", str(len(resp_body)).encode("ascii")))
            wire = (
                conn.send(h11.Response(status_code=status, headers=filtered))
                + (conn.send(h11.Data(data=resp_body)) if resp_body else b"")
                + conn.send(h11.EndOfMessage())
            )
            stream.write_all(wire, idle_timeout)
            if conn.our_state is h11.MUST_CLOSE:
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
        app: Any,
        *,
        run_directory: Path,
        version: str = "",
        verify_peer: Callable[[LocalOSPeer], bool] | None = None,
        own_loop: bool = False,
    ) -> None:
        if not local_control_ipc_supported():
            raise RuntimeError("OS-authenticated local control IPC is unavailable on this platform")
        self._app = app
        self._run_dir = run_directory
        self._verify_peer = verify_peer
        self._stop = threading.Event()
        self._sem = threading.BoundedSemaphore(_MAX_CONCURRENT_CONNECTIONS)
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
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
            af_unix = getattr(socket, "AF_UNIX")
            sock_path = _unix_socket_path(run_directory)
            srv = socket.socket(af_unix, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            sinfo = sock_path.lstat()
            srv.listen(32)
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

    def advertise(self) -> Path | None:
        return write_control_endpoint(self._run_dir, self.endpoint)

    def _target_loop(self) -> asyncio.AbstractEventLoop:
        if self._own_loop is not None:
            return self._own_loop
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            loop = getattr(self._app.state, "event_loop", None)
            if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
                return loop
            time.sleep(0.01)
        raise RuntimeError("coordinator event loop is not running")

    def _dispatch_asgi(
        self,
        method: str,
        target: str,
        headers: list[tuple[bytes, bytes]],
        body: bytes,
        peer: LocalOSPeer,
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        loop = self._target_loop()
        fut = asyncio.run_coroutine_threadsafe(
            _invoke_asgi(
                self._app, method=method, target=target,
                headers=headers, body=body, peer=peer,
            ),
            loop,
        )
        return fut.result(timeout=30.0)

    def _spawn_worker(self, fn: Callable[[], None]) -> None:
        if not self._sem.acquire(blocking=False):
            return

        def _wrapped() -> None:
            try:
                fn()
            finally:
                self._sem.release()
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=_wrapped, daemon=True)
        with self._workers_lock:
            self._workers.add(worker)
        worker.start()

    def _accept_unix_loop(self) -> None:
        assert self._unix_sock is not None and self._wake_r is not None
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
            self._spawn_worker(functools.partial(self._handle_unix_client, conn))

    def _handle_unix_client(self, conn: socket.socket) -> None:
        peer = _unix_peer_cred(conn)
        if peer is None or (self._verify_peer is not None and not self._verify_peer(peer)):
            try:
                conn.close()
            except OSError:
                pass
            return
        _serve_h11_connection(
            _UnixStream(conn),
            initial_data=b"",
            peer=peer,
            dispatch_asgi=self._dispatch_asgi,
        )

    def _accept_windows_loop(self, first_pipe: int, pipe_name: str) -> None:
        assert self._win_api is not None and self._win_stop_event is not None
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
            # Immediately pre-create the next listening instance so concurrent lanes never see PIPE_BUSY.
            try:
                pending = self._win_api.create_server_pipe(pipe_name, first_instance=False)
            except OSError:
                pending = None
            self._spawn_worker(functools.partial(self._handle_windows_client, pipe))
        if pending is not None:
            self._win_api.native.k.CloseHandle(pending)

    def _handle_windows_client(self, pipe: int) -> None:
        from .local_control_ipc_win import WinPipeStream

        assert self._win_api is not None
        stream = WinPipeStream(
            self._win_api, pipe, server_side=True, stop_event=self._win_stop_event,
        )
        try:
            # Windows requires reading at least one byte from the pipe before ImpersonateNamedPipeClient.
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
            dispatch_asgi=self._dispatch_asgi,
        )

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        clear_control_endpoint(self._run_dir, pid=self.endpoint.pid, endpoint=self.endpoint.endpoint)
        if self._win_api is not None and self._win_stop_event is not None:
            self._win_api.native.k.SetEvent(self._win_stop_event)
        if self._wake_w is not None:
            try:
                self._wake_w.send(b"x")
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=3.0)
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.join(timeout=1.0)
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


# -- Client httpx.BaseTransport over OS-authenticated local control IPC ------


class LocalControlIPCTransport(httpx.BaseTransport):
    """Mutually OS-authenticated ``httpx.BaseTransport`` over local UDS or Named Pipe."""

    def __init__(self, endpoint: LocalControlEndpoint, *, timeout: float = 30.0) -> None:
        self.endpoint = endpoint
        self._timeout = timeout
        self._lock = threading.Lock()
        self._win_api: WinPipeAPI | None = None
        if sys.platform == "win32":
            from .local_control_ipc_win import WinPipeAPI

            self._win_api = WinPipeAPI()
        self._closed = False

    def _open_stream(self, timeout: float) -> _ByteStream:
        if self.endpoint.transport == "pipe":
            if self._win_api is None:
                raise httpx.ConnectError("named pipe transport is only available on Windows")
            return self._win_api.connect_client_pipe(
                pipe_name=self.endpoint.endpoint,
                expected_pid=self.endpoint.pid,
                expected_birth=self.endpoint.process_start_time,
                birth_fn=_process_birth,
                timeout=timeout,
            )
        sock_path = Path(self.endpoint.endpoint)
        try:
            parent = sock_path.parent.lstat()
            sinfo = sock_path.lstat()
        except OSError as exc:
            raise httpx.ConnectError(f"local control socket unavailable: {exc}") from exc
        geteuid = getattr(os, "geteuid", None)
        if (
            not stat.S_ISDIR(parent.st_mode)
            or stat.S_ISLNK(parent.st_mode)
            or not stat.S_ISSOCK(sinfo.st_mode)
            or (geteuid is not None and (parent.st_uid != geteuid() or sinfo.st_uid != geteuid()))
            or bool(parent.st_mode & 0o077)
            or bool(sinfo.st_mode & 0o077)
        ):
            raise httpx.ConnectError("local control socket permissions or ownership failed verification")
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(max(0.2, timeout))
        try:
            sock.connect(str(sock_path))
            peer = _unix_peer_cred(sock)
            if peer is None or peer.pid != self.endpoint.pid:
                raise httpx.ConnectError("local control socket server OS peer verification failed")
            live_birth = _process_birth(peer.pid)
            if live_birth is not None and live_birth != self.endpoint.process_start_time:
                raise httpx.ConnectError("local control socket server generation mismatch")
            return _UnixStream(sock)
        except BaseException:
            sock.close()
            raise

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._closed:
            raise httpx.ConnectError("local control transport is closed")
        ext_timeout = (request.extensions or {}).get("timeout") or {}
        req_timeout = float(ext_timeout.get("read") or ext_timeout.get("connect") or self._timeout)
        body = request.read()
        target = request.url.raw_path or b"/"
        headers: list[tuple[bytes, bytes]] = []
        has_host = False
        for k, v in request.headers.raw:
            lk = k.lower()
            if lk == b"host":
                has_host = True
            if lk in (b"connection", b"content-length", b"transfer-encoding"):
                continue
            headers.append((k, v))
        if not has_host:
            headers.append((b"host", b"localhost"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
        headers.append((b"connection", b"close"))

        with self._lock:
            stream = self._open_stream(req_timeout)
            try:
                conn = h11.Connection(h11.CLIENT)
                wire = (
                    conn.send(h11.Request(method=request.method.encode("ascii"), target=target, headers=headers))
                    + (conn.send(h11.Data(data=body)) if body else b"")
                    + conn.send(h11.EndOfMessage())
                )
                stream.write_all(wire, req_timeout)
                status_code = 500
                got_response = False
                resp_headers: list[tuple[bytes, bytes]] = []
                resp_chunks: list[bytes] = []
                while True:
                    event = conn.next_event()
                    if event is h11.NEED_DATA:
                        chunk = stream.read(65536, req_timeout)
                        if not chunk:
                            conn.receive_data(b"")
                            break
                        conn.receive_data(chunk)
                        continue
                    if isinstance(event, h11.Response):
                        got_response = True
                        status_code = event.status_code
                        resp_headers = [(bytes(k), bytes(v)) for k, v in event.headers]
                    elif isinstance(event, h11.Data):
                        resp_chunks.append(bytes(event.data))
                    elif isinstance(event, h11.EndOfMessage):
                        break
                if not got_response:
                    raise httpx.ConnectError(
                        "local control peer closed connection without response", request=request,
                    )
                return httpx.Response(
                    status_code=status_code,
                    headers=resp_headers,
                    content=b"".join(resp_chunks),
                    request=request,
                )
            except TimeoutError as exc:
                raise httpx.ReadTimeout(str(exc), request=request) from exc
            except (OSError, h11.ProtocolError) as exc:
                raise httpx.ConnectError(f"local control IPC error: {exc}", request=request) from exc
            finally:
                stream.close()

    def close(self) -> None:
        self._closed = True
