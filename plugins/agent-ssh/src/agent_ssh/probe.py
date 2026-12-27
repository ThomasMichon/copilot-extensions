"""Shared SSH reachability probe used by ``verify`` and ``refresh-mesh``."""

from __future__ import annotations

import asyncio
import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import IO, Any, TypeVar

from agent_procutil import no_window_flags

from ._probe_diagnostics import (
    ProbeResult as ProbeResult,
)
from ._probe_diagnostics import (
    StderrTailCapture as _StderrTailCapture,
)
from ._probe_diagnostics import (
    build_failure_result as _build_failure_result,
)
from ._probe_diagnostics import (
    combine_probe_stderr as _combine_probe_stderr,
)
from ._probe_diagnostics import (
    is_retryable_failure as is_retryable_failure,
)
from ._probe_diagnostics import (
    sanitize_probe_error as sanitize_probe_error,
)

IS_WINDOWS = sys.platform == "win32"
_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_POPEN = subprocess.Popen
_ORIG_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec

DEFAULT_VERIFY_RETRIES = 2
DEFAULT_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 4.0
_STDERR_DRAIN_GRACE_SECONDS = 0.5
_ROOT_EXIT_POLL_SECONDS = 0.05
_PGROUP_SETTLE_TIMEOUT_SECONDS = 2.0
_STDERR_SELECT_SLICE_SECONDS = 0.05

_R = TypeVar("_R")


def _retry_backoff(attempt: int, base_delay: float) -> float:
    if base_delay <= 0:
        return 0.0
    delay: float = base_delay * (2 ** (attempt - 1))
    return min(delay, MAX_RETRY_DELAY)


def _validate_retry_args(retries: int, retry_delay: float) -> None:
    if type(retries) is not int or retries < 0:
        raise ValueError("SSH probe retries must be a non-negative integer")
    if isinstance(retry_delay, bool) or retry_delay < 0:
        raise ValueError("SSH probe retry_delay must be non-negative")


async def _drain_stderr_tail(
    stream: asyncio.StreamReader,
    capture: _StderrTailCapture,
) -> None:
    try:
        while chunk := await stream.read(4096):
            capture.append(chunk)
    except OSError:
        return


def _drain_sync_stderr_tail(
    stream: IO[bytes],
    capture: _StderrTailCapture,
    stop_event: threading.Event,
) -> None:
    fd: int | None = None
    if sys.platform != "win32":
        try:
            fd = stream.fileno()
        except (OSError, ValueError, AttributeError):
            fd = None
    if fd is not None:
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], _STDERR_SELECT_SLICE_SECONDS)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                return
            if not chunk:
                return
            capture.append(chunk)
        return
    try:
        while not stop_event.is_set():
            chunk = stream.read(4096)
            if not chunk:
                return
            capture.append(chunk)
    except (OSError, ValueError):
        return


async def _wait_for_root_exit(process: Any, timeout: int) -> int | None:
    """Wait for the root SSH process exit independently of descendant stderr EOF.

    Python's asyncio ``BaseSubprocessTransport`` resolves ``process.wait()`` only
    after both root exit and all pipe EOFs, so a lingering ProxyCommand child
    holding ``stderr`` open can stall ``process.wait()`` even after ``ssh`` has
    already set ``process.returncode``.
    """
    wait_task: asyncio.Task[int] = asyncio.create_task(process.wait())
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                rc = getattr(process, "returncode", None)
                return rc if isinstance(rc, int) else None
            done, _pending = await asyncio.wait(
                {wait_task},
                timeout=min(remaining, _ROOT_EXIT_POLL_SECONDS),
            )
            if done:
                try:
                    return wait_task.result()
                except asyncio.TimeoutError:
                    return None
            rc = getattr(process, "returncode", None)
            if isinstance(rc, int):
                return rc
    finally:
        if not wait_task.done():
            wait_task.cancel()
        await asyncio.gather(wait_task, return_exceptions=True)


def _owned_posix_pgid(process: Any, *, started_new_session: bool) -> int | None:
    if sys.platform == "win32" or not started_new_session:
        return None
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        caller_pgid = os.getpgrp()
    except OSError:
        return None
    if pid == caller_pgid:
        return None
    return pid


