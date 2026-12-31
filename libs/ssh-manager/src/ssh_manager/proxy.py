"""Owned loopback transport for Windows OpenSSH ProxyCommand children."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hmac
import logging
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import weakref
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from agent_procutil import (
    JobHandle,
    no_window_kwargs,
    spawn_in_kill_on_close_job,
    windowless_python,
)

from .config_sources import SSHConfig
from .config_sources import ssh_option as _option
from .process import (
    _OWNER_JOBS,
    close_process_job,
    redirected_ssh_env,
    register_process_cleanup,
    run_process_cleanup,
    ssh_subprocess_kwargs,
    terminate_ssh_process_tree,
)
from .proxy_jump import JumpRoute, prepare_windows_launch, resolve_jump_route
from .proxy_jump import expand_proxy_tokens as _expand_tokens
from .redaction import (
    RedactedSSHLaunchError as RedactedSSHLaunchError,
    await_task,
    error_type_name,
    redacted_body,
    redacted_call,
    retrieve_outcome,
    withheld_launch_program,
)

log = logging.getLogger("ssh-manager.proxy")

_T = TypeVar("_T")
_DRAIN_TIMEOUT = 2.0
WINDOWS_OWNED_PROBE_VERSION = 1
_CLIENT_SHELLS: dict[tuple[str, int], str | None] = {}
_CLIENT_SHELL_LOCKS: dict[
    tuple[asyncio.AbstractEventLoop, tuple[str, int]], tuple[asyncio.Lock, int]
] = {}


@contextlib.asynccontextmanager
async def _client_shell_probe(key: tuple[str, int]) -> AsyncIterator[None]:
    selected = asyncio.get_running_loop(), key
    lock, users = _CLIENT_SHELL_LOCKS.get(selected, (asyncio.Lock(), 0))
    _CLIENT_SHELL_LOCKS[selected] = lock, users + 1
    try:
        async with lock:
            yield
    finally:
        _, users = _CLIENT_SHELL_LOCKS[selected]
        if users == 1:
            del _CLIENT_SHELL_LOCKS[selected]
        else:
            _CLIENT_SHELL_LOCKS[selected] = lock, users - 1


def _is_windows() -> bool:
    return sys.platform == "win32"


def _split_windows_command(command: str) -> list[str]:
    if sys.platform != "win32":
        raise OSError("Native Windows command-line splitting is unavailable")
    from ctypes import wintypes

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int),
    ]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    argv = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        kernel.LocalFree(argv)


async def _resolve_shell(
    executable: str, *, cwd: str | None = None,
    environment: Mapping[str, str] | None = None,
    low_integrity: bool = False,
) -> str | None:
    from .profile_probe import capture

    path = Path(shutil.which(executable) or executable)
    key = str(path), path.stat().st_mtime_ns
    if key in _CLIENT_SHELLS:
        return _CLIENT_SHELLS[key]
    async with _client_shell_probe(key):
        if key not in _CLIENT_SHELLS:
            if low_integrity:
                result = await capture(
                    [str(path), "-V"], timeout=5, cwd=cwd, environment=environment,
                    low_integrity=True,
                )
            else:
                result = await capture(
                    [str(path), "-V"], timeout=5, cwd=cwd, environment=environment,
                )
            if result.returncode != 0:
                raise RuntimeError(f"Could not identify SSH client: {result.stderr.strip()}")
            shell = path.with_name("sh.exe")
            selected = (
                str(shell) if "OpenSSH_for_Windows" not in result.stdout + result.stderr
                and shell.is_file() else None
            )
            if len(_CLIENT_SHELLS) >= 8:
                _CLIENT_SHELLS.pop(next(iter(_CLIENT_SHELLS)))
            _CLIENT_SHELLS[key] = selected
        return _CLIENT_SHELLS[key]


def _client_command(port: int, capability: str, *, shell: bool = False) -> str:
    python = windowless_python(require_windowless=True)
    args = [
        python, str(Path(__file__).with_name("proxy_client.py")), str(port), capability,
    ]
    command = (
        shlex.join([args[0].replace("\\", "/"), args[1].replace("\\", "/"), *args[2:]])
        if shell else subprocess.list2cmdline(args)
    )
    return command.replace("%", "%%")


def _broker_args(args: Sequence[str], client_command: str) -> list[str]:
    # Keep HostName/Port untouched: they also expand identity and known-hosts paths.
    return [args[0], "-o", f"ProxyCommand={client_command}", *args[1:]]


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Relay bytes from ``reader`` to ``writer`` until the source is spent.

    On Windows, ProactorEventLoop pipe/socket transports commonly raise
    ``ConnectionResetError`` (``WinError 64``, "the specified network name is
    no longer available") from a read once the peer has gone away, instead of
    the POSIX-style empty-bytes EOF. Observed live bridging a loopback
    ``ProxyCommand`` socket to a spawned ``gh cs ssh --stdio`` child: the
    other pump direction closing first triggers exactly this on a read that
    would otherwise have returned ``b""``. Treat it as a normal end-of-stream
    rather than letting it surface as an unhandled "SSH proxy connection
    failed" warning/traceback -- the peer going away IS the close signal here.
    """
    while True:
        try:
            data = await reader.read(65536)
        except ConnectionResetError:
            return
        if not data:
            return
        writer.write(data)
        await writer.drain()


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, OSError):
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=_DRAIN_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError):
            writer.transport.abort()
            log.warning("SSH proxy writer did not close within the drain allowance")