_CHILD_LOST = object()


def _poll_unreaped_exit(pid: int) -> int | object | None:
    """Return exit code via ``WNOWAIT``, ``None`` if running, or ``_CHILD_LOST``."""
    if sys.platform == "win32":
        return None
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return None
    try:
        info = waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    except ChildProcessError:
        return _CHILD_LOST
    if info is None:
        return None
    if info.si_code == os.CLD_EXITED:
        return int(info.si_status)
    return -int(info.si_status)


def _observe_exit_kqueue_once(pid: int, wait_seconds: float) -> bool | object | None:
    """Observe unreaped *pid* exit on Darwin/BSD via ``kqueue(KQ_FILTER_PROC)``.

    Returns ``True`` if *pid* exited (still unreaped), ``False`` if still
    running after *wait_seconds*, ``_CHILD_LOST`` if the process is already
    absent/reaped, or ``None`` if ``kqueue`` proc filtering is unavailable.
    """
    kqueue_ctor = getattr(select, "kqueue", None)
    kevent_ctor = getattr(select, "kevent", None)
    filter_proc = getattr(select, "KQ_FILTER_PROC", None)
    note_exit = getattr(select, "KQ_NOTE_EXIT", None)
    ev_add = getattr(select, "KQ_EV_ADD", None)
    ev_oneshot = getattr(select, "KQ_EV_ONESHOT", None)
    if (
        not callable(kqueue_ctor)
        or not callable(kevent_ctor)
        or filter_proc is None
        or note_exit is None
        or ev_add is None
        or ev_oneshot is None
    ):
        return None
    kq = kqueue_ctor()
    try:
        event = kevent_ctor(
            pid,
            filter=filter_proc,
            flags=ev_add | ev_oneshot,
            fflags=note_exit,
        )
        try:
            events = kq.control([event], 1, max(0.0, wait_seconds))
        except ProcessLookupError:
            return _CHILD_LOST
        except OSError:
            return None
        return bool(events)
    finally:
        kq.close()


def _wait_popen_unreaped_sync(
    child: subprocess.Popen[bytes],
    timeout: int,
) -> tuple[int | None, bool, bool]:
    """Wait up to *timeout* seconds for *child* to exit without reaping when supported.

    Returns ``(returncode, timed_out, anchored)``. When the child is already
    reaped (for example under ignored ``SIGCHLD``), returns ``anchored=False``
    so settlement never signals an unanchored PGID.
    """
    if sys.platform != "win32" and isinstance(child, _ORIG_POPEN):
        if hasattr(os, "waitid"):
            deadline = time.monotonic() + timeout
            while True:
                rc = _poll_unreaped_exit(child.pid)
                if rc is _CHILD_LOST:
                    return None, False, False
                if isinstance(rc, int):
                    return rc, False, True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    final_rc = _poll_unreaped_exit(child.pid)
                    if final_rc is _CHILD_LOST:
                        return None, False, False
                    if isinstance(final_rc, int):
                        return final_rc, False, True
                    return None, True, True
                time.sleep(min(remaining, _ROOT_EXIT_POLL_SECONDS))
        observed = _observe_exit_kqueue_once(child.pid, float(timeout))
        if observed is _CHILD_LOST:
            return None, False, False
        if isinstance(observed, bool):
            return None, not observed, True
    try:
        return child.wait(timeout=timeout), False, False
    except subprocess.TimeoutExpired:
        return None, True, True