class _ProxyBroker:
    def __init__(
        self, command: list[str], env: dict[str, str] | None, *, cwd: str | None = None,
        capability: str | None = None,
        ssh_route: JumpRoute | None = None,
        redact_diagnostics: bool = False,
        require_job: bool = False,
        low_integrity: bool = False,
    ) -> None:
        self._command = command
        self._env = env
        self._cwd = cwd
        self._ssh_route = ssh_route
        self._redact = bool(redact_diagnostics)
        self._low_integrity = bool(low_integrity)
        self._require_job = bool(require_job) or self._low_integrity
        self.capability = capability or secrets.token_hex(32)
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task[Any]] = set()
        self._cleanups: set[asyncio.Task[Any]] = set()
        self._child_jobs: set[JobHandle] = set()
        self._used = False
        self._close_task: asyncio.Task[Any] | None = None
        self._stderr_tail = bytearray()
        self._stderr_truncated = False

    def captured_stderr(self) -> bytes:
        """Return bounded stderr collected from the brokered proxy child.

        Withholds the entire capture when truncation occurred so prefix-split
        or multiline credentials cannot leak across the capture boundary.
        """
        if self._redact or self._stderr_truncated:
            return b""
        return bytes(self._stderr_tail)

    def _merge_nested_stderr(self, nested: bytes) -> None:
        if self._redact or not nested or self._stderr_truncated:
            return
        current = self.captured_stderr()
        if current:
            combined = nested.rstrip(b"\r\n") + b"\n" + current
        else:
            combined = nested
        if len(combined) > 4096:
            self._stderr_tail.clear()
            self._stderr_truncated = True
        else:
            self._stderr_tail[:] = combined
            self._stderr_truncated = False

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        if self._used or len(self._clients) >= 4:
            writer.close()
            return
        task = asyncio.create_task(
            redacted_body(
                self._redact, "proxy connection", partial(self._serve, reader, writer),
            ),
        )
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)
        if self._redact:
            task.add_done_callback(retrieve_outcome("proxy connection", log))

    async def _spawn_child(self) -> tuple[asyncio.subprocess.Process, JobHandle | None]:
        options: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": self._env,
            "cwd": self._cwd,
        }
        policy = _job_policy(self._require_job)
        integrity_policy = _low_integrity_policy(self._low_integrity)
        if self._ssh_route is not None:
            process = await _create_prepared_ssh(
                self._command, self._ssh_route.config, self._ssh_route.upstream, options,
                **({"redact": True} if self._redact else {}), **policy, **integrity_policy,
            )
            return process, None
        return await _spawn_owned(
            self._redact, *self._command, **options, **policy, **integrity_policy,
            **(no_window_kwargs() if _is_windows() else ssh_subprocess_kwargs()),
        )

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        process = None
        child_job = None
        tasks: list[asyncio.Task[Any]] = []
        stderr_tail = bytearray()

        async def drain_stderr(stream: asyncio.StreamReader) -> None:
            while chunk := await stream.read(4096):
                stderr_tail.extend(chunk)
                del stderr_tail[:-4096]
                if not self._redact:
                    self._stderr_tail.extend(chunk)
                    if len(self._stderr_tail) > 4096:
                        del self._stderr_tail[:-4096]
                        self._stderr_truncated = True

        try:
            capability = await asyncio.wait_for(
                reader.readexactly(64), timeout=3.0,
            )
            if self._used or not hmac.compare_digest(
                capability, self.capability.encode("ascii"),
            ):
                raise RuntimeError("Invalid SSH proxy connection capability")
            self._used = True
            process, child_job = await self._spawn_child()
            if child_job is None:
                from .process import take_process_job

                child_job = take_process_job(process)
            if child_job is not None:
                self._child_jobs.add(child_job)
            if process.stdin is None or process.stdout is None or process.stderr is None:
                raise RuntimeError("SSH proxy did not receive its redirected streams")
            inbound = asyncio.create_task(self._body(partial(_pump, reader, process.stdin)))
            outbound = asyncio.create_task(self._body(partial(_pump, process.stdout, writer)))
            exited = asyncio.create_task(self._body(process.wait))
            errors = asyncio.create_task(self._body(partial(drain_stderr, process.stderr)))
            tasks = [inbound, outbound, exited, errors]
            done, _pending = await asyncio.wait(
                [inbound, outbound, exited], return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                task.result()
            if inbound in done:
                process.stdin.close()
            # asyncio.wait, not wait_for(gather(shield...)): it never cancels the
            # tasks, and a cancelled _serve (every broker close) leaves no
            # orphaned gather future behind -- on Python 3.11 that future's
            # CancelledError went unretrieved and asyncio logged
            # "_GatheringFuture exception was never retrieved" on each connect.
            drained, pending = await asyncio.wait(
                {exited, outbound}, timeout=_DRAIN_TIMEOUT,
            )
            if pending:
                log.debug("SSH proxy did not drain after its transport closed")
            for task in drained:
                task.result()
            if process.returncode not in (None, 0):
                if self._redact:
                    log.warning(
                        "SSH proxy exited with code %s; diagnostics withheld",
                        process.returncode,
                    )
                else:
                    log.warning(
                        "SSH proxy exited with code %s: %s",
                        process.returncode, stderr_tail.decode(errors="replace").strip(),
                    )
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            log.debug("SSH proxy connection closed before authentication")
        except (OSError, ConnectionError, RuntimeError) as exc:
            self._log_failure(exc)
        except Exception as exc:
            if not self._redact:
                raise
            self._log_failure(exc)
        finally:
            cleanup = asyncio.create_task(redacted_body(
                self._redact, "proxy connection cleanup",
                partial(self._cleanup_connection, process, tasks, writer, child_job),
            ))
            self._cleanups.add(cleanup)
            cleanup.add_done_callback(self._cleanup_done)
            await await_task(self._redact, "proxy connection cleanup", cleanup, log)

    def _body(
        self, body: Callable[[], Coroutine[Any, Any, _T]],
    ) -> Coroutine[Any, Any, _T]:
        # A connection's own tasks: value-free under the policy, keeping the
        # control-flow types _serve matches on.
        return redacted_body(
            self._redact, "proxy connection", body,
            passthrough=(asyncio.IncompleteReadError, asyncio.TimeoutError, TimeoutError),
        )

    def _log_failure(self, exc: BaseException) -> None:
        if self._redact:
            # The proxy's own error can carry its profile, destination or output.
            log.warning("SSH proxy connection failed (%s)", error_type_name(exc))
        else:
            log.warning("SSH proxy connection failed", exc_info=exc)

    def _cleanup_done(self, task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is None:
            self._cleanups.discard(task)

    async def _retire_child(
        self, process: asyncio.subprocess.Process, job: JobHandle | None,
    ) -> None:
        if job is not None:
            from .profile_probe import _job_retirement

            await asyncio.to_thread(_job_retirement(), job, 2.0)
        else:
            await terminate_ssh_process_tree(process)

    async def _cleanup_connection(
        self, process: asyncio.subprocess.Process | None,
        tasks: list[asyncio.Task[Any]],
        writer: asyncio.StreamWriter,
        child_job: JobHandle | None,
    ) -> None:
        writer_cleanup = asyncio.create_task(
            redacted_body(
                self._redact, "proxy connection cleanup", partial(_close_writer, writer),
            ),
        )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        settled = process is None
        try:
            if process is not None:
                async def drain(stream: asyncio.StreamReader | None) -> None:
                    if stream is not None:
                        try:
                            while await stream.read(65536):
                                pass
                        except OSError:
                            return

                drained = asyncio.gather(
                    drain(getattr(process, "stdout", None)),
                    drain(getattr(process, "stderr", None)),
                )
                retired = False
                reported = False
                while True:
                    try:
                        if not retired:
                            await self._retire_child(process, child_job)
                            retired = True
                        await run_process_cleanup(process)
                        await process.wait()
                        await drained
                        nested = take_proxy_stderr(process)
                        if nested:
                            self._merge_nested_stderr(nested)
                        settled = True
                        break
                    except (OSError, RuntimeError, TimeoutError, asyncio.TimeoutError):
                        if not reported:
                            log.warning("SSH proxy cleanup unconfirmed; retaining the original owner")
                            reported = True
                        await asyncio.sleep(.1)
        finally:
            if settled and child_job is not None:
                self._child_jobs.discard(child_job)
            reported = False
            while True:
                try:
                    await redacted_call(self._redact, "proxy connection cleanup", writer_cleanup)
                    break
                except (OSError, RuntimeError, TimeoutError, asyncio.TimeoutError):
                    if not reported:
                        log.warning("SSH writer cleanup unconfirmed; retaining the original owner")
                        reported = True
                    await asyncio.sleep(.1)
                    writer_cleanup = asyncio.create_task(
                        redacted_body(
                            self._redact, "proxy connection cleanup", partial(_close_writer, writer),
                        ),
                    )

    async def _close(self) -> None:
        if self._server is not None:
            self._server.close()
        clients = list(self._clients)
        for task in clients:
            task.cancel()
        if clients:
            await asyncio.gather(*clients, return_exceptions=True)
        if self._cleanups:
            await asyncio.gather(*list(self._cleanups))
        if self._server is not None:
            await self._server.wait_closed()

    async def close(self) -> None:
        if self._close_task is None or (
            self._close_task.done()
            and (self._close_task.cancelled() or self._close_task.exception() is not None)
        ):
            self._close_task = asyncio.create_task(
                redacted_body(self._redact, "proxy close", self._close),
            )
        await await_task(self._redact, "proxy close", self._close_task, log)


# How long the ambient background watcher (below) waits for its own
# cleanup before moving on. This watcher has no caller waiting on it for
# correctness -- it exists purely to reap the broker's spawned process once
# the local SSH root exits -- so it must never be allowed to block the
# hosting CLI process's exit for as long as a slow remote `taskkill /T /F`
# takes (observed 100+ seconds on Windows under endpoint-protection
# scanning). The shielded cleanup keeps running in the background past this
# bound; only THIS watcher's wait is capped.
_WATCHER_CLEANUP_TIMEOUT = 10.0


async def _watch_process(process: asyncio.subprocess.Process) -> None:
    try:
        await process.wait()
    finally:
        await run_process_cleanup(process, timeout=_WATCHER_CLEANUP_TIMEOUT)


_WATCHERS: set[asyncio.Task[Any]] = set()
_OWNER_JOB_WATCHERS: set[asyncio.Task[Any]] = set()
_PROCESS_BROKERS: weakref.WeakKeyDictionary[asyncio.subprocess.Process, _ProxyBroker] = (
    weakref.WeakKeyDictionary()
)


def take_proxy_stderr(process: asyncio.subprocess.Process) -> bytes:
    """Return and clear bounded proxy stderr captured for *process*, if any."""
    try:
        broker = _PROCESS_BROKERS.pop(process, None)
    except TypeError:
        return b""
    if broker is None:
        return b""
    return broker.captured_stderr()


def _watcher_done(task: asyncio.Task[Any], *, redact: bool = False) -> None:
    _WATCHERS.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        if redact:
            log.warning("SSH proxy cleanup failed (%s)", error_type_name(error))
            return
        log.warning(
            "SSH proxy cleanup failed",
            exc_info=(type(error), error, error.__traceback__),
        )


def _track_redacted_job(
    process: asyncio.subprocess.Process, job_handle: JobHandle | None, redact: bool,
) -> None:
    # The policy keyword is passed only when on, so the default call is unchanged.
    if redact:
        _track_owner_job(process, job_handle, redact=True)
    else:
        _track_owner_job(process, job_handle)


async def _close_owner_job_when_process_ends(
    process: asyncio.subprocess.Process,
) -> None:
    try:
        await process.wait()
    finally:
        close_process_job(process)


def _job_watcher_done(task: asyncio.Task[Any], *, redact: bool = False) -> None:
    _OWNER_JOB_WATCHERS.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        if redact:
            log.debug("SSH owner job watcher failed (%s)", error_type_name(error))
            return
        log.debug(
            "SSH owner job watcher failed",
            exc_info=(type(error), error, error.__traceback__),
        )


def _track_owner_job(
    process: asyncio.subprocess.Process,
    job_handle: JobHandle | None,
    *,
    redact: bool = False,
) -> None:
    if job_handle is None:
        return
    _OWNER_JOBS[id(process)] = job_handle
    watcher = asyncio.create_task(redacted_body(
        redact, "owner job watcher", partial(_close_owner_job_when_process_ends, process),
    ))
    _OWNER_JOB_WATCHERS.add(watcher)
    watcher.add_done_callback(partial(_job_watcher_done, redact=redact))


def ssh_process_env(
    config: Any, extra: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """The environment an SSH subprocess for ``config`` must run with.

    Starts from the config source's pinned ``process_env`` (for example a
    CodeSpace's owning gh account) instead of the ambient environment, then
    applies ``extra``. ``None`` means "inherit the ambient environment"."""
    base = getattr(config, "process_env", None)
    if base is None and not extra:
        return None
    env = dict(base if base is not None else os.environ)
    env.update(extra or {})
    return env


def _redirected_environment(
    config: SSHConfig, environment: Mapping[str, str] | None,
) -> Mapping[str, str] | None:
    if environment is None:
        environment = ssh_process_env(config)
    return redirected_ssh_env(environment, windows=_is_windows())


def redaction_kwargs(redact: object) -> dict[str, bool]:
    """``create_ssh_subprocess`` keywords for a redaction policy.

    Empty when off, so default-policy callers pass exactly what they did
    before the policy existed. A live policy is read once, here: the launch
    keeps that mode.
    """
    return {"redact_diagnostics": True} if redact else {}


def low_integrity_kwargs(low_integrity: object) -> dict[str, bool]:
    """``create_ssh_subprocess`` keywords for opt-in Windows low-integrity spawn.

    Empty when off, so default-policy callers keep their exact call shapes.
    """
    return {"low_integrity": True} if low_integrity else {}


async def create_ssh_subprocess(
    *args: str, config: SSHConfig, redact_diagnostics: bool = False,
    require_job: bool = False, single_job_only: bool = False,
    low_integrity: bool = False, **kwargs: Any,
) -> asyncio.subprocess.Process:
    """Launch SSH, owning any Windows native proxy outside OpenSSH's child spawn.

    ``redact_diagnostics`` (default off) keeps the launch value-free end to
    end: a launch failure raises :class:`RedactedSSHLaunchError` naming only
    the exception type, and the Windows proxy broker -- nested ProxyJump hops
    included -- and its watchers log exit codes and exception type names
    only, never proxy stderr, profile, destination or traceback.

    ``require_job`` (default off) makes Windows kill-on-close Job containment
    mandatory for the client and for every process its broker starts --
    ProxyCommand programs and nested ProxyJump hops included. A process whose
    Job assignment fails is killed and settled before it ever runs: the
    client launch then raises, and a broker connection is refused, so the
    client's proxy sees end of file. Off Windows it changes nothing.

    ``single_job_only`` requires Windows Job containment and refuses routes
    with an independently launched ProxyCommand or ProxyJump.

    ``low_integrity`` (default off, Windows only) launches both the SSH root
    and every brokered ProxyCommand / ProxyJump child with a privilege-reduced
    Low Mandatory Level token inside a non-breakaway kill-on-close Job
    (implying ``require_job=True``). Fails closed with ``NotImplementedError``
    off Windows.
    """
    if type(low_integrity) is not bool:
        raise ValueError("low_integrity must be a boolean")
    if single_job_only and (not require_job or not _is_windows()):
        raise ValueError("Single SSH Job requires Windows Job custody")
    return await redacted_call(
        redact_diagnostics, "launch",
        _launch_ssh(
            args, config, kwargs, redact=redact_diagnostics,
            require_job=require_job or low_integrity, low_integrity=low_integrity,
            **({"single_job_only": True} if single_job_only else {}),
        ),
        redacted=RedactedSSHLaunchError,
    )


def _job_policy(require_job: bool) -> dict[str, bool]:
    # Empty when off, so default launches keep their call shapes.
    return {"require_job": True} if require_job else {}


def _low_integrity_policy(low_integrity: bool) -> dict[str, bool]:
    # Empty when off, so default launches keep their call shapes.
    return {"low_integrity": True} if low_integrity else {}


async def _spawn_owned(
    redact: bool, *args: str, require_job: bool = False, low_integrity: bool = False,
    **kwargs: Any,
) -> tuple[asyncio.subprocess.Process, JobHandle | None]:
    with withheld_launch_program(redact, args[0] if args else None):
        return await spawn_in_kill_on_close_job(
            *args, **kwargs, **_job_policy(require_job),
            **_low_integrity_policy(low_integrity),
        )


async def _launch_ssh(
    args: Sequence[str], config: SSHConfig, kwargs: dict[str, Any], *, redact: bool,
    require_job: bool = False, low_integrity: bool = False, single_job_only: bool = False,
) -> asyncio.subprocess.Process:
    if low_integrity and not _is_windows():
        raise NotImplementedError("low_integrity spawn is only supported on Windows")
    route: JumpRoute | None = None
    if _is_windows():
        executable = kwargs.get("executable") or args[0]
        probe_env = _redirected_environment(config, kwargs.get("env"))
        if low_integrity:
            args, config = await prepare_windows_launch(
                args, config, executable, cwd=kwargs.get("cwd"),
                environment=probe_env, low_integrity=True,
            )
            route = await resolve_jump_route(
                config, executable, cwd=kwargs.get("cwd"),
                environment=probe_env, low_integrity=True,
            )
        else:
            args, config = await prepare_windows_launch(
                args, config, executable, cwd=kwargs.get("cwd"), environment=probe_env,
            )
            route = await resolve_jump_route(
                config, executable, cwd=kwargs.get("cwd"), environment=probe_env,
            )
    return await _create_prepared_ssh(
        args, config, route, kwargs, redact=redact,
        **_job_policy(require_job), **_low_integrity_policy(low_integrity),
        **({"single_job_only": True} if single_job_only else {}),
    )


async def _create_prepared_ssh(
    args: Sequence[str], config: SSHConfig, route: JumpRoute | None,
    kwargs: dict[str, Any], *, redact: bool = False, require_job: bool = False,
    low_integrity: bool = False, single_job_only: bool = False,
) -> asyncio.subprocess.Process:
    if low_integrity and not _is_windows():
        raise NotImplementedError("low_integrity spawn is only supported on Windows")
    effective_require_job = require_job or low_integrity
    kwargs["env"] = _redirected_environment(config, kwargs.get("env"))
    proxy = getattr(config, "proxy_command", None)
    if not proxy and isinstance(config, SSHConfig):
        proxy = _option(config, "proxycommand")
    brokered = route is not None or bool(proxy and proxy.casefold() != "none")
    if single_job_only and brokered:
        raise ValueError("Brokered SSH has separate process custody")
    if not _is_windows() or not brokered:
        if _is_windows() and (
            single_job_only or config.effective_config or config.proxy_command is not None
            or _option(config, "proxyjump") is not None
        ):
            args = _broker_args(args, "none")
        process, job_handle = await _spawn_owned(
            redact, *args, **ssh_subprocess_kwargs(**kwargs),
            **_job_policy(effective_require_job), **_low_integrity_policy(low_integrity),
        )
        _track_redacted_job(process, job_handle, redact)
        return process
    if low_integrity:
        shell = await _resolve_shell(
            kwargs.get("executable") or args[0], cwd=kwargs.get("cwd"),
            environment=kwargs.get("env"), low_integrity=True,
        )
    else:
        shell = await _resolve_shell(
            kwargs.get("executable") or args[0], cwd=kwargs.get("cwd"),
            environment=kwargs.get("env"),
        )
    if route is not None:
        command = list(route.argv)
    else:
        if proxy is None:
            raise ValueError("SSH proxy command is unavailable")
        expanded = _expand_tokens(proxy, config)
        command = [shell, "-c", expanded] if shell else _split_windows_command(expanded)
    if not command:
        raise ValueError("SSH proxy command is empty")
    capability = secrets.token_hex(32)
    broker_options: dict[str, Any] = {"cwd": kwargs.get("cwd"), "capability": capability}
    if redact:
        broker_options["redact_diagnostics"] = True
    broker_options.update(_job_policy(effective_require_job))
    broker_options.update(_low_integrity_policy(low_integrity))
    if route is not None:
        broker_options["ssh_route"] = route
    broker = _ProxyBroker(command, kwargs.get("env"), **broker_options)
    try:
        port = await broker.start()
        process, job_handle = await _spawn_owned(
            redact,
            *_broker_args(args, _client_command(port, capability, shell=shell is not None)),
            **ssh_subprocess_kwargs(**kwargs),
            **_job_policy(effective_require_job), **_low_integrity_policy(low_integrity),
        )
        _track_redacted_job(process, job_handle, redact)
    except BaseException:
        await broker.close()
        raise
    if not redact:
        with contextlib.suppress(TypeError):
            _PROCESS_BROKERS[process] = broker
    register_process_cleanup(process, broker.close, **({"redact": True} if redact else {}))
    watcher = asyncio.create_task(
        redacted_body(redact, "proxy cleanup", partial(_watch_process, process)),
    )
    _WATCHERS.add(watcher)
    watcher.add_done_callback(partial(_watcher_done, redact=redact))
    return process


async def unbrokered_ssh_launch(
    args: Sequence[str], config: SSHConfig, environment: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Argv and environment for an SSH client another process owns and spawns.

    The argv and env mirror :func:`create_ssh_subprocess` without its Windows
    proxy broker, which lives in the launching process and so cannot serve a
    client another process spawns. A route that still selects a
    ProxyCommand/ProxyJump must therefore be refused on Windows by the caller
    (as :func:`ssh_manager.self_contained_launch.self_contained_launch` does).
    An explicit programmatic ``proxy_command`` -- ``none`` included, which
    disables any ProxyCommand or ProxyJump the profile selects -- is passed to
    OpenSSH ahead of the configuration on every platform, unless
    ``extra_options`` already selects a ProxyCommand or ProxyJump; the caller
    still verifies its jump hosts.
    """
    env = _redirected_environment(config, environment)
    argv = list(args)
    proxy = config.proxy_command
    explicit = {str(key).casefold() for key in config.extra_options}
    if proxy and not explicit & {"proxycommand", "proxyjump"}:
        argv[1:1] = ["-o", f"ProxyCommand={proxy}"]
    return argv, dict(env) if env is not None else None