async def _wait_popen_unreaped_async(
    child: subprocess.Popen[bytes],
    timeout: int,
) -> tuple[int | None, bool, bool]:
    """Async unreaped root-exit wait keeping *child* as PGID ownership anchor."""
    if sys.platform != "win32" and isinstance(child, _ORIG_POPEN):
        if hasattr(os, "waitid"):
            deadline = time.monotonic() + timeout
            while True:
                rc = _poll_unreaped_exit(child.pid)
                if rc is _CHILD_LOST:
                    return None, False, False
                if isinstance(rc, int):
                    return rc, False, True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    final_rc = _poll_unreaped_exit(child.pid)
                    if final_rc is _CHILD_LOST:
                        return None, False, False
                    if isinstance(final_rc, int):
                        return final_rc, False, True
                    return None, True, True
                await asyncio.sleep(min(remaining, _ROOT_EXIT_POLL_SECONDS))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            observed = _observe_exit_kqueue_once(child.pid, 0.0)
            if observed is _CHILD_LOST:
                return None, False, False
            if observed is None:
                break
            if observed is True:
                return None, False, True
            if remaining <= 0:
                return None, True, True
            await asyncio.sleep(min(remaining, _ROOT_EXIT_POLL_SECONDS))
    deadline = time.monotonic() + timeout
    while True:
        rc = child.poll()
        if rc is not None:
            return rc, False, False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, True, True
        await asyncio.sleep(min(remaining, _ROOT_EXIT_POLL_SECONDS))


def _settle_posix_process_group_sync(
    proc: subprocess.Popen[bytes],
    owned_pgid: int | None,
    *,
    leader_anchored: bool = True,
    reader_alive: Callable[[], bool] | None = None,
) -> int | None:
    """Terminate probe-owned descendants only while the unreaped leader anchors PGID."""
    if sys.platform != "win32" and owned_pgid is not None:
        if not leader_anchored:
            return proc.returncode
        # Leader is still unreaped, so owned_pgid cannot have been recycled.
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(owned_pgid, signal.SIGTERM)
        deadline = time.monotonic() + _PGROUP_SETTLE_TIMEOUT_SECONDS
        anchor_lost = False
        while time.monotonic() < deadline:
            if hasattr(os, "waitid"):
                polled = _poll_unreaped_exit(proc.pid)
                if polled is _CHILD_LOST:
                    anchor_lost = True
                    break
                leader_done = isinstance(polled, int)
            else:
                observed = _observe_exit_kqueue_once(proc.pid, 0.0)
                if observed is _CHILD_LOST:
                    anchor_lost = True
                    break
                leader_done = observed is True
            pipe_done = reader_alive is None or not reader_alive()
            if leader_done and pipe_done:
                break
            time.sleep(0.05)
        if not anchor_lost:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(owned_pgid, signal.SIGKILL)
        # Reap the leader LAST, after the final process-group signal.
        try:
            return proc.wait(timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
        except (subprocess.TimeoutExpired, ChildProcessError):
            return None
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            return proc.wait(timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            try:
                return proc.wait(timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return None
    return proc.returncode


async def _settle_posix_process_group_async(
    process: Any,
    owned_pgid: int | None,
    *,
    leader_anchored: bool = False,
    reader_alive: Callable[[], bool] | None = None,
) -> int | None:
    """Settle async POSIX probe without ever signalling an unanchored PGID."""
    if sys.platform != "win32" and owned_pgid is not None:
        if leader_anchored:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(owned_pgid, signal.SIGTERM)
            deadline = time.monotonic() + _PGROUP_SETTLE_TIMEOUT_SECONDS
            pid = getattr(process, "pid", None)
            anchor_lost = False
            while time.monotonic() < deadline:
                if isinstance(pid, int):
                    if hasattr(os, "waitid"):
                        polled = _poll_unreaped_exit(pid)
                        if polled is _CHILD_LOST:
                            anchor_lost = True
                            break
                        leader_done = isinstance(polled, int)
                    else:
                        observed = _observe_exit_kqueue_once(pid, 0.0)
                        if observed is _CHILD_LOST:
                            anchor_lost = True
                            break
                        leader_done = observed is True
                else:
                    leader_done = False
                pipe_done = reader_alive is None or not reader_alive()
                if leader_done and pipe_done:
                    break
                await asyncio.sleep(0.05)
            if not anchor_lost:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(owned_pgid, signal.SIGKILL)
            # Reap the leader LAST, after all group signals have been sent.
            if isinstance(process, _ORIG_POPEN):
                try:
                    return process.wait(timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
                except (subprocess.TimeoutExpired, ChildProcessError):
                    return None
            return None
        # For asyncio.subprocess.Process, only signal while returncode is still
        # None (unreaped); once reaped, the PGID is unanchored and must not be signaled.
        if getattr(process, "returncode", None) is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(owned_pgid, signal.SIGTERM)
            try:
                return int(
                    await asyncio.wait_for(process.wait(), timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
                )
            except asyncio.TimeoutError:
                if getattr(process, "returncode", None) is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(owned_pgid, signal.SIGKILL)
                with contextlib.suppress(asyncio.TimeoutError, OSError):
                    return int(
                        await asyncio.wait_for(
                            process.wait(), timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS
                        )
                    )
        return None
    if getattr(process, "returncode", None) is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.terminate()
        try:
            return int(
                await asyncio.wait_for(process.wait(), timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                return int(
                    await asyncio.wait_for(process.wait(), timeout=_PGROUP_SETTLE_TIMEOUT_SECONDS)
                )
    return None


def _spawn_posix_probe(
    argv: Sequence[str],
    *,
    started_new_session: bool,
) -> subprocess.Popen[bytes]:
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "creationflags": no_window_flags(),
    }
    if started_new_session:
        popen_kwargs["start_new_session"] = True
    return subprocess.Popen(list(argv), **popen_kwargs)


async def _probe_windows_detail(
    name: str, timeout: int, *, config_file: str | None = None,
) -> ProbeResult:
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Windows SSH probe timeout must be a positive integer")
    from ssh_manager import proxy as ssh_proxy
    from ssh_manager.config_sources import SSHProfileSource
    from ssh_manager.process import terminate_ssh_process_tree

    support = getattr(ssh_proxy, "WINDOWS_OWNED_PROBE_VERSION", None)
    if type(support) is not int or support != 1:
        raise RuntimeError("Owned Windows probe support is unavailable; update the SSH runtime")
    executable = shutil.which("ssh")
    if executable is None:
        raise FileNotFoundError("OpenSSH client executable `ssh` is not available")
    source = SSHProfileSource(
        name, config_file=config_file, resolve_timeout=timeout, ssh_executable=executable,
    )
    config = await asyncio.to_thread(source.get_ssh_config)
    args = [executable]
    if config_file is not None:
        args.extend(["-F", config_file])
    args.extend([
        "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
        "-o", "StrictHostKeyChecking=accept-new", name, "exit 0",
    ])
    process = await ssh_proxy.create_ssh_subprocess(
        *args,
        config=config, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    stderr_capture = _StderrTailCapture()
    stderr_stream = getattr(process, "stderr", None)
    drain_task: asyncio.Task[None] | None = (
        asyncio.create_task(_drain_stderr_tail(stderr_stream, stderr_capture))
        if isinstance(stderr_stream, asyncio.StreamReader)
        else None
    )
    timed_out = False
    returncode: int | None = None
    broker_stderr = b""
    try:
        returncode = await _wait_for_root_exit(process, timeout)
        if returncode is None:
            timed_out = True
        elif drain_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(drain_task, timeout=_STDERR_DRAIN_GRACE_SECONDS)
    finally:
        try:
            await terminate_ssh_process_tree(process)
        finally:
            if drain_task is not None:
                if not drain_task.done():
                    drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
            take_stderr = getattr(ssh_proxy, "take_proxy_stderr", None)
            if callable(take_stderr):
                captured = take_stderr(process)
                if isinstance(captured, bytes):
                    broker_stderr = captured
    if not timed_out and returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    combined_stderr = _combine_probe_stderr(broker_stderr, stderr_capture.complete_data())
    return _build_failure_result(
        combined_stderr,
        timed_out=timed_out,
        returncode=returncode,
        timeout=timeout,
    )


async def _probe_windows(
    name: str, timeout: int, *, config_file: str | None = None,
) -> bool:
    return (await _probe_windows_detail(name, timeout, config_file=config_file)).reachable


def _posix_ssh_argv(
    name: str,
    timeout: int,
    *,
    config_file: str | None = None,
) -> list[str]:
    argv = ["ssh"]
    if config_file is not None:
        argv.extend(["-F", config_file])
    argv.extend([
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        name,
        "exit 0",
    ])
    return argv


def _probe_posix_sync_detail(
    name: str,
    timeout: int,
    *,
    config_file: str | None = None,
) -> ProbeResult:
    argv = _posix_ssh_argv(name, timeout, config_file=config_file)
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=timeout,
                creationflags=no_window_flags(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return _build_failure_result(exc.stderr, timed_out=True, timeout=timeout)
        if proc.returncode == 0:
            return ProbeResult(reachable=True, returncode=0)
        raw_stderr = getattr(proc, "stderr", None)
        return _build_failure_result(raw_stderr, returncode=proc.returncode, timeout=timeout)

    started_new_session = sys.platform != "win32"
    child = _spawn_posix_probe(argv, started_new_session=started_new_session)
    owned_pgid = _owned_posix_pgid(child, started_new_session=started_new_session)
    stderr_capture = _StderrTailCapture()
    stop_event = threading.Event()
    reader: threading.Thread | None = None
    if child.stderr is not None:
        reader = threading.Thread(
            target=_drain_sync_stderr_tail,
            args=(child.stderr, stderr_capture, stop_event),
            name="ssh-probe-stderr",
            daemon=True,
        )
        reader.start()
    timed_out = False
    returncode: int | None = None
    anchored = True
    reaped_rc: int | None = None
    try:
        returncode, timed_out, anchored = _wait_popen_unreaped_sync(child, timeout)
        if not timed_out and reader is not None:
            reader.join(timeout=_STDERR_DRAIN_GRACE_SECONDS)
    finally:
        reaped_rc = _settle_posix_process_group_sync(
            child,
            owned_pgid,
            leader_anchored=anchored,
            reader_alive=(reader.is_alive if reader is not None else None),
        )
        stop_event.set()
        if reader is not None:
            reader.join(timeout=0.5)
        if child.stderr is not None and (reader is None or not reader.is_alive()):
            with contextlib.suppress(OSError):
                child.stderr.close()
    if returncode is None and not timed_out:
        returncode = reaped_rc
    if not timed_out and returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    return _build_failure_result(
        stderr_capture.complete_data(),
        timed_out=timed_out,
        returncode=returncode,
        timeout=timeout,
    )


async def _probe_posix_async_detail(
    name: str,
    timeout: int,
    *,
    config_file: str | None = None,
) -> ProbeResult:
    """Async POSIX SSH reachability probe with owned child-process cleanup."""
    argv = _posix_ssh_argv(name, timeout, config_file=config_file)
    started_new_session = sys.platform != "win32"
    if asyncio.create_subprocess_exec is _ORIG_CREATE_SUBPROCESS_EXEC and started_new_session:
        child = _spawn_posix_probe(argv, started_new_session=True)
        owned_pgid = _owned_posix_pgid(child, started_new_session=True)
        stderr_capture = _StderrTailCapture()
        stop_event = threading.Event()
        reader: threading.Thread | None = None
        if child.stderr is not None:
            reader = threading.Thread(
                target=_drain_sync_stderr_tail,
                args=(child.stderr, stderr_capture, stop_event),
                name="ssh-probe-stderr-async",
                daemon=True,
            )
            reader.start()
        timed_out = False
        returncode: int | None = None
        anchored = True
        reaped_rc: int | None = None
        try:
            returncode, timed_out, anchored = await _wait_popen_unreaped_async(child, timeout)
            if not timed_out and reader is not None:
                grace_deadline = time.monotonic() + _STDERR_DRAIN_GRACE_SECONDS
                while reader.is_alive() and time.monotonic() < grace_deadline:
                    await asyncio.sleep(0.02)
        finally:
            try:
                reaped_rc = await _settle_posix_process_group_async(
                    child,
                    owned_pgid,
                    leader_anchored=anchored,
                    reader_alive=(reader.is_alive if reader is not None else None),
                )
            finally:
                stop_event.set()
                if reader is not None:
                    reader.join(timeout=0.5)
                if child.stderr is not None and (reader is None or not reader.is_alive()):
                    with contextlib.suppress(OSError):
                        child.stderr.close()
        if returncode is None and not timed_out:
            returncode = reaped_rc
        if not timed_out and returncode == 0:
            return ProbeResult(reachable=True, returncode=0)
        return _build_failure_result(
            stderr_capture.complete_data(),
            timed_out=timed_out,
            returncode=returncode,
            timeout=timeout,
        )

    exec_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.DEVNULL,
        "stderr": asyncio.subprocess.PIPE,
    }
    if started_new_session:
        exec_kwargs["start_new_session"] = True
    process = await asyncio.create_subprocess_exec(*argv, **exec_kwargs)
    owned_pgid = _owned_posix_pgid(process, started_new_session=started_new_session)
    stderr_capture = _StderrTailCapture()
    drain_task: asyncio.Task[None] | None = (
        asyncio.create_task(_drain_stderr_tail(process.stderr, stderr_capture))
        if process.stderr is not None
        else None
    )
    timed_out = False
    returncode = None
    try:
        returncode = await _wait_for_root_exit(process, timeout)
        if returncode is None:
            timed_out = True
        elif drain_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(drain_task, timeout=_STDERR_DRAIN_GRACE_SECONDS)
    finally:
        try:
            await _settle_posix_process_group_async(process, owned_pgid, leader_anchored=False)
        finally:
            if drain_task is not None:
                if not drain_task.done():
                    drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)
    if not timed_out and returncode == 0:
        return ProbeResult(reachable=True, returncode=0)
    return _build_failure_result(
        stderr_capture.complete_data(),
        timed_out=timed_out,
        returncode=returncode,
        timeout=timeout,
    )


async def _probe_posix_async(
    name: str,
    timeout: int,
    *,
    config_file: str | None = None,
) -> bool:
    return (await _probe_posix_async_detail(name, timeout, config_file=config_file)).reachable


def _probe_with_retries_sync(
    name: str,
    timeout: int,
    *,
    retries: int,
    retry_delay: float,
    probe_fn: Callable[[str, int], ProbeResult],
) -> ProbeResult:
    last = ProbeResult(reachable=False)
    for attempt in range(1, retries + 2):
        last = probe_fn(name, timeout)
        if last.reachable:
            return ProbeResult(reachable=True, attempts=attempt, returncode=last.returncode)
        if attempt > retries or not is_retryable_failure(last):
            return ProbeResult(
                reachable=False,
                reason=last.reason,
                attempts=attempt,
                timed_out=last.timed_out,
                returncode=last.returncode,
                retryable=last.retryable,
            )
        delay = _retry_backoff(attempt, retry_delay)
        if delay > 0:
            time.sleep(delay)
    return ProbeResult(
        reachable=False,
        reason=last.reason,
        attempts=retries + 1,
        timed_out=last.timed_out,
        returncode=last.returncode,
        retryable=last.retryable,
    )


async def _probe_with_retries_async(
    name: str,
    timeout: int,
    *,
    retries: int,
    retry_delay: float,
    probe_coro: Callable[[str, int], Awaitable[ProbeResult]],
) -> ProbeResult:
    last = ProbeResult(reachable=False)
    for attempt in range(1, retries + 2):
        last = await probe_coro(name, timeout)
        if last.reachable:
            return ProbeResult(reachable=True, attempts=attempt, returncode=last.returncode)
        if attempt > retries or not is_retryable_failure(last):
            return ProbeResult(
                reachable=False,
                reason=last.reason,
                attempts=attempt,
                timed_out=last.timed_out,
                returncode=last.returncode,
                retryable=last.retryable,
            )
        delay = _retry_backoff(attempt, retry_delay)
        if delay > 0:
            await asyncio.sleep(delay)
    return ProbeResult(
        reachable=False,
        reason=last.reason,
        attempts=retries + 1,
        timed_out=last.timed_out,
        returncode=last.returncode,
        retryable=last.retryable,
    )


def probe_alias_detail(
    name: str,
    timeout: int,
    *,
    retries: int = 0,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    config_file: str | None = None,
) -> ProbeResult:
    """Probe ``ssh <name> exit 0`` with optional bounded transient retries and diagnostics."""
    _validate_retry_args(retries, retry_delay)
    if IS_WINDOWS:
        return asyncio.run(
            _probe_with_retries_async(
                name,
                timeout,
                retries=retries,
                retry_delay=retry_delay,
                probe_coro=lambda alias, t: _probe_windows_detail(
                    alias, t, config_file=config_file,
                ),
            )
        )
    return _probe_with_retries_sync(
        name,
        timeout,
        retries=retries,
        retry_delay=retry_delay,
        probe_fn=lambda alias, t: _probe_posix_sync_detail(alias, t, config_file=config_file),
    )


def probe_alias(name: str, timeout: int) -> bool:
    """Return ``True`` if ``ssh <name> exit 0`` succeeds within *timeout* seconds.

    A shell-agnostic no-op is required: ``true`` is a POSIX shell builtin that
    does not exist on a pwsh remote shell (the DefaultShell on every
    Windows/dtssh host in this mesh), so it made every such host register as a
    false-negative "unreachable" even though the SSH session itself
    authenticated and ran fine (copilot-extensions#2199). ``exit 0`` is valid,
    no-op syntax under both pwsh and POSIX shells (bash/sh).
    """
    return probe_alias_detail(name, timeout, retries=0).reachable


async def _probe_many_async(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    probe_coro: Callable[[str, int], Awaitable[_R]],
) -> list[_R]:
    """Probe aliases concurrently with bounded fan-out and single-pass cancellation.

    Uses ``asyncio.wait()`` rather than ``asyncio.gather()`` so cancelling the
    parent does not prematurely cancel children and trigger a second cancel
    while slower siblings are awaiting SSH process-tree cleanup.
    """
    if not names:
        return []
    semaphore = asyncio.Semaphore(max(1, int(max_workers)))

    async def _run_one(alias: str) -> _R:
        async with semaphore:
            return await probe_coro(alias, timeout)

    tasks: list[asyncio.Task[_R]] = [asyncio.create_task(_run_one(name)) for name in names]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        return [task.result() for task in tasks]
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _probe_many_windows(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Probe multiple Windows aliases concurrently with bounded fan-out."""
    return await _probe_many_async(
        names,
        timeout,
        max_workers=max_workers,
        probe_coro=lambda alias, t: _probe_windows(alias, t, config_file=config_file),
    )


def supports_async_batch() -> bool:
    """Return True when multi-host probing can use the cancellable asyncio path."""
    return IS_WINDOWS or subprocess.run is _ORIG_SUBPROCESS_RUN


def probe_aliases_detail(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    retries: int = 0,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    config_file: str | None = None,
) -> list[ProbeResult]:
    """Run bounded parallel SSH probes returning sanitized diagnostics per host."""
    _validate_retry_args(retries, retry_delay)
    if IS_WINDOWS:
        return asyncio.run(
            _probe_many_async(
                names,
                timeout,
                max_workers=max_workers,
                probe_coro=lambda alias, t: _probe_with_retries_async(
                    alias,
                    t,
                    retries=retries,
                    retry_delay=retry_delay,
                    probe_coro=lambda target, limit: _probe_windows_detail(
                        target, limit, config_file=config_file,
                    ),
                ),
            )
        )
    return asyncio.run(
        _probe_many_async(
            names,
            timeout,
            max_workers=max_workers,
            probe_coro=lambda alias, t: _probe_with_retries_async(
                alias,
                t,
                retries=retries,
                retry_delay=retry_delay,
                probe_coro=lambda target, limit: _probe_posix_async_detail(
                    target, limit, config_file=config_file,
                ),
            ),
        )
    )


def probe_aliases(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Run bounded parallel SSH probes on one cancellable main-thread event loop."""
    if IS_WINDOWS:
        return asyncio.run(
            _probe_many_windows(
                names,
                timeout,
                max_workers=max_workers,
                config_file=config_file,
            )
        )
    return asyncio.run(
        _probe_many_async(
            names,
            timeout,
            max_workers=max_workers,
            probe_coro=lambda alias, t: _probe_posix_async(alias, t, config_file=config_file),
        )
    )


_ORIG_PROBE_ALIASES = probe_aliases
